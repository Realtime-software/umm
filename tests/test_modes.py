"""
Open and Restricted modes (security design section 11).

    python3 -m unittest tests.test_modes -v

- The environment variable UMM_RESTRICTED_MODE: OPEN or RESTRICTED; not set
  or anything else is Restricted (Open on Windows when not set, where
  Restricted is refused); gui_host's default follows the mode.
- Open mode: no --permissions for the router, no identities for agents, the
  authenticated link and the key service not started, the console told the
  mode, bridges marked --open-a; the Restricted settings stay in their files.
- Restricted: with open_bridges = no a bridge must prove an identity to the
  far router; by default (yes) it may join an Open one.
- runumm console-password writes umm.local.conf and nothing else.
- The bridge passes on tiers only from routers it trusts.
- The console in Open mode: a remote browser has full control, or, with a
  console password, watches until it gives it.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import umm_ctl                                                    # noqa: E402
from umm.core.console_password import make_hash, check, valid      # noqa: E402

CONF = """
[settings]
port = 5300
{settings}

[agent.router]
module = umm.router

[agent.gui]
module = umm_gui.server

[agent.door]
module = umm.modules.timer
identity = door-panel

[agent.umm-link-auth]
module  = umm.modules.link
after   = manual
options = --listen tcp:5310 --auth --identities identities.conf

[agent.umm-keys]
module = umm.modules.keyservice
after  = manual

[agent.bridge-pi]
module  = umm.modules.bridge
after   = manual
options = --router-b pi:5300

[permissions]
default = open
700,1   = privileged
"""


class _Conf(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='ummmode'))
        env = {k: v for k, v in os.environ.items() if not k.startswith('UMM_')}
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def cfg(self, settings='', local=None, windows=False, mode=None):
        (self.dir / 'umm.conf').write_text(CONF.format(settings=settings))
        lp = None
        if local is not None:
            lp = self.dir / 'umm.local.conf'
            lp.write_text(local)
        env = {'UMM_RESTRICTED_MODE': mode} if mode is not None else {}
        with mock.patch.object(umm_ctl, '_is_windows', return_value=windows), \
                mock.patch.dict(os.environ, env):
            cfg = umm_ctl.parse_config(self.dir / 'umm.conf', lp)
        cfg.pid_dir = self.dir / '.pids'
        return cfg

    def cmd(self, cfg, name, extra=None):
        return umm_ctl.ProcessManager(cfg).build_command(cfg.agents[name], extra_args=extra)


class SettingTest(_Conf):
    def test_default_is_restricted_with_a_local_console(self):
        cfg = self.cfg()
        self.assertEqual((cfg.mode, cfg.gui_host, cfg.mode_error), ('restricted', 'localhost', ''))

    def test_open_opens_the_console_unless_gui_host_is_given(self):
        self.assertEqual(self.cfg(mode='OPEN').gui_host, 'all')
        self.assertEqual(self.cfg('gui_host = localhost', mode='OPEN').gui_host, 'localhost')
        self.assertEqual(self.cfg('gui_host = all').gui_host, 'all')

    def test_the_environment_variable_sets_it(self):
        self.assertEqual(self.cfg(mode='OPEN').mode, 'open')
        self.assertEqual(self.cfg(mode='open').mode, 'open')
        self.assertEqual(self.cfg(mode='RESTRICTED').mode, 'restricted')

    def test_anything_else_is_restricted_with_a_warning(self):
        cfg = self.cfg(mode='HOME')
        self.assertEqual((cfg.mode, cfg.mode_error), ('restricted', ''))
        self.assertTrue(any('neither OPEN nor RESTRICTED' in i for i in cfg.validate()))

    def test_a_file_cannot_set_it(self):
        cfg = self.cfg('mode = open', local='[settings]\nmode = open\n')
        self.assertEqual(cfg.mode, 'restricted')
        self.assertTrue(any('mode in [settings] is not used' in i for i in cfg.validate()))

    def test_windows_needs_nothing_set(self):
        cfg = self.cfg(windows=True)
        with mock.patch.object(umm_ctl, '_is_windows', return_value=True):
            self.assertEqual(umm_ctl.cmd_mode(cfg, None), 0)

    def test_windows_is_restricted_like_the_rest(self):
        self.assertEqual(self.cfg(windows=True).mode, 'restricted')
        self.assertEqual(self.cfg(windows=True, mode='OPEN').mode, 'open')
        self.assertEqual(self.cfg(windows=True, mode='RESTRICTED').mode_error, '')

    def test_children_are_told(self):
        cfg = self.cfg(mode='OPEN')
        with mock.patch.dict(os.environ, {}):
            umm_ctl.export_mode(cfg)
            self.assertEqual(os.environ['UMM_RESTRICTED_MODE'], 'OPEN')


class OpenCommandsTest(_Conf):
    def test_router_gets_no_permissions(self):
        self.assertIn('--permissions', self.cmd(self.cfg(), 'router'))
        self.assertNotIn('--permissions', self.cmd(self.cfg(mode='OPEN'), 'router'))

    def test_identities_are_not_used(self):
        r = self.cmd(self.cfg(), 'door')
        self.assertEqual((r[r.index('--port') + 1], r[r.index('--identity') + 1]),
                         ('5310', 'door-panel'))
        o = self.cmd(self.cfg(mode='OPEN'), 'door')
        self.assertEqual(o[o.index('--port') + 1], '5300')
        self.assertNotIn('--identity', o)

    def test_link_auth_and_key_service_are_not_started(self):
        cfg = self.cfg(mode='OPEN')
        pm = umm_ctl.ProcessManager(cfg)
        self.assertIn('Open mode', pm.mode_refusal(cfg.agents['umm-link-auth']))
        self.assertIn('Open mode', pm.mode_refusal(cfg.agents['umm-keys']))
        self.assertIsNone(pm.mode_refusal(cfg.agents['door']))
        r = self.cfg()
        self.assertIsNone(umm_ctl.ProcessManager(r).mode_refusal(r.agents['umm-keys']))

    def test_console_is_told_the_mode_and_gets_the_password_file(self):
        h = make_hash('a good password')
        c = self.cmd(self.cfg(f'console_password = {h}', mode='OPEN'), 'gui')
        self.assertEqual(c[c.index('--mode') + 1], 'open')
        self.assertEqual(c[c.index('--gui-host') + 1], 'all')
        f = Path(c[c.index('--password-file') + 1])
        self.assertEqual(f.read_text().strip(), h)
        self.assertNotIn(h, ' '.join(c))                 # not on the command line
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        r = self.cmd(self.cfg(f'console_password = {h}'), 'gui')
        self.assertEqual(r[r.index('--mode') + 1], 'restricted')
        self.assertNotIn('--password-file', r)           # Restricted ignores it

    def test_open_mode_says_what_it_ignores(self):
        warns = [i for i in self.cfg(mode='OPEN').validate() if 'not enforced' in i]
        self.assertEqual(len(warns), 1)
        self.assertIn('[permissions]', warns[0])
        self.assertIn('identities', warns[0])


class BridgeCommandTest(_Conf):
    def test_open_bridges_no_needs_an_identity_on_the_far_side(self):
        cfg = self.cfg('open_bridges = no')
        with self.assertRaises(RuntimeError) as cm:
            self.cmd(cfg, 'bridge-pi')
        self.assertIn('open_bridges = no', str(cm.exception))
        self.assertTrue(any('open_bridges = no' in i for i in cfg.validate()))
        c = self.cmd(cfg, 'bridge-pi', ['--identity-b', 'mac'])
        self.assertNotIn('--open-a', c)

    def test_by_default_a_bridge_may_join_an_open_system(self):
        c = self.cmd(self.cfg(), 'bridge-pi')
        self.assertNotIn('--identity-b', c)
        self.assertNotIn('--open-a', c)

    def test_open_mode_bridges_anywhere_marked_open(self):
        c = self.cmd(self.cfg(mode='OPEN'), 'bridge-pi')
        self.assertIn('--open-a', c)


class BridgeTrustTest(unittest.TestCase):
    def sides(self, **kw):
        from umm.modules.bridge import BridgeModule
        b = BridgeModule(host_a='127.0.0.1', port_a=1, host_b='127.0.0.1', port_b=2, **kw)
        return b._sides['A'].trusted, b._sides['B'].trusted

    def test_trust(self):
        self.assertEqual(self.sides(), (True, False))
        self.assertEqual(self.sides(identity_b='mac'), (True, True))
        self.assertEqual(self.sides(open_a=True), (False, False))
        self.assertEqual(self.sides(open_a=True, identity_a='x'), (True, False))


class LocalConfCommandsTest(_Conf):
    def test_mode_command_only_shows(self):
        cfg = self.cfg(local='[settings]\nrouter_id = 1.1\n')
        self.assertEqual(umm_ctl.cmd_mode(cfg, None), 0)
        self.assertEqual(umm_ctl.cmd_mode(cfg, 'open'), 0)
        self.assertEqual(umm_ctl.cmd_mode(cfg, 'home'), 2)
        self.assertEqual((self.dir / 'umm.local.conf').read_text(), '[settings]\nrouter_id = 1.1\n')

    def test_console_password_set_and_removed(self):
        cfg = self.cfg(local='[settings]\n', mode='OPEN')
        with mock.patch('getpass.getpass', side_effect=['horse battery', 'horse battery']), \
                mock.patch.object(sys.stdin, 'isatty', return_value=True):
            self.assertEqual(umm_ctl.cmd_console_password(cfg, None), 0)
        line = [l for l in (self.dir / 'umm.local.conf').read_text().splitlines()
                if l.startswith('console_password')][0]
        self.assertNotIn('horse', line)
        self.assertTrue(check('horse battery', line.split('=', 1)[1].strip()))
        with mock.patch('getpass.getpass', side_effect=['one thing', 'another']), \
                mock.patch.object(sys.stdin, 'isatty', return_value=True):
            self.assertEqual(umm_ctl.cmd_console_password(cfg, None), 1)
        self.assertEqual(umm_ctl.cmd_console_password(cfg, 'off'), 0)
        self.assertNotIn('console_password', (self.dir / 'umm.local.conf').read_text())


class PasswordHashTest(unittest.TestCase):
    def test_check(self):
        h = make_hash('pässwörd 77')
        self.assertTrue(valid(h))
        self.assertTrue(check('pässwörd 77', h))
        self.assertFalse(check('passwort 77', h))
        self.assertFalse(check('x', 'scrypt:1:1:1:AA==:AA=='))   # refuses silly costs
        self.assertFalse(check('x', 'nonsense'))

    def test_a_python_without_scrypt(self):
        from umm.core import kdf
        from umm.core.console_password import checkable
        from umm.core.identity import password_seed
        # made by a Python that has it
        made = 'scrypt:16384:8:1:c3Nzc3Nzc3Nzc3Nzc3Nzcw==:kkUb7iVAKVWJvKW2IxZ+0hmXVmVfoibfc1UtAdREo3o='
        seed = bytes.fromhex('b8240527921db888d787ddc6c95b495b16d05f3708dec1a0546afbfb53f74dfe')
        none = {'cryptography.hazmat.primitives.kdf.scrypt': None}
        with mock.patch.object(kdf, 'BUILT_IN', False), mock.patch.dict(sys.modules, none):
            h = make_hash('horse battery')
            self.assertTrue(h.startswith('pbkdf2:'))
            self.assertTrue(valid(h) and checkable(h) and check('horse battery', h))
            self.assertFalse(check('horse batterz', h))
            self.assertFalse(checkable(made) or check('horse battery', made))
            with self.assertRaisesRegex(ValueError, 'cryptography'):
                password_seed('horse battery', b's' * 16, 'ann')
        self.assertTrue(check('horse battery', h))              # and one with it checks both
        if kdf.BUILT_IN:
            self.assertTrue(check('horse battery', made))
            self.assertEqual(password_seed('horse battery', b's' * 16, 'ann'), seed)
        self.assertFalse(check('x', 'pbkdf2:1:AA==:AA=='))
        try:
            import cryptography  # noqa: F401
        except ImportError:
            return
        with mock.patch.object(kdf, 'BUILT_IN', False):
            self.assertEqual(password_seed('horse battery', b's' * 16, 'ann'), seed)


try:
    import websockets  # noqa: F401
    HAVE_WS = True
except ImportError:
    HAVE_WS = False


@unittest.skipUnless(HAVE_WS, "websockets not installed (the console needs it)")
class OpenConsoleTest(unittest.TestCase):
    """A real router and console in Open mode, reached from this machine's
    network address (as another machine would)."""
    password = None

    def setUp(self):
        from test_ruby_agent import free_port, wait_listening
        from test_console_login import lan_address
        self.ip = lan_address()
        if not self.ip:
            self.skipTest("no network address to reach the console from")
        self.dir = Path(tempfile.mkdtemp(prefix='ummoc'))
        self.port, self.procs = free_port(), []
        self.procs.append(subprocess.Popen(
            [sys.executable, '-m', 'umm.router', '--port', str(self.port)], cwd=ROOT,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.assertTrue(wait_listening(self.port))
        self.gport = free_port()
        cmd = [sys.executable, str(ROOT / 'umm_gui' / 'server.py'), '--router', '127.0.0.1',
               '--port', str(self.port), '--gui-port', str(self.gport), '--gui-host', 'all',
               '--mode', 'open']
        if self.password:
            f = self.dir / 'pw'
            f.write_text(make_hash(self.password))
            cmd += ['--password-file', str(f)]
        self.procs.append(subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL))
        self.assertTrue(wait_listening(self.gport))

    def tearDown(self):
        for p in self.procs:
            p.kill()
            p.wait()

    def run_client(self, steps):
        return asyncio.run(self._client(steps))

    async def _client(self, steps):
        import websockets
        out = []
        async with websockets.connect(f'ws://{self.ip}:{self.gport}',
                                      origin=f'http://{self.ip}:{self.gport}') as ws:
            async def recv_until(kind, secs=10):
                end = time.time() + secs
                while time.time() < end:
                    m = json.loads(await asyncio.wait_for(ws.recv(), end - time.time()))
                    if m.get('type') == kind:
                        return m
                raise AssertionError(f"no {kind}")
            out.append(await recv_until('status'))
            for cmd, expect in steps:
                await ws.send(json.dumps(cmd))
                out.append(await recv_until(expect))
        return out

    SEND = {'action': 'send', 'mtype': 700, 'subtype': 1}


class OpenConsoleNoPasswordTest(OpenConsoleTest):
    def test_remote_has_full_control(self):
        out = self.run_client([(self.SEND, 'sent'),
                               ({'action': 'login', 'name': 'phil'}, 'login_result'),
                               ({'action': 'connect', 'host': 'x', 'port': 1}, 'error')])
        self.assertEqual((out[0]['mode'], out[0]['remote'], out[0]['watch_only']),
                         ('open', True, False))
        self.assertFalse(out[2]['ok'])
        self.assertIn('Open mode', out[2]['msg'])
        self.assertIn('own machine', out[3]['msg'])      # still never from elsewhere


class OpenConsolePasswordTest(OpenConsoleTest):
    password = 'a good password'

    def test_watch_until_the_password(self):
        out = self.run_client([(self.SEND, 'error'),
                               ({'action': 'unlock', 'password': 'wrong'}, 'unlock_result'),
                               ({'action': 'unlock', 'password': self.password}, 'unlock_result'),
                               (self.SEND, 'sent'),
                               ({'action': 'lock'}, 'status'),
                               (self.SEND, 'error')])
        self.assertTrue(out[0]['watch_only'])
        self.assertTrue(out[0]['password'])
        self.assertIn('console password', out[1]['msg'])
        self.assertFalse(out[2]['ok'])
        self.assertTrue(out[3]['ok'])
        self.assertTrue(out[5]['watch_only'])


del OpenConsoleTest

if __name__ == '__main__':
    unittest.main()
