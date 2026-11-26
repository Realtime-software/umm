"""
The Ruby pump agent (examples/tankLevel/pump.rb) works on both routers.

    python3 -m unittest tests.test_ruby_agent -v

pump.rb uses umm-ruby/umm.rb, which speaks the wire format directly with no
UMM library, so this checks that an agent written from Volume 2 alone
interoperates with Python agents. Skipped when Ruby is not installed; the C
router case is skipped when it has not been built (make -C umm-c).
"""

from __future__ import annotations

import shutil
import socket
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

RUBY = shutil.which('ruby')
C_ROUTER = ROOT / 'umm-c' / 'build' / 'umm_router_bin'
PUMP = ROOT / 'examples' / 'tankLevel' / 'pump.rb'


from router_procs import free_port            # noqa: E402,F401  (re-exported)


def wait_listening(port: int, timeout: float = 10) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(('127.0.0.1', port), 0.3):
                return True
        except OSError:
            time.sleep(0.1)
    return False


@unittest.skipUnless(RUBY, "ruby is not installed")
class RubyPumpTest(unittest.TestCase):

    def run_pump(self, router_cmd: list) -> None:
        port = free_port()
        procs = []
        try:
            procs.append(subprocess.Popen(router_cmd + ['--port', str(port)], cwd=ROOT,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            self.assertTrue(wait_listening(port), "router did not start")
            pump = subprocess.Popen([RUBY, str(PUMP), '--router', '127.0.0.1', '--port', str(port)],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            procs.append(pump)

            echoes = []
            agent = UMMAgent(host='127.0.0.1', port=port, process_name='RubyPumpTest')
            agent.connect()
            try:
                agent.register(mtype=5001, subtype=102, callback=lambda m: echoes.append(
                    [(t.type_id, t.meta, t.value) for t in decode_all(m.tdata.value)]))
                time.sleep(1.0)             # let the pump attach and subscribe
                i, b = IntType(), BoolType()
                for tank, on in [(0, True), (0, True), (3, True), (0, False)]:
                    agent.send(mtype=5001, subtype=101,
                               tlvs=[i.make_tlv(tank, meta=4), b.make_tlv(on)])
                    time.sleep(0.2)
                # status requests: every tank, then one it has never seen
                agent.send(mtype=5001, subtype=103)
                time.sleep(0.2)
                agent.send(mtype=5001, subtype=103, tlvs=[i.make_tlv(7, meta=4)])
                deadline = time.time() + 5
                while len(echoes) < 6 and time.time() < deadline:
                    time.sleep(0.1)
            finally:
                agent.disconnect()

            # the duplicate (0, True) is ignored, so three echoes; then the
            # status replies: tanks 0 and 3 in order, and tank 7, never started, off
            got = [(i.unpack(f[0][2]), b.unpack(f[1][2]), f[0][1], f[1][1]) for f in echoes]
            self.assertEqual(got, [(0, True, 4, 4), (3, True, 4, 4), (0, False, 4, 4),
                                   (0, False, 4, 4), (3, True, 4, 4), (7, False, 4, 4)])

            pump.terminate()                # SIGTERM: detaches and exits
            out, _ = pump.communicate(timeout=5)
            self.assertIn('attached', out)
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait()

    def test_python_router(self):
        self.run_pump([sys.executable, '-m', 'umm.router'])

    @unittest.skipUnless(C_ROUTER.exists(), "C router not built (make -C umm-c)")
    def test_c_router(self):
        self.run_pump([str(C_ROUTER)])


if __name__ == '__main__':
    unittest.main()
