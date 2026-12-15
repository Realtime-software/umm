"""
Security on Windows: the loopback link and private files.

    python3 -m unittest tests.test_link_loopback -v

Windows has no Unix sockets in Python, so there the router's link
connections are two 127.0.0.1 ports, and a connection must first send the
token from link.json, which only this user can read.  UMM_LINK_LOOPBACK=1
selects that on any system, so these tests run it here:

- link.json is written and private;
- a connection without the token, or with a wrong one, is closed before the
  router says anything; with it, the router sends INIT;
- every umm_link test (facts recorded, AttachFacts refused from anyone but
  the plug-in on the control connection) passes over the loopback link;
- the Windows access-list reader: what other users may do, from SDDL.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.core import private                              # noqa: E402
from test_ruby_agent import free_port, wait_listening    # noqa: E402
import test_link                                          # noqa: E402

ME = 'S-1-5-21-1111111111-2222222222-3333333333-1001'
OTHER = 'S-1-5-21-1111111111-2222222222-3333333333-1002'


class SddlTest(unittest.TestCase):
    """What others may do, read from an access list in SDDL."""

    def judge(self, sddl):
        return private.judge(private.parse_sddl(sddl), ME)

    def test_private_file(self):
        self.assertEqual(self.judge(f'D:PAI(A;;FA;;;{ME})(A;;FA;;;SY)'), '')

    def test_admins_and_system_are_trusted(self):
        self.assertEqual(self.judge(f'D:PAI(A;;FA;;;{ME})(A;;FA;;;SY)(A;;FA;;;BA)'), '')

    def test_users_can_read(self):
        self.assertEqual(self.judge(f'D:AI(A;ID;FA;;;{ME})(A;ID;0x1200a9;;;BU)'), 'read')

    def test_authenticated_users_can_modify(self):
        # a folder at the top of C:, as Windows sets it up
        self.assertEqual(self.judge('D:AI(A;ID;FA;;;SY)(A;ID;0x1301bf;;;AU)(A;ID;FR;;;BU)'),
                         'write')

    def test_everyone_generic_read(self):
        self.assertEqual(self.judge(f'D:(A;;GR;;;WD)(A;;FA;;;{ME})'), 'read')

    def test_another_user(self):
        self.assertEqual(self.judge(f'D:P(A;;FA;;;{ME})(A;;FRFW;;;{OTHER})'), 'write')

    def test_inherit_only_entries_do_not_count(self):
        self.assertEqual(self.judge(f'D:P(A;OICIIO;GA;;;CO)(A;;FA;;;{ME})'), '')

    def test_deny_entries_are_not_counted_as_access(self):
        self.assertEqual(self.judge(f'D:P(D;;FA;;;{OTHER})(A;;FA;;;{ME})'), '')

    def test_sacl_is_ignored(self):
        self.assertEqual(self.judge(f'O:{ME}D:P(A;;FA;;;{ME})S:(AU;SA;FA;;;WD)'), '')


@unittest.skipIf(sys.platform == 'win32', "the Unix modes")
class PosixPrivateTest(unittest.TestCase):
    def test_make_private_and_check(self):
        d = Path(tempfile.mkdtemp(prefix='ummpv'))
        f = d / 'secret'
        f.write_text('x')
        os.chmod(f, 0o666)
        self.assertEqual(private.others_can(f), 'write')
        private.make_private(f)
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        self.assertEqual(private.others_can(f), '')
        private.make_private(d, directory=True)
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)


class _Loopback:
    """Every test here with UMM_LINK_LOOPBACK=1, for this process and the
    router and umm_link it starts."""

    def setUp(self):
        self._env = mock.patch.dict(os.environ, {'UMM_LINK_LOOPBACK': '1'})
        self._env.start()
        super().setUp()

    def tearDown(self):
        super().tearDown()
        self._env.stop()


class LoopbackRouterTest(_Loopback, unittest.TestCase):

    def setUp(self):
        super().setUp()
        self.port = free_port()
        self.link_dir = tempfile.mkdtemp(prefix='ummlb')
        self.router = subprocess.Popen(
            [sys.executable, '-m', 'umm.router', '--port', str(self.port),
             '--link-dir', self.link_dir], cwd=ROOT,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertTrue(wait_listening(self.port), "router did not start")
        self.info_path = Path(self.link_dir) / 'link.json'
        self.assertTrue(test_link._wait(self.info_path.exists), "no link.json")
        self.info = json.loads(self.info_path.read_text())

    def tearDown(self):
        if self.router.poll() is None:
            self.router.terminate()
            self.router.wait(10)
        super().tearDown()

    def _first_bytes(self, port, send: bytes) -> bytes:
        s = socket.create_connection(('127.0.0.1', port), timeout=8)
        try:
            if send:
                s.sendall(send)
            data = b''
            while len(data) < 56:
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
            return data
        finally:
            s.close()

    def test_link_json(self):
        self.assertEqual(set(self.info), {'link', 'control', 'token'})
        self.assertEqual(len(self.info['token']), 64)
        if sys.platform != 'win32':
            self.assertEqual(stat.S_IMODE(self.info_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(Path(self.link_dir).stat().st_mode), 0o700)
        self.assertEqual(private.others_can(self.info_path), '')

    def test_token_is_required(self):
        good = self.info['token'].encode() + b'\n'
        for which in ('link', 'control'):
            port = self.info[which]
            self.assertEqual(self._first_bytes(port, b'0' * 64 + b'\n'), b'', which)
            self.assertEqual(self._first_bytes(port, good[:-1] + b'x'), b'', which)
            init = self._first_bytes(port, good)
            self.assertGreaterEqual(len(init), 56, which)
            self.assertEqual(init[:1], b'U', which)

    def test_silence_is_closed(self):
        t = time.time()
        self.assertEqual(self._first_bytes(self.info['control'], b''), b'')
        self.assertLess(time.time() - t, 8)


class LoopbackRelayTest(_Loopback, test_link.PythonRouterRelayTest):
    """The umm_link tests, over the loopback link."""


del test_link.PythonRouterRelayTest       # run once here as loopback, not again plain
del test_link.CRouterRelayTest

if __name__ == '__main__':
    unittest.main()
