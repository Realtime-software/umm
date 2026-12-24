"""
The services the supervisor starts from supervisor.conf (the core timer and
the type directory) are shown with core, and another of one can be added.

    python3 -m unittest tests.test_supervisor_services -v

- runumm status (and --json status, which the Manager reads) lists each
  Start "python3 -m umm.modules.X ... --name N" line as a service in core,
  with its usual mtype, running when a process of that module and name is
  on this router's port; the console and one-off tools are left out.
- runumm copy takes a service as its source: another timer, with its own
  name and mtype, as an agent of umm.local.conf.
"""

import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import umm_ctl  # noqa: E402

CONF = """
[settings]
port = 59871

[agent.router]
module = umm.router
after  = manual
group  = core

[agent.supervisor]
module  = umm.modules.supervisor
group   = core
after   = router
options = --config {d}/supervisor.conf

[agent.tanktimer]
module = umm.modules.timer
type   = 5050
after  = manual
"""

SUPERVISOR = """
# the standard services
Start "python3 -m umm.modules.timer --router {router} --port {port} --name timer"  E
Start "python3 -m umm.modules.typedir --router {router} --port {port} --name typedir"  C
# Start "python3 -m umm.modules.database --name database"  E
Start "python3 umm_gui/server.py --router {router} --port {port} --gui-port {gui_port}"
Start "python3 -m umm.tools.send --file init.conf --router {router} --port {port}"
"""


class SupervisorServicesTest(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix='ummsvc'))
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        (self.d / 'umm.conf').write_text(CONF.format(d=self.d))
        (self.d / 'supervisor.conf').write_text(SUPERVISOR)
        self.cfg = umm_ctl.parse_config(self.d / 'umm.conf')

    def test_services_listed_with_core(self):
        sv = umm_ctl.supervisor_services(self.cfg, procs=[])
        self.assertEqual([(x['name'], x['display_name'], x['module'], x['mtype'], x['restart'])
                          for x in sv],
                         [('timer', 'Timer', 'umm.modules.timer', 2, 'always'),
                          ('typedir', 'TypeDirectory', 'umm.modules.typedir', 10, 'always'),
                          ('console', 'Console', 'umm_gui.server', None, 'never')])
        self.assertTrue(all(x['service'] and x['groups'] == ['core'] and x['state'] == 'stopped'
                            for x in sv))

    def test_running_is_this_routers_process(self):
        py = '/usr/bin/python3 -m '
        procs = [(101, py + 'umm.modules.timer --router localhost --port 5300 --name timer'),
                 (102, py + 'umm.modules.timer --router localhost --port 59871 --name timer'),
                 (103, py + 'umm.modules.typedir --router localhost --port 59871 --name other'),
                 (104, '/usr/bin/python3 umm_gui/server.py --router localhost --port 59871 --gui-port 1'),
                 (105, f'/usr/bin/python3 umm_gui/server.py --router localhost --port 59871 '
                       f'--gui-port {self.cfg.gui_port} --gui-host localhost')]
        sv = {x['name']: x for x in umm_ctl.supervisor_services(self.cfg, procs=procs)}
        self.assertEqual((sv['timer']['state'], sv['timer']['pid']), ('running', 102))
        self.assertEqual(sv['typedir']['state'], 'stopped', 'another name is not it')
        self.assertEqual((sv['console']['state'], sv['console']['pid']), ('running', 105))

    def test_a_node_lists_its_console_only(self):
        self.cfg.agents['supervisor'].options.append('--node-only')
        self.assertEqual([x['name'] for x in umm_ctl.supervisor_services(self.cfg)], ['console'])

    def test_the_console_is_not_copied(self):
        with redirect_stdout(io.StringIO()):
            self.assertNotEqual(umm_ctl.cmd_copy(self.cfg, 'console', ['console-2', '5062']), 0)

    def test_in_status(self):
        st = umm_ctl.status_data(self.cfg)
        self.assertEqual([x['name'] for x in st['services']], ['timer', 'typedir', 'console'])
        out = io.StringIO()
        with redirect_stdout(out):
            umm_ctl.cmd_status(self.cfg, None)
        self.assertIn('Timer', out.getvalue())
        self.assertIn('[by the supervisor]', out.getvalue())

    def test_another_timer_from_the_service(self):
        with redirect_stdout(io.StringIO()):
            r = umm_ctl.cmd_copy(self.cfg, 'timer', ['timer-2', '5060'])
        self.assertEqual(r, 0)
        cfg = umm_ctl.parse_config(self.d / 'umm.conf', self.d / 'umm.local.conf')
        a = cfg.agents['timer-2']
        self.assertEqual((a.module, a.agent_type, a.copy_of, a.is_manual),
                         ('umm.modules.timer', 5060, 'timer', True))
        # not a name the supervisor's services have, nor a used mtype
        with redirect_stdout(io.StringIO()):
            self.assertNotEqual(umm_ctl.cmd_copy(cfg, 'timer', ['typedir', '5061']), 0)
            self.assertNotEqual(umm_ctl.cmd_copy(cfg, 'timer', ['timer-3', '5050']), 0)


class WindowsProcessListTest(unittest.TestCase):
    """PowerShell's list of processes, for a folder with a space in its path."""

    def test_a_path_with_a_space(self):
        exe = r'""C:\Users\Jo Blow\UMM\.venv\Scripts\python.exe""'
        out = ('"ProcessId","CommandLine"\n'
               f'"41","{exe} -m umm.modules.timer --name timer --port 5300"\n'
               f'"42","{exe} -u ""C:\\Users\\Jo Blow\\UMM\\umm_gui\\server.py"" --port 5300"\n'
               '"43","""C:\\Program Files\\Editor\\edit.exe"" umm.router"\n'
               '"44","python -m umm.router --port 5300"\n')

        def run(cmd, **kw):
            if cmd[0] == 'wmic':                  # newer Windows has none
                raise FileNotFoundError(cmd[0])
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr='')
        with mock.patch.object(umm_ctl.sys, 'platform', 'win32'), \
                mock.patch.object(umm_ctl.subprocess, 'run', run):
            got = umm_ctl._list_umm_processes()
        self.assertEqual([p for p, _ in got], [41, 42, 44])
        self.assertTrue(got[0][1].endswith('-m umm.modules.timer --name timer --port 5300'))


if __name__ == '__main__':
    unittest.main()
