"""
umm.core.xchacha — XChaCha20-Poly1305 in plain Python
=====================================================
The authenticated encryption UMM's sealed fields use (security stage 4):
ChaCha20 and Poly1305 from RFC 8439, with the 24-byte-nonce extension
(HChaCha20) from draft-irtf-cfrg-xchacha.  A 24-byte nonce is large enough
to choose at random for every seal, so no counter has to be kept.

    ct = encrypt(key, nonce, plaintext, aad)    # ciphertext + 16-byte tag
    pt = decrypt(key, nonce, ct, aad)           # raises AuthError if altered

Plain Python, so UMM needs nothing installed; checked against OpenSSL's
ChaCha20 and Poly1305 in tests/test_seal.py.  Not constant-time — suited
to messages on a local network, not to secrets an attacker can time.
"""

from __future__ import annotations

import hmac
import struct

__all__ = ['AuthError', 'encrypt', 'decrypt', 'chacha20_block', 'hchacha20', 'poly1305']

_M32 = 0xFFFFFFFF
_SIGMA = struct.unpack('<4I', b'expand 32-byte k')


class AuthError(ValueError):
    """The ciphertext, its associated data or the key is wrong."""


def _quarter(s, a, b, c, d):
    s[a] = (s[a] + s[b]) & _M32; s[d] ^= s[a]; s[d] = ((s[d] << 16) | (s[d] >> 16)) & _M32
    s[c] = (s[c] + s[d]) & _M32; s[b] ^= s[c]; s[b] = ((s[b] << 12) | (s[b] >> 20)) & _M32
    s[a] = (s[a] + s[b]) & _M32; s[d] ^= s[a]; s[d] = ((s[d] << 8) | (s[d] >> 24)) & _M32
    s[c] = (s[c] + s[d]) & _M32; s[b] ^= s[c]; s[b] = ((s[b] << 7) | (s[b] >> 25)) & _M32


def _rounds(s):
    for _ in range(10):
        _quarter(s, 0, 4, 8, 12); _quarter(s, 1, 5, 9, 13)
        _quarter(s, 2, 6, 10, 14); _quarter(s, 3, 7, 11, 15)
        _quarter(s, 0, 5, 10, 15); _quarter(s, 1, 6, 11, 12)
        _quarter(s, 2, 7, 8, 13); _quarter(s, 3, 4, 9, 14)


def chacha20_block(key: bytes, counter: int, nonce: bytes) -> bytes:
    """One 64-byte ChaCha20 block (RFC 8439 §2.3): 32-byte key, 12-byte nonce."""
    init = list(_SIGMA) + list(struct.unpack('<8I', key)) + [counter & _M32] + \
        list(struct.unpack('<3I', nonce))
    s = init[:]
    _rounds(s)
    return struct.pack('<16I', *((x + y) & _M32 for x, y in zip(s, init)))


def hchacha20(key: bytes, nonce16: bytes) -> bytes:
    """The 32-byte subkey for XChaCha20 (draft-irtf-cfrg-xchacha §2.2)."""
    s = list(_SIGMA) + list(struct.unpack('<8I', key)) + list(struct.unpack('<4I', nonce16))
    _rounds(s)
    return struct.pack('<8I', *(s[0:4] + s[12:16]))


def _chacha20_xor(key: bytes, counter: int, nonce: bytes, data: bytes) -> bytes:
    out = bytearray()
    for i in range(0, len(data), 64):
        block = chacha20_block(key, counter + i // 64, nonce)
        chunk = data[i:i + 64]
        out += bytes(a ^ b for a, b in zip(chunk, block))
    return bytes(out)


def poly1305(key: bytes, msg: bytes) -> bytes:
    """The 16-byte Poly1305 tag of msg under a one-time 32-byte key (RFC 8439 §2.5)."""
    r = int.from_bytes(key[:16], 'little') & 0x0ffffffc0ffffffc0ffffffc0fffffff
    s = int.from_bytes(key[16:], 'little')
    p = (1 << 130) - 5
    acc = 0
    for i in range(0, len(msg), 16):
        n = int.from_bytes(msg[i:i + 16] + b'\x01', 'little')
        acc = (acc + n) * r % p
    return ((acc + s) & ((1 << 128) - 1)).to_bytes(16, 'little')


def _pad16(b: bytes) -> bytes:
    return b'\x00' * (-len(b) % 16)


def _tag(otk: bytes, aad: bytes, ct: bytes) -> bytes:
    return poly1305(otk, aad + _pad16(aad) + ct + _pad16(ct) +
                    struct.pack('<QQ', len(aad), len(ct)))


def _subkey(key: bytes, nonce: bytes):
    if len(key) != 32 or len(nonce) != 24:
        raise ValueError("XChaCha20-Poly1305 takes a 32-byte key and a 24-byte nonce")
    return hchacha20(key, nonce[:16]), b'\x00\x00\x00\x00' + nonce[16:]


def encrypt(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes = b'') -> bytes:
    """Ciphertext followed by the 16-byte tag."""
    k, n = _subkey(key, nonce)
    otk = chacha20_block(k, 0, n)[:32]
    ct = _chacha20_xor(k, 1, n, plaintext)
    return ct + _tag(otk, aad, ct)


def decrypt(key: bytes, nonce: bytes, sealed: bytes, aad: bytes = b'') -> bytes:
    """The plaintext; AuthError if the tag does not match."""
    if len(sealed) < 16:
        raise AuthError("too short to be sealed")
    k, n = _subkey(key, nonce)
    ct, tag = sealed[:-16], sealed[-16:]
    otk = chacha20_block(k, 0, n)[:32]
    if not hmac.compare_digest(_tag(otk, aad, ct), tag):
        raise AuthError("does not open: wrong key, or altered")
    return _chacha20_xor(k, 1, n, ct)
