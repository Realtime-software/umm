"""
The ESP32 Switch agent (examples/esp32), built for this machine with
simulated pins: the same switch logic the board runs, tested against a
router - commands, status, flashing, refusals, the tank pump relayed to it,
and losing the router and finding it again.

    python3 -m unittest tests.test_esp32_switch -v

Skipped if there is no C compiler.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.agent import UMMAgent                       # noqa: E402
from umm.core.tlv import decode_all                  # noqa: E402
from umm.tools import send                           # noqa: E402
from umm.types.builtin import IntType, BoolType      # noqa: E402
from router_procs import free_port                   # noqa: E402
from test_ruby_agent import wait_listening           # noqa: E402

HOST_DIR = ROOT / 'examples' / 'esp32' / 'host'
BINARY = HOST_DIR / 'esp_switch'
MT = 5101
I, B = IntType(), BoolType()


def build() -> bool:
    if not (shutil.which('cc') or shutil.which('gcc')):
        return False
    r = subprocess.run(['make', '-C', str(HOST_DIR), '-s'], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stdout + r.stderr)
    return BINARY.exists()


HAVE = build()


@unittest.skipUnless(HAVE, "no C compiler")
class EspSwitchTest(unittest.TestCase):

    def setUp(self):
        self.port = free_port()
        self.router = self.start_router()
        self.procs = []

    def tearDown(self):
        for p in self.procs + [self.router]:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
            if p.stdout:
                p.stdout.close()

    def start_router(self):
        p = subprocess.Popen([sys.executable, '-m', 'umm.router', '--port', str(self.port)],
                             cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertTrue(wait_listening(self.port), "router did not start")
        return p

    def start_switch(self, *extra):
        p = subprocess.Popen([str(BINARY), '--router', '127.0.0.1', '--port', str(self.port),
                              '--pins', '26,20,21', '--retry', '0.5', *extra],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.procs.append(p)
        lines = []
        threading.Thread(target=lambda: [lines.append(ln) for ln in p.stdout],
                         daemon=True).start()
        self.lines = lines
        self.assertTrue(self.until(lambda: any('Connected' in ln for ln in lines)),
                        ''.join(lines))
        self.assertIn('3 switch(es) on GPIO 26, 20, 21 (simulated); all off', lines[0])
        return p

    @staticmethod
    def until(cond, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if cond():
                return True
            time.sleep(0.05)
        return False

    def watch(self, times=None):
        states = []

        def got(m):
            states.append(tuple((t.type_id, t.meta, t.value) for t in decode_all(m.tdata.value)))
            if times is not None:
                times.append(time.monotonic())
        agent = UMMAgent(host='127.0.0.1', port=self.port, process_name='EspTest')
        agent.connect()
        self.addCleanup(agent.disconnect)
        agent.register(mtype=MT, subtype=102, callback=got)
        time.sleep(0.5)
        return agent, states

    @staticmethod
    def decoded(states):
        return [(I.unpack(s[0][2]), B.unpack(s[1][2]), s[1][1]) for s in states]

    def settle(self, states, n):
        self.until(lambda: len(states) >= n)
        time.sleep(0.3)

    def out(self):
        return ''.join(self.lines)

    def test_commands_and_status(self):
        self.start_switch()
        agent, states = self.watch()
        agent.send(mtype=MT, subtype=103)                           # all three, all off
        time.sleep(0.3)
        for n, on in [(1, True), (1, True), (2, True), (1, False), (7, True)]:
            agent.send(mtype=MT, subtype=101, tlvs=[I.make_tlv(n, meta=4), B.make_tlv(on)])
            time.sleep(0.2)
        agent.send(mtype=MT, subtype=103, tlvs=[I.make_tlv(2, meta=4)])
        self.settle(states, 7)
        self.assertEqual(self.decoded(states),
                         [(0, False, 100), (1, False, 100), (2, False, 100),
                          (1, True, 100), (2, True, 100), (1, False, 100), (2, True, 100)])
        self.assertIn('[SWITCH 1] GPIO20 ON (simulated)', self.out())
        self.assertIn('No switch 7', self.out())

    def test_flash_count_without_drift(self):
        self.start_switch()
        times = []
        agent, states = self.watch(times)
        agent.send(mtype=MT, subtype=104, tlvs=[I.make_tlv(n) for n in (1, 150, 100, 3)])
        self.settle(states, 6)
        self.assertEqual(self.decoded(states), [(1, True, 100), (1, False, 100)] * 3)
        gaps = [b - a for a, b in zip(times, times[1:])]
        for gap, want in zip(gaps, [0.15, 0.10] * 3):
            self.assertAlmostEqual(gap, want, delta=0.06, msg=gaps)
        self.assertAlmostEqual(times[-1] - times[0], 0.65, delta=0.06, msg=gaps)

    def test_command_stops_a_flash_and_refusals(self):
        self.start_switch()
        agent, states = self.watch()
        agent.send(mtype=MT, subtype=104, tlvs=[I.make_tlv(n) for n in (0, 100, 100)])
        time.sleep(0.45)
        agent.send(mtype=MT, subtype=101, tlvs=[I.make_tlv(0, meta=4), B.make_tlv(True)])
        time.sleep(0.5)
        self.assertEqual(self.decoded(states)[-1][:2], (0, True))
        n = len(states)
        time.sleep(0.4)
        self.assertEqual(len(states), n, "still flashing after a SwitchCommand")
        for ints in ((0, 20, 100), (9, 100, 100), (0, 100)):
            agent.send(mtype=MT, subtype=104, tlvs=[I.make_tlv(v) for v in ints])
        agent.send(mtype=MT, subtype=101, tlvs=[I.make_tlv(0)])     # no Bool
        time.sleep(0.5)
        self.assertEqual(len(states), n)
        out = self.out()
        self.assertIn('Flashing 100 ms on, 100 ms off, until stopped', out)
        self.assertIn('at least 50 ms', out)
        self.assertIn('No switch 9', out)
        self.assertIn('needs Int(switch) Int(on-ms) Int(off-ms)', out)
        self.assertIn('needs Int(switch) and Bool', out)

    def test_index_wins_over_fields_in_front(self):
        self.start_switch()
        agent, states = self.watch()
        front = [I.make_tlv(1, meta=1001), I.make_tlv(1, meta=1002)]
        agent.send(mtype=MT, subtype=101,
                   tlvs=front + [I.make_tlv(0, meta=4), B.make_tlv(True)])
        self.settle(states, 1)
        agent.send(mtype=MT, subtype=104,
                   tlvs=front + [I.make_tlv(2, meta=4)] + [I.make_tlv(n) for n in (100, 100, 1)])
        self.settle(states, 3)
        self.assertEqual(self.decoded(states),
                         [(0, True, 100), (2, True, 100), (2, False, 100)])

    def test_tank_pump_relayed_to_it(self):
        self.procs.append(subprocess.Popen(
            [sys.executable, '-m', 'umm.modules.relay', '--router', '127.0.0.1',
             '--port', str(self.port)], cwd=ROOT,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.start_switch()
        agent, states = self.watch()
        time.sleep(1.0)
        agent.send(mtype=21, subtype=101, tlvs=send.parse_message(
            f'21,101 Msg{{5001,101 Int[index] 0}} Msg{{{MT},101 Int[index] 2}}')[2])
        time.sleep(0.5)
        agent.send(mtype=5001, subtype=101, tlvs=[I.make_tlv(0, meta=4), B.make_tlv(True, meta=4)])
        self.settle(states, 1)
        self.assertEqual(self.decoded(states), [(2, True, 100)])

    def test_router_lost_and_found_again(self):
        self.start_switch()
        agent = UMMAgent(host='127.0.0.1', port=self.port, process_name='EspTest')
        agent.connect()
        agent.send(mtype=MT, subtype=101, tlvs=[I.make_tlv(0, meta=4), B.make_tlv(True)])
        self.assertTrue(self.until(lambda: 'GPIO26 ON' in self.out()))
        agent.disconnect()
        self.router.terminate()
        self.router.wait()
        self.assertTrue(self.until(lambda: 'Lost the router; all off' in self.out()), self.out())
        self.assertTrue(self.until(lambda: 'Cannot reach the router' in self.out()))
        self.router = self.start_router()
        self.assertTrue(self.until(lambda: self.out().count('Connected') == 2, 10), self.out())
        agent2, states = self.watch()
        agent2.send(mtype=MT, subtype=103, tlvs=[I.make_tlv(0, meta=4)])
        self.settle(states, 1)
        self.assertEqual(self.decoded(states), [(0, False, 100)])  # turned off when lost

    def test_stops_cleanly(self):
        p = self.start_switch()
        p.terminate()
        self.assertEqual(p.wait(timeout=5), 0)

    def test_bad_pins_refused(self):
        r = subprocess.run([str(BINARY), '--pins', '4,4'], capture_output=True, text=True,
                           timeout=10)
        self.assertEqual(r.returncode, 2)
        self.assertIn('each GPIO number once', r.stdout)


if __name__ == '__main__':
    unittest.main()
