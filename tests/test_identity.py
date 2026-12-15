"""
Security stage 3: identities, and proving one through umm_link --auth.

    python3 -m unittest tests.test_identity -v

- Ed25519 (umm.core.ed25519, plain Python) against RFC 8032's test vectors.
- identities.conf and key files; runumm identity new / list / remove.
- The proof is bound to its challenge, connection and name.
- End to end, on the Python and C routers: an agent with a listed identity
  attaches and the router records identity= and tier= facts; no identity, a
  wrong key, or an unknown name are refused at once, with AuthFailed (18,111)
  saying why; an identity added while umm_link runs is accepted.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.agent import UMMAgent, UMMConnectionError               # noqa: E402
from umm.core import ed25519, identity as I                      # noqa: E402
from umm.core.tlv import decode_all                              # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402

C_ROUTER = ROOT / 'umm-c' / 'build' / 'umm_router_bin'

# RFC 8032 §7.1: TEST 1, TEST 2, TEST 3
RFC_VECTORS = [
    ('9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60',
     'd75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a', '',
     'e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bac'
     'c61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b'),
    ('4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb',
     '3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c', '72',
     '92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e'
     '458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00'),
    ('c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7',
     'fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025', 'af82',
     '6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290'
     'ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a'),
]


class Ed25519Test(unittest.TestCase):

    def test_rfc8032_vectors(self):
        for sk, pk, msg, sig in RFC_VECTORS:
            sk, pk, msg, sig = (bytes.fromhex(x) for x in (sk, pk, msg, sig))
            self.assertEqual(ed25519.public_key(sk), pk)
            self.assertEqual(ed25519.sign(sk, msg), sig)
            self.assertTrue(ed25519.verify(pk, msg, sig))

    def test_tampering_detected(self):
        seed = ed25519.new_seed()
        pk, sig = ed25519.public_key(seed), ed25519.sign(seed, b'unlock door 3')
        self.assertTrue(ed25519.verify(pk, b'unlock door 3', sig))
        self.assertFalse(ed25519.verify(pk, b'unlock door 4', sig))
        bad = bytearray(sig); bad[10] ^= 1
        self.assertFalse(ed25519.verify(pk, b'unlock door 3', bytes(bad)))
        other = ed25519.public_key(ed25519.new_seed())
        self.assertFalse(ed25519.verify(other, b'unlock door 3', sig))
        self.assertFalse(ed25519.verify(pk, b'x', b'short'))


class IdentityFilesTest(unittest.TestCase):

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_round_trip_and_permissions(self):
        seed = ed25519.new_seed()
        key = self.dir / 'keys' / 'a.key'
        I.write_key(key, seed)
        from umm.core.private import others_can       # file modes, or the access list on Windows
        self.assertEqual(others_can(key), '')
        self.assertEqual(I.read_key(key), seed)
        conf = self.dir / 'identities.conf'
        I.add_identity(conf, I.Identity('hall-panel', ed25519.public_key(seed), 'privileged'))
        ids = I.load_identities(conf)
        self.assertEqual(ids['hall-panel'].tier, 'privileged')
        self.assertEqual(ids['hall-panel'].public, ed25519.public_key(seed))
        self.assertNotIn(I.encode_key(seed), conf.read_text())   # public keys only
        self.assertTrue(I.remove_identity(conf, 'hall-panel'))
        self.assertEqual(I.load_identities(conf), {})

    def test_bad_tier_and_names(self):
        conf = self.dir / 'identities.conf'
        conf.write_text('[identity.x]\nkey = ' + I.encode_key(b'\0' * 32) + '\ntier = root\n')
        with self.assertRaises(ValueError):
            I.load_identities(conf)
        self.assertTrue(I.valid_name('hall-panel.2'))
        for bad in ('', '-x', 'a b', 'a/b', 'x' * 65):
            self.assertFalse(I.valid_name(bad), bad)

    def test_proof_is_bound(self):
        seed = ed25519.new_seed()
        ident = I.Identity('panel', ed25519.public_key(seed))
        ch = os.urandom(I.CHALLENGE_LEN)
        proof = I.make_proof(seed, ch, 65537, 7, 'panel')
        self.assertTrue(I.check_proof(ident, ch, 65537, 7, 'panel', proof))
        self.assertFalse(I.check_proof(ident, os.urandom(32), 65537, 7, 'panel', proof))  # replay
        self.assertFalse(I.check_proof(ident, ch, 65537, 8, 'panel', proof))   # other connection
        self.assertFalse(I.check_proof(ident, ch, 65537, 7, 'other', proof))   # other name

    def test_runumm_identity_commands(self):
        import umm_ctl
        (self.dir / 'umm.conf').write_text('[settings]\nport = 5300\n')
        cfg = umm_ctl.parse_config(self.dir / 'umm.conf')
        self.assertEqual(umm_ctl.cmd_identity(cfg, 'new', ['panel']), 0)
        self.assertEqual(umm_ctl.cmd_identity(cfg, 'new', ['ops', '--tier', 'privileged']), 0)
        self.assertEqual(umm_ctl.cmd_identity(cfg, 'new', ['panel']), 1)          # exists
        self.assertEqual(umm_ctl.cmd_identity(cfg, 'new', ['bad name']), 2)
        ids = I.load_identities(self.dir / 'identities.conf')
        self.assertEqual({n: i.tier for n, i in ids.items()},
                         {'panel': 'authenticated', 'ops': 'privileged'})
        seed = I.read_key(self.dir / 'keys' / 'panel.key')
        self.assertEqual(ed25519.public_key(seed), ids['panel'].public)
        self.assertEqual(umm_ctl.cmd_identity(cfg, 'remove', ['ops']), 0)
        self.assertNotIn('ops', I.load_identities(self.dir / 'identities.conf'))


class _AuthTest:
    router_cmd: list = []

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='ummid'))
        self.conf = self.dir / 'identities.conf'
        self.seed = ed25519.new_seed()
        I.write_key(self.dir / 'panel.key', self.seed)
        I.add_identity(self.conf, I.Identity('hall-panel', ed25519.public_key(self.seed)))
        self.port, self.agents, self.procs = free_port(), [], []
        link_dir = str(self.dir / 'lk')
        self.procs.append(subprocess.Popen(self.router_cmd + ['--port', str(self.port),
                                                              '--link-dir', link_dir],
                                           cwd=ROOT, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL))
        self.assertTrue(wait_listening(self.port))
        self.lport = free_port()
        self.procs.append(subprocess.Popen(
            [sys.executable, '-m', 'umm.modules.link', '--router', f'127.0.0.1:{self.port}',
             '--link-dir', link_dir, '--listen', f'tcp:{self.lport}@127.0.0.1',
             '--auth', '--identities', str(self.conf)], cwd=ROOT,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.assertTrue(wait_listening(self.lport))
        self.watch = self.agent(self.port, 'Watcher')
        self.lists, self.fails = [], []
        self.watch.register(1, 111, lambda m: self.lists.append(
            json.loads(decode_all(m.tdata.value)[0].value.rstrip(b'\x00'))))
        self.watch.register(18, 111, lambda m: self.fails.append(
            [t.value.rstrip(b'\x00').decode() for t in decode_all(m.tdata.value)]))
        time.sleep(0.4)

    def tearDown(self):
        for a in self.agents:
            try:
                a.disconnect()
            except Exception:
                pass
        for p in self.procs:
            p.kill()
            p.wait()

    def agent(self, port, name, ident=None, seed=None):
        a = UMMAgent(host='127.0.0.1', port=port, process_name=name)
        if ident:
            a.use_identity(ident, key=seed)
        self.agents.append(a)
        a.connect()
        return a

    def facts(self, name):
        n = len(self.lists)
        self.watch.send(1, 110)
        end = time.time() + 3
        while len(self.lists) == n and time.time() < end:
            time.sleep(0.05)
        return {a['name']: a.get('facts', {}) for a in self.lists[-1]['agents']}.get(name)

    def test_listed_identity_attaches_with_facts(self):
        self.agent(self.lport, 'Panel', 'hall-panel', self.seed)
        time.sleep(0.4)
        f = self.facts('Panel')
        self.assertEqual(f.get('identity'), 'hall-panel')
        self.assertEqual(f.get('tier'), 'authenticated')
        self.assertEqual(self.fails, [])

    def _refused(self, ident, seed, reason):
        t = time.time()
        with self.assertRaises(UMMConnectionError):
            self.agent(self.lport, 'Bad', ident, seed)
        self.assertLess(time.time() - t, 3.0, "refusal was not immediate")
        end = time.time() + 3
        while not self.fails and time.time() < end:
            time.sleep(0.05)
        self.assertTrue(self.fails, "no AuthFailed")
        self.assertEqual(self.fails[-1][3], reason)

    def test_no_identity_refused(self):
        self._refused(None, None, 'no identity given')

    def test_wrong_key_refused(self):
        self._refused('hall-panel', ed25519.new_seed(), 'proof does not match')

    def test_unknown_identity_refused(self):
        self._refused('stranger', self.seed, 'unknown identity')

    def test_identity_added_while_running(self):
        seed = ed25519.new_seed()
        I.add_identity(self.conf, I.Identity('late', ed25519.public_key(seed), 'privileged'))
        self.agent(self.lport, 'Late', 'late', seed)
        time.sleep(0.4)
        self.assertEqual(self.facts('Late').get('tier'), 'privileged')


class PythonRouterAuthTest(_AuthTest, unittest.TestCase):
    router_cmd = [sys.executable, '-m', 'umm.router']


@unittest.skipUnless(C_ROUTER.exists(), "C router not built (make -C umm-c)")
class CRouterAuthTest(_AuthTest, unittest.TestCase):
    router_cmd = [str(C_ROUTER)]


if __name__ == '__main__':
    unittest.main()
