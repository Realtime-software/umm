"""
umm_link: agents reach the router through another link.

    python3 -m unittest tests.test_link -v

umm_link copies each connection to the router unchanged, so an agent behind
it attaches, subscribes and publishes like any other.  These tests use its
tcp link (Bluetooth needs real hardware), on the Python router and the C
router (skipped unless built: make -C umm-c), and check:

- an agent through the link and a direct agent exchange messages both ways;
- DeviceConnected / DeviceDisconnected carry the device's address and the
  attach id the router gave it;
- Status replies with the connections;
- --allow refuses a device that is not listed;
- through the router's link sockets (--link-dir), the router records facts
  about the device (link, address), shows them in ListAgents and announces
  them as AgentFacts — and refuses AttachFacts from anyone but a link
  plug-in on the control socket, including the relayed device itself.
"""

from __future__ import annotations

import json
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.agent import UMMAgent, UMMConnectionError       # noqa: E402
from umm.core.tlv import decode_all, TLV_ATTID, TLV_STRING, TLV_JSON  # noqa: E402
from umm.types.builtin import IntType                    # noqa: E402

from test_ruby_agent import free_port, wait_listening    # noqa: E402

C_ROUTER = ROOT / 'umm-c' / 'build' / 'umm_router_bin'
LINK = 18


def _fields(msg):
    out = []
    for t in decode_all(msg.tdata.value):
        if t.type_id == TLV_STRING:
            out.append(t.value.rstrip(b'\x00').decode())
        elif t.type_id == TLV_ATTID:
            out.append(struct.unpack('!II', t.value[:8]))
        elif t.type_id == TLV_JSON:
            out.append(json.loads(t.value.rstrip(b'\x00')))
    return out


def _wait(cond, secs=5.0):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


class _RelayTest:
    router_cmd: list = []

    def setUp(self):
        self.port = free_port()
        self.link_dir = tempfile.mkdtemp(prefix='ummlk')
        self.procs, self.agents = [], []
        self.procs.append(subprocess.Popen(self.router_cmd + ['--port', str(self.port),
                                                              '--link-dir', self.link_dir],
                                           cwd=ROOT,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.assertTrue(wait_listening(self.port), "router did not start")

    def tearDown(self):
        for a in self.agents:
            try:
                a.disconnect()
            except Exception:
                pass
        for p in self.procs:
            if p.poll() is None:
                p.kill()
                p.wait()

    def relay(self, *extra, link_dir=True) -> int:
        lport = free_port()
        p = subprocess.Popen([sys.executable, '-m', 'umm.modules.link',
                              '--router', f'127.0.0.1:{self.port}',
                              *(['--link-dir', self.link_dir] if link_dir else []),
                              '--listen', f'tcp:{lport}@127.0.0.1', *extra],
                             cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.procs.append(p)
        self.assertTrue(wait_listening(lport), "relay did not start listening")
        return lport

    def agent(self, port, name) -> UMMAgent:
        a = UMMAgent(host='127.0.0.1', port=port, process_name=name)
        a.connect()
        self.agents.append(a)
        return a

    def test_relayed_agent_is_an_ordinary_agent(self):
        lport = self.relay()
        events = []
        watcher = self.agent(self.port, 'Watcher')
        watcher.register(LINK, 0, lambda m: events.append((m.subtype, _fields(m))))
        direct = self.agent(self.port, 'Direct')
        dev = self.agent(lport, 'ViaRelay')

        got_direct, got_dev = [], []
        direct.register(700, 1, lambda m: got_direct.append(m))
        dev.register(700, 2, lambda m: got_dev.append(m))
        time.sleep(0.5)
        dev.send(700, 1, [IntType().make_tlv(1)])
        direct.send(700, 2, [IntType().make_tlv(2)])
        self.assertTrue(_wait(lambda: got_direct and got_dev), "messages did not cross the relay")

        self.assertTrue(_wait(lambda: any(e[0] == 101 for e in events)), "no DeviceConnected")
        link, addr, att = next(e[1] for e in events if e[0] == 101)
        self.assertEqual(link, f'tcp:{lport}')
        self.assertTrue(addr.startswith('127.0.0.1:'), addr)
        self.assertNotEqual(att[1], 0)

        # Status lists the connection
        replies = []
        watcher.register(LINK, 104, lambda m: replies.append(_fields(m)[0]))
        watcher.send(LINK, 103)
        self.assertTrue(_wait(lambda: replies), "no StatusReply")
        conns = replies[0]['connections']
        self.assertEqual([c['address'] for c in conns], [addr])
        self.assertEqual(conns[0]['attach_id'], f'{att[0]}.{att[1]}')

        dev.disconnect()
        self.agents.remove(dev)
        self.assertTrue(_wait(lambda: any(e[0] == 102 for e in events)), "no DeviceDisconnected")
        self.assertEqual(next(e[1] for e in events if e[0] == 102), [link, addr, att])

    def test_allow_list_refuses_others(self):
        with tempfile.NamedTemporaryFile('w', suffix='.allow', delete=False) as f:
            f.write("# only this one\nAA:BB:CC:DD:EE:FF\n")
        lport = self.relay('--allow', f.name)
        # A refused device is closed at once: it never sees the router's INIT
        with socket.create_connection(('127.0.0.1', lport), timeout=5) as s:
            self.assertEqual(s.recv(100), b'', "a device not on the allow list got an INIT")

    def test_allow_list_by_host(self):
        with tempfile.NamedTemporaryFile('w', suffix='.allow', delete=False) as f:
            f.write("127.0.0.1\n")
        lport = self.relay('--allow', f.name)
        self.agent(lport, 'Allowed')          # connects and attaches


    # ── facts (link sockets) ─────────────────────────────────────────────────

    def list_agents(self, watcher):
        """The router's current agent list, keyed by name (one subscription
        per watcher, made on first use)."""
        got = getattr(watcher, '_lists', None)
        if got is None:
            got = watcher._lists = []
            watcher.register(1, 111, lambda m: got.append(
                json.loads(decode_all(m.tdata.value)[0].value.rstrip(b'\x00'))))
            time.sleep(0.3)
        n = len(got)
        watcher.send(1, 110)
        self.assertTrue(_wait(lambda: len(got) > n), "no ListAgentsResponse")
        return {a['name']: a for a in got[-1]['agents']}

    def test_facts_recorded_and_announced(self):
        lport = self.relay()
        facts_events = []
        watcher = self.agent(self.port, 'Watcher')
        watcher.register(1, 117, lambda m: facts_events.append(_fields(m)))
        time.sleep(0.3)
        dev = self.agent(lport, 'ViaLink')
        self.assertTrue(_wait(lambda: facts_events), "no AgentFacts")
        att, *kv = facts_events[0]
        self.assertEqual(sorted(kv)[0].split('=')[0], 'address')
        self.assertIn(f'link=tcp:{lport}', kv)

        agents = self.list_agents(watcher)
        self.assertEqual(agents['ViaLink']['via'], 'link')
        self.assertEqual(agents['ViaLink']['facts']['link'], f'tcp:{lport}')
        self.assertTrue(agents['ViaLink']['facts']['address'].startswith('127.0.0.1:'))
        self.assertEqual(agents['ViaLink']['attach_id'], att[1])
        self.assertEqual(agents['umm_link']['via'], 'link-control')
        self.assertEqual(agents['Watcher']['via'], 'tcp')
        self.assertEqual(agents['Watcher']['facts'], {})

    def _attach_facts(self, sender, target_attach, *kv):
        from umm.core.tlv import TLV
        sender.send(1, 116, [TLV(type_id=TLV_ATTID, value=struct.pack('!II', 0, target_attach))]
                    + [TLV(type_id=TLV_STRING, value=t.encode() + b'\x00') for t in kv])

    def test_device_cannot_set_its_own_facts(self):
        lport = self.relay()
        watcher = self.agent(self.port, 'Watcher')
        dev = self.agent(lport, 'ViaLink')
        time.sleep(0.5)
        aid = self.list_agents(watcher)['ViaLink']['attach_id']
        self._attach_facts(dev, aid, 'identity=hall-panel')
        time.sleep(0.5)
        self.assertNotIn('identity', self.list_agents(watcher)['ViaLink']['facts'],
                         "a relayed device set facts about itself")

    def test_ordinary_agent_cannot_set_facts(self):
        lport = self.relay()
        watcher = self.agent(self.port, 'Watcher')
        self.agent(lport, 'ViaLink')
        rogue = self.agent(self.port, 'Rogue')
        time.sleep(0.5)
        aid = self.list_agents(watcher)['ViaLink']['attach_id']
        self._attach_facts(rogue, aid, 'identity=hall-panel')
        time.sleep(0.5)
        self.assertNotIn('identity', self.list_agents(watcher)['ViaLink']['facts'],
                         "an agent on the TCP port set facts")

    def test_control_socket_cannot_tag_tcp_agents(self):
        import os
        watcher = self.agent(self.port, 'Watcher')
        ctl = UMMAgent(process_name='FakePlugin')
        ctl.link_target = (self.link_dir, 'control')     # Unix socket or loopback port
        ctl.connect()
        self.agents.append(ctl)
        time.sleep(0.5)
        aid = self.list_agents(watcher)['Watcher']['attach_id']
        self._attach_facts(ctl, aid, 'identity=admin')
        time.sleep(0.5)
        self.assertEqual(self.list_agents(watcher)['Watcher']['facts'], {},
                         "facts were set on an agent that came in on TCP")

    def test_link_sockets_are_private(self):
        import os
        from umm.core import linkpath, private
        self.assertEqual(private.others_can(self.link_dir), '')
        names = (('link.json',) if linkpath.loopback()
                 else ('link.sock', 'link-control.sock'))
        for name in names:
            self.assertEqual(private.others_can(os.path.join(self.link_dir, name)), '', name)

    def test_without_link_dir_no_facts(self):
        lport = self.relay(link_dir=False)
        watcher = self.agent(self.port, 'Watcher')
        self.agent(lport, 'ViaTcp')
        time.sleep(0.3)
        agents = self.list_agents(watcher)
        self.assertEqual(agents['ViaTcp']['via'], 'tcp')
        self.assertEqual(agents['ViaTcp']['facts'], {})


class PythonRouterRelayTest(_RelayTest, unittest.TestCase):
    router_cmd = [sys.executable, '-m', 'umm.router']


@unittest.skipUnless(C_ROUTER.exists(), "C router not built (make -C umm-c)")
class CRouterRelayTest(_RelayTest, unittest.TestCase):
    router_cmd = [str(C_ROUTER)]


class LinkSpecTest(unittest.TestCase):

    def test_bad_specs(self):
        from umm.modules.link import Link
        for spec in ('tcp', 'serial:/dev/ttyS0', 'rfcomm:40'):
            with self.assertRaises(ValueError, msg=spec):
                Link(spec)

    @unittest.skipIf(hasattr(socket, 'AF_BLUETOOTH'), "this machine has Bluetooth sockets")
    def test_bluetooth_needs_linux(self):
        from umm.modules.link import Link
        with self.assertRaisesRegex(ValueError, 'Linux'):
            Link('rfcomm:3')


if __name__ == '__main__':
    unittest.main()


class RunummLinkDirTest(unittest.TestCase):
    """runumm gives the router and umm_link the same link directory."""

    def test_link_dir(self):
        import umm_ctl
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf')
        d = cfg.link_dir
        if sys.platform != 'win32':
            self.assertLess(len(d) + len('/link-control.sock'), 100)   # fits a socket name
        router = next(a for a in cfg.agents.values() if a.is_router)
        link = cfg.agents['umm-link']
        pm = umm_ctl.ProcessManager(cfg)
        for agent in (router, link):
            cmd = pm.build_command(agent)
            self.assertIn('--link-dir', cmd, agent.name)
            self.assertEqual(cmd[cmd.index('--link-dir') + 1], d, agent.name)

    def test_long_path_falls_back(self):
        import umm_ctl
        cfg = umm_ctl.Config()
        cfg.pid_dir = Path('/' + 'x' * 120) / '.pids'
        if sys.platform != 'win32':
            self.assertLess(len(cfg.link_dir) + len('/link-control.sock'), 100)
