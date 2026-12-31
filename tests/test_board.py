"""
Setting up a UMM board over USB (umm/tools/board.py, runumm board and the
Manager's requests), with the pretend board of examples/esp32/host on a
pseudo-terminal in place of the cable.

    python3 -m unittest tests.test_board -v

Skipped without a C compiler, and on Windows.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.tools import board                          # noqa: E402
from router_procs import free_port                   # noqa: E402
from test_ruby_agent import wait_listening           # noqa: E402

try:
    from test_esp32_switch import BINARY, HAVE       # noqa: E402  (builds it)
except ImportError:
    HAVE = False


class LineTest(unittest.TestCase):
    """What is sent, and what is refused before it is."""

    def test_text_is_sent_in_hex(self):
        self.assertEqual(board.line_for({'wifi': 'My café "1"', 'port': '5300'}),
                         'set wifi=' + 'My café "1"'.encode().hex() + ' port=5300')

    def test_refused(self):
        for bad in ({}, {'wifi': ''}, {'wifi': 'x' * 33}, {'wifi': 'é' * 17}, {'password': 'short'},
                    {'password': 'x' * 65}, {'router': 'a b'}, {'router': 'x"y'}, {'name': 'two words'},
                    {'name': ''}, {'mtype': 0}, {'mtype': 'x'}, {'mtype': True}, {'port': 65536},
                    {'address': 'x.y'}, {'pins': '1'}, {'wifi': 'a\0b'}):
            with self.assertRaises(board.BoardError, msg=str(bad)):
                board.line_for(bad)

    def test_an_answer_among_other_lines(self):
        said = 'I (12) wifi: x\n@UMM info {"a":I (13) broken\n[SWITCH] y@UMM info {"a":1}\nmore'
        self.assertEqual(board._answer(said), ('info', {'a': 1}))
        self.assertIsNone(board._answer('@UMM info {"a":1'))

    def test_where_umm_is(self):
        cfg = types.SimpleNamespace(router='localhost', port=5300)
        with mock.patch('umm.nodes.default_node_name', return_value='attic'):
            u = board.umm_here(cfg)
        self.assertEqual((u['router'], u['port'], u['here']), ('attic.local', 5300, True))
        cfg.router = '192.168.1.20'
        self.assertEqual(board.umm_here(cfg)['router'], '192.168.1.20')

    def test_a_board_that_is_away_keeps_its_mtype(self):
        cfg = types.SimpleNamespace(agents={})
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {'HOME': home, 'USERPROFILE': home}):
            there = {'id': 'a', 'name': 'Shed', 'mtype': 5101, 'state': 'wifi', 'wifi': 'net'}
            self.assertEqual(board.free_mtype(cfg, [there]), 5102)
            self.assertEqual(board.free_mtype(cfg, []), 5102)
            self.assertNotIn('net', (Path(home) / '.umm' / 'boards.json').read_text())
            board.free_mtype(cfg, [{**there, 'mtype': 5103}])          # it was changed
            self.assertEqual(board.free_mtype(cfg, []), 5101)

    def test_a_free_mtype(self):
        cfg = types.SimpleNamespace(agents={'a': types.SimpleNamespace(agent_type=5101),
                                            'b': types.SimpleNamespace(agent_type=None)})
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {'HOME': home, 'USERPROFILE': home}):
            self.assertEqual(board.free_mtype(cfg, [{'mtype': 5102}, {'why': 'x'}]), 5103)


@unittest.skipUnless(HAVE and sys.platform != 'win32', "no C compiler, or Windows")
class BoardTest(unittest.TestCase):

    def setUp(self):
        import pty
        import tty
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.port = free_port()
        # the board has the far end of the cable; the near end is the port
        far, near = pty.openpty()
        tty.setraw(near)
        tty.setraw(far)
        self.tty, self.near = os.ttyname(near), near
        self.board = subprocess.Popen(
            [str(BINARY), '--board', str(self.dir / 'settings'), '--retry', '0.3', '--pins', '10,9',
             '--router', 'nowhere.invalid', '--port', '1'], stdin=far, stdout=far, stderr=subprocess.DEVNULL)
        os.close(far)
        self.addCleanup(os.close, near)
        self.addCleanup(self.board.wait)
        self.addCleanup(self.board.kill)
        self.env = {**os.environ, board.EXTRA_PORTS: self.tty, 'NO_COLOR': '1', 'HOME': str(self.dir)}
        p = mock.patch.dict(os.environ, {board.EXTRA_PORTS: self.tty, 'HOME': str(self.dir)})
        p.start()
        self.addCleanup(p.stop)

    def router(self):
        p = subprocess.Popen([sys.executable, '-m', 'umm.router', '--port', str(self.port)], cwd=ROOT,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.assertTrue(wait_listening(self.port))
        return p

    def until(self, state, seconds=8):
        end = time.time() + seconds
        d = None
        while time.time() < end:
            try:
                d = board.board_info(self.tty, 1)
                if d['state'] == state:
                    return d
            except board.BoardError:
                pass
            time.sleep(0.1)
        self.fail(f'not {state}: {d}')

    def test_a_new_board_is_set_up_and_connects(self):
        self.router()
        d = board.boards()[0]
        self.assertEqual((d['state'], d['pins'], d['password']), ('new', '10,9', False))
        board.board_set(self.tty, {'wifi': 'Café "5G" net', 'password': 'a secret = # é', 'router': 'localhost',
                                   'port': self.port, 'name': 'Garage-1', 'mtype': 5104})
        d = self.until('connected')
        self.assertEqual((d['wifi'], d['password'], d['name'], d['mtype'], d['address']),
                         ('Café "5G" net', True, 'Garage-1', 5104, '127.0.0.1'))
        self.assertNotIn('secret', json.dumps(d))
        # one thing changed leaves the rest
        board.board_set(self.tty, {'name': 'Shed'})
        time.sleep(0.5)
        d = self.until('connected')
        self.assertEqual((d['wifi'], d['name'], d['mtype']), ('Café "5G" net', 'Shed', 5104))

    def test_the_last_address_is_used_when_the_name_is_not_found(self):
        self.router()
        board.board_set(self.tty, {'wifi': 'net', 'router': 'gone.invalid', 'address': '127.0.0.1', 'port': self.port})
        self.assertEqual(self.until('connected')['router'], 'gone.invalid')

    def test_it_says_what_is_wrong(self):
        board.board_set(self.tty, {'wifi': 'missing', 'password': 'longenough'})
        self.assertIn('no Wi-Fi network with that name', self.until('wifi')['says'])
        board.board_set(self.tty, {'wifi': 'net', 'router': '127.0.0.1', 'port': self.port})
        self.assertIn('is it running there?', self.until('router')['says'])
        self.router()
        self.until('connected')

    def test_the_board_checks_too(self):
        for line, why in (('set wifi=zz', '32'), ('set password=' + 'x'.encode().hex(), 'at least 8'),
                          ('set mtype=-1', 'mtype'), ('set name=' + 'a"b'.encode().hex(), 'letters'),
                          ('set colour=1', 'unknown'), ('set', 'nothing'), ('jump', 'unknown')):
            with self.assertRaisesRegex(board.BoardError, why):
                board.ask(self.tty, line)
        # a line with one bad value saves none of it
        with self.assertRaises(board.BoardError):
            board.ask(self.tty, 'set mtype=77 port=0')
        self.assertEqual(board.board_info(self.tty)['mtype'], 5101)

    def test_forget(self):
        board.board_set(self.tty, {'wifi': 'net', 'router': '127.0.0.1', 'port': self.port})
        self.until('router')
        board.ask(self.tty, 'forget', again=False)
        self.assertEqual(self.until('new')['wifi'], '')

    def test_runumm_board(self):
        def run(*words, stdin=''):
            r = subprocess.run([sys.executable, str(ROOT / 'umm_ctl.py'), *words], cwd=ROOT, env=self.env,
                               input=stdin, capture_output=True, text=True, timeout=30)
            return r.returncode, r.stdout + r.stderr
        code, said = run('board')
        self.assertEqual(code, 0, said)
        self.assertIn('not set up yet', said)
        code, said = run('--json', 'board', 'set', '--port', self.tty, '--stdin',
                         stdin=json.dumps({'wifi': 'net', 'password': 'topsecret9', 'name': 'Attic'}))
        self.assertEqual((code, json.loads(said)), (0, {'saved': True}))
        code, said = run('--json', 'board', 'set', '--port', self.tty, '--stdin', stdin='{"mtype": 0}')
        self.assertEqual(code, 1)
        self.assertIn('mtype', json.loads(said)['error'])
        code, said = run('board', 'set', '--port', '/dev/null', '--name', 'x')
        self.assertEqual(code, 1)
        self.assertIn('is not there', said)

    def test_the_manager(self):
        import umm_manager
        rn = umm_manager.Runumm(ROOT, python=sys.executable)
        seen = []
        real = subprocess.run
        with mock.patch.object(umm_manager.subprocess, 'run',
                               side_effect=lambda cmd, **k: (seen.append(cmd), real(cmd, **k))[1]):
            d = rn.boards()
            self.assertEqual(d['boards'][0]['state'], 'new')
            self.assertGreater(d['free_mtype'], 5101)          # EspSwitch's own is not free here
            self.assertEqual(rn.board_set(self.tty, {'wifi': 'net', 'password': 'topsecret9'}), {'saved': True})
        self.assertNotIn('topsecret9', str(seen))               # not where ps shows it
        with self.assertRaises(ValueError):
            rn.board_set(self.tty, {'mtype': 0})
        for bad in ('', '--x'):
            with self.assertRaises(ValueError):
                rn.board_set(bad, {'name': 'x'})


if __name__ == '__main__':
    unittest.main()
