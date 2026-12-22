"""
runumm knows why an agent is not running, and says it as JSON too
(UMM Manager design, stage 1).

    python3 -m unittest tests.test_runumm_state -v

- An exit nobody asked for is recorded by the agent's launcher
  (.pids/NAME.pid.exit): an error exit is 'failed', exit 0 'finished';
  five restarts in a minute and it is 'failed' with gave_up.
- runumm stop and a new start forget the record; status shows it.
- --json on status, show, validate, mode and version.
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import umm_ctl  # noqa: E402

CONF = """
[settings]
port = {port}

[agent.router]
module = umm.router
after  = manual

[agent.crash]
module = {d}/crash.sh
binary = true
after  = manual
group  = tests

[agent.done]
module = {d}/done.sh
binary = true
after  = manual
group  = tests

[agent.loop]
module        = {d}/crash.sh
binary        = true
after         = manual
restart       = always
restart_delay = 0.1

[agent.long]
module = {d}/long.sh
binary = true
after  = manual
group  = tests
"""


@unittest.skipIf(sys.platform == 'win32', "uses shell scripts as agents")
class StateTest(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix='ummstate'))
        for name, body in (('crash.sh', 'sleep 1.5; exit 3'), ('done.sh', 'sleep 1.5; exit 0'),
                           ('long.sh', 'sleep 30')):
            f = self.d / name
            f.write_text(f'#!/bin/sh\n{body}\n')
            f.chmod(0o755)
        (self.d / 'umm.conf').write_text(CONF.format(d=self.d, port=59999))
        self.cfg = umm_ctl.parse_config(self.d / 'umm.conf')
        self.pm = umm_ctl.ProcessManager(self.cfg)
        self.addCleanup(self.stop_all)

    def stop_all(self):
        with redirect_stdout(io.StringIO()):
            for a in self.cfg.agents.values():
                if a.status() == 'running' or a.launcher_pid():
                    self.pm.stop(a)

    def start(self, name):
        with redirect_stdout(io.StringIO()):
            self.pm.start(self.cfg.agents[name], wait=0.2)
        return self.cfg.agents[name]

    def wait_for(self, agent, state, secs=10):
        end = time.time() + secs
        while time.time() < end:
            st = agent.state()
            if st['state'] == state:
                return st
            time.sleep(0.1)
        self.fail(f"{agent.name}: {agent.state()} never became {state}")

    def test_error_exit_is_failed(self):
        a = self.start('crash')
        self.assertEqual(a.state()['state'], 'running')
        st = self.wait_for(a, 'failed')
        self.assertEqual((st['exit']['code'], st['exit']['gave_up']), (3, False))
        self.assertIn('exit 3 at', umm_ctl._exit_text(st['exit']))

    def test_exit_0_is_finished(self):
        st = self.wait_for(self.start('done'), 'finished')
        self.assertEqual(st['exit']['code'], 0)

    def test_gives_up_after_five_restarts(self):
        a = self.cfg.agents['loop']
        # quicker than the scripts above
        (self.d / 'quick.sh').write_text('#!/bin/sh\nexit 1\n')
        (self.d / 'quick.sh').chmod(0o755)
        a.module = str(self.d / 'quick.sh')
        with redirect_stdout(io.StringIO()):
            self.pm.start(a, wait=0)
        st = self.wait_for(a, 'failed', 15)
        self.assertTrue(st['exit']['gave_up'])
        self.assertEqual(st['exit']['restarts'], 5)
        self.assertIn('gave up after 5 restarts', umm_ctl._exit_text(st['exit']))

    def test_stop_is_not_a_failure_and_start_forgets(self):
        a = self.start('crash')
        self.wait_for(a, 'failed')
        a = self.start('crash')                      # a new run
        self.assertEqual((a.state()['state'], a.state()['exit']), ('running', None))
        with redirect_stdout(io.StringIO()):
            self.pm.stop(a)
        time.sleep(0.5)
        self.assertEqual((a.state()['state'], a.state()['exit']), ('stopped', None))
        b = self.start('long')
        with redirect_stdout(io.StringIO()):
            self.pm.stop(b)
        time.sleep(0.5)
        self.assertEqual(b.state()['state'], 'stopped')

    def test_runumm_stop_acknowledges_a_failure(self):
        a = self.start('crash')
        self.wait_for(a, 'failed')
        with redirect_stdout(io.StringIO()):
            umm_ctl.cmd_stop(self.cfg, 'crash', self.pm)
        self.assertEqual(a.state()['state'], 'stopped')

    def test_status_shows_it(self):
        self.wait_for(self.start('crash'), 'failed')
        out = io.StringIO()
        with redirect_stdout(out):
            umm_ctl.cmd_status(self.cfg, None)
        self.assertIn('failed', out.getvalue())
        self.assertIn('exit 3 at', out.getvalue())

    def test_status_json(self):
        self.wait_for(self.start('crash'), 'failed')
        data = umm_ctl.status_data(self.cfg)
        crash = next(a for a in data['agents'] if a['name'] == 'crash')
        self.assertEqual((crash['state'], crash['exit']['code']), ('failed', 3))
        self.assertFalse(data['router']['running'])
        self.assertIn({'name': 'tests', 'agents': ['crash', 'done', 'long'],
                       'description': '', 'startup_messages': 0, 'stop_messages': 0}, data['groups'])
        json.dumps(data)                             # all of it is JSON


class JsonCommandTest(unittest.TestCase):
    def run_json(self, *args):
        d = Path(tempfile.mkdtemp(prefix='ummjson'))
        (d / 'umm.conf').write_text('[settings]\nport = 59998\n\n[agent.router]\n'
                                    'module = umm.router\n')
        env = {k: v for k, v in os.environ.items() if k != 'UMM_RESTRICTED_MODE'}
        r = subprocess.run([sys.executable, str(ROOT / 'umm_ctl.py'), '--config',
                            str(d / 'umm.conf'), *args], capture_output=True, text=True,
                           env=env, timeout=60)
        return r.returncode, r.stdout

    def test_each_command(self):
        code, out = self.run_json('--json', 'status')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['agents'][0]['state'], 'stopped')
        self.assertIn('settings', json.loads(self.run_json('show', '--json')[1]))
        self.assertTrue(json.loads(self.run_json('--json', 'validate')[1])['valid'])
        self.assertEqual(json.loads(self.run_json('--json', 'mode')[1])['mode'], 'restricted')
        self.assertIn('release', json.loads(self.run_json('--json', 'version')[1]))

    def test_other_commands_refuse(self):
        code, _ = self.run_json('--json', 'start')
        self.assertEqual(code, 2)


if __name__ == '__main__':
    unittest.main()
