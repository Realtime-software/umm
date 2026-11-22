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
"""

from __future__ import annotations

import base64
import configparser
import os
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

from . import ed25519

# Meta words on the Raw TLVs that carry the exchange
META_CHALLENGE = 0x55430001          # 'UC' 1: in INIT, from umm_link
META_PROOF     = 0x55430002          # 'UC' 2: in ATTACH, from the agent

CHALLENGE_LEN = 32
TIERS = ('authenticated', 'privileged')
_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')


@dataclass
class Identity:
    name:   str
    public: bytes            # 32-byte Ed25519 public key
    tier:   str = 'authenticated'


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
        p.read(path)
    out: Dict[str, Identity] = {}
    for section in p.sections():
        if not section.startswith('identity.'):
            continue
        name = section[len('identity.'):]
        s = p[section]
        tier = s.get('tier', 'authenticated').strip()
        if tier not in TIERS:
            raise ValueError(f"[{section}] tier must be one of {TIERS}, not {tier!r}")
        out[name] = Identity(name, decode_key(s.get('key', '')), tier)
    return out


def add_identity(path, ident: Identity) -> None:
    """Add (or replace) one identity in identities.conf, keeping the rest."""
    p = configparser.ConfigParser(inline_comment_prefixes=('#',))
    if os.path.exists(path):
        p.read(path)
    section = f'identity.{ident.name}'
    if not p.has_section(section):
        p.add_section(section)
    p[section]['key'] = encode_key(ident.public)
    p[section]['tier'] = ident.tier
    _write(path, p)


def remove_identity(path, name: str) -> bool:
    p = configparser.ConfigParser(inline_comment_prefixes=('#',))
    if not os.path.exists(path):
        return False
    p.read(path)
    found = p.remove_section(f'identity.{name}')
    if found:
        _write(path, p)
    return found


def _write(path, p: configparser.ConfigParser) -> None:
    header = ("# identities.conf — who may prove an identity to this UMM system\n"
              "# Public keys only: safe to read.  Managed with: runumm identity ...\n\n")
    tmp = str(path) + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(header)
        p.write(f)
    os.replace(tmp, path)


# ── key files ─────────────────────────────────────────────────────────────────

def write_key(path, seed: bytes) -> None:
    """Write a private key file, readable by its owner only."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='ascii') as f:
        f.write(encode_key(seed) + '\n')
    os.chmod(path, 0o600)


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
