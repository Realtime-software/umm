"""
runumm only stops what it started.

    python3 -m unittest tests.test_runumm_ownership -v

Each test runs throw-away copies of the project, on spare ports, through
umm_ctl.py exactly as a user would (start, stop, stop core), and checks:

  - starting or stopping one UMM system leaves another one running, even
    when the two share a router port (a fresh download beside a working copy);
  - a router will not start on a port another system holds, and says why;
  - stopping the supervisor also stops the agents it started (timer, typedir,
    web console, plugins), so nothing is left orphaned;
  - the web console listens on gui_port from umm.conf.

Processes are told apart by working directory, which needs /proc or lsof,
so the module is skipped on Windows.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import umm_ctl  # noqa: E402

# *.local.conf: the copies run the release configuration, not this machine's
# overlay (which might, say, start a bridge to another machine).
IGNORE = shutil.ignore_patterns('.pids', '.git', 'logs', 'pids', '__pycache__', 'build',
                                '*.pyc', '.umm-build', '*.local.conf', 'target')


def free_port() -> int:
    from router_procs import free_port as pick
    return pick()


_taken: set = set()


def router_port() -> int:
    """A free port whose neighbour (the router's plugin port) is free too."""
    while True:
        p = free_port()
        if not ({p, p + 1} & _taken) and not listening(p + 1):
            _taken.update({p, p + 1})
            return p


def gui_port() -> int:
    while True:
        p = free_port()
        if p not in _taken:
            _taken.add(p)
            return p


def listening(port: int) -> bool:
    try:
        with socket.create_connection(('127.0.0.1', port), 0.3):
            return True
    except OSError:
        return False


def wait_until(pred, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.2)
    return pred()


class _Copy:
    """A private copy of the project with its own ports."""

    def __init__(self, base: Path, name: str, port: int, gui_port: int) -> None:
        self.dir = base / name
        shutil.copytree(ROOT, self.dir, ignore=IGNORE)
        self.port, self.gui_port = port, gui_port
        conf = self.dir / 'umm.conf'
        text = conf.read_text()
        text = re.sub(r'(?m)^port\s*=.*$', f'port      = {port}', text, count=1)
        text = re.sub(r'(?m)^gui_port\s*=.*$', f'gui_port  = {gui_port}', text, count=1)
        conf.write_text(text)
        self.resolved = self.dir.resolve()

    def run(self, *args: str, timeout: float = 120) -> str:
        env = dict(os.environ)
        env.pop('UMM_ROUTER', None)
        r = subprocess.run([sys.executable, 'umm_ctl.py', *args], cwd=self.dir,
                           capture_output=True, text=True, timeout=timeout, env=env)
        return re.sub(r'\x1b\[[0-9;]*m', '', r.stdout + r.stderr)

    def processes(self) -> list:
        """UMM processes running from this copy (by working directory)."""
        procs = umm_ctl._list_umm_processes()
        cwds = umm_ctl._proc_cwds([pid for pid, _ in procs])
        mine = []
        for pid, cmd in procs:
            cwd = cwds.get(pid)
            if cwd and Path(cwd).resolve() == self.resolved:
                mine.append((pid, cmd))
        return mine

    def force_clean(self) -> None:
        """Last-resort tidy-up: kill whatever is left of this copy only."""
        for pid, _ in self.processes():
            try:
                os.kill(pid, 9)
            except OSError:
                pass


@unittest.skipIf(sys.platform == 'win32', "needs /proc or lsof to see working directories")
class RunummOwnershipTest(unittest.TestCase):

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix='umm-own-'))
        self.copies: list = []

    def tearDown(self) -> None:
        for c in self.copies:
            try:
                c.run('stop', timeout=60)
            except Exception:
                pass
            c.force_clean()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, name: str, port: int = 0) -> _Copy:
        c = _Copy(self.tmp, name, port or router_port(), gui_port())
        self.copies.append(c)
        return c

    def start(self, c: _Copy) -> str:
        out = c.run('start')
        self.assertTrue(wait_until(lambda: listening(c.port), 10),
                        f"router of {c.dir.name} did not come up:\n{out}")
        # the supervisor starts timer, typedir, web console and two plugins
        self.assertTrue(wait_until(lambda: len(c.processes()) >= 7, 15),
                        f"{c.dir.name} did not start its agents: {c.processes()}\n{out}")
        return out

    @staticmethod
    def gone(c: _Copy, before: list) -> list:
        """Long-running processes of `c` from `before` that are no longer there.

        One-shot tools (umm.tools.send for init.conf) exit by themselves, and
        an agent may still be starting when `before` is taken, so only
        disappearances count.
        """
        now = {p for p, _ in c.processes()}
        return [umm_ctl._describe(cmd) for p, cmd in before
                if p not in now and 'umm.tools.' not in cmd]

    def assertStopped(self, c: _Copy) -> None:
        self.assertTrue(wait_until(lambda: not c.processes(), 15),
                        f"left running in {c.dir.name}: "
                        f"{[(p, umm_ctl._describe(cmd)) for p, cmd in c.processes()]}")
        self.assertFalse(listening(c.port))

    # ── tests ────────────────────────────────────────────────────────────────

    def test_start_and_stop_leave_another_system_alone(self):
        a, b = self.make('a'), self.make('b')
        self.start(a)
        before = a.processes()

        self.start(b)                       # full start: runs the stale-process clean-up
        self.assertFalse(self.gone(a, before), "starting b stopped part of a")
        b.run('stop')                       # full stop: runs the clean-up again
        self.assertStopped(b)
        self.assertFalse(self.gone(a, before), "stopping b stopped part of a")
        self.assertTrue(listening(a.port))

        a.run('stop')
        self.assertStopped(a)

    def test_same_port_is_refused_not_killed(self):
        a = self.make('a')
        self.start(a)
        before = a.processes()

        twin = self.make('twin', port=a.port)   # a second copy on the same port
        out = twin.run('start')
        self.assertIn('already in use', out)
        self.assertIn('Another UMM system is running', out)
        self.assertIn(f'cd "{a.resolved}" && ./runumm stop', out)
        self.assertFalse(self.gone(a, before), "the twin stopped part of a")
        self.assertFalse(twin.processes())

        a.run('stop')
        self.assertStopped(a)

    def test_start_when_running_leaves_it_and_restart_restarts(self):
        a = self.make('a')
        self.start(a)
        before = a.processes()

        out = a.run('start')                    # no terminal: not asked, left running
        self.assertIn('UMM is already running here', out)
        self.assertIn("'./runumm restart' restarts it", out)
        self.assertFalse(self.gone(a, before), "start stopped part of a running system")

        a.run('restart')                        # restart doesn't ask
        self.assertTrue(wait_until(lambda: listening(a.port), 10))
        self.assertTrue(self.gone(a, before), "restart did not restart")

        a.run('stop')
        self.assertStopped(a)

    def test_stop_core_stops_the_supervisor_and_its_agents(self):
        a = self.make('a')
        self.start(a)
        out = a.run('stop', 'core')
        self.assertIn('supervisor stopped', out)
        self.assertStopped(a)

    def test_web_console_uses_gui_port(self):
        try:
            import websockets  # noqa: F401
        except ImportError:
            self.skipTest("websockets not installed: no web console")
        a = self.make('a')
        self.start(a)

        def page():
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{a.gui_port}/', timeout=1) as r:
                    return r.status == 200
            except Exception:
                return False
        log = a.dir / 'logs' / 'umm_gui' / 'server.log'
        self.assertTrue(wait_until(page, 20),
                        f"no web console on gui_port {a.gui_port}; "
                        f"processes {[umm_ctl._describe(c) + ' ' + c[-60:] for _, c in a.processes()]}; "
                        f"log: {log.read_text()[-800:] if log.exists() else '(none)'}")
        a.run('stop')
        self.assertStopped(a)


if __name__ == '__main__':
    unittest.main()
