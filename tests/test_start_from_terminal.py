"""
start_from = terminal: on a Mac, an agent that reaches other computers (a
bridge to a Pi, say) is started by way of Terminal, because macOS's Local
Network privacy blocks one started from the UMM Manager ("No route to
host") and cannot be told to allow it.  runumm writes a script that runs
'runumm start NAME' and opens it in Terminal; the agent then runs in the
background as usual.

    python3 -m unittest tests.test_start_from_terminal -v
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import umm_ctl  # noqa: E402

CONF = """\
[settings]
router   = 127.0.0.1
port     = 5996
log_dir  = {logs}
pid_dir  = {pids}

[agent.far]
module     = umm.modules.parser
after      = manual
name       = Far
start_from = terminal

[agent.near]
module     = umm.modules.parser
after      = manual
name       = Near
"""


class StartFromTerminalTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.conf = self.dir / 'umm.conf'
        self.conf.write_text(CONF.format(logs=self.dir / 'logs', pids=self.dir / 'pids'))

    def tearDown(self):
        self.tmp.cleanup()

    def load(self):
        return umm_ctl.load_config(SimpleNamespace(config=str(self.conf), local_conf=None,
                                                   no_local_conf=True))

    def test_read_from_the_conf(self):
        cfg = self.load()
        self.assertEqual(cfg.agents['far'].start_from, 'terminal')
        self.assertEqual(cfg.agents['near'].start_from, '')

    def test_anything_else_is_refused(self):
        self.conf.write_text(self.conf.read_text().replace('start_from = terminal',
                                                           'start_from = iterm'))
        with self.assertRaises(ValueError) as cm:      # runumm says so and stops
            umm_ctl.parse_config(self.conf, None)
        self.assertIn('start_from', str(cm.exception))
        with self.assertRaises(SystemExit):
            self.load()

    def test_only_on_a_mac_and_not_from_a_terminal(self):
        cfg = self.load()
        far, near = cfg.agents['far'], cfg.agents['near']
        self.assertTrue(umm_ctl.from_terminal(far, 'darwin', {}))
        self.assertFalse(umm_ctl.from_terminal(far, 'darwin', {'TERM_PROGRAM': 'Apple_Terminal'}))
        self.assertFalse(umm_ctl.from_terminal(far, 'linux', {}))
        self.assertFalse(umm_ctl.from_terminal(far, 'win32', {}))
        self.assertFalse(umm_ctl.from_terminal(near, 'darwin', {}))

    def test_global_args_are_passed_on(self):
        self.assertEqual(umm_ctl._global_args(['--config', 'a.conf', '--debug', 'start', 'x']),
                         ['--config', 'a.conf'])
        self.assertEqual(umm_ctl._global_args(['--local-conf=b.conf', '--no-local-conf',
                                               '--node', 'pi', 'restart', 'bridge-pi']),
                         ['--local-conf=b.conf', '--no-local-conf', '--node', 'pi'])

    def test_opens_a_script_in_terminal_and_waits_for_the_agent(self):
        cfg = self.load()
        pm = umm_ctl.ProcessManager(cfg)
        far = cfg.agents['far']
        opened = []
        state = {'running': False}

        def opener(argv, check):
            opened.append(argv)
            state['running'] = True              # as if Terminal had started it
        far.status = lambda: 'running' if state['running'] else 'stopped'
        far.pid = 4321
        self.assertTrue(pm.start_by_terminal(far, ['--x', 'y z'], opener=opener, timeout=3))
        self.assertEqual(opened[0][:3], ['open', '-a', 'Terminal'])
        script = Path(opened[0][3])
        self.assertTrue(os.access(script, os.X_OK))
        text = script.read_text()
        self.assertIn(f"cd '{ROOT}'" if ' ' in str(ROOT) else f"cd {ROOT}", text)
        self.assertIn("start far -- --x 'y z'", text)
        # the script itself runs: sh can parse it
        self.assertEqual(subprocess.run(['sh', '-n', str(script)]).returncode, 0)

    def test_says_so_when_it_does_not_start(self):
        cfg = self.load()
        pm = umm_ctl.ProcessManager(cfg)
        far = cfg.agents['far']
        far.status = lambda: 'stopped'
        self.assertFalse(pm.start_by_terminal(far, opener=lambda argv, check: None, timeout=1))

        def fails(argv, check):
            raise subprocess.CalledProcessError(1, argv)
        self.assertFalse(pm.start_by_terminal(far, opener=fails, timeout=1))


if __name__ == '__main__':
    unittest.main()
