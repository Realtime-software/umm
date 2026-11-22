"""
The Bits type (TLV 20) and its operators: and, or, nand, nor (and = / !=).

    python3 -m unittest tests.test_bits_type -v

Bits is 32 flags, not a number.  In a subscription the value is the mask;
the operator applies its gate to the masked bits and matches when the
result is true.  Checked in the type itself, then end to end on the Python
router and the C router (skipped unless built: make -C umm-c), which must
agree.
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
from umm.core.tlv import TLV, TLV_BITS, decode_all   # noqa: E402
from umm.core.registry import registry               # noqa: E402
from umm.types._base import MatchOp                  # noqa: E402
from umm.types.builtin import BitsType, IntType      # noqa: E402

from test_ruby_agent import free_port, wait_listening  # noqa: E402

C_ROUTER = ROOT / 'umm-c' / 'build' / 'umm_router_bin'

VALUES = [0x0, 0x1, 0x5, 0x7, 0x8, 0xD, 0xFFFFFFFF, 0x80000000]
MASK = 0x5          # bits 0 and 2

# What each operator should pass from VALUES, with mask 0x5
EXPECTED = {
    MatchOp.AND:  [0x5, 0x7, 0xD, 0xFFFFFFFF],              # both bits set
    MatchOp.OR:   [0x1, 0x5, 0x7, 0xD, 0xFFFFFFFF],         # either set
    MatchOp.NAND: [0x0, 0x1, 0x8, 0x80000000],              # not both
    MatchOp.NOR:  [0x0, 0x8, 0x80000000],                   # neither
    MatchOp.EQ:   [0x5],                                    # whole word
    MatchOp.NE:   [v for v in VALUES if v != 0x5],
}


def bits_tlv(value, op=0):
    return TLV(type_id=TLV_BITS, value=BitsType().pack(value), match=int(op))


class BitsTypeUnitTest(unittest.TestCase):

    def test_registered(self):
        h = registry.get_by_id(TLV_BITS)
        self.assertIsNotNone(h)
        self.assertEqual(h.TYPE_NAME, 'Bits')

    def test_operators(self):
        b = BitsType()
        for op, want in EXPECTED.items():
            got = [v for v in VALUES if b.match(bits_tlv(v), bits_tlv(MASK, op))]
            self.assertEqual(got, want, op.name)

    def test_no_ordering(self):
        b = BitsType()
        for op in (MatchOp.GT, MatchOp.LT, MatchOp.GE, MatchOp.LE):
            self.assertFalse(b.match(bits_tlv(7), bits_tlv(1, op)), op.name)

    def test_text(self):
        b = BitsType()
        self.assertEqual(b.to_text(261), '0x00000105')
        for text in ('0x105', '261', '0b100000101', 'bits:0,2,8', 'BITS: 8, 2, 0'):
            self.assertEqual(b.from_text(text), 0x105, text)
        for bad in ('bits:32', '-1', '0x1FFFFFFFF'):
            with self.assertRaises(ValueError, msg=bad):
                b.from_text(bad)

    def test_high_bit_is_unsigned(self):
        b = BitsType()
        self.assertEqual(b.unpack(b.pack(0x80000000)), 0x80000000)


class _RouterBitsTest:
    """One subscriber per operator; every value published once."""

    router_cmd: list = []

    def test_routing(self):
        port = free_port()
        router = subprocess.Popen(self.router_cmd + ['--port', str(port)], cwd=ROOT,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        agents = []
        try:
            self.assertTrue(wait_listening(port), "router did not start")
            got = {op: [] for op in EXPECTED}
            for op in EXPECTED:
                a = UMMAgent(host='127.0.0.1', port=port, process_name=f'Bits{op.name}')
                a.connect()
                agents.append(a)
                a.register(mtype=4200, subtype=1,
                           callback=lambda m, op=op: got[op].append(
                               BitsType().unpack(decode_all(m.tdata.value)[0].value)),
                           match_tlvs=[bits_tlv(MASK, op)])
            # A Bits criterion must not match an Int field carrying the same number
            wrong_type = []
            agents[0].register(mtype=4200, subtype=2, callback=lambda m: wrong_type.append(m),
                               match_tlvs=[bits_tlv(MASK, MatchOp.AND)])
            pub = UMMAgent(host='127.0.0.1', port=port, process_name='BitsPub')
            pub.connect()
            agents.append(pub)
            time.sleep(0.5)
            for v in VALUES:
                pub.send(mtype=4200, subtype=1, tlvs=[bits_tlv(v)])
            pub.send(mtype=4200, subtype=2, tlvs=[IntType().make_tlv(MASK)])

            deadline = time.time() + 5
            total = sum(len(w) for w in EXPECTED.values())
            while sum(len(g) for g in got.values()) < total and time.time() < deadline:
                time.sleep(0.05)
            time.sleep(0.3)             # anything extra would arrive by now
            for op, want in EXPECTED.items():
                self.assertEqual(sorted(got[op]), sorted(want), op.name)
            self.assertEqual(wrong_type, [])
        finally:
            for a in agents:
                try:
                    a.disconnect()
                except Exception:
                    pass
            router.kill()
            router.wait()


class PythonRouterBitsTest(_RouterBitsTest, unittest.TestCase):
    router_cmd = [sys.executable, '-m', 'umm.router']


@unittest.skipUnless(C_ROUTER.exists(), "C router not built (make -C umm-c)")
class CRouterBitsTest(_RouterBitsTest, unittest.TestCase):
    router_cmd = [str(C_ROUTER)]


if __name__ == '__main__':
    unittest.main()
