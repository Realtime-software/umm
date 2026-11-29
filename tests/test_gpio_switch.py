"""
The Switch agent (examples/gpio/switch.py): commands, states, status
requests, flashing, and the tank pump driving switch 0 through the relay.

    python3 -m unittest tests.test_gpio_switch -v

It runs with --simulate everywhere.  Where gpiozero is installed it also
runs on gpiozero's mock pins (GPIOZERO_PIN_FACTORY=mock), which checks the
real pin code, active-low included, without hardware.
"""

from __future__ import annotations

import os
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
from umm.types.builtin import IntType, BoolType      # noqa: E402
from umm.tools import send                           # noqa: E402
from router_procs import free_port                   # noqa: E402
from test_ruby_agent import wait_listening           # noqa: E402

try:
    import gpiozero  # noqa: F401
    HAVE_GPIOZERO = True
except ImportError:
    HAVE_GPIOZERO = False

I, B = IntType(), BoolType()


class SwitchTest(unittest.TestCase):

    def setUp(self):
        self.port = free_port()
        self.procs = []
        self.procs.append(subprocess.Popen(
            [sys.executable, '-m', 'umm.router', '--port', str(self.port)], cwd=ROOT,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.assertTrue(wait_listening(self.port), "router did not start")

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
            if p.stdout and not p.stdout.closed:
                p.stdout.close()

    def start_switch(self, *extra, env=None):
        p = subprocess.Popen([sys.executable, '-m', 'examples.gpio.switch', '--router', '127.0.0.1',
                              '--port', str(self.port), '--pins', '26,20,21', *extra],
                             cwd=ROOT, env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        self.procs.append(p)
        line = p.stdout.readline()
        self.assertIn('3 switch(es)', line)
        return p

    def watch(self, times=None):
        states = []

        def got(m):
            states.append(tuple((t.type_id, t.meta, t.value) for t in decode_all(m.tdata.value)))
            if times is not None:
                times.append(time.monotonic())
        agent = UMMAgent(host='127.0.0.1', port=self.port, process_name='SwitchTest')
        agent.connect()
        self.addCleanup(agent.disconnect)
        agent.register(mtype=5100, subtype=102, callback=got)
        time.sleep(0.5)
        return agent, states

    def flash(self, agent, *ints):
        agent.send(mtype=5100, subtype=104, tlvs=[I.make_tlv(n) for n in ints])

    @staticmethod
    def decoded(states):
        return [(I.unpack(s[0][2]), B.unpack(s[1][2]), s[1][1]) for s in states]

    def wait_for(self, states, n):
        deadline = time.time() + 5
        while len(states) < n and time.time() < deadline:
            time.sleep(0.1)
        time.sleep(0.3)                      # and nothing more

    def run_commands(self, *extra, env=None):
        switch = self.start_switch(*extra, env=env)
        agent, states = self.watch()
        agent.send(mtype=5100, subtype=103)                         # all three, all off
        time.sleep(0.3)
        for n, on in [(1, True), (1, True), (2, True), (1, False), (7, True)]:
            agent.send(mtype=5100, subtype=101, tlvs=[I.make_tlv(n, meta=4), B.make_tlv(on)])
            time.sleep(0.2)
        agent.send(mtype=5100, subtype=103, tlvs=[I.make_tlv(2, meta=4)])
        self.wait_for(states, 7)
        # the repeated (1, on) changes nothing, and there is no switch 7
        self.assertEqual(self.decoded(states),
                         [(0, False, 100), (1, False, 100), (2, False, 100),
                          (1, True, 100), (2, True, 100), (1, False, 100), (2, True, 100)])
        switch.terminate()
        out, _ = switch.communicate(timeout=5)
        self.assertIn('[SWITCH 1] GPIO20 ON', out)
        self.assertIn('No switch 7', out)

    def test_simulated(self):
        self.run_commands('--simulate')

    @unittest.skipUnless(HAVE_GPIOZERO, "gpiozero is not installed")
    def test_gpiozero_mock_pins(self):
        self.run_commands('--active-low', env=dict(os.environ, GPIOZERO_PIN_FACTORY='mock'))

    def check_flash_count(self, *extra, env=None):
        self.start_switch(*extra, env=env)
        times = []
        agent, states = self.watch(times)
        self.flash(agent, 1, 150, 100, 3)              # 150 ms on, 100 ms off, three times
        self.wait_for(states, 6)
        self.assertEqual(self.decoded(states), [(1, True, 100), (1, False, 100)] * 3)
        gaps = [b - a for a, b in zip(times, times[1:])]
        for gap, want in zip(gaps, [0.15, 0.10] * 3):
            self.assertAlmostEqual(gap, want, delta=0.06, msg=gaps)
        # the edges are timed from when they were due, so the whole run is not stretched
        self.assertAlmostEqual(times[-1] - times[0], 0.65, delta=0.06, msg=gaps)

    def test_flash_count_simulated(self):
        self.check_flash_count('--simulate')

    @unittest.skipUnless(HAVE_GPIOZERO, "gpiozero is not installed")
    def test_flash_count_gpiozero_mock_pins(self):
        self.check_flash_count('--active-low', env=dict(os.environ, GPIOZERO_PIN_FACTORY='mock'))

    def test_command_stops_a_flash_and_a_new_flash_replaces_it(self):
        switch = self.start_switch('--simulate')
        agent, states = self.watch()
        self.flash(agent, 0, 100, 100)                 # until stopped
        time.sleep(0.45)
        agent.send(mtype=5100, subtype=101, tlvs=[I.make_tlv(0, meta=4), B.make_tlv(True)])
        time.sleep(0.6)
        seen = self.decoded(states)
        self.assertGreaterEqual(len(seen), 4)
        self.assertEqual(seen[-1][:2], (0, True), seen)       # stopped, left on as asked
        n = len(states)
        time.sleep(0.4)
        self.assertEqual(len(states), n)                      # and nothing more

        self.flash(agent, 2, 100, 100)
        time.sleep(0.25)
        self.flash(agent, 2, 100, 100, 1)                     # replaces the first
        time.sleep(0.6)
        self.assertEqual(self.decoded(states)[-1][:2], (2, False))
        n = len(states)
        time.sleep(0.4)
        self.assertEqual(len(states), n)

        self.flash(agent, 0, 20, 100)                         # too fast
        self.flash(agent, 9, 100, 100)                        # no switch 9
        self.flash(agent, 0, 100)                             # no off time
        time.sleep(0.4)
        self.assertEqual(len(states), n)
        switch.terminate()
        out, _ = switch.communicate(timeout=5)
        self.assertIn('Flashing 100 ms on, 100 ms off, until stopped', out)
        self.assertIn('at least 50 ms', out)
        self.assertIn('No switch 9', out)
        self.assertIn('needs Int(switch) Int(on-ms) Int(off-ms)', out)

    def test_pump_commands_relayed_to_switch_0(self):
        self.procs.append(subprocess.Popen(
            [sys.executable, '-m', 'umm.modules.relay', '--router', '127.0.0.1',
             '--port', str(self.port)], cwd=ROOT,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.start_switch('--simulate')
        agent, states = self.watch()
        time.sleep(1.0)                                              # relay attached
        agent.send(mtype=21, subtype=101, tlvs=send.parse_message(
            '21,101 Msg{5001,101} Msg{5100,101}')[2])
        time.sleep(0.5)
        agent.send(mtype=5001, subtype=101, tlvs=[I.make_tlv(0, meta=4), B.make_tlv(True, meta=4)])
        self.wait_for(states, 1)
        self.assertEqual(self.decoded(states), [(0, True, 100)])

    def test_index_wins_over_fields_in_front(self):
        # A relayed message keeps the caught message's fields in front (a chess
        # move's Int[colour] and Int[game-status]): Int[index] is the switch.
        self.start_switch('--simulate')
        agent, states = self.watch()
        front = [I.make_tlv(1, meta=1001), I.make_tlv(1, meta=1002)]
        agent.send(mtype=5100, subtype=101,
                   tlvs=front + [I.make_tlv(0, meta=4), B.make_tlv(True)])
        self.wait_for(states, 1)
        agent.send(mtype=5100, subtype=104,
                   tlvs=front + [I.make_tlv(2, meta=4)] + [I.make_tlv(n) for n in (100, 100, 1)])
        self.wait_for(states, 3)
        self.assertEqual(self.decoded(states),
                         [(0, True, 100), (2, True, 100), (2, False, 100)])

    def test_bad_pins_refused(self):
        r = subprocess.run([sys.executable, '-m', 'examples.gpio.switch', '--port', str(self.port),
                            '--pins', '26,26', '--simulate'], cwd=ROOT,
                           capture_output=True, text=True, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('each GPIO number once', r.stderr)



class SwitchMetaWordTest(unittest.TestCase):
    """SwitchState's Bool shows as Bool[on] without --project switch.conf."""

    def test_on_is_built_in(self):
        from umm.core.meta import meta_registry, BOOL_META_ON
        from umm.core.tlv import TLV_BOOL
        self.assertEqual(BOOL_META_ON, 100)
        self.assertEqual(meta_registry.name(TLV_BOOL, BOOL_META_ON), 'on')
        tlvs = send.parse_tlv_args(['Bool[on]', 'true'])
        self.assertEqual(tlvs[0].meta, BOOL_META_ON)


if __name__ == '__main__':
    unittest.main()
