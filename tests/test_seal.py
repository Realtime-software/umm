"""
Security stage 4: sealed fields and match tokens.

    python3 -m unittest tests.test_seal -v

- XChaCha20-Poly1305 (umm.core.xchacha): RFC 8439's AEAD example, the
  XChaCha draft's HChaCha20 vector, and — when the openssl command is there
  — ChaCha20 blocks, HChaCha20 and Poly1305 against OpenSSL.
- Seals: open with the key; refused with another key, moved to another
  message, altered, stale or replayed.  Tokens depend on key and value.
- Key files and runumm key.
- End to end, on the Python and C routers: a receiver with the key reads a
  sealed field, one without sees only Sealed[door]; match tokens route a
  sealed message to the subscriber of its value only; the send tool seals
  (--key --seal --token) and the parser opens (--key).
"""

from __future__ import annotations

import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.agent import UMMAgent                                   # noqa: E402
from umm.core import xchacha as X                                # noqa: E402
from umm.core.seal import (Keyring, ReplayGuard, SealError, new_key,   # noqa: E402
                           read_key, write_key, fingerprint, describe)
from umm.core.tlv import TLV, TLV_INT, TLV_STRING, TLV_SEALED, decode_all  # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402

C_ROUTER = ROOT / 'umm-c' / 'build' / 'umm_router_bin'
OPENSSL = shutil.which('openssl')
MT = 700


def i32(v):
    return TLV(type_id=TLV_INT, value=struct.pack('!i', v))


def text(s):
    return TLV(type_id=TLV_STRING, value=s.encode() + b'\0')


class CipherTest(unittest.TestCase):

    def test_rfc8439_aead_example(self):
        key = bytes(range(0x80, 0xa0))
        nonce = bytes.fromhex('070000004041424344454647')
        aad = bytes.fromhex('50515253c0c1c2c3c4c5c6c7')
        pt = (b"Ladies and Gentlemen of the class of '99: If I could offer you only one tip "
              b"for the future, sunscreen would be it.")
        otk = X.chacha20_block(key, 0, nonce)[:32]
        ct = X._chacha20_xor(key, 1, nonce, pt)
        self.assertEqual(ct[:16].hex(), 'd31a8d34648e60db7b86afbc53ef7ec2')
        self.assertEqual(X._tag(otk, aad, ct).hex(), '1ae10b594f09e26a7e902ecbd0600691')

    def test_hchacha20_vector(self):
        self.assertEqual(X.hchacha20(bytes(range(32)),
                                     bytes.fromhex('000000090000004a0000000031415927')).hex(),
                         '82413b4227b27bfed30e42508a877d73a0f9e4d58a74a853c12ec41326d3ecdc')

    def test_round_trip_and_tamper(self):
        k, n = os.urandom(32), os.urandom(24)
        for size in (0, 1, 63, 64, 65, 1000):
            pt = os.urandom(size)
            ct = X.encrypt(k, n, pt, b'ad')
            self.assertEqual(X.decrypt(k, n, ct, b'ad'), pt)
        ct = X.encrypt(k, n, b'unlock', b'ad')
        for bad in ((k, n, ct, b'ax'), (os.urandom(32), n, ct, b'ad'),
                    (k, n, bytes([ct[0] ^ 1]) + ct[1:], b'ad')):
            with self.assertRaises(X.AuthError):
                X.decrypt(*bad)

    @unittest.skipUnless(OPENSSL, "openssl is not installed")
    def test_against_openssl(self):
        def stream(key, iv16, n):
            return subprocess.run([OPENSSL, 'enc', '-chacha20', '-K', key.hex(), '-iv', iv16.hex(),
                                   '-nosalt', '-nopad'], input=b'\0' * n,
                                  capture_output=True, check=True).stdout
        for _ in range(3):
            key, ctr, nonce = os.urandom(32), 7, os.urandom(12)
            self.assertEqual(stream(key, struct.pack('<I', ctr) + nonce, 64),
                             X.chacha20_block(key, ctr, nonce))
        key, n16 = os.urandom(32), os.urandom(16)
        ks = struct.unpack('<16I', stream(key, n16, 64))
        init = list(X._SIGMA) + list(struct.unpack('<8I', key)) + list(struct.unpack('<4I', n16))
        perm = [(a - b) & 0xffffffff for a, b in zip(ks, init)]
        self.assertEqual(struct.pack('<8I', *(perm[0:4] + perm[12:16])), X.hchacha20(key, n16))
        r = subprocess.run([OPENSSL, 'mac', '-help'], capture_output=True)
        if r.returncode != 0 and b'Usage' not in r.stderr + r.stdout:
            return                                  # no "openssl mac" (OpenSSL < 3)
        for size in (0, 15, 16, 17, 200):
            k, m = os.urandom(32), os.urandom(size)
            ref = subprocess.run([OPENSSL, 'mac', '-macopt', 'hexkey:' + k.hex(), '-in',
                                  '/dev/stdin', 'POLY1305'], input=m, capture_output=True,
                                 check=True).stdout.strip().decode().lower()
            self.assertEqual(ref, X.poly1305(k, m).hex())


class SealTest(unittest.TestCase):

    def setUp(self):
        self.ring = Keyring({'door': new_key()})
        self.fields = [i32(3), text('front')]

    def test_open(self):
        s = self.ring.seal('door', MT, 101, self.fields)
        self.assertEqual(s.type_id, TLV_SEALED)
        self.assertTrue(describe(s.value).startswith('Sealed[door] '))
        self.assertNotIn(b'front', s.value)
        got = self.ring.open(s, MT, 101)
        self.assertEqual([(t.type_id, t.value) for t in got],
                         [(t.type_id, t.value) for t in self.fields])

    def test_refusals(self):
        s = self.ring.seal('door', MT, 101, self.fields)
        for label, fn in (('other key', lambda: Keyring({'door': new_key()}).open(s, MT, 101)),
                          ('other subtype', lambda: self.ring.open(s, MT, 102)),
                          ('other mtype', lambda: self.ring.open(s, MT + 1, 101)),
                          ('no key', lambda: Keyring().open(s, MT, 101))):
            with self.assertRaises(SealError, msg=label):
                fn()
        altered = bytearray(s.value)
        altered[-1] ^= 1
        with self.assertRaises(SealError):
            self.ring.open(TLV(type_id=TLV_SEALED, value=bytes(altered)), MT, 101)

    def test_replay_and_stale(self):
        g = ReplayGuard()
        s = self.ring.seal('door', MT, 101, self.fields)
        self.ring.open(s, MT, 101, g)
        with self.assertRaisesRegex(SealError, 'replayed'):
            self.ring.open(s, MT, 101, g)
        old = self.ring.seal('door', MT, 101, self.fields, now=time.time() - 400)
        with self.assertRaisesRegex(SealError, 'stale'):
            self.ring.open(old, MT, 101, ReplayGuard())
        self.ring.open(old, MT, 101)                 # an observer (no guard) still reads it

    def test_tokens(self):
        a = self.ring.token('door', i32(3))
        self.assertEqual(a.value, self.ring.token('door', i32(3)).value)
        self.assertNotEqual(a.value, self.ring.token('door', i32(4)).value)
        self.assertNotEqual(a.value, Keyring({'door': new_key()}).token('door', i32(3)).value)
        self.assertEqual(self.ring.token('door', i32(3), slot=2).meta, a.meta + 2)

    def test_key_files_and_runumm(self):
        import umm_ctl
        d = Path(tempfile.mkdtemp())
        k = new_key()
        write_key(d / 'seal' / 'x.key', k)
        self.assertEqual(read_key(d / 'seal' / 'x.key'), k)
        from umm.core.private import others_can       # file modes, or the access list on Windows
        self.assertEqual(others_can(d / 'seal' / 'x.key'), '')
        self.assertEqual(others_can(d / 'seal'), '')
        (d / 'umm.conf').write_text('[settings]\nport = 5300\n')
        cfg = umm_ctl.parse_config(d / 'umm.conf')
        self.assertEqual(umm_ctl.cmd_key(cfg, 'new', ['door']), 0)
        self.assertEqual(umm_ctl.cmd_key(cfg, 'new', ['door']), 1)           # exists
        self.assertEqual(umm_ctl.cmd_key(cfg, 'new', ['bad name']), 2)
        self.assertEqual(umm_ctl.cmd_key(cfg, 'list', []), 0)
        self.assertEqual(others_can(d / 'keys'), '')
        self.assertEqual(fingerprint(read_key(d / 'keys' / 'seal' / 'door.key')),
                         fingerprint(read_key(d / 'keys' / 'seal' / 'door.key')))
        self.assertEqual(umm_ctl.cmd_key(cfg, 'remove', ['door']), 0)
        self.assertFalse((d / 'keys' / 'seal' / 'door.key').exists())


class _EndToEnd:
    router_cmd: list = []

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='ummseal'))
        self.key = new_key()
        write_key(self.dir / 'keys' / 'seal' / 'door.key', self.key)
        self.procs, self.agents = [], []
        self.port = free_port()
        self.procs.append(subprocess.Popen(self.router_cmd + ['--port', str(self.port)],
                                           cwd=ROOT, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL))
        self.assertTrue(wait_listening(self.port))

    def tearDown(self):
        for a in self.agents:
            try:
                a.disconnect()
            except Exception:
                pass
        for p in self.procs:
            p.kill()
            p.wait()

    def agent(self, name, keys=True):
        a = UMMAgent(host='127.0.0.1', port=self.port, process_name=name)
        if keys:
            a.keyring.add('door', self.key)
        self.agents.append(a)
        a.connect()
        return a

    def wait(self, cond, secs=4):
        end = time.time() + secs
        while not cond() and time.time() < end:
            time.sleep(0.05)
        return cond()

    def test_reader_and_eavesdropper(self):
        reader, nosy, sender = self.agent('Lock'), self.agent('Nosy', keys=False), self.agent('Panel')
        got, seen = [], []
        reader.register(MT, 101, lambda m: got.append(m))
        nosy.register(MT, 101, lambda m: seen.append(m))
        time.sleep(0.3)
        sender.send(MT, 101, [sender.seal('door', MT, 101, [i32(3), text('unlock')])])
        self.assertTrue(self.wait(lambda: got and seen))
        fields = reader.open(got[0])
        self.assertEqual(struct.unpack('!i', fields[0].value)[0], 3)
        self.assertEqual(fields[1].value.rstrip(b'\0'), b'unlock')
        with self.assertRaisesRegex(SealError, 'replayed'):
            reader.open(got[0])                       # acting on it twice is refused
        nosy_fields = nosy.open(seen[0])               # no key: left sealed
        self.assertEqual(nosy_fields[0].type_id, TLV_SEALED)
        self.assertNotIn(b'unlock', seen[0].tdata.value)

    def test_match_tokens_route(self):
        three, four, sender = self.agent('Three'), self.agent('Four'), self.agent('Panel')
        g3, g4 = [], []
        tok = lambda a, v: TLV(type_id=1, value=a.token('door', i32(v)).value,   # noqa: E731
                               meta=a.token('door', i32(v)).meta, match=0)
        three.register(MT, 101, lambda m: g3.append(m), match_tlvs=[tok(three, 3)])
        four.register(MT, 101, lambda m: g4.append(m), match_tlvs=[tok(four, 4)])
        time.sleep(0.3)
        for v in (3, 3, 4):
            sender.send(MT, 101, [sender.seal('door', MT, 101, [i32(v)]),
                                  sender.token('door', i32(v))])
        time.sleep(1)
        self.assertEqual((len(g3), len(g4)), (2, 1))
        self.assertEqual(struct.unpack('!i', three.open(g3[0])[0].value)[0], 3)

    def test_send_tool_and_parser(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        parser = subprocess.Popen(
            [sys.executable, '-m', 'umm.modules.parser', '--router', '127.0.0.1', '--port',
             str(self.port), '--mtype', str(MT), '--key', 'door', '--log-opened',
             '--no-color'], cwd=self.dir, env=env, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding='utf-8')
        self.procs.append(parser)
        plain = subprocess.Popen(
            [sys.executable, '-m', 'umm.modules.parser', '--router', '127.0.0.1', '--port',
             str(self.port), '--mtype', str(MT), '--no-color'], cwd=self.dir, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding='utf-8')
        self.procs.append(plain)
        time.sleep(1.5)
        r = subprocess.run([sys.executable, '-m', 'umm.tools.send', '--router', '127.0.0.1',
                            '--port', str(self.port), '--key', 'door', '--seal', 'door',
                            '--token', '1', f'{MT},101', 'Int', '3', 'Char', 'unlock'],
                           cwd=self.dir, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("sealed with key 'door'", r.stdout)
        time.sleep(1)
        for p in (parser, plain):
            p.terminate()
        out_key, out_plain = parser.communicate(timeout=10)[0], plain.communicate(timeout=10)[0]
        self.assertIn('Sealed[door] ✓ { Int 3 · Char "unlock" }', out_key)
        self.assertIn('Raw[token]', out_key)
        self.assertIn('Sealed[door] ', out_plain)
        self.assertNotIn('unlock', out_plain)


class PythonRouterSealTest(_EndToEnd, unittest.TestCase):
    router_cmd = [sys.executable, '-m', 'umm.router']


@unittest.skipUnless(C_ROUTER.exists(), "C router not built (make -C umm-c)")
class CRouterSealTest(_EndToEnd, unittest.TestCase):
    router_cmd = [str(C_ROUTER)]


if __name__ == '__main__':
    unittest.main()
