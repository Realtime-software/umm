"""
The tank demo's Python pump (examples/tankLevel/pump.py): commands, duplicates
and the PumpStatus request (5001,103) that a GUI sends when it starts.

    python3 -m unittest tests.test_pump_agent -v

The Ruby and Rust pumps have the same test in test_ruby_agent and test_rust_agent.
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
from umm.types.builtin import IntType, BoolType      # noqa: E402
from router_procs import free_port                   # noqa: E402
from test_ruby_agent import wait_listening           # noqa: E402


class PythonPumpTest(unittest.TestCase):

    def test_commands_and_status(self):
        port = free_port()
        procs = []
        try:
            procs.append(subprocess.Popen([sys.executable, '-m', 'umm.router', '--port', str(port)],
                                          cwd=ROOT, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL))
            self.assertTrue(wait_listening(port), "router did not start")
            pump = subprocess.Popen([sys.executable, '-m', 'examples.tankLevel.pump',
                                     '--router', '127.0.0.1', '--port', str(port)],
                                    cwd=ROOT, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True)
            procs.append(pump)

            echoes = []
            agent = UMMAgent(host='127.0.0.1', port=port, process_name='PythonPumpTest')
            agent.connect()
            try:
                agent.register(mtype=5001, subtype=102, callback=lambda m: echoes.append(
                    [(t.type_id, t.meta, t.value) for t in decode_all(m.tdata.value)]))
                time.sleep(1.5)             # let the pump attach and subscribe
                i, b = IntType(), BoolType()
                agent.send(mtype=5001, subtype=103)          # nothing started yet: no reply
                time.sleep(0.2)
                for tank, on in [(0, True), (0, True), (3, True), (0, False)]:
                    agent.send(mtype=5001, subtype=101,
                               tlvs=[i.make_tlv(tank, meta=4), b.make_tlv(on)])
                    time.sleep(0.2)
                agent.send(mtype=5001, subtype=103)
                time.sleep(0.2)
                agent.send(mtype=5001, subtype=103, tlvs=[i.make_tlv(7, meta=4)])
                deadline = time.time() + 5
                while len(echoes) < 6 and time.time() < deadline:
                    time.sleep(0.1)
                time.sleep(0.3)             # nothing more should arrive
            finally:
                agent.disconnect()

            got = [(i.unpack(f[0][2]), b.unpack(f[1][2]), f[0][1], f[1][1]) for f in echoes]
            self.assertEqual(got, [(0, True, 4, 4), (3, True, 4, 4), (0, False, 4, 4),
                                   (0, False, 4, 4), (3, True, 4, 4), (7, False, 4, 4)])
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                p.communicate()


if __name__ == '__main__':
    unittest.main()
