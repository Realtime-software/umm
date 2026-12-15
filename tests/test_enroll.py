"""
Security stage 3: enrollment — a device asks to join with a key it made.

    python3 -m unittest tests.test_enroll -v

- umm.core.identity: fingerprints, the pending file, approve, the window.
- runumm identity pending / approve / deny / enroll.
- End to end, on the Python and C routers, through umm_link --auth --enroll:
  a new device is told it is waiting (with its fingerprint), is published
  once as EnrollRequest, and is admitted after approval — by runumm's files,
  or by EnrollApprove from a privileged agent (ignored from anyone else).
  A taken name is refused; with --enroll window, requests are taken only
  while the window is open.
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
from umm.core.tlv import TLV, TLV_INT, TLV_STRING, decode_all    # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402

C_ROUTER = ROOT / 'umm-c' / 'build' / 'umm_router_bin'
LINK = 18


def text(s):
    return TLV(type_id=TLV_STRING, value=s.encode() + b'\0')


class EnrollFilesTest(unittest.TestCase):

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.conf = self.dir / 'identities.conf'
        self.pend = I.pending_path(self.conf)

    def test_fingerprint(self):
        fp = I.fingerprint(b'\x01' * 32)
        self.assertRegex(fp, r'^[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}$')
        self.assertNotEqual(fp, I.fingerprint(b'\x02' * 32))

    def test_pending_refresh_cap_and_mode(self):
        k = ed25519.public_key(ed25519.new_seed())
        r = I.add_pending(self.pend, 'panel', k, 'tcp:5310', '10.0.0.5:4000')
        self.assertTrue(r['new'])
        r = I.add_pending(self.pend, 'panel', k, 'tcp:5310', '10.0.0.5:4001')
        self.assertFalse(r['new'])
        self.assertEqual(r['count'], 2)
        self.assertEqual(len(I.load_pending(self.pend)), 1)
        from umm.core.private import others_can       # file modes, or the access list on Windows
        self.assertEqual(others_can(self.pend), '')
        for n in range(I.PENDING_MAX - 1):
            I.add_pending(self.pend, f'd{n}', os.urandom(32), 'l', 'a')
        self.assertIsNone(I.add_pending(self.pend, 'one-too-many', os.urandom(32), 'l', 'a'))
        # expired requests drop out
        self.assertEqual(I.load_pending(self.pend, now=time.time() + I.PENDING_TTL + 1), [])

    def test_approve(self):
        k1, k2 = os.urandom(32), os.urandom(32)
        with self.assertRaises(ValueError):
            I.approve(self.conf, 'panel')                       # nothing pending
        I.add_pending(self.pend, 'panel', k1, 'l', 'a')
        I.add_pending(self.pend, 'panel', k2, 'l', 'b')
        with self.assertRaises(ValueError):
            I.approve(self.conf, 'panel')                       # two: which one?
        with self.assertRaises(ValueError):
            I.approve(self.conf, 'panel', I.fingerprint(k1), tier='root')
        ident = I.approve(self.conf, 'panel', I.fingerprint(k1).lower(), 'privileged')
        self.assertEqual(ident.public, k1)
        self.assertEqual(I.load_identities(self.conf)['panel'].tier, 'privileged')
        self.assertEqual([r['fingerprint'] for r in I.load_pending(self.pend)],
                         [I.fingerprint(k2)])
        with self.assertRaises(ValueError):
            I.approve(self.conf, 'panel', I.fingerprint(k2))   # name now taken

    def test_window(self):
        w = I.window_path(self.conf)
        self.assertEqual(I.window_left(w), 0)
        I.open_window(w, 120)
        self.assertGreater(I.window_left(w), 100)
        I.open_window(w, 0)
        self.assertEqual(I.window_left(w), 0)

    def test_runumm_commands(self):
        import umm_ctl
        (self.dir / 'umm.conf').write_text('[settings]\nport = 5300\n')
        cfg = umm_ctl.parse_config(self.dir / 'umm.conf')
        k = os.urandom(32)
        I.add_pending(self.pend, 'panel', k, 'tcp:5310', '10.0.0.5:4000')
        I.add_pending(self.pend, 'spare', os.urandom(32), 'tcp:5310', '10.0.0.6:4000')
        self.assertEqual(umm_ctl.cmd_identity(cfg, 'pending', []), 0)
        self.assertEqual(umm_ctl.cmd_identity(cfg, 'approve', ['panel', '--fingerprint',
                                                               '0000-0000-0000']), 1)
        self.assertEqual(umm_ctl.cmd_identity(cfg, 'approve', ['panel']), 0)
        self.assertEqual(I.load_identities(self.conf)['panel'].public, k)
        self.assertEqual(umm_ctl.cmd_identity(cfg, 'deny', ['spare']), 0)
        self.assertEqual(umm_ctl.cmd_identity(cfg, 'deny', ['spare']), 1)
        self.assertEqual(I.load_pending(self.pend), [])
        self.assertEqual(umm_ctl.cmd_identity(cfg, 'enroll', ['--for', '90s']), 0)
        self.assertGreater(I.window_left(I.window_path(self.conf)), 80)
        self.assertEqual(umm_ctl.cmd_identity(cfg, 'enroll', ['--for', 'soon']), 2)
        self.assertEqual(umm_ctl.cmd_identity(cfg, 'enroll', ['--close']), 0)
        self.assertEqual(I.window_left(I.window_path(self.conf)), 0)


class _EnrollTest:
    router_cmd: list = []

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='ummen'))
        self.conf = self.dir / 'identities.conf'
        self.ops = ed25519.new_seed()
        I.add_identity(self.conf, I.Identity('ops', ed25519.public_key(self.ops), 'privileged'))
        self.taken = ed25519.new_seed()
        I.add_identity(self.conf, I.Identity('hall-panel', ed25519.public_key(self.taken)))
        self.port, self.agents, self.procs = free_port(), [], []
        self.link_dir = str(self.dir / 'lk')
        self.procs.append(subprocess.Popen(self.router_cmd + ['--port', str(self.port),
                                                              '--link-dir', self.link_dir],
                                           cwd=ROOT, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL))
        self.assertTrue(wait_listening(self.port))
        self.lport = self.link('always')
        self.watch = self.agent(self.port, 'Watcher')
        self.requests, self.enrolled, self.lists = [], [], []
        self.watch.register(LINK, 113, lambda m: self.requests.append(self.texts(m)))
        self.watch.register(LINK, 116, lambda m: self.enrolled.append(self.texts(m)))
        self.watch.register(1, 111, lambda m: self.lists.append(
            json.loads(decode_all(m.tdata.value)[0].value.rstrip(b'\x00'))))
        time.sleep(0.4)

    def link(self, mode, name='umm_link'):
        port = free_port()
        self.procs.append(subprocess.Popen(
            [sys.executable, '-m', 'umm.modules.link', '--router', f'127.0.0.1:{self.port}',
             '--link-dir', self.link_dir, '--listen', f'tcp:{port}@127.0.0.1', '--name', name,
             '--auth', '--identities', str(self.conf), '--enroll', mode], cwd=ROOT,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.assertTrue(wait_listening(port))
        return port

    def tearDown(self):
        for a in self.agents:
            try:
                a.disconnect()
            except Exception:
                pass
        for p in self.procs:
            p.kill()
            p.wait()

    @staticmethod
    def texts(m):
        return [t.value.rstrip(b'\x00').decode() for t in decode_all(m.tdata.value)]

    def agent(self, port, name, ident=None, seed=None, key_file=None, enroll=False):
        a = UMMAgent(host='127.0.0.1', port=port, process_name=name)
        if ident:
            a.fingerprint = a.use_identity(ident, key=seed, key_file=key_file, enroll=enroll)
        self.agents.append(a)
        a.connect()
        return a

    def device(self, port, name='door-3', key='door-3.key'):
        """Attach as an enrolling device; the error text if refused."""
        try:
            self.agent(port, 'Door', name, key_file=str(self.dir / key), enroll=True)
            return None
        except UMMConnectionError as exc:
            return str(exc)

    def facts(self, name):
        n = len(self.lists)
        self.watch.send(1, 110)
        end = time.time() + 3
        while len(self.lists) == n and time.time() < end:
            time.sleep(0.05)
        return {a['name']: a.get('facts', {}) for a in self.lists[-1]['agents']}.get(name)

    def wait(self, cond, secs=4):
        end = time.time() + secs
        while not cond() and time.time() < end:
            time.sleep(0.05)
        return cond()

    def test_request_then_approve(self):
        why = self.device(self.lport)
        self.assertTrue((self.dir / 'door-3.key').exists())      # made its own key
        fp = I.fingerprint(ed25519.public_key(I.read_key(self.dir / 'door-3.key')))
        self.assertIn('waiting for approval', why)
        self.assertIn(fp, why)
        self.assertTrue(self.wait(lambda: self.requests))
        self.assertEqual(self.requests[0][:2], ['door-3', fp])
        self.assertIn('door-3', [r['name'] for r in I.load_pending(I.pending_path(self.conf))])
        self.assertIn('waiting', self.device(self.lport))        # asks again: same key
        time.sleep(0.4)
        self.assertEqual(len(self.requests), 1)                  # published once
        I.approve(self.conf, 'door-3')                           # runumm identity approve
        self.assertIsNone(self.device(self.lport))
        time.sleep(0.3)
        f = self.facts('Door')
        self.assertEqual((f.get('identity'), f.get('tier')), ('door-3', 'authenticated'))

    def test_name_taken(self):
        why = self.device(self.lport, name='hall-panel', key='impostor.key')
        self.assertIn('name already taken', why)
        self.assertEqual(I.load_pending(I.pending_path(self.conf)), [])

    def test_bus_approval_needs_privilege(self):
        self.assertIn('waiting', self.device(self.lport))
        fp = I.fingerprint(ed25519.public_key(I.read_key(self.dir / 'door-3.key')))
        anon = self.agent(self.port, 'Anon')                     # open: ignored
        anon.send(LINK, 114, [text('door-3'), text(fp)])
        time.sleep(1.5)
        self.assertEqual(self.enrolled, [])
        self.assertNotIn('door-3', I.load_identities(self.conf))
        ops = self.agent(self.lport, 'Ops', 'ops', self.ops)     # privileged
        ops.send(LINK, 114, [text('door-3'), text(fp), text('privileged')])
        self.assertTrue(self.wait(lambda: self.enrolled, 6), "no Enrolled")
        self.assertEqual(self.enrolled[0], ['door-3', fp, 'privileged', 'ops'])
        self.assertIsNone(self.device(self.lport))
        time.sleep(0.3)
        self.assertEqual(self.facts('Door').get('tier'), 'privileged')

    def test_window(self):
        wport = self.link('window', name='umm_link_w')
        self.assertIn('enrollment is closed', self.device(wport))
        self.assertEqual(I.load_pending(I.pending_path(self.conf)), [])
        I.open_window(I.window_path(self.conf), 60)              # runumm identity enroll
        self.assertIn('waiting for approval', self.device(wport))
        I.open_window(I.window_path(self.conf), 0)


class PythonRouterEnrollTest(_EnrollTest, unittest.TestCase):
    router_cmd = [sys.executable, '-m', 'umm.router']


@unittest.skipUnless(C_ROUTER.exists(), "C router not built (make -C umm-c)")
class CRouterEnrollTest(_EnrollTest, unittest.TestCase):
    router_cmd = [str(C_ROUTER)]


if __name__ == '__main__':
    unittest.main()
