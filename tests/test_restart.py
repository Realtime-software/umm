"""
runumm restarts the agents it starts as their 'restart' setting says
(always, on-failure, never), restart_delay seconds later, and 'runumm stop'
stops them for good.

    python3 -m unittest tests.test_restart -v
"""

from __future__ import annotations

import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import umm_ctl  # noqa: E402

CONF = """
[settings]
router = localhost
port   = 1

[agent.dummy]
module    = tests.restart_dummy
after     = manual
name      = Dummy
restart   = {restart}
restart_delay = {delay}
options   = {options}
"""


@unittest.skipIf(sys.platform == 'win32', "uses POSIX signals to crash the agent")
class RestartTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def manager(self, restart, options='', delay=0.5):
        conf = Path(self.tmp.name) / 'umm.conf'
        conf.write_text(CONF.format(restart=restart, options=options, delay=delay),
                        encoding='utf-8')
        cfg = umm_ctl.parse_config(conf)
        pm = umm_ctl.ProcessManager(cfg)
        agent = cfg.agents['dummy']
        self.addCleanup(self.stop_quietly, pm, agent)
        return pm, agent

    @staticmethod
    def stop_quietly(pm, agent):
        if agent.status() == 'running' or agent.launcher_pid():
            pm.stop(agent)

    def pid(self, agent):
        try:
            return int(agent.pid_file.read_text(encoding='utf-8').strip())
        except (OSError, ValueError):
            return None

    def wait_for_new_pid(self, agent, old, seconds=5.0):
        deadline = time.time() + seconds
        while time.time() < deadline:
            pid = self.pid(agent)
            if pid and pid != old and agent.status() == 'running':
                return pid
            time.sleep(0.1)
        return None

    def crash(self, agent):
        pid = self.pid(agent)
        os.kill(pid, signal.SIGKILL)
        return pid

    def test_always_restarts_after_a_crash_and_stop_is_final(self):
        pm, agent = self.manager('always')
        self.assertTrue(pm.start(agent, wait=0.5))
        old = self.crash(agent)
        new = self.wait_for_new_pid(agent, old)
        self.assertIsNotNone(new, "not restarted")
        self.assertTrue(pm.stop(agent))
        time.sleep(1.5)                                   # longer than restart_delay
        self.assertNotEqual(agent.status(), 'running')
        self.assertIsNone(self.wait_for_new_pid(agent, new, seconds=1.0))

    def launchers(self, agent):
        import subprocess
        out = subprocess.run(['ps', 'ax', '-o', 'command='],
                             capture_output=True, text=True).stdout
        return sum(1 for line in out.splitlines()
                   if 'import subprocess, sys, os' in line
                   and str(agent.pid_file) in line)

    def test_start_between_restarts_does_not_start_a_second_copy(self):
        pm, agent = self.manager('always', delay=2)
        self.assertTrue(pm.start(agent, wait=0.5))
        old = self.crash(agent)
        time.sleep(0.5)                                   # inside restart_delay
        self.assertNotEqual(agent.status(), 'running')
        self.assertIsNotNone(agent.launcher_pid())
        self.assertTrue(pm.start(agent, wait=0.5))        # must not launch again
        self.assertEqual(self.launchers(agent), 1)
        self.assertIsNotNone(self.wait_for_new_pid(agent, old))

    def test_stop_between_restarts_is_final(self):
        pm, agent = self.manager('always', delay=2)
        self.assertTrue(pm.start(agent, wait=0.5))
        old = self.crash(agent)
        time.sleep(0.5)                                   # inside restart_delay
        self.assertTrue(pm.stop(agent))
        self.assertTrue(pm.start(agent, wait=0.5))        # a fresh start...
        new = self.pid(agent)
        time.sleep(2.5)                                   # ...and the old launcher
        self.assertEqual(self.launchers(agent), 1)        #    did not come back
        self.assertEqual(self.pid(agent), new)
        self.assertNotEqual(new, old)

    def test_on_failure_restarts_after_a_crash(self):
        pm, agent = self.manager('on-failure')
        self.assertTrue(pm.start(agent, wait=0.5))
        old = self.crash(agent)
        self.assertIsNotNone(self.wait_for_new_pid(agent, old))

    def test_never_stays_down(self):
        pm, agent = self.manager('never')
        self.assertTrue(pm.start(agent, wait=0.5))
        old = self.crash(agent)
        self.assertIsNone(self.wait_for_new_pid(agent, old, seconds=2.0))

    def test_on_failure_leaves_a_clean_exit(self):
        pm, agent = self.manager('on-failure', options='--exit-now')
        pm.start(agent, wait=0.3)
        time.sleep(1.5)
        self.assertNotEqual(agent.status(), 'running')
        log = pm._log_file.read_text(encoding='utf-8')
        self.assertEqual(log.count('dummy agent running'), 1)
        self.assertNotIn('restarting', log)


if __name__ == '__main__':
    unittest.main()
