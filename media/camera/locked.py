"""
media/camera/locked.py
======================
Encrypted recordings: the key they are locked with, and how each piece of one
is locked.  The encryption agent (encryption.py) locks them; only a browser,
given the password, unlocks them (unlock.js).

There are two keys, made together in a browser.  What one locks, only the
other unlocks.  This computer has the first, in keys/recordings.json.  The
other is there as well, and at the start of every recording, but is itself
locked, once with the password and once with the recovery key: neither of
those is ever given to UMM, or written down by it.  So a program here can
make an encrypted recording, and none can open one.

    keys/recordings.json
        on      whether recordings are encrypted
        id      which key this is: the start of the SHA-256 of n
        n       the public key (RSA, 3072 bits, exponent 65537), in base64
        made    when, in seconds since 1970;  node: on which computer
        ways    the private key (PKCS #8), locked in each of two ways:
                for (password or recovery), salt and rounds (PBKDF2, SHA-256),
                iv and key (AES-256-GCM), in base64

A locked piece is a box, as an MP4's are: its size (4 bytes), ummE, and then,
all numbers with the highest byte first:

        1   version, 1
        1   I: the MP4's start-up part, or V: about a second of video
        4   the camera             8   the recording's number
        4   its place in the recording, in ms
        8   the key's id
        2   a length, and then the piece's own key, locked with the public key
            (RSA-OAEP, SHA-256).  A recording's pieces share one, 32 bytes
        16  the counter to start from
        4   a length, and then, for I, JSON: id, made, node and ways, as above
        ..  the piece (AES-256-CTR, the key HMAC-SHA256(own key, "encrypt"))
        32  HMAC-SHA256 of all from the version on, the key
            HMAC-SHA256(own key, "check")

The times in the pieces are moved to start at 0, so the start-up part and then
the pieces, unlocked, are an ordinary MP4 file.

It needs no packages: the encryption is the operating system's (CommonCrypto
on macOS, CNG on Windows, OpenSSL elsewhere).
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.util
import hashlib
import hmac
import json
import os
import struct
import sys
from pathlib import Path

NAME = b'ummE'
VERSION = 1
INIT, VIDEO = b'I', b'V'
BITS, EXPONENT = 3072, 65537
HEADER = '!BcIQI8s'                    # version, what, camera, number, position, key id
WAYS = ('password', 'recovery')
ROUNDS = 100_000                       # fewer than this is not accepted


def key_file() -> Path:
    return Path(os.environ.get('UMM_RECORDING_KEY')
                or Path(__file__).resolve().parents[2] / 'keys' / 'recordings.json')


# ── the key ───────────────────────────────────────────────────────────────────

def checked(doc) -> dict:
    """DOC as a key's document, with nothing else in it; ValueError if it is not one."""
    def raw(text, low, high):
        data = base64.b64decode(text, validate=True)
        if not low <= len(data) <= high:
            raise ValueError('a part of it has the wrong length')
        return base64.b64encode(data).decode()
    try:
        n = raw(doc['n'], BITS // 8, BITS // 8)
        number = base64.b64decode(n)
        if not number[0] & 0x80 or not number[-1] & 1:
            raise ValueError('its number is not a key')
        ident = hashlib.sha256(number).hexdigest()[:16]
        if doc['id'] != ident:
            raise ValueError('its id is another key\'s')
        ways = []
        for w in doc['ways']:
            if w['for'] not in WAYS or not ROUNDS <= int(w['rounds']) <= 10_000_000:
                raise ValueError('it is not locked properly')
            ways.append({'for': w['for'], 'salt': raw(w['salt'], 16, 64), 'rounds': int(w['rounds']),
                         'iv': raw(w['iv'], 12, 12), 'key': raw(w['key'], 1500, 2200)})
        if sorted(w['for'] for w in ways) != sorted(WAYS):
            raise ValueError('it needs a password and a recovery key')
        return {'on': doc.get('on') is True, 'id': ident, 'n': n, 'made': int(doc['made']),
                'node': str(doc.get('node') or '')[:80], 'ways': ways}
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f'it is not a key for recordings ({exc})') from None


def load(path: Path = None):
    """The key's document, or None when there is none.  ValueError, OSError: it
    cannot be read."""
    try:
        text = (path or key_file()).read_text(encoding='utf-8')
    except FileNotFoundError:
        return None
    return checked(json.loads(text))


def save(doc: dict, path: Path = None) -> dict:
    """Keep DOC; the one it replaces stays beside it, as its recordings may need it."""
    doc, path = checked(doc), path or key_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        old = load(path)
    except (ValueError, OSError):
        old = None
    if old and old['id'] != doc['id']:
        os.replace(path, path.with_name(f"recordings-{old['id']}.json"))
    part = path.with_name(path.name + '.part')
    with os.fdopen(os.open(str(part), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w', encoding='utf-8') as fh:
        json.dump(doc, fh, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    try:
        from umm.core.private import make_private
        make_private(part)
    except (ImportError, OSError):
        pass
    os.replace(part, path)
    return doc


def turn(on: bool) -> dict:
    """Encrypt recordings from now on, or not."""
    doc = load()
    if doc is None:
        raise ValueError('there is no key yet: choose a password in UMM Surveillance, '
                         'under Encrypt the recordings')
    return save({**doc, 'on': on})


class Watch:
    """Whether recordings are to be encrypted, as the file says now."""

    def __init__(self) -> None:
        self.stamp, self.doc, self.wrong = (), None, ''

    def look(self):
        try:
            st = key_file().stat()
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            stamp = None
        if stamp != self.stamp:
            self.stamp, self.wrong = stamp, ''
            try:
                self.doc = load()
            except (ValueError, OSError) as exc:
                self.doc, self.wrong = None, f'{key_file().name}: {exc}'
        return self.doc

    @property
    def on(self) -> bool:
        """A file that cannot be read counts as on: nothing is saved unencrypted
        because of it."""
        doc = self.look()
        return bool(self.wrong or doc and doc['on'])


# ── opening them without UMM ──────────────────────────────────────────────────

OPENER = 'Open encrypted recordings.html'


def opener(host: str = '') -> str:
    """The page that plays them, all in one file.  HOST: a line of JavaScript
    for the program whose window it is in (player.py)."""
    here = Path(__file__).parent
    return (here / 'open_recordings.html').read_text(encoding='utf-8').replace('/*host*/', host).replace(
        '/*unlock.js*/', (here / 'unlock.js').read_text(encoding='utf-8'))


# ── the operating system's AES ────────────────────────────────────────────────

def _common_crypto():
    lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib')
    fn = lib.CCCrypt
    fn.argtypes = [ctypes.c_uint32] * 3 + [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_char_p,
                                           ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t,
                                           ctypes.POINTER(ctypes.c_size_t)]
    fn.restype = ctypes.c_int32

    def aes(key: bytes, blocks: bytes) -> bytes:
        out, n = ctypes.create_string_buffer(len(blocks)), ctypes.c_size_t()
        if fn(0, 0, 2, key, len(key), None, blocks, len(blocks), out, len(blocks), n) or n.value != len(blocks):
            raise OSError('macOS could not encrypt')
        return out.raw
    return aes


def _cng():
    lib = ctypes.WinDLL('bcrypt')
    void, ulong = ctypes.c_void_p, ctypes.c_ulong

    def ok(status):
        if status:
            raise OSError(f'Windows could not encrypt ({status & 0xffffffff:#x})')
    lib.BCryptOpenAlgorithmProvider.argtypes = [ctypes.POINTER(void), ctypes.c_wchar_p, ctypes.c_wchar_p, ulong]
    lib.BCryptSetProperty.argtypes = [void, ctypes.c_wchar_p, void, ulong, ulong]
    lib.BCryptGenerateSymmetricKey.argtypes = [void, ctypes.POINTER(void), void, ulong, ctypes.c_char_p, ulong, ulong]
    lib.BCryptEncrypt.argtypes = [void, ctypes.c_char_p, ulong, void, void, ulong, ctypes.c_char_p, ulong,
                                  ctypes.POINTER(ulong), ulong]
    lib.BCryptDestroyKey.argtypes = [void]
    for f in (lib.BCryptOpenAlgorithmProvider, lib.BCryptSetProperty, lib.BCryptGenerateSymmetricKey, lib.BCryptEncrypt):
        f.restype = ulong
    provider = void()
    ok(lib.BCryptOpenAlgorithmProvider(provider, 'AES', None, 0))
    mode = ctypes.create_unicode_buffer('ChainingModeECB')
    ok(lib.BCryptSetProperty(provider, 'ChainingMode', mode, ctypes.sizeof(mode), 0))

    def aes(key: bytes, blocks: bytes) -> bytes:
        handle, n = void(), ulong()
        ok(lib.BCryptGenerateSymmetricKey(provider, handle, None, 0, key, len(key), 0))
        try:
            out = ctypes.create_string_buffer(len(blocks))
            ok(lib.BCryptEncrypt(handle, blocks, len(blocks), None, None, 0, out, len(blocks), n, 0))
            return out.raw
        finally:
            lib.BCryptDestroyKey(handle)
    return aes


def _openssl():
    for name in (ctypes.util.find_library('crypto'), 'libcrypto.so.3', 'libcrypto.so.1.1', 'libcrypto.so'):
        try:
            lib = ctypes.CDLL(name) if name else None
            if lib is not None and lib.EVP_aes_256_ecb:
                break
        except (OSError, AttributeError):
            continue
    else:
        raise OSError('there is no OpenSSL here (libcrypto)')
    void, num = ctypes.c_void_p, ctypes.c_int
    lib.EVP_CIPHER_CTX_new.restype = lib.EVP_aes_256_ecb.restype = void
    lib.EVP_CIPHER_CTX_free.argtypes = [void]
    lib.EVP_CIPHER_CTX_free.restype = None
    lib.EVP_CIPHER_CTX_set_padding.argtypes = [void, num]
    lib.EVP_EncryptInit_ex.argtypes = [void, void, void, ctypes.c_char_p, ctypes.c_char_p]
    lib.EVP_EncryptUpdate.argtypes = [void, ctypes.c_char_p, ctypes.POINTER(num), ctypes.c_char_p, num]

    def aes(key: bytes, blocks: bytes) -> bytes:
        ctx, n = lib.EVP_CIPHER_CTX_new(), num()
        out = ctypes.create_string_buffer(len(blocks) + 16)
        try:
            if not ctx or lib.EVP_EncryptInit_ex(ctx, lib.EVP_aes_256_ecb(), None, key, None) != 1 \
                    or lib.EVP_CIPHER_CTX_set_padding(ctx, 0) != 1 \
                    or lib.EVP_EncryptUpdate(ctx, out, n, blocks, len(blocks)) != 1 or n.value != len(blocks):
                raise OSError('OpenSSL could not encrypt')
            return out.raw[:len(blocks)]
        finally:
            lib.EVP_CIPHER_CTX_free(ctx)
    return aes


_AES = []


def aes(key: bytes, blocks: bytes) -> bytes:
    """Each 16 bytes of BLOCKS, encrypted (AES-256)."""
    if not _AES:
        made = (_common_crypto if sys.platform == 'darwin' else _cng if sys.platform == 'win32' else _openssl)()
        # FIPS 197, appendix C.3: what it must give, before it is trusted
        if made(bytes(range(32)), bytes(range(0, 256, 17))).hex() != '8ea2b7ca516745bfeafc49904b496089':
            raise OSError("this computer's AES gives wrong answers")
        _AES.append(made)
    return _AES[0](key, blocks)


def ctr(key: bytes, counter: bytes, data: bytes) -> bytes:
    """AES-256-CTR, the last 8 bytes of COUNTER counting."""
    if not data:
        return b''
    fixed, first = struct.unpack('!QQ', counter)
    blocks = (len(data) + 15) // 16
    numbers = [fixed] * (2 * blocks)
    numbers[1::2] = range(first, first + blocks)
    stream = aes(key, struct.pack(f'!{2 * blocks}Q', *numbers))[:len(data)]
    return (int.from_bytes(data, 'big') ^ int.from_bytes(stream, 'big')).to_bytes(len(data), 'big')


# ── RSA-OAEP, the half that needs nothing secret ──────────────────────────────

def _mask(seed: bytes, size: int) -> bytes:
    out = b''.join(hashlib.sha256(seed + struct.pack('!I', i)).digest() for i in range((size + 31) // 32))
    return out[:size]


def _xor(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b))


def lock_key(n: bytes, secret: bytes) -> bytes:
    """SECRET, as only the private key unlocks it (RFC 8017, 7.1.1)."""
    size = len(n)
    if len(secret) > size - 66:
        raise ValueError('too long')
    block = hashlib.sha256(b'').digest() + b'\0' * (size - 66 - len(secret)) + b'\1' + secret
    seed = os.urandom(32)
    block = _xor(block, _mask(seed, len(block)))
    seed = _xor(seed, _mask(block, 32))
    return pow(int.from_bytes(b'\0' + seed + block, 'big'), EXPONENT, int.from_bytes(n, 'big')).to_bytes(size, 'big')


# ── locking ───────────────────────────────────────────────────────────────────

def is_locked(data) -> bool:
    return data is not None and bytes(data[4:8]) == NAME


class Lock:
    """One recording's: it has a key of its own, the same for all its pieces."""

    def __init__(self, doc: dict, camera: int, number: int) -> None:
        self.camera, self.number = camera, number
        self.id = bytes.fromhex(doc['id'])
        self.ways = json.dumps({k: doc[k] for k in ('id', 'made', 'node', 'ways')}, separators=(',', ':')).encode()
        own = os.urandom(32)
        self.locked = lock_key(base64.b64decode(doc['n']), own)
        self.key = hmac.new(own, b'encrypt', hashlib.sha256).digest()
        self.check = hmac.new(own, b'check', hashlib.sha256).digest()

    def box(self, what: bytes, position: int, data: bytes) -> bytes:
        counter = os.urandom(8) + bytes(8)
        ways = self.ways if what == INIT else b''
        body = b''.join((
            struct.pack(HEADER, VERSION, what, self.camera & 0xffffffff, self.number, max(0, position), self.id),
            struct.pack('!H', len(self.locked)), self.locked, counter,
            struct.pack('!I', len(ways)), ways, ctr(self.key, counter, data)))
        body += hmac.new(self.check, body, hashlib.sha256).digest()
        return struct.pack('!I', len(body) + 8) + NAME + body
