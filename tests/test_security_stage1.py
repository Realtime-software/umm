"""
Security stage 1: two holes closed.

    python3 -m unittest tests.test_security_stage1 -v

- The supervisor's StartAgent (12,101) runs a command line sent by any
  agent.  It is now refused unless the supervisor has --allow-start FILE,
  and then only for command lines matching FILE's patterns.
- The web console accepted WebSocket connections from any web page, so a
  site the user visited could drive the bus through their browser.  It now
  accepts only its own pages (same origin), and listens on localhost unless
  gui_host says otherwise.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT / 'umm_gui'))

from umm.agent import UMMAgent                                   # noqa: E402
from umm.core.tlv import TLV, TLV_STRING                         # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402

PY = sys.executable


def _text(s):
    return TLV(type_id=TLV_STRING, value=s.encode() + b'\x00')


class SameOriginTest(unittest.TestCase):

    def test_rules(self):
        from server import _same_origin
        self.assertTrue(_same_origin(None, 'localhost:8765'))                 # a program
        self.assertTrue(_same_origin('http://localhost:8765', 'localhost:8765'))
        self.assertTrue(_same_origin('http://192.168.0.5:8765', '192.168.0.5:8765'))
        self.assertFalse(_same_origin('https://evil.example', 'localhost:8765'))
        self.assertFalse(_same_origin('http://localhost:9999', 'localhost:8765'))
        self.assertFalse(_same_origin('null', 'localhost:8765'))              # file / sandbox
        self.assertFalse(_same_origin('http://localhost:8765', None))


class ConsoleServerTest(unittest.TestCase):
    """The real console server: cross-site WebSocket refused, its own page allowed."""

    def setUp(self):
        self.port = free_port()
        self.procs = [subprocess.Popen([PY, '-m', 'umm.router', '--port', str(self.port)], cwd=ROOT,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)]
        self.assertTrue(wait_listening(self.port))
        # chosen after the router is up, so it can't be the router's plugin port (+1)
        self.gui = free_port()
        self.procs.append(subprocess.Popen(
            [PY, 'umm_gui/server.py', '--router', '127.0.0.1', '--port', str(self.port),
             '--gui-port', str(self.gui)], cwd=ROOT,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.assertTrue(wait_listening(self.gui), "console did not start")

    def tearDown(self):
        for p in self.procs:
            p.kill()
            p.wait()

    def upgrade(self, origin):
        """Send a WebSocket upgrade request; return the HTTP status code."""
        req = (f"GET / HTTP/1.1\r\nHost: localhost:{self.gui}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
               + (f"Origin: {origin}\r\n" if origin else "") + "\r\n")
        with socket.create_connection(('127.0.0.1', self.gui), timeout=5) as s:
            s.sendall(req.encode())
            line = s.recv(200).split(b'\r\n', 1)[0].decode()
        return int(line.split()[1])

    def test_cross_site_refused(self):
        self.assertEqual(self.upgrade('https://evil.example'), 403)
        self.assertEqual(self.upgrade('null'), 403)

    def test_own_page_and_programs_allowed(self):
        self.assertEqual(self.upgrade(f'http://localhost:{self.gui}'), 101)
        self.assertEqual(self.upgrade(None), 101)

    def test_listens_on_localhost_only(self):
        addrs = {a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
                 if not a[4][0].startswith('127.')}
        for addr in addrs:
            with self.assertRaises(OSError, msg=addr):
                socket.create_connection((addr, self.gui), timeout=2).close()


class StartAgentTest(unittest.TestCase):
    """StartAgent is refused without --allow-start, and outside its patterns."""

    def setUp(self):
        self.port = free_port()
        self.dir = Path(tempfile.mkdtemp())
        self.marker = self.dir / 'ran'
        (self.dir / 'supervisor.conf').write_text('# nothing to start\n')
        self.procs = [subprocess.Popen([PY, '-m', 'umm.router', '--port', str(self.port)], cwd=ROOT,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)]
        self.assertTrue(wait_listening(self.port))

    def tearDown(self):
        for p in self.procs:
            p.kill()
            p.wait()

    def supervisor(self, *extra):
        p = subprocess.Popen([PY, '-m', 'umm.modules.supervisor', '--router', '127.0.0.1',
                              '--port', str(self.port), '--config', str(self.dir / 'supervisor.conf'),
                              *extra], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.procs.append(p)
        time.sleep(2.0)
        return p

    def start_agent(self, command):
        a = UMMAgent(host='127.0.0.1', port=self.port, process_name='Requester')
        a.connect()
        a.send(12, 101, [_text(command)])
        time.sleep(2.0)
        a.disconnect()

    def test_off_by_default(self):
        self.supervisor()
        self.start_agent(f'touch {self.marker}')
        self.assertFalse(self.marker.exists(), "StartAgent ran a command with no allow-file")

    def test_allow_file(self):
        allow = self.dir / 'start.allow'
        allow.write_text(f'touch {self.marker}\n')
        self.supervisor('--allow-start', str(allow))
        self.start_agent(f'rm -rf {self.dir}/nothing')            # not listed
        self.assertTrue(self.dir.exists())
        self.start_agent(f'touch {self.marker}')                  # listed
        deadline = time.time() + 5
        while not self.marker.exists() and time.time() < deadline:
            time.sleep(0.1)
        self.assertTrue(self.marker.exists(), "an allowed StartAgent did not run")


if __name__ == '__main__':
    unittest.main()
