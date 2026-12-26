"""
U running programs again: the restart line, and AtStart (whenever U starts).
Through a router, with a copy of examples/u whose programs folder is a
temporary one.

    python3 -m unittest tests.test_u_restart -v

- on-failure: an error runs it again after the seconds given, with fresh
  variables; on halt runs first, and restarting says it will run again.
- Halt ends it for good, also while it waits to run again; so does stop.
- always: also after its last line.
- Five restarts for errors in a minute, and it is given up.
- AtStart: run when U is first told, waiting for Arith and Text; a second
  one, or Bool[run] false, only notes them; Status gives the list.
"""

import os
import shutil
import subprocess
import sys
import tempfile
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

FILE = 1131
PROGRAMS = {
    # tells 7000,1 when it runs, and in on halt whether it will run again;
    # 7000,5 is an error, 7000,6 is stop
    'watcher': 'restart on-failure 1\nuses ignore 7000\nInt[n] = 0\n'
               'on halt\n  send 7000,2 restarting\nend\n'
               'on 7000,5\n  n = n + 1\n  Int[x] = "text"\nend\non 7000,6\n  stop\nend\n'
               'send 7000,1 n\n',
    'slow': 'restart on-failure 30\nuses ignore 7000\nsend 7000,1 1\nInt[x] = "text"\n',
    'again': 'restart always 1\nuses ignore 7000\nsend 7000,1 1 + 1\n',
    'bad': 'restart on-failure 1\nuses ignore 7000\nsend 7000,1 1\nInt[x] = "text"\n',
}


class Restart(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # examples/u runs programs from folders beside it, so a copy of it
        shutil.copytree(ROOT / 'examples' / 'u', self.tmp / 'examples' / 'u',
                        ignore=shutil.ignore_patterns('__pycache__'))
        (self.tmp / 'programs').mkdir()
        for name, text in PROGRAMS.items():
            (self.tmp / 'programs' / f'{name}.u').write_text(text)
        self.port = free_port()
        self.procs = []
        self.addCleanup(self.stop)
        self.start('-m', 'umm.router')
        time.sleep(1)
        self.a = UMMAgent(host='localhost', port=self.port, process_name='Test', agent_mtype=7000)
        self.assertTrue(self.a.connect())
        self.ran, self.ends, self.u = [], [], []
        self.a.register(7000, 1, lambda m: self.ran.append(self.values(m)[0]), channel=0)
        self.a.register(7000, 2, lambda m: self.ends.append(self.values(m)[0]), channel=0)
        self.a.register(6030, 0, lambda m: self.u.append((m.subtype, self.values(m), self.metas(m))), channel=0)

    @staticmethod
    def values(msg):
        return [value_of(t)[1] for t in (decode_all(msg.tdata.value) if msg.tdata.value else [])]

    @staticmethod
    def metas(msg):
        return [(t.meta, value_of(t)[1]) for t in (decode_all(msg.tdata.value) if msg.tdata.value else [])]

    def start(self, *a):
        env = dict(os.environ, UMM_RESTRICTED_MODE='OPEN', PYTHONPATH=str(ROOT))
        env.pop('UMM_ROUTER', None)
        p = subprocess.Popen([sys.executable, *a, '--port', str(self.port)], cwd=ROOT, env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        return p

    def operators(self):
        for name in ('arith', 'text'):
            self.start(str(self.tmp / 'examples' / 'u' / f'{name}.py'))

    def interpreter(self):
        p = self.start(str(self.tmp / 'examples' / 'u' / 'u.py'))

        def up():
            self.a.send(6030, 115, [])
            return wait_until(lambda: self.got(116), 0.5)
        self.assertTrue(wait_until(up, 20))
        del self.u[:]
        return p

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
        return [v for st, v, _ in self.u if st == subtype]

    def tell(self, subtype, *names, more=()):
        self.a.send(6030, subtype, [tlv('Char', n, FILE) for n in names] + list(more))

    def status(self):
        n = len(self.got(116))
        self.tell(115)
        self.assertTrue(wait_until(lambda: len(self.got(116)) > n, 5))
        metas = [m for st, _, m in self.u if st == 116][-1]
        return {k: [Path(v).stem for meta, v in metas if meta == num and v]
                for k, num in (('running', FILE), ('watching', 600006), ('at', 600007), ('again', 600008))}

    def test_on_failure_halt_and_stop(self):
        self.operators()
        self.interpreter()
        self.tell(111, 'watcher')
        self.assertTrue(wait_until(lambda: self.got(105), 15))
        t = time.monotonic()
        self.a.send(7000, 5, [])
        self.assertTrue(wait_until(lambda: len(self.got(105)) == 2, 10))
        self.assertGreater(time.monotonic() - t, 1.0)
        self.assertEqual(self.ends, [True])
        self.assertEqual(self.ran, [0, 0])                      # fresh variables
        self.assertIn('stopped, line 9', self.got(106)[0][1])
        self.assertEqual((self.got(102), self.got(103)), ([], []))     # it has not ended
        self.tell(113, 'watcher')
        self.assertTrue(wait_until(lambda: self.got(102), 5))
        self.assertEqual(self.ends, [True, False])
        # and stop
        self.tell(111, 'watcher')
        self.assertTrue(wait_until(lambda: len(self.got(105)) == 3, 5))
        self.a.send(7000, 6, [])
        self.assertTrue(wait_until(lambda: len(self.got(102)) == 2, 5))
        time.sleep(1.5)
        self.assertEqual(len(self.ran), 3)
        self.assertEqual(self.status()['watching'], [])

    def test_halted_while_it_waits(self):
        self.operators()
        self.interpreter()
        self.tell(111, 'slow')
        self.assertTrue(wait_until(lambda: self.got(106), 15))
        self.assertEqual(self.got(106)[0][2], 30)
        self.assertEqual(self.status()['again'], ['slow'])
        self.tell(113, 'slow')
        self.assertTrue(wait_until(lambda: self.got(114) and self.got(102), 5))
        self.assertEqual(self.status()['again'], [])

    def test_always_and_giving_up(self):
        self.operators()
        self.interpreter()
        self.tell(111, 'again', 'bad')
        self.assertTrue(wait_until(lambda: self.got(103), 25))
        self.assertIn('given up after 5 restarts', self.got(103)[0][1])
        self.assertEqual(self.ran.count(1), 6)
        self.assertGreater(self.ran.count(2), 4)                # not counted: no errors
        self.tell(113, 'again')
        self.assertTrue(wait_until(lambda: self.got(102), 5))

    def test_at_start(self):
        u = self.interpreter()                                  # before Arith and Text
        self.tell(117, 'watcher', 'again', 'no-such')
        self.assertTrue(wait_until(lambda: self.got(118), 5))
        time.sleep(1.5)
        self.assertEqual(self.got(101), [])                     # waiting for them
        self.operators()
        self.assertTrue(wait_until(lambda: self.got(105) and 2 in self.ran, 15))
        self.assertEqual(self.status()['at'], ['watcher', 'again', 'no-such'])
        self.tell(113, 'watcher')
        self.assertTrue(wait_until(lambda: self.got(114), 5))
        self.tell(117, 'watcher')                               # the router came back, say
        time.sleep(1.5)
        s = self.status()
        self.assertEqual((s['at'], s['watching']), (['watcher'], []))
        u.terminate()
        u.wait(10)
        del self.u[:]
        self.interpreter()
        self.tell(117, 'watcher', more=[tlv('Bool', False, 600010)])
        time.sleep(1.5)
        s = self.status()
        self.assertEqual((s['at'], s['watching']), (['watcher'], []))


if __name__ == '__main__':
    unittest.main()
