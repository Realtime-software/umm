"""
umm.core.seal — sealed fields and match tokens
==============================================
Security stage 4: who may *read*.  A message stays visible on the bus —
the router routes it, the parser shows it, the database stores it, replay
replays it — but chosen fields are sealed: encrypted with a named key, so
only holders of that key can read them, and nobody can alter them unseen.

A sealed field is one TLV, type Sealed (21), holding three fields:

    Char [key name] · Raw [24-byte nonce] · Raw [ciphertext + 16-byte tag]

The ciphertext is XChaCha20-Poly1305 (umm.core.xchacha) of ordinary TLVs:
first a UTime — when it was sealed — then the sealed fields themselves.  The
associated data is ``"UMM-SEAL\\0" + mtype + subtype + key name``, so a seal
cannot be cut from one message and pasted into another.  A receiver that acts
on seals keeps a ReplayGuard: a seal older than the window (5 minutes), or
seen before, is refused — a recorded "unlock" cannot be sent again.

Match tokens let the router route on a secret value without learning it:

    Raw [16 bytes]  meta 0x55430010 + slot  =  HMAC-SHA256(token key, type ‖ meta ‖ value)

A sender adds the token beside the sealed field; a subscriber with the key
subscribes to the same token (match EQ).  Equality only, and a repeated
value is recognisable as a repeat.

Keys are 32 random bytes, kept one per file in ``keys/seal/NAME.key``
(``xchacha20:`` + base64, mode 0600), made with ``runumm key new NAME`` and
given to the agents that should read.  Two working keys are derived from
each: one for sealing, one for tokens.

    ring = Keyring.load(['door'])                  # keys/seal/door.key
    t = ring.seal('door', 5001, 101, [TLV(INT, ...)])
    fields = ring.open(t, 5001, 101)               # [TLV(INT, ...)], or SealError
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import struct
import threading
import time
from pathlib import Path

from .private import make_private
from typing import Dict, Iterable, List, Optional, Tuple

from . import xchacha
from .tlv import TLV, TLVBuffer, TLV_RAW, TLV_STRING, TLV_UTIME, TLV_SEALED, decode_all

META_MATCH_TOKEN = 0x55430010     # 'UC' 0x10: a match token (slots add 0-15)
NONCE_LEN = 24
TOKEN_LEN = 16
WINDOW = 300.0                    # seconds a seal is accepted for, either way
KEY_DIR = Path('keys') / 'seal'
_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')


class SealError(ValueError):
    """A seal that cannot be opened, or that is refused (stale or replayed)."""


def valid_name(name: str) -> bool:
    return bool(_NAME_RE.match(name or ''))


# ── key files ─────────────────────────────────────────────────────────────────

def key_path(name: str, key_dir=None) -> Path:
    return Path(key_dir or KEY_DIR) / f'{name}.key'


def new_key() -> bytes:
    return os.urandom(32)


def write_key(path, key: bytes) -> None:
    """Write a sealing key file, readable by its owner only."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    make_private(path.parent, directory=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='ascii') as f:
        f.write('xchacha20:' + base64.b64encode(key).decode('ascii') + '\n')
    make_private(path)


def read_key(path) -> bytes:
    with open(path, encoding='ascii') as f:
        kind, _, b64 = f.read().strip().partition(':')
    if kind != 'xchacha20' or not b64:
        raise ValueError(f"{path}: not a sealing key")
    key = base64.b64decode(b64)
    if len(key) != 32:
        raise ValueError(f"{path}: a sealing key is 32 bytes")
    return key


def fingerprint(key: bytes) -> str:
    """Short, safe to show: tells two copies of a key apart from different keys."""
    h = hashlib.sha256(b'UMM-SEAL-ID\x00' + key).hexdigest()[:12].upper()
    return f"{h[0:4]}-{h[4:8]}-{h[8:12]}"


def _derive(key: bytes, purpose: bytes) -> bytes:
    return hmac.new(key, b'UMM-SEAL-' + purpose, hashlib.sha256).digest()


def _aad(mtype: int, subtype: int, name: str) -> bytes:
    return b'UMM-SEAL\x00' + struct.pack('!ii', mtype, subtype) + name.encode('utf-8')


# ── what a Sealed field looks like from outside ──────────────────────────────

def parts(value: bytes) -> Tuple[str, bytes, bytes]:
    """(key name, nonce, ciphertext+tag) of a Sealed field's value."""
    tl = decode_all(value)
    if len(tl) < 3 or tl[0].type_id != TLV_STRING or tl[1].type_id != TLV_RAW \
            or tl[2].type_id != TLV_RAW or len(tl[1].value) != NONCE_LEN:
        raise SealError("not a well-formed Sealed field")
    return tl[0].value.rstrip(b'\x00').decode('utf-8', 'replace'), bytes(tl[1].value), \
        bytes(tl[2].value)


def describe(value: bytes) -> str:
    """``Sealed[door] 48 bytes`` — what anyone without the key sees."""
    name, _, ct = parts(value)
    return f"Sealed[{name}] {max(0, len(ct) - 16)} bytes"


# ── replay ────────────────────────────────────────────────────────────────────

class ReplayGuard:
    """Refuses a seal sealed more than ``window`` seconds from now, or seen
    already.  Keep one per receiving agent (an observer such as the parser
    need not: seeing a message twice is not acting on it twice)."""

    def __init__(self, window: float = WINDOW) -> None:
        self.window = window
        self._seen: Dict[bytes, float] = {}
        self._lock = threading.Lock()

    def check(self, nonce: bytes, sealed_at: float, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        if abs(now - sealed_at) > self.window:
            raise SealError(f"stale: sealed {now - sealed_at:+.0f} s ago "
                            f"(accepted within {self.window:.0f} s — check the clocks)")
        with self._lock:
            if nonce in self._seen:
                raise SealError("replayed: this seal has been opened before")
            # forget what can no longer pass the time check
            if len(self._seen) > 1024:
                cutoff = now - 2 * self.window
                self._seen = {n: t for n, t in self._seen.items() if t > cutoff}
            self._seen[nonce] = now


# ── the keyring ───────────────────────────────────────────────────────────────

class Keyring:
    """The sealing keys an agent holds, by name."""

    def __init__(self, keys: Optional[Dict[str, bytes]] = None) -> None:
        self.keys: Dict[str, bytes] = {}
        for name, key in (keys or {}).items():
            self.add(name, key)

    @classmethod
    def load(cls, names: Iterable[str], key_dir=None) -> 'Keyring':
        ring = cls()
        for name in names:
            ring.add(name, read_key(key_path(name, key_dir)))
        return ring

    def add(self, name: str, key: bytes) -> None:
        if not valid_name(name):
            raise ValueError(f"{name!r} is not a valid key name")
        if len(key) != 32:
            raise ValueError("a sealing key is 32 bytes")
        self.keys[name] = key

    def __contains__(self, name: str) -> bool:
        return name in self.keys

    def __bool__(self) -> bool:
        return bool(self.keys)

    def _key(self, name: str) -> bytes:
        try:
            return self.keys[name]
        except KeyError:
            raise SealError(f"no key '{name}'")

    # sealing
    def seal(self, name: str, mtype: int, subtype: int, fields: List[TLV],
             now: Optional[float] = None) -> TLV:
        """A Sealed field holding ``fields``, for a message (mtype, subtype)."""
        key = _derive(self._key(name), b'ENC')
        t = time.time() if now is None else now
        secs = int(t)
        plain = TLVBuffer()
        plain.add(TLV(type_id=TLV_UTIME, value=struct.pack('!IHhhxx', secs,
                                                            int((t - secs) * 1000), 0, 0)))
        for f in fields:
            plain.add(f)
        nonce = os.urandom(NONCE_LEN)
        ct = xchacha.encrypt(key, nonce, plain.encode(), _aad(mtype, subtype, name))
        outer = TLVBuffer()
        outer.add(TLV(type_id=TLV_STRING, value=name.encode('utf-8') + b'\x00'))
        outer.add(TLV(type_id=TLV_RAW, value=nonce))
        outer.add(TLV(type_id=TLV_RAW, value=ct))
        return TLV(type_id=TLV_SEALED, value=outer.encode())

    def open(self, sealed: TLV, mtype: int, subtype: int,
             guard: Optional[ReplayGuard] = None) -> List[TLV]:
        """The fields inside a Sealed field.  SealError if it is not ours to
        open, will not open (wrong key, altered, moved to another message),
        or — with a guard — is stale or replayed."""
        name, nonce, ct = parts(sealed.value)
        key = _derive(self._key(name), b'ENC')
        try:
            plain = xchacha.decrypt(key, nonce, ct, _aad(mtype, subtype, name))
        except xchacha.AuthError:
            raise SealError(f"Sealed[{name}] does not open: altered, the wrong key, "
                            f"or taken from another message")
        fields = decode_all(plain)
        if not fields or fields[0].type_id != TLV_UTIME:
            raise SealError(f"Sealed[{name}]: no seal time inside")
        secs, ms = struct.unpack('!IH', fields[0].value[:6])
        if guard is not None:
            guard.check(nonce, secs + ms / 1000.0)
        return fields[1:]

    def open_all(self, fields: List[TLV], mtype: int, subtype: int,
                 guard: Optional[ReplayGuard] = None) -> List[TLV]:
        """A message's fields with each Sealed field this keyring can open
        replaced by what it holds.  Seals for other keys are left as they
        are; one of ours that will not open raises SealError."""
        out: List[TLV] = []
        for f in fields:
            if f.type_id == TLV_SEALED and parts(f.value)[0] in self.keys:
                out.extend(self.open(f, mtype, subtype, guard))
            else:
                out.append(f)
        return out

    # match tokens
    def token(self, name: str, field: TLV, slot: int = 0, match: int = 0) -> TLV:
        """The match token for a field's value: send it beside the sealed
        field, or subscribe to it (with match EQ = 0) to receive messages
        whose sealed field holds that value.  ``slot`` (0-15) tells several
        tokens in one message apart."""
        if not 0 <= slot <= 15:
            raise ValueError("a token slot is 0-15")
        meta = META_MATCH_TOKEN + slot
        tok = hmac.new(_derive(self._key(name), b'TOKEN'),
                       struct.pack('!II', field.type_id, field.meta) + bytes(field.value),
                       hashlib.sha256).digest()[:TOKEN_LEN]
        return TLV(type_id=TLV_RAW, value=tok, meta=meta, match=match)


def list_keys(key_dir=None) -> Dict[str, bytes]:
    """Every key in keys/seal/: name → key (unreadable files are skipped)."""
    out: Dict[str, bytes] = {}
    d = Path(key_dir or KEY_DIR)
    if d.is_dir():
        for p in sorted(d.glob('*.key')):
            try:
                out[p.stem] = read_key(p)
            except (OSError, ValueError):
                pass
    return out
