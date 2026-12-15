"""
Security stage 3: who may send what — [permissions] and tiers.

    python3 -m unittest tests.test_permissions -v

- umm.core.permissions: the section syntax, the most specific rule, the
  exempt subtypes, the compiled form both routers read.
- runumm: [permissions] parsed and validated; the compiled file passed to
  the router with --permissions.
- End to end, on the Python and C routers, through umm_link --auth: an
  anonymous agent, an authenticated identity and a privileged identity each
  send restricted messages; what is delivered, the SysDenied sent back and
  the MessageDenied (1,118) announced.
- A malformed permissions file stops the router starting (never open by
  accident).
"""

from __future__ import annotations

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
from umm.core import ed25519, identity as I                      # noqa: E402
from umm.core.permissions import Permissions, parse_section      # noqa: E402
from umm.core.tlv import decode_all                              # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402

C_ROUTER = ROOT / 'umm-c' / 'build' / 'umm_router_bin'
MT = 700                     # a test mtype


class RulesTest(unittest.TestCase):

    def test_section_and_specificity(self):
        p = parse_section([('default', 'open'), ('700', 'authenticated'),
                           ('700,10-20', 'open'), ('700,15', 'privileged'),
                           ('0x2BC,30', 'privileged'), ('1,59', 'privileged')])
        self.assertTrue(p.active)
        self.assertEqual(p.required(MT, 1), 'authenticated')     # whole mtype
        self.assertEqual(p.required(MT, 12), 'open')             # range beats mtype
        self.assertEqual(p.required(MT, 15), 'privileged')       # subtype beats range
        self.assertEqual(p.required(MT, 30), 'privileged')       # hex mtype
        self.assertEqual(p.required(701, 1), 'open')             # default
        self.assertEqual(p.required(1, 59), 'privileged')
        self.assertTrue(p.allows('privileged', MT, 15))
        self.assertFalse(p.allows('authenticated', MT, 15))
        self.assertFalse(p.allows(None, MT, 1))
        self.assertTrue(p.allows(None, MT, 12))

    def test_exempt_never_refused(self):
        p = parse_section([('default', 'privileged'), ('1', 'privileged')])
        for st in (1, 3, 4, 5):                  # ATTACH DETACH REGISTER UNREGISTER
            self.assertTrue(p.allows(None, 1, st))
        self.assertFalse(p.allows(None, 1, 110))

    def test_inactive_and_errors(self):
        self.assertFalse(parse_section([('default', 'open')]).active)
        for bad in ([('700', 'root')], [('x', 'open')], [('700,9-3', 'open')],
                    [('700,a', 'open')]):
            with self.assertRaises(ValueError):
                parse_section(bad)

    def test_compiled_round_trip(self):
        p = parse_section([('default', 'authenticated'), ('700,1-2', 'privileged'),
                           ('12', 'open')])
        f = Path(tempfile.mkdtemp()) / 'permissions'
        f.write_text(p.compiled(), encoding='utf-8')     # as runumm writes it
        q = Permissions.load(f)
        self.assertEqual(q.default, 'authenticated')
        self.assertEqual([(r.mtype, r.lo, r.hi, r.tier) for r in q.rules],
                         [(700, 1, 2, 'privileged'), (12, 0, 0xFFFFFFFF, 'open')])
        f.write_text('default open\n700 1 privileged\n')
        with self.assertRaises(ValueError):
            Permissions.load(f)


class WhoTextTest(unittest.TestCase):
    """runumm agents and the console show each agent's identity and tier
    from its ListAgents entry, by the routers' own rule."""

    def test_entries(self):
        from umm.core.permissions import who_text
        self.assertEqual(who_text({'name': 'router', 'mtype': 1}), '')
        self.assertEqual(who_text({'via': 'tcp', 'facts': {}}), 'open')
        self.assertEqual(who_text({'via': 'link-control', 'facts': {}}), 'privileged')
        self.assertEqual(who_text({'via': 'link', 'facts': {
            'identity': 'ops', 'tier': 'privileged', 'link': 'tcp:5310'}}), 'ops (privileged)')
        self.assertEqual(who_text({'via': 'link', 'facts': {'link': 'ble'}}), 'open')

    def test_console_mirrors_it(self):
        page = (ROOT / 'umm_gui' / 'gui.html').read_text(encoding='utf-8')
        self.assertIn("function whoText(a)", page)
        self.assertIn("a.via==='link-control'?'privileged':(f.tier||'open')", page)
        self.assertIn("escHtml(whoText(a))", page)


class RunummTest(unittest.TestCase):

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def _cfg(self, section):
        import umm_ctl
        (self.dir / 'umm.conf').write_text('[settings]\nport = 5300\n\n' + section)
        return umm_ctl.parse_config(self.dir / 'umm.conf')

    def test_parsed_and_compiled(self):
        import umm_ctl
        cfg = self._cfg('[permissions]\ndefault = open\n700,1 = authenticated\n'
                        '700,2 = privileged\n')
        self.assertEqual(cfg.permissions.required(MT, 2), 'privileged')
        self.assertFalse([i for i in cfg.validate() if 'permissions' in i.lower()])
        pm = umm_ctl.ProcessManager(cfg)
        router = next(a for a in cfg.agents if a.name in ('router', 'umm-router')) \
            if any(a.name in ('router', 'umm-router') for a in cfg.agents) else None
        agent = router or type('A', (), {'options': ''})()
        args = pm._permissions_args(agent)
        self.assertEqual(args[0], '--permissions')
        self.assertEqual(Permissions.load(args[1]).required(MT, 1), 'authenticated')

    def test_nothing_restricted_passes_nothing(self):
        import umm_ctl
        cfg = self._cfg('[permissions]\ndefault = open\n')
        pm = umm_ctl.ProcessManager(cfg)
        self.assertEqual(pm._permissions_args(type('A', (), {'options': ''})()), [])

    def test_bad_section_reported(self):
        cfg = self._cfg('[permissions]\n700 = superuser\n')
        self.assertTrue(any(i.startswith('ERROR') and 'superuser' in i
                            for i in cfg.validate()))


class _EnforceTest:
    router_cmd: list = []

    RULES = ('default open\n'
             f'{MT} 1 1 authenticated\n'
             f'{MT} 2 2 privileged\n')

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='ummperm'))
        perm = self.dir / 'permissions'
        perm.write_text(self.RULES)
        self.conf = self.dir / 'identities.conf'
        self.seeds = {}
        for name, tier in (('panel', 'authenticated'), ('ops', 'privileged')):
            self.seeds[name] = ed25519.new_seed()
            I.add_identity(self.conf, I.Identity(name, ed25519.public_key(self.seeds[name]),
                                                 tier))
        self.port, self.agents, self.procs = free_port(), [], []
        link_dir = str(self.dir / 'lk')
        self.procs.append(subprocess.Popen(
            self.router_cmd + ['--port', str(self.port), '--link-dir', link_dir,
                               '--permissions', str(perm)],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.assertTrue(wait_listening(self.port))
        self.lport = free_port()
        self.procs.append(subprocess.Popen(
            [sys.executable, '-m', 'umm.modules.link', '--router', f'127.0.0.1:{self.port}',
             '--link-dir', link_dir, '--listen', f'tcp:{self.lport}@127.0.0.1',
             '--auth', '--identities', str(self.conf)], cwd=ROOT,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.assertTrue(wait_listening(self.lport))

        self.got, self.denials = [], []
        self.watch = self.agent(self.port, 'Watcher')
        self.watch.register(MT, 0, lambda m: self.got.append((m.origin.id, m.subtype)))
        self.watch.register(1, 118, lambda m: self.denials.append(self._denial(m)))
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

    @staticmethod
    def _denial(m):
        t = decode_all(m.tdata.value)
        import struct
        return (struct.unpack('!II', t[0].value)[1], struct.unpack('!i', t[1].value)[0],
                struct.unpack('!i', t[2].value)[0], t[3].value.rstrip(b'\0').decode())

    def agent(self, port, name, ident=None):
        a = UMMAgent(host='127.0.0.1', port=port, process_name=name)
        if ident:
            a.use_identity(ident, key=self.seeds[ident])
        self.agents.append(a)
        a.connect()
        return a

    def _send_all(self, a):
        for st in (1, 2, 3):
            a.send(MT, st)
        time.sleep(0.6)

    def _delivered(self, a):
        return sorted(st for att, st in self.got if att == a.attach_id.id)

    def test_tiers(self):
        anon = self.agent(self.port, 'Anon')                      # plain TCP: open
        panel = self.agent(self.lport, 'Panel', 'panel')          # authenticated
        ops = self.agent(self.lport, 'Ops', 'ops')                # privileged
        for a in (anon, panel, ops):
            self._send_all(a)

        self.assertEqual(self._delivered(anon), [3])
        self.assertEqual(self._delivered(panel), [1, 3])
        self.assertEqual(self._delivered(ops), [1, 2, 3])

        self.assertEqual(sorted(self.denials),
                         sorted([(anon.attach_id.id, MT, 1, 'authenticated'),
                                 (anon.attach_id.id, MT, 2, 'privileged'),
                                 (panel.attach_id.id, MT, 2, 'privileged')]))
        self.assertEqual(len(anon.denials), 2)
        self.assertIn('needs privileged; you are authenticated', list(panel.denials)[0])
        self.assertEqual(list(ops.denials), [])
        self.assertEqual(len(panel.denials), 1)    # SysDenied goes to the sender only

    def test_spoofed_denial_refused(self):
        # MessageDenied is the router's to send
        anon = self.agent(self.port, 'Anon')
        anon.send(1, 118)
        time.sleep(0.4)
        self.assertEqual(self.denials, [])

    def test_bad_file_stops_router(self):
        bad = self.dir / 'bad'
        bad.write_text('default open\n700 1 nobody\n')
        p = subprocess.run(self.router_cmd + ['--port', str(free_port()),
                                              '--permissions', str(bad)],
                           cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=10)
        self.assertNotEqual(p.returncode, 0)


class _LockedDownTest(_EnforceTest):
    """default = authenticated: open agents may attach and subscribe but send
    nothing; umm_link (on the link control socket) still reports identities."""
    RULES = 'default authenticated\n'

    def setUp(self):
        super().setUp()

    def test_tiers(self):
        anon = self.agent(self.port, 'Anon')
        panel = self.agent(self.lport, 'Panel', 'panel')
        for a in (anon, panel):
            self._send_all(a)
        self.assertEqual(self._delivered(anon), [])
        self.assertEqual(self._delivered(panel), [1, 2, 3])
        self.assertEqual(len(anon.denials), 3)

    test_spoofed_denial_refused = None
    test_bad_file_stops_router = None


class PythonRouterLockedDownTest(_LockedDownTest, unittest.TestCase):
    router_cmd = [sys.executable, '-m', 'umm.router']


@unittest.skipUnless(C_ROUTER.exists(), "C router not built (make -C umm-c)")
class CRouterLockedDownTest(_LockedDownTest, unittest.TestCase):
    router_cmd = [str(C_ROUTER)]


class PythonRouterEnforceTest(_EnforceTest, unittest.TestCase):
    router_cmd = [sys.executable, '-m', 'umm.router']


@unittest.skipUnless(C_ROUTER.exists(), "C router not built (make -C umm-c)")
class CRouterEnforceTest(_EnforceTest, unittest.TestCase):
    router_cmd = [str(C_ROUTER)]


if __name__ == '__main__':
    unittest.main()
