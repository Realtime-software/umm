"""
Nodes, stage 1: two machines' supervisors on one router (umm.nodes).

    python3 -m unittest tests.test_nodes -v

- Each node's supervisor (--node NAME --node-only) answers NodeStatus for
  its own node, and both answer one with no node ('runumm nodes').
- NodeStart / NodeStop name an agent or group in that node's own
  configuration; the node runs runumm to do it and answers NodeResult; the
  other node is not touched; the change is published as NodeChanged.
- Refused: names it does not have, 'all', command lines, foreground agents,
  the router, and stopping the supervisor that takes the orders.
- runumm --node NAME status / start and runumm nodes, from another folder.
- runumm passes --node-only only where the router is elsewhere.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import umm_ctl  # noqa: E402
from umm import nodes  # noqa: E402
from router_procs import free_port, wait_until  # noqa: E402

CONF = """
[settings]
port = {port}
log_dir = {d}/logs
node = {node}

[agent.router]
module = umm.router
after  = manual
group  = core

[agent.supervisor]
module = umm.modules.supervisor
after  = manual
group  = core

[agent.lister]
module     = umm.modules.parser
after      = manual
foreground = true
group      = tools

[agent.sleeper]
module = {d}/sleep.sh
binary = true
after  = manual
group  = tools
"""


def env():
    e = dict(os.environ, UMM_RESTRICTED_MODE='OPEN', NO_COLOR='1')
    e.pop('UMM_ROUTER', None)
    return e


class NodesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = Path(tempfile.mkdtemp(prefix='ummnodes'))
        cls.port = free_port()
        cls.procs = []
        cls.dirs = {}
        for name in ('alpha', 'beta'):
            d = cls.base / name
            (d / 'logs').mkdir(parents=True)
            (d / 'umm.conf').write_text(CONF.format(port=cls.port, d=d, node=name))
            sh = d / 'sleep.sh'
            sh.write_text('#!/bin/sh\nsleep 60\n')
            sh.chmod(0o755)
            cls.dirs[name] = d
        cls.rlog = open(cls.base / 'router.log', 'w')
        cls.logs = [cls.rlog]
        cls.procs.append(subprocess.Popen(
            [sys.executable, '-m', 'umm.router', '--port', str(cls.port)],
            cwd=ROOT, env=env(), stdout=cls.rlog, stderr=subprocess.STDOUT))
        time.sleep(1.0)
        for name, d in cls.dirs.items():
            log = open(d / 'logs' / 'supervisor.log', 'w')
            cls.logs.append(log)
            cls.procs.append(subprocess.Popen(
                [sys.executable, '-m', 'umm.modules.supervisor', '--port', str(cls.port),
                 '--node', name, '--node-only', '--name', 'supervisor',
                 '--umm-conf', str(d / 'umm.conf')],
                cwd=ROOT, env=env(), stdout=log, stderr=subprocess.STDOUT))
        wait_until(lambda: len(cls.discover()) >= 2, 20)

    @classmethod
    def discover(cls):
        return nodes.discover('localhost', cls.port, wait=1.0)

    @classmethod
    def tearDownClass(cls):
        for d in cls.dirs.values():
            subprocess.run([sys.executable, str(ROOT / 'umm_ctl.py'), '--config',
                            str(d / 'umm.conf'), 'stop', 'sleeper'],
                           env=env(), capture_output=True, timeout=60)
        for p in reversed(cls.procs):
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
        for f in cls.logs:
            f.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def ask(self, node, action, name='', timeout=60):
        return nodes.ask('localhost', self.port, node, action, name, timeout=timeout)

    def state(self, node, agent='sleeper'):
        rep = self.ask(node, 'status')['report']
        return next(a['state'] for a in rep['agents'] if a['name'] == agent)

    def runumm(self, node_dir, *args):
        return subprocess.run([sys.executable, str(ROOT / 'umm_ctl.py'), '--config',
                               str(self.dirs[node_dir] / 'umm.conf')] + list(args),
                              env=env(), capture_output=True, text=True, timeout=120)

    def test_discover_both(self):
        found = self.discover()
        self.assertEqual(sorted(e['node'] for e in found), ['alpha', 'beta'])
        for e in found:
            self.assertTrue(e['release'])
            self.assertEqual(e['report']['node'], e['node'])
            self.assertIn('sleeper', [a['name'] for a in e['report']['agents']])

    def test_status_answers_for_its_node_only(self):
        got = self.ask('beta', 'status')
        self.assertEqual(got['report']['node'], 'beta')
        self.assertEqual(got['report']['mode'], 'open')
        self.assertIsNone(self.ask('gamma', 'status', timeout=1.5))

    def test_start_stop_on_one_node(self):
        changed = []
        c = nodes._client('localhost', self.port, 'test-watch')
        try:
            c.register(nodes.MT_NODES, nodes.ST_NODE_CHANGED,
                       lambda m: changed.append(nodes.fields(m)[0]), dont_send_self=False)
            got = self.ask('beta', 'start', 'sleeper')
            self.assertEqual(got['code'], 0, got['text'])
            self.assertEqual(self.state('beta'), 'running')
            self.assertEqual(self.state('alpha'), 'stopped')
            self.assertTrue(wait_until(
                lambda: ['beta', 'sleeper', 'running'] in [x[:3] for x in changed], 10), changed)
            got = self.ask('beta', 'stop', 'sleeper')
            self.assertEqual(got['code'], 0, got['text'])
            self.assertEqual(self.state('beta'), 'stopped')
            self.assertTrue(wait_until(
                lambda: ['beta', 'sleeper', 'stopped'] in [x[:3] for x in changed], 10), changed)
        finally:
            c.disconnect()

    def test_refused(self):
        for action, name, says in [
                ('start', 'nothing', 'no agent or group'),
                ('start', 'all', 'not an agent or group name'),
                ('start', 'sleeper; rm -rf x', 'not an agent or group name'),
                ('start', '--debug', 'not an agent or group name'),
                ('start', 'lister', 'runs in a terminal'),
                ('start', 'tools', 'runs in a terminal'),        # a group with lister
                ('stop', 'supervisor', "node's supervisor"),
                ('restart', 'core', "node's supervisor"),
                ('stop', 'router', 'not started or stopped by message')]:
            got = self.ask('alpha', action, name)
            self.assertEqual(got['code'], nodes.CODE_REFUSED, (action, name, got))
            self.assertIn(says, got['text'], (action, name))

    def test_runumm_node_from_another_folder(self):
        r = self.runumm('alpha', '--node', 'beta', 'status')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('Node beta', r.stdout)
        self.assertIn('sleeper', r.stdout)
        r = self.runumm('alpha', '--node', 'beta', 'start', 'nothing')
        self.assertEqual(r.returncode, 1)
        self.assertIn('no agent or group', r.stdout)
        r = self.runumm('alpha', '--node', 'gamma', 'status')
        self.assertEqual(r.returncode, 1)
        self.assertIn("No answer from node 'gamma'", r.stdout)
        r = self.runumm('alpha', 'nodes')
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn('alpha', r.stdout)
        self.assertIn('beta', r.stdout)


class NodeConfigTest(unittest.TestCase):
    def cfg(self, text):
        d = Path(tempfile.mkdtemp(prefix='ummnodecfg'))
        self.addCleanup(shutil.rmtree, d, True)
        (d / 'umm.conf').write_text(text)
        old = os.environ.pop('UMM_ROUTER', None)
        if old is not None:
            self.addCleanup(os.environ.__setitem__, 'UMM_ROUTER', old)
        return umm_ctl.parse_config(d / 'umm.conf', None)

    def test_router_here(self):
        router = "[agent.router]\nmodule = umm.router\n"
        self.assertTrue(umm_ctl.router_here(self.cfg("[settings]\nrouter = localhost\n" + router)))
        self.assertFalse(umm_ctl.router_here(self.cfg("[settings]\nrouter = mac.example.org\n" + router)))
        self.assertTrue(umm_ctl.router_here(self.cfg("[settings]\nrouter = localhost\n")))
        self.assertFalse(umm_ctl.router_here(self.cfg(
            "[settings]\nrouter = localhost\n" + router +
            "[agent.supervisor]\nmodule = umm.modules.supervisor\noptions = --node-only\n")))

    def test_node_name(self):
        self.assertEqual(umm_ctl.node_name(self.cfg("[settings]\nnode = pi\n")), 'pi')
        self.assertEqual(umm_ctl.node_name(self.cfg("[settings]\n")), nodes.default_node_name())
        issues = self.cfg("[settings]\nnode = my pi\n").validate()
        self.assertTrue(any('node' in x and x.startswith('ERROR') for x in issues), issues)


if __name__ == '__main__':
    unittest.main()
