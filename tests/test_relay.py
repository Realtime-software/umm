"""
umm_relay: agents reach the router through another link.

    python3 -m unittest tests.test_relay -v

The relay copies each connection to the router unchanged, so an agent behind
it attaches, subscribes and publishes like any other.  These tests use its
tcp link (Bluetooth needs real hardware), on the Python router and the C
router (skipped unless built: make -C umm-c), and check:

- an agent through the relay and a direct agent exchange messages both ways;
- DeviceConnected / DeviceDisconnected carry the device's address and the
  attach id the router gave it;
- Status replies with the connections;
- --allow refuses a device that is not listed.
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
RELAY = 18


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
        self.procs, self.agents = [], []
        self.procs.append(subprocess.Popen(self.router_cmd + ['--port', str(self.port)], cwd=ROOT,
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

    def relay(self, *extra) -> int:
        lport = free_port()
        p = subprocess.Popen([sys.executable, '-m', 'umm.modules.relay',
                              '--router', f'127.0.0.1:{self.port}',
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
        watcher.register(RELAY, 0, lambda m: events.append((m.subtype, _fields(m))))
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
        watcher.register(RELAY, 104, lambda m: replies.append(_fields(m)[0]))
        watcher.send(RELAY, 103)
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
        with self.assertRaises(UMMConnectionError):
            a = UMMAgent(host='127.0.0.1', port=lport, process_name='Stranger')
            self.agents.append(a)
            a.connect()

    def test_allow_list_by_host(self):
        with tempfile.NamedTemporaryFile('w', suffix='.allow', delete=False) as f:
            f.write("127.0.0.1\n")
        lport = self.relay('--allow', f.name)
        self.agent(lport, 'Allowed')          # connects and attaches


class PythonRouterRelayTest(_RelayTest, unittest.TestCase):
    router_cmd = [sys.executable, '-m', 'umm.router']


@unittest.skipUnless(C_ROUTER.exists(), "C router not built (make -C umm-c)")
class CRouterRelayTest(_RelayTest, unittest.TestCase):
    router_cmd = [str(C_ROUTER)]


class LinkSpecTest(unittest.TestCase):

    def test_bad_specs(self):
        from umm.modules.relay import Link
        for spec in ('tcp', 'serial:/dev/ttyS0', 'rfcomm:40'):
            with self.assertRaises(ValueError, msg=spec):
                Link(spec)

    @unittest.skipIf(hasattr(socket, 'AF_BLUETOOTH'), "this machine has Bluetooth sockets")
    def test_bluetooth_needs_linux(self):
        from umm.modules.relay import Link
        with self.assertRaisesRegex(ValueError, 'Linux'):
            Link('rfcomm:3')


if __name__ == '__main__':
    unittest.main()
