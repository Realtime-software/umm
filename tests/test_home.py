"""
The home example (examples/home): the aircon, the simulated room and its
thermometer, the two relay rules that make a thermostat, and the switch agent
on its own mtype as the lights.

    python3 -m unittest tests.test_home -v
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
from umm.core.meta import BOOL_META_ON, FLOAT_META_TEMPERATURE   # noqa: E402
from umm.types.builtin import IntType, BoolType, FloatType       # noqa: E402
from umm.tools import send                           # noqa: E402
from router_procs import free_port                   # noqa: E402
from test_ruby_agent import wait_listening           # noqa: E402

I, B, F = IntType(), BoolType(), FloatType()


class HomeTest(unittest.TestCase):

    def setUp(self):
        self.port = free_port()
        self.procs = []
        self.start('umm.router', '--port', str(self.port), quiet=True)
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

    def start(self, module, *args, quiet=False):
        extra = [] if module == 'umm.router' else ['--router', '127.0.0.1', '--port', str(self.port)]
        p = subprocess.Popen([sys.executable, '-m', module, *extra, *args], cwd=ROOT,
                             stdout=subprocess.DEVNULL if quiet else subprocess.PIPE,
                             stderr=subprocess.DEVNULL if quiet else subprocess.STDOUT, text=True)
        self.procs.append(p)
        return p

    def watcher(self, *subs):
        got = []
        agent = UMMAgent(host='127.0.0.1', port=self.port, process_name='HomeTest')
        agent.connect()
        self.addCleanup(agent.disconnect)
        for mtype, subtype in subs:
            agent.register(mtype=mtype, subtype=subtype,
                           callback=lambda m: got.append((m.mtype, m.subtype, decode_all(m.tdata.value)
                                                          if m.tdata.value else [])))
        time.sleep(0.5)
        return agent, got

    def test_aircon_commands_and_status(self):
        aircon = self.start('examples.home.aircon')
        self.assertIn('Aircon (mtype 5200, simulated): off', aircon.stdout.readline())
        agent, got = self.watcher((5200, 102))
        for on in (True, True, False):                     # the repeat changes nothing
            agent.send(mtype=5200, subtype=101, tlvs=[I.make_tlv(0), F.make_tlv(26.5), B.make_tlv(on)])
            time.sleep(0.2)
        agent.send(mtype=5200, subtype=103)
        time.sleep(0.5)
        states = [(B.unpack(t[0].value), t[0].meta) for _, _, t in got]
        self.assertEqual(states, [(True, BOOL_META_ON), (False, BOOL_META_ON), (False, BOOL_META_ON)])

    def test_thermostat_from_two_relays(self):
        self.start('umm.modules.relay', quiet=True)
        self.start('examples.home.aircon', quiet=True)
        time.sleep(1.0)
        agent, got = self.watcher((5200, 102), (5210, 102))
        for line in ('Relay,RelayRequest Msg{5210,102 Float[temperature] >= 26} Msg{5200,101 Bool true}',
                     'Relay,RelayRequest Msg{5210,102 Float[temperature] <= 23} Msg{5200,101 Bool false}'):
            mtype, subtype, tlvs = send.parse_message(line)
            agent.send(mtype=mtype, subtype=subtype, tlvs=tlvs)
        time.sleep(0.5)
        self.start('examples.home.temperature', '--start', '25.0', '--every', '0.15',
                   '--rise', '0.5', '--cool', '0.5', quiet=True)
        deadline = time.time() + 15
        while time.time() < deadline:
            aircon = [B.unpack(t[0].value) for mt, _, t in got if mt == 5200]
            if aircon[:2] == [True, False]:
                break
            time.sleep(0.1)
        self.assertEqual(aircon[:2], [True, False], got)
        temps, on = [], False
        for mt, _, t in got:                         # each switch at its threshold
            if mt == 5210:
                temps.append((F.unpack(t[1].value), on))
                self.assertEqual(t[1].meta, FLOAT_META_TEMPERATURE)
            else:
                on = B.unpack(t[0].value)
        self.assertTrue(any(v >= 26 for v, _ in temps))
        self.assertTrue(all(v <= 26.6 for v, _ in temps), temps)
        self.assertTrue(all(v >= 22.4 for v, _ in temps), temps)

    def test_lights_on_their_own_mtype(self):
        lights = self.start('examples.gpio.switch', '--type', '5102', '--name', 'Lights',
                            '--pins', '1,2,3', '--simulate')
        self.assertIn('3 switch(es)', lights.stdout.readline())
        agent, got = self.watcher((5102, 102), (5100, 102))
        agent.send(mtype=5102, subtype=101, tlvs=[I.make_tlv(1, meta=4), B.make_tlv(True)])
        agent.send(mtype=5100, subtype=101, tlvs=[I.make_tlv(2, meta=4), B.make_tlv(True)])
        time.sleep(0.6)
        self.assertEqual([(mt, I.unpack(t[0].value), B.unpack(t[1].value)) for mt, _, t in got],
                         [(5102, 1, True)])

    def test_goodnight_scene(self):
        self.start('umm.modules.relay', quiet=True)
        self.start('examples.home.aircon', quiet=True)
        self.start('examples.gpio.switch', '--type', '5102', '--name', 'Lights',
                   '--pins', '1,2,3', '--simulate', quiet=True)
        time.sleep(1.0)
        agent, got = self.watcher((5102, 102), (5200, 102))
        lines = [f'Relay,RelayRequest Msg{{5300,101}} Msg{{5102,101 Int[index] {n} Bool false}}'
                 for n in range(3)]
        lines.append('Relay,RelayRequest Msg{5300,101} Msg{5200,101 Bool false}')
        lines += [f'5102,101 Int {n} Bool true' for n in range(3)] + ['5200,101 Bool true']
        for line in lines:
            mtype, subtype, tlvs = send.parse_message(line)
            agent.send(mtype=mtype, subtype=subtype, tlvs=tlvs)
            time.sleep(0.1)
        time.sleep(0.5)
        del got[:]
        agent.send(mtype=5300, subtype=101)                  # one message: everything off
        time.sleep(1.0)
        lights = sorted((I.unpack(t[0].value), B.unpack(t[1].value)) for mt, _, t in got if mt == 5102)
        aircon = [B.unpack(t[0].value) for mt, _, t in got if mt == 5200]
        self.assertEqual(lights, [(0, False), (1, False), (2, False)])
        self.assertEqual(aircon, [False])


if __name__ == '__main__':
    unittest.main()
