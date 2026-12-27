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
- Startup messages: each supervisor sends its startup_msg lines only for
  agents running on its own node; the main supervisor (beta here) leaves
  an agent that runs on another node to that node, though it has a
  section of the same name.  Each node's lines go to its own mtype.
- runumm nodes fills in mtypes from the router and warns when running
  agents on two nodes share one.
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

[agent.idler]
module = {d}/sleep.sh
binary = true
group  = idle

[agent.listener]
module      = {d}/listen.sh
binary      = true
after       = manual
name        = Listener
options     = {mtype} {port} {d}/heard.txt
startup_msg = {mtype},1 Char "from-{node}"
"""

LISTENER = '''
import sys, time
sys.path.insert(0, {root!r})
from umm.agent import UMMAgent
from umm.core.tlv import decode_all
mtype, port, out = int(sys.argv[-3]), int(sys.argv[-2]), sys.argv[-1]   # after --router, --port, --name
def heard(m):
    for t in decode_all(m.tdata.value):
        with open(out, 'a') as f:
            f.write(t.value.rstrip(b'\\x00').decode() + '\\n')
a = UMMAgent(host='localhost', port=port, process_name='Listener', agent_mtype=mtype)
a.connect()
a.register(7401, 1, heard)
a.register(7402, 1, heard)
time.sleep(120)
'''


MTYPE = {'alpha': 7401, 'beta': 7402}     # each node's listener lines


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
            (d / 'umm.conf').write_text(CONF.format(port=cls.port, d=d, node=name,
                                                    mtype=MTYPE[name]))
            sh = d / 'sleep.sh'
            sh.write_text('#!/bin/sh\nsleep 60\n')
            sh.chmod(0o755)
            py = d / 'listen.py'
            py.write_text(LISTENER.format(root=str(ROOT)))
            sh = d / 'listen.sh'            # a path with spaces cannot be a #! line
            sh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py}" "$@"\n')
            sh.chmod(0o755)
            cls.dirs[name] = d
        cls.rlog = open(cls.base / 'router.log', 'w')
        cls.logs = [cls.rlog]
        cls.procs.append(subprocess.Popen(
            [sys.executable, '-m', 'umm.router', '--port', str(cls.port)],
            cwd=ROOT, env=env(), stdout=cls.rlog, stderr=subprocess.STDOUT))
        time.sleep(1.0)
        from umm.modules.onattach import compiled
        for name, d in cls.dirs.items():
            log = open(d / 'logs' / 'supervisor.log', 'w')
            cls.logs.append(log)
            (d / 'startup-messages').write_text(
                compiled({'Listener': [f'{MTYPE[name]},1 Char "from-{name}"']}))
            # alpha is a node; beta is the main node's supervisor.  A node
            # starts the console from its supervisor.conf and nothing else
            mode = ['--config', str(d / 'supervisor.conf')]
            if name == 'alpha':
                mode.append('--node-only')
                (d / 'umm_gui').mkdir()
                for stub in ('umm_gui/server.py', 'other.py'):
                    (d / stub).write_text('import pathlib, sys, time\n'
                                          'pathlib.Path(sys.argv[0] + ".ran").write_text(" ".join(sys.argv[1:]))\n'
                                          'time.sleep(120)\n')
                (d / 'supervisor.conf').write_text(
                    'Start "python3 other.py"  E\n'
                    'Start "python3 umm_gui/server.py --router {router} --gui-port {gui_port}"\n')
            else:
                (d / 'supervisor.conf').write_text('# nothing\n')
            cls.procs.append(subprocess.Popen(
                [sys.executable, '-m', 'umm.modules.supervisor', '--port', str(cls.port),
                 '--node', name, '--name', 'supervisor', '--umm-conf', str(d / 'umm.conf'),
                 '--startup-messages', str(d / 'startup-messages')] + mode,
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
            for name in ('listener', 'idler'):
                subprocess.run([sys.executable, str(ROOT / 'umm_ctl.py'), '--config',
                                str(d / 'umm.conf'), 'stop', name],
                               env=env(), capture_output=True, timeout=60)
        for p in reversed(cls.procs):
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
        for f in cls.logs:
            f.close()
        if not os.environ.get('UMM_TEST_KEEP'):
            shutil.rmtree(cls.base, ignore_errors=True)
        else:
            print('kept', cls.base)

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

    def keep(self, node, name, lines, subtypes=(), wait=30):
        """Send a NodeKeep; (node, code, text) of the answers."""
        got, req = [], nodes.new_request()
        c = nodes._client('localhost', self.port, 'keeper')
        try:
            def on_result(m):
                strs, ints, _ = nodes.fields(m)
                if ints[0] == req:
                    got.append((strs[0], ints[1], strs[1]))
            c.register(12, nodes.ST_NODE_RESULT, on_result, channel=0)
            time.sleep(0.3)
            c.send(12, nodes.ST_NODE_KEEP, [nodes.s(node), nodes.s(name)]
                   + [nodes.s(l) for l in lines] + [nodes.i(req)] + [nodes.i(n) for n in subtypes])
            wait_until(lambda: got, wait)
            time.sleep(0.5)
        finally:
            c.disconnect()
        return got

    def test_keep_settings_for_the_next_start(self):
        d = self.dirs['alpha']
        heard, local = d / 'heard.txt', d / 'umm.local.conf'
        read = lambda: heard.read_text().split() if heard.exists() else []
        try:
            self.assertEqual(self.ask('alpha', 'start', 'listener')['code'], 0)
            wait_until(lambda: 'from-alpha' in read(), 20)
            before = len(read())
            # no node named: the one that runs a Listener does it, alone
            got = self.keep('', 'Listener', ['7401,1 Char "kept-1"'], [2])
            self.assertEqual([g[:2] for g in got], [('alpha', 0)], got)
            self.assertIn('[startup.listener]\n7401,1 Char "kept-1"\n', local.read_text())
            self.assertFalse((self.dirs['beta'] / 'umm.local.conf').exists())
            time.sleep(1)
            self.assertEqual(len(read()), before)        # it has them: not sent now
            self.assertEqual(self.ask('alpha', 'restart', 'listener')['code'], 0)
            wait_until(lambda: 'kept-1' in read(), 20)
            self.assertNotIn('kept-1', read()[:before])
            # refused: another service's message, not a message, no such agent
            for name, line in (('Listener', '12,103 Char "x"'), ('Listener', 'nonsense'),
                               ('Listener', '7401,1 Char "a"\n[agent.x]'), ('nobody', '7401,1')):
                was = local.read_text()
                got = self.keep('alpha', name, [line])
                self.assertEqual(len(got), 1, line)
                self.assertNotEqual(got[0][1], 0, line)
                self.assertEqual(local.read_text(), was)
        finally:
            self.ask('alpha', 'stop', 'listener')
            for f in d.glob('umm.local.conf*'):
                f.unlink()

    def test_polling_stays_off_the_app_bus(self):
        # NodeStatus, NodeHello, NodeReport and ListAgents go on SERVICE (8):
        # a parser on the app bus (channel 1) sees none of them
        seen = []
        c = nodes._client('localhost', self.port, 'app-bus-watch')
        try:
            c.register(0, 0, lambda m: seen.append((m.mtype, m.subtype, m.channel)),
                       dont_send_self=False, channel=1)
            time.sleep(0.3)
            found = self.discover()
            self.ask('beta', 'status')
            time.sleep(0.5)
        finally:
            c.disconnect()
        self.assertEqual(len(found), 2)
        noise = [x for x in seen if x[0] == 12 and x[1] in (110, nodes.ST_NODE_REPORT, -113)
                 or x[0] == 1 and x[1] in (110, 111)]
        self.assertEqual(noise, [])

    def test_report_has_what_the_supervisor_starts(self):
        rep = self.ask('alpha', 'status')['report']
        names = [a['name'] for a in rep['agents'] if a.get('service')]
        self.assertEqual(names, ['timer', 'typedir', 'console'])
        core = next(g for g in rep['groups'] if g['name'] == 'core')
        self.assertEqual(core['agents'][-3:], names)

    def test_a_node_runs_its_own_console_only(self):
        d = self.dirs['alpha']
        ran = d / 'umm_gui' / 'server.py.ran'
        self.assertTrue(wait_until(ran.exists, 10), 'the console was not started')
        time.sleep(0.5)
        self.assertIn('--gui-port 8765', ran.read_text())
        self.assertFalse((d / 'other.py.ran').exists(), 'started more than the console')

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

    def heard(self, node):
        try:
            return (self.dirs[node] / 'heard.txt').read_text().split()
        except OSError:
            return []

    def test_startup_messages_go_by_node(self):
        # The listener on alpha (a node): alpha sends it its line; beta (the
        # main supervisor) sends nothing, though its configuration has a
        # Listener too: that one is not running on beta.
        got = self.ask('alpha', 'start', 'listener')
        self.assertEqual(got['code'], 0, got['text'])
        self.assertTrue(wait_until(lambda: 'from-alpha' in self.heard('alpha'), 15),
                        self.heard('alpha'))
        time.sleep(3)
        self.assertNotIn('from-beta', self.heard('alpha'))
        # beta's own listener gets beta's line, on beta's mtype
        got = self.ask('beta', 'start', 'listener')
        self.assertEqual(got['code'], 0, got['text'])
        self.assertTrue(wait_until(lambda: 'from-beta' in self.heard('beta'), 15),
                        self.heard('beta'))
        for node in ('alpha', 'beta'):
            self.assertEqual(self.ask(node, 'stop', 'listener')['code'], 0)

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

    def test_manager_sees_and_starts_on_another_node(self):
        # The Manager on alpha (stage 2): beta in its list, alpha (here) not;
        # Start and Stop on beta's agent by runumm --node beta.
        import umm_manager
        os.environ['UMM_MANAGER_PREFS'] = str(self.base / 'prefs.json')    # not the user's
        try:
            rn = umm_manager.Runumm(ROOT, python=sys.executable,
                                    config=str(self.dirs['alpha'] / 'umm.conf'))
            st = rn.status()
            self.assertEqual(st['node'], 'alpha')
            # the test's router has no pid file of alpha's: say it runs
            rn.status = lambda max_age=1.0: {**st, 'router': {**st['router'], 'running': True}}
            rn.nodes(fresh=True)
            self.assertTrue(wait_until(lambda: not rn._nodes_busy, 30))
            d = rn.nodes()
            self.assertEqual([e['node'] for e in d['nodes']], ['beta'], d)
            for action, state in (('start', 'running'), ('stop', 'stopped')):
                rn.run(action, 'sleeper', node='beta')
                self.assertTrue(wait_until(lambda: not rn.job()['running'], 120))
                job = rn.job()
                self.assertEqual(job['code'], 0, job['lines'])
                self.assertEqual(self.state('beta'), state)
            self.assertEqual(self.state('alpha'), 'stopped')
        finally:
            os.environ.pop('UMM_MANAGER_PREFS', None)

    def test_start_a_nodes_default_agents(self):
        # Stage 4: NodeStart with no name starts that node's default agents
        # not running (runumm start --missing), from its own configuration;
        # the main node's runumm start asks every other node so.  The
        # router and supervisor here are manual, so idler is the default.
        got = self.ask('alpha', 'start', '')
        self.assertEqual(got['code'], 0, got['text'])
        self.assertEqual(self.state('alpha', 'idler'), 'running')
        self.assertEqual(self.state('beta', 'idler'), 'stopped')
        self.assertEqual(self.state('alpha', 'sleeper'), 'stopped')     # manual
        pid = next(a['pid'] for a in self.ask('alpha', 'status')['report']['agents']
                   if a['name'] == 'idler')
        # again: nothing is stopped or started twice
        got = self.ask('alpha', 'start', '')
        self.assertEqual(got['code'], 0, got['text'])
        self.assertNotIn('[OK]', got['text'])
        self.assertEqual(next(a['pid'] for a in self.ask('alpha', 'status')['report']['agents']
                              if a['name'] == 'idler'), pid)
        self.assertEqual(self.ask('alpha', 'stop', 'idler')['code'], 0)
        # from beta, the main node: every other node is asked, not beta itself
        results = nodes.start_nodes('localhost', self.port, 'beta', wait=1.5)
        self.assertEqual([(r['node'], r['code']) for r in results], [('alpha', 0)], results)
        self.assertTrue(results[0]['release'])
        self.assertEqual(self.state('alpha', 'idler'), 'running')
        self.assertEqual(self.state('beta', 'idler'), 'stopped')
        self.assertEqual(self.ask('alpha', 'stop', 'idler')['code'], 0)
        # stop and restart still need a name
        r = self.runumm('beta', '--node', 'alpha', 'stop')
        self.assertNotEqual(r.returncode, 0)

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
        # beta's listener: its mtype comes from the router (no type = in its section)
        self.assertEqual(self.ask('beta', 'start', 'listener')['code'], 0)
        try:
            r = self.runumm('alpha', 'nodes')
            self.assertRegex(r.stdout, r'Listener\s+mtype 7402')
            self.assertNotIn('used on more than one node', r.stdout)
        finally:
            self.ask('beta', 'stop', 'listener')


class OldNodeTest(unittest.TestCase):
    """A machine still on 1.3.8 answers on the old subtypes (-110, -111):
    runumm and the Manager still hear it."""

    @classmethod
    def setUpClass(cls):
        cls.port = free_port()
        cls.router = subprocess.Popen([sys.executable, '-m', 'umm.router', '--port',
                                       str(cls.port), '--id', '9.9'], cwd=str(ROOT),
                                      env=env(), stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL)
        cls.old = None
        wait_until(lambda: cls._connect(), 15)

    @classmethod
    def _connect(cls):
        try:
            cls.old = nodes._client('localhost', cls.port, 'OldNode')
            return True
        except Exception:
            return False

    @classmethod
    def tearDownClass(cls):
        try:
            cls.old.disconnect()
        except Exception:
            pass
        cls.router.terminate()
        cls.router.wait(10)

    def test_old_replies_heard(self):
        c = self.old

        def on_status(msg):
            strs, ints, _ = nodes.fields(msg)
            c.send(nodes.MT_NODES, nodes.ST_OLD_NODE_REPORT,
                   [nodes.s('old'), nodes.i(ints[-1]), nodes.j({'node': 'old', 'agents': []})],
                   channel=nodes.SVC)

        def on_start(msg):
            strs, ints, _ = nodes.fields(msg)
            c.send(nodes.MT_NODES, nodes.ST_OLD_NODE_RESULT,
                   [nodes.s('old'), nodes.i(ints[-1]), nodes.i(0), nodes.s('started')],
                   channel=nodes.SVC)

        c.register(nodes.MT_NODES, nodes.ST_NODE_STATUS, on_status, channel=nodes.SVC)
        c.register(nodes.MT_NODES, nodes.ST_NODE_START, on_start, channel=nodes.SVC)
        threading.Thread(target=c.run, daemon=True).start()
        time.sleep(0.3)
        got = nodes.ask('localhost', self.port, 'old', 'status', timeout=5)
        self.assertEqual(got['report']['node'], 'old')
        got = nodes.ask('localhost', self.port, 'old', 'start', 'x', timeout=5)
        self.assertEqual(got['code'], 0)


class MtypeTest(unittest.TestCase):
    def test_fill_from_router(self):
        rep = {'node': 'pi', 'agents': [
            {'name': 'umm-relay', 'display_name': 'Relay', 'state': 'running', 'mtype': None},
            {'name': 'timer', 'display_name': 'Timer', 'state': 'running', 'mtype': 1050},
            {'name': 'lights', 'display_name': 'Lights', 'state': 'stopped', 'mtype': None},
            {'name': 'feed', 'display_name': 'Feed', 'state': 'running', 'mtype': None}]}
        attached = [{'name': 'Relay', 'mtype': 1200}, {'name': 'Timer', 'mtype': 1099},
                    {'name': 'Feed', 'mtype': 5000}, {'name': 'Feed', 'mtype': 5001}]
        nodes.fill_mtypes(rep, attached)
        got = {a['name']: a['mtype'] for a in rep['agents']}
        self.assertEqual(got, {'umm-relay': 1200,      # from the router
                               'timer': 1050,          # declared wins
                               'lights': None,         # not running
                               'feed': None})          # two answers: not known

    def test_shared_across_nodes(self):
        reports = [
            {'node': 'mac', 'agents': [
                {'name': 'relay', 'display_name': 'Relay', 'state': 'running', 'mtype': 1200},
                {'name': 'supervisor', 'state': 'running', 'mtype': 12, 'supervisor': True},
                {'name': 'timer', 'state': 'running', 'mtype': 1050},
                {'name': 'timer-2', 'state': 'running', 'mtype': 1050}]},
            {'node': 'pi', 'agents': [
                {'name': 'relay', 'display_name': 'Relay', 'state': 'running', 'mtype': 1200},
                {'name': 'supervisor', 'state': 'running', 'mtype': 12, 'supervisor': True},
                {'name': 'gpio', 'state': 'running', 'mtype': 1300},
                {'name': 'mine', 'display_name': 'Mine', 'state': 'running', 'mtype': 1050},
                {'name': 'old', 'state': 'stopped', 'mtype': 1300}]}]
        # the same agent on both (relay) is there on purpose; different ones are not
        several = [{'node': n, 'agents': [{'name': a, 'mtype': 5510, 'state': 'running', 'several': True}]}
                   for n, a in (('alpha', 'camera'), ('beta', 'camera-2'))]
        self.assertEqual(nodes.shared_mtypes(several), {})
        self.assertEqual(nodes.shared_mtypes(reports),
                         {1050: [('mac', 'timer'), ('mac', 'timer-2'), ('pi', 'Mine')]})


class ReleaseTest(unittest.TestCase):
    def test_other_releases(self):
        found = [{'node': 'pi', 'release': '1.3.3'}, {'node': 'mac', 'release': '1.3.4'},
                 {'node': 'old', 'release': ''}]
        self.assertEqual(nodes.other_releases(found, '1.3.4'), [('pi', '1.3.3'), ('old', '?')])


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
