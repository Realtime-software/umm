"""
umm.core.keybox — handing a key to one identity over an open bus
================================================================
Security stage 4: the key service gives each identity the sealing keys it
is entitled to.  Its replies travel on the bus like any message, so each
key is put in a *box* only the requesting identity can open: X25519 key
agreement with the identity's own key pair (its Ed25519 key, converted as
libsodium does), then XChaCha20-Poly1305.

    box = seal_to(identity_public, key, aad)       # the key service
    key = open_box(identity_seed, box, aad)        # the agent

A box is 32 bytes of the sender's one-time X25519 public key, a 24-byte
nonce, then the ciphertext and tag.  The working key is
HMAC-SHA256(shared secret, "UMM-KEYBOX" + one-time key + recipient key).
X25519 is plain Python (RFC 7748), checked against its test vectors in
tests/test_keyservice.py.
"""

from __future__ import annotations

import hashlib
import hmac
import os

from . import xchacha

_P = 2 ** 255 - 19
_A24 = 121665


def _clamp(k: bytes) -> int:
    b = bytearray(k[:32])
    b[0] &= 248
    b[31] &= 127
    b[31] |= 64
    return int.from_bytes(b, 'little')


def x25519(scalar: bytes, u: bytes) -> bytes:
    """X25519(k, u) (RFC 7748 §5), Montgomery ladder."""
    k = _clamp(scalar)
    x1 = int.from_bytes(u, 'little') & ((1 << 255) - 1)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for t in reversed(range(255)):
        kt = (k >> t) & 1
        swap ^= kt
        if swap:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = kt
        a, b = (x2 + z2) % _P, (x2 - z2) % _P
        aa, bb = a * a % _P, b * b % _P
        e = (aa - bb) % _P
        c, d = (x3 + z3) % _P, (x3 - z3) % _P
        da, cb = d * a % _P, c * b % _P
        x3 = (da + cb) ** 2 % _P
        z3 = x1 * (da - cb) ** 2 % _P
        x2 = aa * bb % _P
        z2 = e * (aa + _A24 * e) % _P
    if swap:
        x2, z2 = x3, z3
    return (x2 * pow(z2, _P - 2, _P) % _P).to_bytes(32, 'little')


BASE = (9).to_bytes(32, 'little')


def public_from_seed(seed: bytes) -> bytes:
    """The X25519 public key of an Ed25519 private key (seed)."""
    return x25519(hashlib.sha512(seed).digest()[:32], BASE)


def x_public_from_ed(ed_public: bytes) -> bytes:
    """An Ed25519 public key as an X25519 one: u = (1 + y) / (1 - y)."""
    y = int.from_bytes(ed_public, 'little') & ((1 << 255) - 1)
    u = (1 + y) * pow((1 - y) % _P, _P - 2, _P) % _P
    return u.to_bytes(32, 'little')


def _box_key(shared: bytes, eph: bytes, recipient: bytes) -> bytes:
    if shared == bytes(32):
        raise ValueError("unusable key agreement")
    return hmac.new(shared, b'UMM-KEYBOX' + eph + recipient, hashlib.sha256).digest()


def seal_to(ed_public: bytes, plaintext: bytes, aad: bytes = b'') -> bytes:
    """A box only the holder of ed_public's private key can open."""
    recipient = x_public_from_ed(ed_public)
    eph_secret = os.urandom(32)
    eph = x25519(eph_secret, BASE)
    key = _box_key(x25519(eph_secret, recipient), eph, recipient)
    nonce = os.urandom(24)
    return eph + nonce + xchacha.encrypt(key, nonce, plaintext, aad)


def open_box(seed: bytes, box: bytes, aad: bytes = b'') -> bytes:
    """What seal_to put in the box; xchacha.AuthError if it is not ours."""
    if len(box) < 32 + 24 + 16:
        raise xchacha.AuthError("too short to be a key box")
    eph, nonce, ct = box[:32], box[32:56], box[56:]
    scalar = hashlib.sha512(seed).digest()[:32]
    key = _box_key(x25519(scalar, eph), eph, x25519(scalar, BASE))
    return xchacha.decrypt(key, nonce, ct, aad)
