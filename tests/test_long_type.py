"""The Long type (22): a signed 64-bit integer, big-endian."""
import unittest

from umm.core.registry import registry
from umm.core.tlv import TLV_LONG, decode_all
from umm.types._base import MatchOp
from umm.types.builtin import LongType


class LongTypeTest(unittest.TestCase):
    def setUp(self):
        self.L = LongType()

    def test_registered_as_long(self):
        h = registry.get_by_id(TLV_LONG)
        self.assertIsNotNone(h)
        self.assertEqual(h.TYPE_NAME, 'Long')
        self.assertEqual(TLV_LONG, 22)

    def test_round_trip_and_wire_form(self):
        for v in (0, 1, -1, 2 ** 31, 5_000_000_001, -5_000_000_001, 2 ** 63 - 1, -2 ** 63):
            self.assertEqual(self.L.unpack(self.L.pack(v)), v)
        self.assertEqual(self.L.pack(5_000_000_001), bytes([0, 0, 0, 1, 0x2A, 0x05, 0xF2, 0x01]))
        t = self.L.make_tlv(5_000_000_001, meta=7)
        back = decode_all(t.encode())[0]
        self.assertEqual((back.type_id, back.meta, len(back.value)), (22, 7, 8))

    def test_out_of_range_refused(self):
        with self.assertRaises(ValueError):
            self.L.pack(2 ** 63)
        with self.assertRaises(ValueError):
            self.L.from_text('9223372036854775808')

    def test_text(self):
        self.assertEqual(self.L.from_text('5000000001'), 5_000_000_001)
        self.assertEqual(self.L.from_text('5_000_000_001'), 5_000_000_001)
        self.assertEqual(self.L.from_text('0x12A05F201'), 5_000_000_001)
        self.assertEqual(self.L.to_text(-5_000_000_001), '-5000000001')

    def test_matching_past_32_bits(self):
        msg = self.L.make_tlv(5_000_000_001)
        cases = [(MatchOp.GT, 2 ** 32, True), (MatchOp.LT, 2 ** 32, False),
                 (MatchOp.EQ, 5_000_000_001, True), (MatchOp.NE, 5_000_000_001, False),
                 (MatchOp.GE, 5_000_000_001, True), (MatchOp.LE, -1, False)]
        for op, value, want in cases:
            with self.subTest(op=op.name, value=value):
                self.assertEqual(registry.match(msg, self.L.make_subscription_tlv(value, op)), want)

    def test_send_tool_reads_it(self):
        from umm.tools.send import parse_tlv_args
        tlvs = parse_tlv_args(['Long', '5000000001', 'Long[7]', '-3'])
        self.assertEqual([(t.type_id, t.meta, self.L.unpack(t.value)) for t in tlvs],
                         [(22, 0, 5_000_000_001), (22, 7, -3)])


if __name__ == '__main__':
    unittest.main()
