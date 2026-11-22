"""
umm.core.ed25519 — Ed25519 signatures in plain Python
=====================================================
The signature scheme UMM identities use (security stage 3).  Implemented
directly from RFC 8032, §5.1, so UMM needs nothing installed; checked against
the RFC's test vectors in tests/test_identity.py.  A signature takes a few
milliseconds — UMM signs and checks once per attach, never per message.

If the ``cryptography`` package happens to be installed it is used instead,
for speed; the results are identical.

    seed = new_seed()                 # 32 random bytes: the private key
    public = public_key(seed)         # 32 bytes, safe to publish
    sig = sign(seed, b'message')      # 64 bytes
    verify(public, b'message', sig)   # True

Constant-time arithmetic is not attempted: Python's integers are not
constant-time.  That suits attach-time proofs on a local network; keep the
seed file private (mode 0600), as with an SSH key.
"""

from __future__ import annotations

import hashlib
import os

__all__ = ['new_seed', 'public_key', 'sign', 'verify']

try:                                    # optional speed-up
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey as _Priv, Ed25519PublicKey as _Pub)
    from cryptography.hazmat.primitives import serialization as _ser
    from cryptography.exceptions import InvalidSignature as _Invalid
    _FAST = True
except Exception:                       # not installed: plain Python below
    _FAST = False

# ── the curve (RFC 8032 §5.1) ─────────────────────────────────────────────────

_p = 2 ** 255 - 19
_q = 2 ** 252 + 27742317777372353535851937790883648493


def _inv(x: int) -> int:
    return pow(x, _p - 2, _p)


_d = -121665 * _inv(121666) % _p
_SQRT_M1 = pow(2, (_p - 1) // 4, _p)


def _sha512(b: bytes) -> bytes:
    return hashlib.sha512(b).digest()


def _sha512_modq(b: bytes) -> int:
    return int.from_bytes(_sha512(b), 'little') % _q


# Points in extended homogeneous coordinates (X, Y, Z, T), x = X/Z, y = Y/Z, xy = T/Z

def _add(P, Q):
    A = (P[1] - P[0]) * (Q[1] - Q[0]) % _p
    B = (P[1] + P[0]) * (Q[1] + Q[0]) % _p
    C = 2 * P[3] * Q[3] * _d % _p
    D = 2 * P[2] * Q[2] % _p
    E, F, G, H = B - A, D - C, D + C, B + A
    return (E * F % _p, G * H % _p, F * G % _p, E * H % _p)


def _mul(s: int, P):
    Q = (0, 1, 1, 0)                    # the neutral element
    while s > 0:
        if s & 1:
            Q = _add(Q, P)
        P = _add(P, P)
        s >>= 1
    return Q


def _equal(P, Q) -> bool:
    return ((P[0] * Q[2] - Q[0] * P[2]) % _p == 0 and
            (P[1] * Q[2] - Q[1] * P[2]) % _p == 0)


def _recover_x(y: int, sign: int):
    if y >= _p:
        return None
    x2 = (y * y - 1) * _inv(_d * y * y + 1) % _p
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_p + 3) // 8, _p)
    if (x * x - x2) % _p != 0:
        x = x * _SQRT_M1 % _p
    if (x * x - x2) % _p != 0:
        return None
    if (x & 1) != sign:
        x = _p - x
    return x


_gy = 4 * _inv(5) % _p
_gx = _recover_x(_gy, 0)
_G = (_gx, _gy, 1, _gx * _gy % _p)


def _compress(P) -> bytes:
    zi = _inv(P[2])
    x, y = P[0] * zi % _p, P[1] * zi % _p
    return (y | ((x & 1) << 255)).to_bytes(32, 'little')


def _decompress(s: bytes):
    if len(s) != 32:
        return None
    y = int.from_bytes(s, 'little')
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    return None if x is None else (x, y, 1, x * y % _p)


def _expand(seed: bytes):
    if len(seed) != 32:
        raise ValueError("an Ed25519 private key (seed) is 32 bytes")
    h = _sha512(seed)
    a = int.from_bytes(h[:32], 'little')
    a &= (1 << 254) - 8
    a |= (1 << 254)
    return a, h[32:]


# ── public API ────────────────────────────────────────────────────────────────

def new_seed() -> bytes:
    """A new private key: 32 random bytes from the operating system."""
    return os.urandom(32)


def public_key(seed: bytes) -> bytes:
    """The 32-byte public key for a 32-byte seed."""
    if _FAST:
        return _Priv.from_private_bytes(seed).public_key().public_bytes(
            _ser.Encoding.Raw, _ser.PublicFormat.Raw)
    a, _ = _expand(seed)
    return _compress(_mul(a, _G))


def sign(seed: bytes, message: bytes) -> bytes:
    """A 64-byte signature of message."""
    if _FAST:
        return _Priv.from_private_bytes(seed).sign(message)
    a, prefix = _expand(seed)
    A = _compress(_mul(a, _G))
    r = _sha512_modq(prefix + message)
    Rs = _compress(_mul(r, _G))
    h = _sha512_modq(Rs + A + message)
    s = (r + h * a) % _q
    return Rs + s.to_bytes(32, 'little')


def verify(public: bytes, message: bytes, signature: bytes) -> bool:
    """True if signature is the holder of public's signature of message."""
    if len(public) != 32 or len(signature) != 64:
        return False
    if _FAST:
        try:
            _Pub.from_public_bytes(public).verify(signature, message)
            return True
        except (_Invalid, ValueError):
            return False
    A = _decompress(public)
    R = _decompress(signature[:32])
    if A is None or R is None:
        return False
    s = int.from_bytes(signature[32:], 'little')
    if s >= _q:
        return False
    h = _sha512_modq(signature[:32] + public + message)
    return _equal(_mul(s, _G), _add(R, _mul(h, A)))
