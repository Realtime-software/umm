"""
The Switch agent (examples/gpio/switch.py): commands, states, status
requests, and the tank pump driving switch 0 through the relay.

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

    def watch(self):
        states = []
        agent = UMMAgent(host='127.0.0.1', port=self.port, process_name='SwitchTest')
        agent.connect()
        self.addCleanup(agent.disconnect)
        agent.register(mtype=5100, subtype=102, callback=lambda m: states.append(
            tuple((t.type_id, t.meta, t.value) for t in decode_all(m.tdata.value))))
        time.sleep(0.5)
        return agent, states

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

    def test_pump_commands_relayed_to_switch_0(self):
        self.procs.append(subprocess.Popen(
            [sys.executable, '-m', 'umm.modules.relay', '--router', '127.0.0.1',
             '--port', str(self.port)], cwd=ROOT,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        self.start_switch('--simulate')
        agent, states = self.watch()
        time.sleep(1.0)                                              # relay attached
        agent.send(mtype=21, subtype=101, tlvs=[
            I.make_tlv(5001, meta=9), I.make_tlv(101, meta=10), I.make_tlv(5100, meta=12)])
        time.sleep(0.5)
        agent.send(mtype=5001, subtype=101, tlvs=[I.make_tlv(0, meta=4), B.make_tlv(True, meta=4)])
        self.wait_for(states, 1)
        self.assertEqual(self.decoded(states), [(0, True, 100)])

    def test_bad_pins_refused(self):
        r = subprocess.run([sys.executable, '-m', 'examples.gpio.switch', '--port', str(self.port),
                            '--pins', '26,26', '--simulate'], cwd=ROOT,
                           capture_output=True, text=True, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('each GPIO number once', r.stderr)


if __name__ == '__main__':
    unittest.main()
