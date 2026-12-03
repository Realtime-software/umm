"""The Open-mode console password (security design §11.6).

One shared password for the web console when UMM runs in Open mode, where
there are no identities.  Only a scrypt hash is kept, in umm.local.conf:

    console_password = scrypt:16384:8:1:SALT:HASH      (SALT, HASH in base64)

``runumm console-password`` makes it; the console checks a password a browser
sends against it.  Restricted mode ignores it (the console login applies).
"""

import base64
import hashlib
import hmac
import os
from typing import Optional

MIN_LENGTH = 8
_N, _R, _P = 16384, 8, 1


def make_hash(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or os.urandom(16)
    h = hashlib.scrypt(password.encode('utf-8'), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return ':'.join(['scrypt', str(_N), str(_R), str(_P),
                     base64.b64encode(salt).decode(), base64.b64encode(h).decode()])


def check(password: str, stored: str) -> bool:
    """True if password matches the stored hash; False for a malformed one."""
    try:
        kind, n, r, p, salt, want = stored.strip().split(':')
        if kind != 'scrypt':
            return False
        n, r, p = int(n), int(r), int(p)
        if not (1024 <= n <= 1 << 20 and 1 <= r <= 32 and 1 <= p <= 16):
            return False
        salt, want = base64.b64decode(salt), base64.b64decode(want)
        got = hashlib.scrypt(password.encode('utf-8'), salt=salt, n=n, r=r, p=p,
                             dklen=len(want), maxmem=128 * r * (n + p + 2) + (1 << 20))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)


def valid(stored: str) -> bool:
    """A hash this module can check (the format only)."""
    parts = stored.strip().split(':')
    return len(parts) == 6 and parts[0] == 'scrypt'
