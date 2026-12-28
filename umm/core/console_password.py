"""The Open-mode console password (security design §11.6).

One shared password for the web console when UMM runs in Open mode, where
there are no identities.  Only a hash is kept, in umm.local.conf:

    console_password = scrypt:16384:8:1:SALT:HASH      (SALT, HASH in base64)
    console_password = pbkdf2:600000:SALT:HASH        (made where Python has no scrypt)

``runumm console-password`` makes it; the console checks a password a browser
sends against it.  Restricted mode ignores it (the console login applies).
"""

import base64
import hashlib
import hmac
import os
from typing import Optional

from . import kdf
from .kdf import NoScrypt, scrypt

MIN_LENGTH = 8
_N, _R, _P = 16384, 8, 1
_ROUNDS = 600000                 # PBKDF2-HMAC-SHA256, which every Python has


def make_hash(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or os.urandom(16)
    if not kdf.BUILT_IN:
        h = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, _ROUNDS)
        return ':'.join(['pbkdf2', str(_ROUNDS),
                         base64.b64encode(salt).decode(), base64.b64encode(h).decode()])
    h = scrypt(password.encode('utf-8'), salt, _N, _R, _P)
    return ':'.join(['scrypt', str(_N), str(_R), str(_P),
                     base64.b64encode(salt).decode(), base64.b64encode(h).decode()])


def check(password: str, stored: str) -> bool:
    """True if password matches the stored hash; False for a malformed one."""
    try:
        kind, *rest = stored.strip().split(':')
        if kind == 'pbkdf2':
            rounds, salt, want = rest
            if not 100000 <= int(rounds) <= 10000000:
                return False
            got = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'),
                                      base64.b64decode(salt), int(rounds))
            return hmac.compare_digest(got, base64.b64decode(want))
        if kind != 'scrypt':
            return False
        n, r, p, salt, want = rest
        n, r, p = int(n), int(r), int(p)
        if not (1024 <= n <= 1 << 20 and 1 <= r <= 32 and 1 <= p <= 16):
            return False
        salt, want = base64.b64decode(salt), base64.b64decode(want)
        got = scrypt(password.encode('utf-8'), salt, n, r, p, len(want))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)


def valid(stored: str) -> bool:
    """A hash this module can check (the format only)."""
    parts = stored.strip().split(':')
    return (len(parts), parts[0]) in ((6, 'scrypt'), (4, 'pbkdf2'))


def checkable(stored: str) -> bool:
    """Whether this Python can check it: a scrypt hash made elsewhere may not be."""
    if stored.strip().startswith('scrypt'):
        try:
            scrypt(b'', b'', 2, 1, 1)
        except NoScrypt:
            return False
    return True
