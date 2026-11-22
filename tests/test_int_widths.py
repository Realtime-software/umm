"""
Integer criteria match by each type's own width and sign, on both routers.

    python3 -m unittest tests.test_int_widths -v

UInt and UShort are unsigned (a UInt above 2^31 is large, not negative);
Short and UShort are 2 bytes on the wire, not 4.  The C router once read
every integer as a signed 4-byte value, so UInt comparisons above 2^31 went
wrong and Short/UShort criteria never matched.  The C router case is
skipped unless it is built (make -C umm-c).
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

from umm.agent import UMMAgent                                   # noqa: E402
from umm.core.tlv import decode_all                              # noqa: E402
from umm.types._base import MatchOp                              # noqa: E402
from umm.types.builtin import IntType, UIntType, ShortType, UShortType  # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402

C_ROUTER = ROOT / 'umm-c' / 'build' / 'umm_router_bin'

# (subtype, type, operator, criterion, values published, values that should arrive)
CASES = [
    (1, UIntType(),   MatchOp.GT, 2_000_000_000, [1_000_000_000, 3_000_000_000, 4_294_967_295],
     [3_000_000_000, 4_294_967_295]),
    (2, UIntType(),   MatchOp.LT, 3_000_000_000, [5, 2_500_000_000, 3_500_000_000],
     [5, 2_500_000_000]),
    (3, ShortType(),  MatchOp.LT, 0,             [-5, 0, 5, -32768], [-5, -32768]),
    (4, ShortType(),  MatchOp.EQ, 7,             [7, 8], [7]),
    (5, UShortType(), MatchOp.GT, 40_000,        [100, 50_000, 65_535], [50_000, 65_535]),
    (6, IntType(),    MatchOp.LT, 0,             [-1, 1, -2_000_000_000], [-1, -2_000_000_000]),
]


class _WidthTest:
    router_cmd: list = []

    def test_widths(self):
        port = free_port()
        router = subprocess.Popen(self.router_cmd + ['--port', str(port)], cwd=ROOT,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        agents = []
        try:
            self.assertTrue(wait_listening(port), "router did not start")
            sub = UMMAgent(host='127.0.0.1', port=port, process_name='WidthSub')
            sub.connect()
            agents.append(sub)
            got = {c[0]: [] for c in CASES}
            for st, t, op, crit, _, _ in CASES:
                sub.register(mtype=4300, subtype=st,
                             callback=lambda m, t=t, st=st: got[st].append(
                                 t.unpack(decode_all(m.tdata.value)[0].value)),
                             match_tlvs=[t.make_tlv(crit, match=int(op))])
            pub = UMMAgent(host='127.0.0.1', port=port, process_name='WidthPub')
            pub.connect()
            agents.append(pub)
            time.sleep(0.5)
            for st, t, _, _, values, _ in CASES:
                for v in values:
                    pub.send(mtype=4300, subtype=st, tlvs=[t.make_tlv(v)])
            total = sum(len(c[5]) for c in CASES)
            deadline = time.time() + 5
            while sum(len(g) for g in got.values()) < total and time.time() < deadline:
                time.sleep(0.05)
            time.sleep(0.3)
            for st, t, op, crit, _, want in CASES:
                self.assertEqual(sorted(got[st]), sorted(want),
                                 f"{t.TYPE_NAME} {op.name} {crit}")
        finally:
            for a in agents:
                try:
                    a.disconnect()
                except Exception:
                    pass
            router.kill()
            router.wait()


class PythonRouterWidthTest(_WidthTest, unittest.TestCase):
    router_cmd = [sys.executable, '-m', 'umm.router']


@unittest.skipUnless(C_ROUTER.exists(), "C router not built (make -C umm-c)")
class CRouterWidthTest(_WidthTest, unittest.TestCase):
    router_cmd = [str(C_ROUTER)]


if __name__ == '__main__':
    unittest.main()
