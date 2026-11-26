"""
The Rust agent library (umm-rust) interoperates with Python agents.

    python3 -m unittest tests.test_rust_agent -v

umm-rust speaks the wire format directly with no UMM library, like the Ruby
agent. These tests build its examples with cargo, then check that:

- examples/pump.rs is a drop-in for the tank demo's pump, on both routers;
- examples/watch.rs receives through a bridge (a remote subscription).

Skipped when cargo is not installed (it is looked for on PATH and in
~/.cargo/bin); the C router case is skipped when it has not been built
(make -C umm-c).
"""

from __future__ import annotations

import os
import shutil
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

from test_ruby_agent import free_port, wait_listening  # noqa: E402

CARGO = shutil.which('cargo') or next(
    (p for p in [Path.home() / '.cargo' / 'bin' / 'cargo'] if p.exists()), None)
CRATE = ROOT / 'umm-rust'
EXAMPLES = CRATE / 'target' / 'release' / 'examples'
C_ROUTER = ROOT / 'umm-c' / 'build' / 'umm_router_bin'


def setUpModule():
    if not CARGO:
        return
    r = subprocess.run([str(CARGO), 'build', '--release', '--examples', '--quiet'],
                       cwd=CRATE, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError('cargo build failed:\n' + r.stderr)


def _kill(procs):
    for p in procs:
        if p.poll() is None:
            p.kill()
            p.wait()


@unittest.skipUnless(CARGO, "cargo is not installed")
class RustPumpTest(unittest.TestCase):

    def run_pump(self, router_cmd: list) -> None:
        port = free_port()
        procs = []
        try:
            procs.append(subprocess.Popen(router_cmd + ['--port', str(port)], cwd=ROOT,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            self.assertTrue(wait_listening(port), "router did not start")
            pump = subprocess.Popen([str(EXAMPLES / 'pump'), '--router', '127.0.0.1', '--port', str(port)],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            procs.append(pump)

            echoes = []
            agent = UMMAgent(host='127.0.0.1', port=port, process_name='RustPumpTest')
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

            pump.terminate()
            out, _ = pump.communicate(timeout=5)
            self.assertIn('attached', out)
            self.assertIn('Ignoring duplicate', out)
        finally:
            _kill(procs)

    def test_python_router(self):
        self.run_pump([sys.executable, '-m', 'umm.router'])

    @unittest.skipUnless(C_ROUTER.exists(), "C router not built (make -C umm-c)")
    def test_c_router(self):
        self.run_pump([str(C_ROUTER)])


@unittest.skipUnless(CARGO, "cargo is not installed")
class RustBridgeTest(unittest.TestCase):
    """A Rust agent on router 1.1 watches channel 7, where the bridge
    forwards router 1.2's messages."""

    def test_watches_forwarded_messages(self):
        import logging
        from test_slow_subscriber import _RouterThread, _wait_until
        from umm.modules.bridge import BridgeModule
        logging.getLogger('umm').setLevel(logging.CRITICAL)

        ra = _RouterThread(router_id=(1 << 16) | 1)
        rb = _RouterThread(router_id=(1 << 16) | 2)
        ra.start()
        rb.start()
        bridge = BridgeModule(host_a='127.0.0.1', port_a=ra.port, host_b='127.0.0.1', port_b=rb.port,
                              reconnect_delay=0.5, forwards_to_a=[(700, 1)])
        procs, agent = [], None
        try:
            bridge.start()
            self.assertTrue(_wait_until(lambda: bridge.status()['sides']['B']['connected'], 5.0),
                            "bridge did not connect")
            watch = subprocess.Popen([str(EXAMPLES / 'watch'), '700', '1', '--channel', '7', '--count', '2',
                                      '--router', f'127.0.0.1:{ra.port}'],
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            procs.append(watch)
            time.sleep(1.0)

            agent = UMMAgent(host='127.0.0.1', port=rb.port, process_name='FarPublisher')
            agent.connect()
            for v in (41, 42):
                agent.send(700, 1, [IntType().make_tlv(v)])
            out, _ = watch.communicate(timeout=10)
            lines = [l for l in out.splitlines() if l.startswith('700,1')]
            self.assertEqual(lines, ['700,1 from 1.2: 2=41', '700,1 from 1.2: 2=42'])
        finally:
            if agent:
                agent.disconnect()
            _kill(procs)
            bridge.stop()
            ra.stop()
            rb.stop()


if __name__ == '__main__':
    unittest.main()
