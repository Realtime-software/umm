"""
The railway example (examples/railway): train controllers that hear only
their own train, the layout's detectors, block signalling and the level
crossing made of relay rules, and the emergency stop.

    python3 -m unittest tests.test_railway -v
"""

from __future__ import annotations

import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.agent import UMMAgent                       # noqa: E402
from umm.core.tlv import decode_all                  # noqa: E402
from umm.types.builtin import IntType, BoolType, FloatType   # noqa: E402
from umm.tools import send                           # noqa: E402
from router_procs import free_port                   # noqa: E402
from test_ruby_agent import wait_listening           # noqa: E402

I, B, F = IntType(), BoolType(), FloatType()

RULES = [
    'Relay,RelayRequest Msg{5400,101} Msg{5401,101 Bool true}',
    'Relay,RelayRequest Msg{5400,102} Msg{5401,101 Bool false}',
    'Relay,RelayRequest Msg{5400,101 Int[index] 1} Msg{5402,104 Int[index] 0 Int 400 Int 400}',
    'Relay,RelayRequest Msg{5400,101 Int[index] 1} Msg{5402,101 Int[index] 1 Bool true}',
    'Relay,RelayRequest Msg{5400,102 Int[index] 1} Msg{5402,101 Int[index] 0 Bool false}',
    'Relay,RelayRequest Msg{5400,102 Int[index] 1} Msg{5402,101 Int[index] 1 Bool false}',
    'Relay,RelayRequest Msg{5420,101} Msg{5410,101 Int[index] 1 Int 0}',
    'Relay,RelayRequest Msg{5420,101} Msg{5410,101 Int[index] 2 Int 0}',
]


class RailwayTest(unittest.TestCase):

    def setUp(self):
        self.port = free_port()
        self.procs = []
        self.start('umm.router', '--port', str(self.port))
        self.assertTrue(wait_listening(self.port), "router did not start")

    def tearDown(self):
        for p in reversed(self.procs):
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()

    def start(self, module, *args):
        extra = [] if module == 'umm.router' else ['--router', '127.0.0.1', '--port', str(self.port)]
        p = subprocess.Popen([sys.executable, '-m', module, *extra, *args], cwd=ROOT,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        return p

    def watcher(self, *subs):
        got = []
        agent = UMMAgent(host='127.0.0.1', port=self.port, process_name='RailwayTest')
        agent.connect()
        self.addCleanup(agent.disconnect)
        for mtype, subtype in subs:
            agent.register(mtype=mtype, subtype=subtype,
                           callback=lambda m: got.append((m.mtype, m.subtype, decode_all(m.tdata.value)
                                                          if m.tdata.value else [])))
        time.sleep(0.5)
        return agent, got

    @staticmethod
    def send(agent, line):
        mtype, subtype, tlvs = send.parse_message(line)
        agent.send(mtype=mtype, subtype=subtype, tlvs=tlvs)

    def test_each_controller_hears_only_its_train(self):
        self.start('examples.railway.train', '--train', '1', '--name', 'Train1')
        self.start('examples.railway.train', '--train', '2', '--name', 'Train2')
        time.sleep(1.0)
        agent, got = self.watcher((5410, 102))
        self.send(agent, 'Train,101 Int[index] 2 Int 40')
        self.send(agent, 'Train,101 Int[index] 1 Int 150')          # capped at 100
        time.sleep(0.8)
        states = sorted((I.unpack(t[0].value), I.unpack(t[1].value)) for _, _, t in got)
        self.assertEqual(states, [(1, 100), (2, 40)])

    def test_signals_hold_a_train_and_the_crossing_works(self):
        self.start('umm.modules.relay')
        self.start('examples.gpio.switch', '--type', '5401', '--name', 'Signals',
                   '--pins', '1,2,3,4,5,6', '--simulate')
        self.start('examples.gpio.switch', '--type', '5402', '--name', 'Crossing',
                   '--pins', '7,8', '--simulate')
        self.start('examples.railway.train', '--train', '1', '--name', 'Train1')
        self.start('examples.railway.train', '--train', '2', '--name', 'Train2')
        time.sleep(1.0)
        agent, got = self.watcher((5400, 101), (5400, 102), (5400, 105), (5402, 102), (5410, 102))
        for line in RULES:
            self.send(agent, line)
        time.sleep(0.5)
        self.start('examples.railway.layout', '--report', '0.2')
        time.sleep(1.0)
        self.send(agent, 'Train,101 Int[index] 1 Int 100')           # train 2 stays at section 3
        time.sleep(11)                                               # long enough to reach it

        entered = [I.unpack(t[0].value) for mt, st, t in got
                   if (mt, st) == (5400, 101) and I.unpack(t[1].value) == 1]
        self.assertEqual(entered[-2:], [1, 2], entered)              # into 1 and 2, not 3
        last = [F.unpack(t[1].value) for mt, st, t in got
                if (mt, st) == (5400, 105) and I.unpack(t[0].value) == 1][-1]
        self.assertTrue(280 <= last < 300, last)                     # waiting at signal 3
        barrier = [B.unpack(t[1].value) for mt, st, t in got
                   if (mt, st) == (5402, 102) and I.unpack(t[0].value) == 1]
        self.assertEqual(barrier, [True, False])                     # down for section 1, then up
        lamps = [B.unpack(t[1].value) for mt, st, t in got
                 if (mt, st) == (5402, 102) and I.unpack(t[0].value) == 0]
        self.assertGreaterEqual(lamps.count(True), 2)                # it flashed

        del got[:]
        self.send(agent, 'Train,101 Int[index] 2 Int 60')
        time.sleep(0.5)
        self.send(agent, 'Railway,EmergencyStop')
        time.sleep(0.8)
        stopped = sorted(I.unpack(t[0].value) for mt, st, t in got
                         if (mt, st) == (5410, 102) and I.unpack(t[1].value) == 0)
        self.assertEqual(stopped, [1, 2], got)                       # one message, both trains


if __name__ == '__main__':
    unittest.main()
