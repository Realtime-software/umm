"""
umm.core.identity — who an agent is, and proving it
===================================================
Security stage 3.  An identity is a name with an Ed25519 key pair.  The
public half is listed in ``identities.conf`` with the identity's tier; the
private half (a 32-byte seed) is kept by the agent, in ``keys/NAME.key``.

    [identity.hall-panel]
    key  = ed25519:W3x...=          # the public key, base64
    tier = authenticated            # or privileged

identities.conf holds public keys only, so it is safe to read and to back up
— like SSH's authorized_keys.  A key file is private (mode 0600).  Neither is
part of a release: they belong to one installation.

Proving an identity at attach (umm_link --auth):

1. umm_link adds a one-time Challenge — Raw (32 random bytes), meta
   META_CHALLENGE — to the INIT it relays from the router.
2. The agent attaches with its identity name as the LogId login, and a
   Proof — Raw (64-byte signature), meta META_PROOF — in its ATTACH.
3. umm_link checks the proof against identities.conf and tells the router
   ``identity=NAME`` and ``tier=…`` (AttachFacts).

The signature covers the challenge, the router id, the attach id and the
name (proof_message), so it is useless on any other connection and no secret
ever crosses the wire.

Enrollment (umm_link --enroll) — a device that is not listed yet asks to join:

1. It makes its own key pair; the private key never leaves it.
2. It attaches as above, adding its public key — Raw (32 bytes), meta
   META_ENROLL — and signing the challenge with the new key, which shows it
   holds the private half.
3. umm_link does not admit it.  It records a pending request beside
   identities.conf (enroll-pending.json) and publishes EnrollRequest with the
   key's fingerprint (e.g. 7F3A-91C2-04BD), which the device can show too.
4. A person approves it — runumm identity approve NAME, or a privileged agent
   on the bus — and only then is it written to identities.conf.
5. The device's next attach is an ordinary proof.

Requests are taken always, or only while an enrollment window is open
(enroll-window, opened by runumm identity enroll --for 2m).

Password identities (runumm identity new NAME --password): the key pair is
derived from the password, so a person needs only to remember it — no key
file — and the exchange above is unchanged: the password never crosses the
wire.  The seed is scrypt(password, "UMM-PW" + this installation's salt +
name), N = 2^15, r = 8, p = 1.  The installation salt is random, kept in
identities.conf ([umm] salt) and sent by umm_link in INIT — Raw (16 bytes),
meta META_SALT — so a guess made for one UMM system is useless on another.
Because the public key now lets someone test password guesses (slowly),
identities.conf is written owner-only while it holds a password identity.
"""

from __future__ import annotations

import base64
import configparser
import hashlib
import json
import time
import os
import re
import struct
from dataclasses import dataclass

from .private import make_private
from pathlib import Path
from typing import Dict, List, Optional

from . import ed25519

# Meta words on the Raw TLVs that carry the exchange
META_CHALLENGE = 0x55430001          # 'UC' 1: in INIT, from umm_link
META_PROOF     = 0x55430002          # 'UC' 2: in ATTACH, from the agent
META_ENROLL    = 0x55430003          # 'UC' 3: in ATTACH, a new public key asking to join
META_SALT      = 0x55430004          # 'UC' 4: in INIT, this installation's password salt

SALT_LEN = 16
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1
MIN_PASSWORD = 8

CHALLENGE_LEN = 32
TIERS = ('authenticated', 'privileged')
_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')


@dataclass
class Identity:
    name:   str
    public: bytes            # 32-byte Ed25519 public key
    tier:   str = 'authenticated'
    kind:   str = 'key'          # 'key' (a key file) or 'password'


def valid_name(name: str) -> bool:
    """Letters, digits, '.', '_' and '-'; 1–64 characters, not starting with punctuation."""
    return bool(_NAME_RE.match(name or ''))


def encode_key(raw: bytes) -> str:
    return 'ed25519:' + base64.b64encode(raw).decode('ascii')


def decode_key(text: str) -> bytes:
    kind, _, b64 = text.strip().partition(':')
    if kind != 'ed25519' or not b64:
        raise ValueError(f"not an ed25519 key: {text!r}")
    raw = base64.b64decode(b64)
    if len(raw) != 32:
        raise ValueError("an ed25519 key is 32 bytes")
    return raw


# ── identities.conf ───────────────────────────────────────────────────────────

def load_identities(path) -> Dict[str, Identity]:
    """Read identities.conf: name → Identity.  A missing file is empty."""
    p = configparser.ConfigParser(inline_comment_prefixes=('#',))
    if path and os.path.exists(path):
        p.read(path, encoding='utf-8')
    out: Dict[str, Identity] = {}
    for section in p.sections():
        if not section.startswith('identity.'):
            continue
        name = section[len('identity.'):]
        s = p[section]
        tier = s.get('tier', 'authenticated').strip()
        if tier not in TIERS:
            raise ValueError(f"[{section}] tier must be one of {TIERS}, not {tier!r}")
        kind = s.get('kind', 'key').strip()
        out[name] = Identity(name, decode_key(s.get('key', '')), tier,
                             'password' if kind == 'password' else 'key')
    return out


def add_identity(path, ident: Identity) -> None:
    """Add (or replace) one identity in identities.conf, keeping the rest."""
    p = configparser.ConfigParser(inline_comment_prefixes=('#',))
    if os.path.exists(path):
        p.read(path, encoding='utf-8')
    section = f'identity.{ident.name}'
    if not p.has_section(section):
        p.add_section(section)
    p[section]['key'] = encode_key(ident.public)
    p[section]['tier'] = ident.tier
    if ident.kind == 'password':
        p[section]['kind'] = 'password'
    elif p.has_option(section, 'kind'):
        p.remove_option(section, 'kind')
    _write(path, p)


def remove_identity(path, name: str) -> bool:
    p = configparser.ConfigParser(inline_comment_prefixes=('#',))
    if not os.path.exists(path):
        return False
    p.read(path, encoding='utf-8')
    found = p.remove_section(f'identity.{name}')
    if found:
        _write(path, p)
    return found


def _write(path, p: configparser.ConfigParser) -> None:
    header = ("# identities.conf — who may prove an identity to this UMM system\n"
              "# Public keys only: safe to read.  Managed with: runumm identity ...\n\n")
    private = any(p.get(sec, 'kind', fallback='') == 'password' for sec in p.sections())
    tmp = str(path) + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o644)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(header)
        p.write(f)
    if private:
        make_private(tmp)                  # password hashes: this user only
    elif os.name == 'posix':
        os.chmod(tmp, 0o644)
    os.replace(tmp, path)


# ── key files ─────────────────────────────────────────────────────────────────

def write_key(path, seed: bytes) -> None:
    """Write a private key file, readable by its owner only."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='ascii') as f:
        f.write(encode_key(seed) + '\n')
    make_private(path)


def read_key(path) -> bytes:
    with open(path, encoding='ascii') as f:
        return decode_key(f.read())


# ── the attach proof ──────────────────────────────────────────────────────────

def proof_message(challenge: bytes, router_id: int, attach_id: int, name: str) -> bytes:
    """What the agent signs: bound to this challenge, connection and name."""
    return (b'UMM-ATTACH\x00' + challenge +
            struct.pack('!II', router_id & 0xFFFFFFFF, attach_id & 0xFFFFFFFF) +
            name.encode('utf-8'))


def make_proof(seed: bytes, challenge: bytes, router_id: int, attach_id: int,
               name: str) -> bytes:
    return ed25519.sign(seed, proof_message(challenge, router_id, attach_id, name))


def check_proof(ident: Optional[Identity], challenge: bytes, router_id: int,
                attach_id: int, name: str, proof: bytes) -> bool:
    if ident is None or ident.name != name:
        return False
    return ed25519.verify(ident.public, proof_message(challenge, router_id, attach_id, name),
                          proof)


# ── enrollment ────────────────────────────────────────────────────────────────

PENDING_FILE = 'enroll-pending.json'
WINDOW_FILE = 'enroll-window'
PENDING_TTL = 3600          # a request not repeated for an hour is dropped
PENDING_MAX = 32            # requests held at once; more are refused


def fingerprint(public: bytes) -> str:
    """A short, readable digest of a public key: 7F3A-91C2-04BD (48 bits)."""
    h = hashlib.sha256(public).hexdigest()[:12].upper()
    return f"{h[0:4]}-{h[4:8]}-{h[8:12]}"


def pending_path(identities_path) -> Path:
    return Path(identities_path).resolve().parent / PENDING_FILE


def window_path(identities_path) -> Path:
    return Path(identities_path).resolve().parent / WINDOW_FILE


def load_pending(path, now: Optional[float] = None) -> List[dict]:
    """The pending requests still current: dicts with name, key, fingerprint,
    link, address, first, last, count, by."""
    now = time.time() if now is None else now
    try:
        with open(path, encoding='utf-8') as f:
            items = json.load(f)
    except (OSError, ValueError):
        return []
    return [r for r in items if isinstance(r, dict) and now - r.get('last', 0) < PENDING_TTL]


def _save_pending(path, items: List[dict]) -> None:
    tmp = str(path) + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(items, f, indent=1)
    make_private(tmp)
    os.replace(tmp, path)


def add_pending(path, name: str, public: bytes, link: str, address: str,
                by: str = '') -> Optional[dict]:
    """Record (or refresh) a request.  Returns it, with ``new`` True the first
    time; None if PENDING_MAX requests are already waiting."""
    now = time.time()
    items = load_pending(path, now)
    fp = fingerprint(public)
    for r in items:
        if r['name'] == name and r['fingerprint'] == fp:
            r.update(last=now, count=r.get('count', 1) + 1, link=link, address=address)
            _save_pending(path, items)
            return dict(r, new=False)
    if len(items) >= PENDING_MAX:
        return None
    r = {'name': name, 'key': encode_key(public), 'fingerprint': fp, 'link': link,
         'address': address, 'first': now, 'last': now, 'count': 1, 'by': by}
    items.append(r)
    _save_pending(path, items)
    return dict(r, new=True)


def find_pending(path, name: str, fp: Optional[str] = None) -> List[dict]:
    fp = (fp or '').upper()
    return [r for r in load_pending(path) if r['name'] == name
            and (not fp or r['fingerprint'] == fp)]


def remove_pending(path, name: str, fp: Optional[str] = None) -> List[dict]:
    """Remove the matching requests; returns them."""
    fp = (fp or '').upper()
    items = load_pending(path)
    gone = [r for r in items if r['name'] == name and (not fp or r['fingerprint'] == fp)]
    if gone:
        _save_pending(path, [r for r in items if r not in gone])
    return gone


def approve(identities, name: str, fp: Optional[str] = None,
            tier: str = 'authenticated') -> Identity:
    """Turn a pending request into an identity in identities.conf.

    ValueError if there is no such request, more than one (give the
    fingerprint), the name is already listed, or the tier is wrong."""
    if tier not in TIERS:
        raise ValueError(f"tier must be one of {', '.join(TIERS)}, not {tier!r}")
    pend = pending_path(identities)
    found = find_pending(pend, name, fp)
    if not found:
        raise ValueError(f"no pending request for '{name}'"
                         + (f" with fingerprint {fp.upper()}" if fp else ''))
    if len(found) > 1:
        raise ValueError(f"{len(found)} requests for '{name}' "
                         f"({', '.join(r['fingerprint'] for r in found)}): give the fingerprint")
    if name in load_identities(identities):
        raise ValueError(f"'{name}' is already an identity — remove it first")
    ident = Identity(name, decode_key(found[0]['key']), tier)
    add_identity(identities, ident)
    remove_pending(pend, name, found[0]['fingerprint'])
    return ident


def open_window(path, seconds: float) -> None:
    """Accept enrollment requests for this many seconds (0 closes)."""
    if seconds <= 0:
        try:
            os.remove(path)
        except OSError:
            pass
        return
    with open(path, 'w', encoding='ascii') as f:
        f.write(f"{time.time() + seconds:.0f}\n")


def window_left(path) -> float:
    """Seconds the enrollment window has left; 0 when closed."""
    try:
        with open(path, encoding='ascii') as f:
            return max(0.0, float(f.read().strip()) - time.time())
    except (OSError, ValueError):
        return 0.0


# ── password identities ───────────────────────────────────────────────────────

def install_salt(path, create: bool = False) -> Optional[bytes]:
    """This installation's password salt, from identities.conf [umm] salt;
    made (and saved) if create and there is none.  None if there is none."""
    p = configparser.ConfigParser(inline_comment_prefixes=('#',))
    if path and os.path.exists(path):
        p.read(path, encoding='utf-8')
    text = p.get('umm', 'salt', fallback='').strip()
    if text:
        try:
            raw = base64.b64decode(text)
            if len(raw) == SALT_LEN:
                return raw
        except ValueError:
            pass
    if not create:
        return None
    raw = os.urandom(SALT_LEN)
    if not p.has_section('umm'):
        p.add_section('umm')
    p['umm']['salt'] = base64.b64encode(raw).decode('ascii')
    _write(path, p)
    return raw


def password_seed(password: str, salt: bytes, name: str) -> bytes:
    """The Ed25519 seed for a password identity (scrypt; ~0.1-0.3 s)."""
    import unicodedata
    pw = unicodedata.normalize('NFC', password).encode('utf-8')
    return hashlib.scrypt(pw, salt=b'UMM-PW\x00' + salt + name.encode('utf-8'),
                          n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, maxmem=64 * 1024 * 1024,
                          dklen=32)


def password_identity(path, name: str, password: str, tier: str = 'authenticated',
                      ) -> Identity:
    """Add (or replace) a password identity in identities.conf."""
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"a password needs at least {MIN_PASSWORD} characters")
    salt = install_salt(path, create=True)
    ident = Identity(name, ed25519.public_key(password_seed(password, salt, name)),
                     tier, 'password')
    add_identity(path, ident)
    return ident
