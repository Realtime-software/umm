"""
Security stage 4: the key service (umm_keys) and key boxes.

    python3 -m unittest tests.test_keyservice -v

- X25519 (umm.core.keybox) against RFC 7748; an identity's Ed25519 keys
  convert consistently; a box opens only for its identity and binding.
- [keys] grants: identities and @tiers; runumm compiles them for --grants
  and validate reports problems.
- End to end, on the Python and C routers, through umm_link --auth: each
  identity fetches exactly the keys it is granted (by name or all), is told
  why others are refused, and can then open seals made with them; an agent
  with no identity is refused; an eavesdropper sees the boxes but cannot
  open them; --fetch-keys does it on connect.
"""

from __future__ import annotations

import struct
import subprocess
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.agent import UMMAgent                                   # noqa: E402
from umm.core import ed25519, identity as I, keybox              # noqa: E402
from umm.core.seal import Keyring, new_key, write_key            # noqa: E402
from umm.core.tlv import TLV, TLV_INT, TLV_RAW, decode_all       # noqa: E402
from umm.modules import keyservice as KS                         # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402

C_ROUTER = ROOT / 'umm-c' / 'build' / 'umm_router_bin'
h = bytes.fromhex


class KeyboxTest(unittest.TestCase):

    def test_rfc7748(self):
        self.assertEqual(keybox.x25519(
            h('a546e36bf0527c9d3b16154b82465edd62144c0ac1fc5a18506a2244ba449ac4'),
            h('e6db6867583030db3594c1a424b15f7c726624ec26b3353b10a903a6d0ab1c4c')).hex(),
            'c3da55379de9c6908e94ea4df28d084f32eccf03491c71f754b4075577a28552')
        a = h('77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a')
        b = h('5dab087e624a8a4b79e17f8b83800ee66f3bb1292618b6fd1c2f8b27ff88e0eb')
        self.assertEqual(keybox.x25519(a, keybox.BASE).hex(),
                         '8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a')
        self.assertEqual(keybox.x25519(a, keybox.x25519(b, keybox.BASE)).hex(),
                         '4a5d9d5ba4ce2de1728e3bf480350f25e07e21c947d19e3376f09b3c1e161742')

    def test_box(self):
        seed = ed25519.new_seed()
        self.assertEqual(keybox.public_from_seed(seed),
                         keybox.x_public_from_ed(ed25519.public_key(seed)))
        box = keybox.seal_to(ed25519.public_key(seed), b'K' * 32, b'door')
        self.assertEqual(keybox.open_box(seed, box, b'door'), b'K' * 32)
        for bad in ((ed25519.new_seed(), box, b'door'), (seed, box, b'gate')):
            with self.assertRaises(Exception):
                keybox.open_box(*bad)


class GrantsTest(unittest.TestCase):

    def test_parse_and_entitled(self):
        g = KS.parse_grants([('door', 'panel, ops'), ('gauge', '@authenticated'),
                             ('vault', '@privileged')])
        self.assertTrue(KS.entitled(g, 'door', 'panel', 'authenticated'))
        self.assertFalse(KS.entitled(g, 'door', 'x', 'privileged'))
        self.assertTrue(KS.entitled(g, 'gauge', 'x', 'authenticated'))
        self.assertFalse(KS.entitled(g, 'vault', 'panel', 'authenticated'))
        self.assertTrue(KS.entitled(g, 'vault', 'ops', 'privileged'))
        f = Path(tempfile.mkdtemp()) / 'grants'
        f.write_text(KS.compiled(g), encoding='utf-8')   # as runumm writes it
        self.assertEqual(KS.load_grants(f), g)
        for bad in ([('door', '')], [('door', '@root')], [('bad name', 'x')]):
            with self.assertRaises(ValueError):
                KS.parse_grants(bad)

    def test_runumm(self):
        import umm_ctl
        d = Path(tempfile.mkdtemp())
        (d / 'umm.conf').write_text('[settings]\nport = 5300\n\n[agent.umm-keys]\n'
                                    'module = umm.modules.keyservice\nafter = manual\n\n'
                                    '[keys]\ndoor = panel\nvault = @privileged\n')
        cfg = umm_ctl.parse_config(d / 'umm.conf')
        issues = [i for i in cfg.validate() if '[keys]' in i]
        self.assertTrue(any("no key keys/seal/door.key" in i for i in issues))
        self.assertTrue(any("'panel' is not in identities.conf" in i for i in issues))
        cmd = umm_ctl.ProcessManager(cfg).build_command(cfg.agents['umm-keys'])
        grants = KS.load_grants(cmd[cmd.index('--grants') + 1])
        self.assertEqual(grants, {'door': ['panel'], 'vault': ['@privileged']})


class _ServiceTest:
    router_cmd: list = []

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='ummks'))
        conf = self.dir / 'identities.conf'
        self.seeds = {}
        for name, tier in (('panel', 'authenticated'), ('ops', 'privileged')):
            self.seeds[name] = ed25519.new_seed()
            I.add_identity(conf, I.Identity(name, ed25519.public_key(self.seeds[name]), tier))
        I.password_identity(conf, 'phil', 'correct horse 9', 'authenticated')
        self.keys = {n: new_key() for n in ('door', 'gauge', 'vault')}
        for n, k in self.keys.items():
            write_key(self.dir / 'keys' / 'seal' / f'{n}.key', k)
        grants = self.dir / 'grants'
        grants.write_text(KS.compiled({'door': ['panel'], 'gauge': ['@authenticated'],
                                       'vault': ['@privileged'], 'missing': ['panel']}),
                          encoding='utf-8')
        self.procs, self.agents = [], []
        lk = str(self.dir / 'lk')
        self.port = free_port()
        self.spawn(self.router_cmd + ['--port', str(self.port), '--link-dir', lk])
        self.assertTrue(wait_listening(self.port))
        self.lport = free_port()
        self.spawn([sys.executable, '-m', 'umm.modules.link', '--router',
                    f'127.0.0.1:{self.port}', '--link-dir', lk, '--listen',
                    f'tcp:{self.lport}@127.0.0.1', '--auth', '--identities', str(conf)])
        self.assertTrue(wait_listening(self.lport))
        self.spawn([sys.executable, '-m', 'umm.modules.keyservice', '--router', '127.0.0.1',
                    '--port', str(self.port), '--grants', str(grants)], cwd=self.dir,
                   env=({**os.environ, 'PYTHONPATH': str(ROOT)} if sys.platform == 'win32'
                        else {'PYTHONPATH': str(ROOT), 'PATH': '/usr/bin:/bin'}))
        time.sleep(1.5)

    def spawn(self, cmd, cwd=None, env=None):
        self.procs.append(subprocess.Popen(cmd, cwd=cwd or ROOT, env=env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

    def tearDown(self):
        for a in self.agents:
            try:
                a.disconnect()
            except Exception:
                pass
        for p in self.procs:
            p.kill()
            p.wait()

    def agent(self, name, ident=None, connect=True, fetch=False):
        a = UMMAgent(host='127.0.0.1', port=self.lport if ident else self.port,
                     process_name=name)
        if ident:
            a.use_identity(ident, key=self.seeds[ident])
        a.fetch_keys_on_connect = fetch
        self.agents.append(a)
        if connect:
            a.connect()
        return a

    def test_each_identity_gets_its_keys(self):
        panel = self.agent('Panel', 'panel')
        got = panel.fetch_keys()
        self.assertEqual(sorted(got['granted']), ['door', 'gauge'])
        self.assertEqual(got['denied'], {'missing': 'no such key here'})
        for n in ('door', 'gauge'):
            self.assertEqual(panel.keyring.keys[n], self.keys[n])
        named = panel.fetch_keys(['vault'])
        self.assertEqual(named['granted'], [])
        self.assertIn("not granted", named['denied']['vault'])
        ops = self.agent('Ops', 'ops')
        self.assertEqual(sorted(ops.fetch_keys()['granted']), ['gauge', 'vault'])

    def test_fetched_key_opens_seals(self):
        panel = self.agent('Panel', 'panel')
        panel.fetch_keys(['door'])
        sender = Keyring({'door': self.keys['door']})
        s = sender.seal('door', 700, 101, [TLV(type_id=TLV_INT, value=struct.pack('!i', 3))])
        self.assertEqual(struct.unpack('!i', panel.keyring.open(s, 700, 101)[0].value)[0], 3)

    def test_no_identity_and_eavesdropper(self):
        anon = self.agent('Anon')
        with self.assertRaisesRegex(RuntimeError, 'proven identity'):
            anon.fetch_keys()
        boxes, refusals = [], []
        anon.register(19, 102, lambda m: boxes.append(m), channel=8)
        anon.register(19, 103, lambda m: refusals.append(m), channel=8)
        time.sleep(0.3)
        anon.send(19, 101, [], channel=8)                       # asking with no identity
        time.sleep(1.5)
        self.assertTrue(any(b'no proven identity' in r.tdata.value for r in refusals))
        panel = self.agent('Panel', 'panel')
        panel.fetch_keys(['door'])
        time.sleep(0.5)
        self.assertTrue(boxes, "the grant was not visible on the bus")
        box = next(bytes(t.value) for t in decode_all(boxes[-1].tdata.value) if t.type_id == TLV_RAW)
        with self.assertRaises(Exception):               # the eavesdropper's own key
            keybox.open_box(ed25519.new_seed(), box, KS.box_aad('door', 'panel',
                                                                panel.attach_id.id))

    def test_password_identity(self):
        a = UMMAgent(host='127.0.0.1', port=self.lport, process_name='Phil')
        a.use_identity('phil', password='correct horse 9')
        self.agents.append(a)
        a.connect()
        self.assertEqual(a.fetch_keys()['granted'], ['gauge'])
        self.assertEqual(a.keyring.keys['gauge'], self.keys['gauge'])

    def test_fetch_on_connect(self):
        ops = self.agent('Ops', 'ops', fetch=True)
        self.assertIn('vault', ops.keyring)


class PythonRouterKeyServiceTest(_ServiceTest, unittest.TestCase):
    router_cmd = [sys.executable, '-m', 'umm.router']


@unittest.skipUnless(C_ROUTER.exists(), "C router not built (make -C umm-c)")
class CRouterKeyServiceTest(_ServiceTest, unittest.TestCase):
    router_cmd = [str(C_ROUTER)]


if __name__ == '__main__':
    unittest.main()
