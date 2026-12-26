"""
The chess demo's programs in U (examples/u/chess_lights.u, chess_speech.u),
through a router, with U, Arith and Text running.

    python3 -m unittest tests.test_u_chess -v

- The lights: the side that moved goes off; the other side's comes on at
  check and flashes at checkmate; a new game puts both off.
- Halt turns both off, and so does stopping U itself (on halt).
- The speech: White check, Black check, who has won, New game.
- chess: runs the other two, has the engines go; halting it halts them and
  stops the engines.
- A program that is running is not run again: two could not both be halted.
"""

import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT / 'examples' / 'u'))
from opbase import make as tlv, value_of  # noqa: E402
from router_procs import free_port, wait_until  # noqa: E402
from umm.agent import UMMAgent  # noqa: E402
from umm.core.tlv import decode_all  # noqa: E402


def values(msg):
    return [value_of(t)[1]
            for t in (decode_all(msg.tdata.value) if msg.tdata.value else [])]


def move(colour, status):
    """A MoveConfirmed as the chess rules agent sends it."""
    return [tlv('Char', 'd1h5', 2001), tlv('Char', 'Qh5+', 2002), tlv('Char', 'fen', 2003),
            tlv('Int', colour, 1001), tlv('Int', status, 1002), tlv('Int', 9, 1004), tlv('Int', 1, 1000)]


class ChessPrograms(unittest.TestCase):
    def setUp(self):
        self.port = free_port()
        self.procs = []
        env = dict(os.environ, UMM_RESTRICTED_MODE='OPEN')
        env.pop('UMM_ROUTER', None)
        start = lambda *a: self.procs.append(subprocess.Popen(
            [sys.executable, '-m', *a, '--port', str(self.port)], cwd=ROOT, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)) or self.procs[-1]
        self.addCleanup(self.stop)
        start('umm.router')
        time.sleep(1)
        # the speaker, as far as U can tell: it must not start a real one
        self.a = UMMAgent(host='localhost', port=self.port, process_name='Speaker', agent_mtype=24)
        self.assertTrue(self.a.connect())
        self.lights, self.said, self.u = [], [], []
        self.a.register(5100, 101, lambda m: self.lights.append(tuple(values(m))), channel=0)
        self.a.register(5100, 104, lambda m: self.lights.append(('flash', *values(m))), channel=0)
        self.a.register(24, 101, lambda m: self.said.append(values(m)[0]), channel=0)
        self.a.register(6030, 0, lambda m: self.u.append((m.subtype, values(m))), channel=0)
        start('examples.u.arith')
        start('examples.u.text')
        self.agent = start('examples.u.u')

    def stop(self):
        try:
            self.a.disconnect()
        except Exception:
            pass
        for p in reversed(self.procs):
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()

    def got(self, subtype):
        return [v for st, v in self.u if st == subtype]

    def run_program(self, name):
        def asked():
            self.a.send(6030, 111, [tlv('Char', name, 1131)])
            return wait_until(lambda: self.got(105) or self.got(103), 1)
        self.assertTrue(wait_until(asked, 20))
        self.assertTrue(self.got(105), self.u)
        time.sleep(0.2)
        del self.u[:]

    def test_lights(self):
        self.run_program('chess_lights')
        for sent, lights in ((move(0, 0), [(0, False)]),
                             (move(0, 1), [(0, False), (1, True)]),
                             (move(1, 0), [(1, False)]),
                             (move(1, 1), [(1, False), (0, True)]),
                             (move(0, 2), [(0, False), ('flash', 1, 300, 300)]),
                             (move(1, 2), [(1, False), ('flash', 0, 300, 300)]),
                             (None, [(0, False), (1, False)])):
            del self.lights[:]
            self.a.send(2000, 103 if sent else 105, sent)
            wait_until(lambda: len(self.lights) >= len(lights), 5)
            time.sleep(0.15)
            self.assertEqual(self.lights, lights)
        self.a.send(6030, 111, [tlv('Char', 'chess_lights', 1131)])
        self.assertTrue(wait_until(lambda: self.got(100), 5))
        self.assertIn('already running', self.got(100)[0][1])
        del self.lights[:]
        self.a.send(6030, 113, [tlv('Char', 'chess_lights', 1131)])
        self.assertTrue(wait_until(lambda: self.got(102), 5))        # Finished: after on halt
        self.assertTrue(wait_until(lambda: len(self.lights) == 2, 2))
        self.assertEqual(self.lights, [(0, False), (1, False)])
        # it can be run again; and stopping U itself puts them off too
        del self.u[:]
        self.run_program('chess_lights')
        del self.lights[:]
        if os.name == 'posix':
            self.agent.terminate()
            self.assertEqual(self.agent.wait(8), 0)
            self.assertTrue(wait_until(lambda: len(self.lights) == 2, 2))

    def test_chess_runs_the_others(self):
        for name, mt in (('ChessRules', 2000), ('ChessEngineB', 2002)):     # as if started
            a = UMMAgent(host='localhost', port=self.port, process_name=name, agent_mtype=mt)
            self.assertTrue(a.connect())
            self.addCleanup(a.disconnect)
        engine = []
        self.a.register(2002, 0, lambda m: engine.append(m.subtype), channel=0)
        def ready():
            self.a.send(6030, 115, [])
            return wait_until(lambda: self.got(116), 0.5)
        self.assertTrue(wait_until(ready, 15))
        self.a.send(6030, 111, [tlv('Char', 'chess', 1131)])
        if not wait_until(lambda: len(self.got(105)) == 3, 20):
            self.fail(self.u)
        self.assertEqual(sorted(v[0] for v in self.got(105)),
                         [str(Path('examples/u') / f'{n}.u') for n in ('chess', 'chess_lights', 'chess_speech')])
        self.assertEqual(engine, [101])
        self.a.send(2000, 103, move(1, 1))
        self.assertTrue(wait_until(lambda: self.said and len(self.lights) == 2, 5))
        self.assertEqual((self.said, self.lights), (['White check'], [(1, False), (0, True)]))
        del self.lights[:]
        self.a.send(6030, 113, [tlv('Char', 'chess', 1131)])
        self.assertTrue(wait_until(lambda: len(self.got(102)) == 3, 8), self.u)
        self.assertEqual(engine, [101, 102])
        self.assertTrue(wait_until(lambda: self.lights == [(0, False), (1, False)], 2))

    def test_speech(self):
        self.run_program('chess_speech')
        for sent, words in ((move(0, 0), None), (move(0, 1), 'Black check'), (move(1, 1), 'White check'),
                            (move(0, 2), 'Checkmate. White wins'), (move(1, 2), 'Checkmate. Black wins'),
                            (None, 'New game')):
            del self.said[:]
            self.a.send(2000, 103 if sent else 105, sent)
            wait_until(lambda: self.said, 5 if words else 0.5)
            self.assertEqual(self.said, [words] if words else [])


if __name__ == '__main__':
    unittest.main()
