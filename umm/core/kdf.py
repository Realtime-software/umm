"""scrypt, where this Python has it.

Apple's Python (Xcode, the command line tools) is built without it.  The
cryptography package does the same sum, so it is used there if installed.
"""

import hashlib

BUILT_IN = hasattr(hashlib, 'scrypt')


class NoScrypt(ValueError):
    """Neither this Python nor a package can work out scrypt."""

    def __init__(self) -> None:
        super().__init__("this Python has no scrypt, which passwords need (Apple's has not): "
                         "install the cryptography package for it (python3 -m pip install "
                         "cryptography), or use Python from python.org")


def scrypt(password: bytes, salt: bytes, n: int, r: int, p: int, dklen: int = 32) -> bytes:
    if BUILT_IN:
        return hashlib.scrypt(password, salt=salt, n=n, r=r, p=p, dklen=dklen,
                              maxmem=128 * r * (n + p + 2) + (1 << 20))
    try:
        from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    except ImportError:
        raise NoScrypt() from None
    return Scrypt(salt=salt, length=dklen, n=n, r=r, p=p).derive(password)
