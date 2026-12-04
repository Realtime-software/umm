"""
Every agent takes the standard options from umm/cli.py.

    python3 -m unittest discover -s tests -v

Checks, for each agent:
  * --help lists --router --port --name --permanent --debug --version, and
    --type exactly when the agent has an mtype of its own;
  * an abbreviated option (--ty) is rejected;
  * where it can run here, the agent finds the router from UMM_ROUTER alone
    (no --router/--port), attaches with the mtype given by --type, and
    attaches as permanent with --permanent.
"""

from __future__ import annotations

import asyncio
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from umm.core.messages import AttachFlag                          # noqa: E402
from test_slow_subscriber import _RouterThread, _wait_until, _free_port  # noqa: E402

STANDARD = ['--router', '--port', '--name', '--permanent', '--debug', '--version']


def _tmp(text: str, suffix: str) -> str:
    f = tempfile.NamedTemporaryFile('w', suffix=suffix, delete=False)
    f.write(text)
    f.close()
    return f.name


EMPTY_SUPERVISOR = _tmp('# no agents\n', '.conf')
EMPTY_FEED = _tmp('# no sources\n', '.conf')
FSM_FILE = os.path.join(ROOT, 'examples', 'tankLevel', 'tankLevel_tank0.fsm')

# (label, command, has --type, extra args needed to run, live: name it attaches as)
AGENTS = [
    ('timer',      ['-m', 'umm.modules.timer'],        True,  [], 'Timer'),
    ('typedir',    ['-m', 'umm.modules.typedir'],      True,  [], 'TypeDirectory'),
    ('fsm',        ['-m', 'umm.modules.fsm'],          True,  ['--config', FSM_FILE], 'FSM'),
    ('database',   ['-m', 'umm.modules.database'],     True,  None, None),
    ('feed',       ['-m', 'umm.modules.feed'],         True,  ['--config', EMPTY_FEED], 'Feed'),
    ('supervisor', ['-m', 'umm.modules.supervisor'],   True,  ['--config', EMPTY_SUPERVISOR], 'Supervisor'),
    ('watchdog',   ['-m', 'umm.modules.watchdog'],     False, [], 'Watchdog'),
    ('parser',     ['-m', 'umm.modules.parser'],       False, [], 'Parser'),
    ('send',       ['-m', 'umm.tools.send'],           True,  None, None),
    ('ms',         ['-m', 'umm.tools.ms'],             True,  None, None),
    ('cmd',        ['-m', 'umm.modules.cmd'],          True,  ['--allow-file', EMPTY_FEED], 'umm_cmd'),
    ('cmd-console', ['-m', 'umm.modules.cmd_console'], True,  [], 'umm_cmd_console'),
    ('speaker',    ['-m', 'umm.modules.speaker'],      True,  [], 'umm_speaker'),
    ('gui',        [os.path.join(ROOT, 'umm_gui', 'server.py')], True, None, None),
    ('string',     ['-m', 'umm.plugins.string_match'], False, None, None),
    ('coord',      ['-m', 'umm.plugins.coord_match'],  False, None, None),
    # examples
    ('tank',       ['-m', 'examples.tankLevel.tankLevel'], True, None, None),
    ('pump',       ['-m', 'examples.tankLevel.pump'],      True, None, None),
    ('sorting',    ['-m', 'examples.sorting.sorting_demo'], False, None, None),
    ('currency',   [os.path.join(ROOT, 'examples', 'currency', 'currency_service.py')], True, None, None),
    ('cur-annc',   [os.path.join(ROOT, 'examples', 'currency', 'currency_announcer.py')], True, None, None),
    ('dec-annc',   [os.path.join(ROOT, 'examples', 'decimal', 'decimal_announcer.py')], True, None, None),
]
try:
    import chess  # noqa: F401
    AGENTS += [
        ('ch-rules',  ['-m', 'examples.chess.rules_agent'],  True, None, None),
        ('ch-engine', ['-m', 'examples.chess.engine_agent'], True, None, None),
        ('ch-play',   ['-m', 'examples.chess.playback'],     True, None, None),
    ]
except ImportError:
    pass


def _env(**extra):
    return dict(os.environ, PYTHONPATH=ROOT, **extra)


class HelpAndAbbreviationTest(unittest.TestCase):

    def test_standard_options_listed(self):
        for label, cmd, has_type, _x, _n in AGENTS:
            with self.subTest(agent=label):
                p = subprocess.run([sys.executable] + cmd + ['--help'], env=_env(),
                                   capture_output=True, text=True, timeout=30)
                self.assertEqual(p.returncode, 0, p.stderr)
                for opt in STANDARD:
                    self.assertIn(opt, p.stdout, f"{label} lacks {opt}")
                self.assertEqual(bool(re.search(r'--type\b(?!dir)', p.stdout)), has_type,
                                 f"{label}: --type {'missing' if has_type else 'unexpected'}")

    def test_abbreviation_rejected(self):
        for label, cmd, _t, _x, _n in AGENTS:
            with self.subTest(agent=label):
                p = subprocess.run([sys.executable] + cmd + ['--deb'], env=_env(),
                                   capture_output=True, text=True, timeout=30, input='')
                self.assertEqual(p.returncode, 2, f"{label} accepted --deb: {p.stderr[-200:]}")


class LiveTest(unittest.TestCase):
    """Agents that can run here, started with UMM_ROUTER only."""

    def setUp(self):
        import logging
        logging.getLogger('umm').setLevel(logging.CRITICAL)
        self.rt = _RouterThread(plugin_port=0)          # plugin port = port + 1
        self.rt.start()
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
        self.rt.stop()

    def attached(self, name):
        async def get():
            for i in self.rt.router._attaches.values():
                if i.login and i.login.process_name == name and i.attached:
                    return i.agent_mtype, i.attach_flags
            return None
        return asyncio.run_coroutine_threadsafe(get(), self.rt.loop).result(2)

    def start(self, cmd, args):
        p = subprocess.Popen([sys.executable] + cmd + args,
                             env=_env(UMM_ROUTER=f'127.0.0.1:{self.rt.port}'),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE)
        self.procs.append(p)
        return p

    def test_agents_attach_with_type_and_permanent(self):
        import importlib.util
        for label, cmd, has_type, extra, name in AGENTS:
            if extra is None:
                continue
            with self.subTest(agent=label):
                # The feed agent needs the optional feedparser package
                if label == 'feed' and importlib.util.find_spec('feedparser') is None:
                    self.skipTest("feedparser is not installed (pip install feedparser)")
                args = list(extra) + ['--permanent']
                want = None
                if has_type:
                    want = 9000 + len(self.procs)
                    args += ['--type', str(want)]
                p = self.start(cmd, args)
                ok = _wait_until(lambda: self.attached(name) or p.poll() is not None, 15)
                if p.poll() is not None:
                    self.fail(f"{label} exited: {p.stderr.read().decode()[-400:]}")
                self.assertTrue(ok, f"{label} did not attach using UMM_ROUTER alone")
                mtype, flags = self.attached(name)
                if has_type:
                    self.assertEqual(mtype, want, f"{label} ignored --type")
                self.assertTrue(flags & int(AttachFlag.PERM_KEEP_CONN),
                                f"{label} ignored --permanent")

    def test_match_plugins_find_the_plugin_port(self):
        for label, mod in (('string', 'umm.plugins.string_match'),
                           ('coord', 'umm.plugins.coord_match')):
            with self.subTest(plugin=label):
                before = len(self.rt.router._plugins)
                p = self.start(['-m', mod], [])
                ok = _wait_until(lambda: len(self.rt.router._plugins) > before
                                 or p.poll() is not None, 15)
                self.assertIsNone(p.poll(), p.stderr.read().decode()[-400:] if p.poll() else '')
                self.assertTrue(ok, f"{label} plugin did not reach router port + 1")

    def test_gui_server_starts_with_type(self):
        try:
            import websockets  # noqa: F401
        except ImportError:
            self.skipTest('websockets not installed')
        gui = _free_port()
        p = self.start([os.path.join(ROOT, 'umm_gui', 'server.py')],
                       ['--gui-port', str(gui), '--type', '9613'])

        def serving():
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{gui}/', timeout=1) as r:
                    return r.status == 200
            except Exception:
                return p.poll() is not None
        self.assertTrue(_wait_until(serving, 15))
        self.assertIsNone(p.poll(), p.stderr.read().decode()[-400:] if p.poll() else '')


if __name__ == '__main__':
    unittest.main()
