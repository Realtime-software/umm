"""A TLV type nothing here knows: shown by its size, never guessed at as text.

Two agents may share a structure (as a type of their own, say 117) that
nothing in between needs to understand.  The routers pass it on untouched;
the parser and console show it as user-defined, with its bytes in hex
mode (parser) or the tooltip (console).
"""
import struct
import unittest

from umm.core.tlv import (TLV, USER_TYPE_MIN, grouped_hex, is_user_defined,
                          opaque_label, printable_text)
from umm.modules.parser import MessageFormatter
from umm_gui.server import format_tlv

# two Ints, "bolt" in 32 bytes, a Long 42: every byte happens to be valid UTF-8
PART = struct.pack('!ii32sq', 7, 3, b'bolt', 42)


def parser_text(tlv, show_hex=False):
    f = MessageFormatter.__new__(MessageFormatter)
    f._names_ref = None
    return f._format_one(tlv, show_hex)


class HelpersTest(unittest.TestCase):
    def test_labels(self):
        self.assertEqual(opaque_label(117, 48), '(user-defined, 48 bytes)')
        self.assertEqual(opaque_label(117, 1), '(user-defined, 1 byte)')
        self.assertEqual(opaque_label(23, 8), '(unknown type, 8 bytes)')
        self.assertTrue(is_user_defined(USER_TYPE_MIN, known=False))
        self.assertFalse(is_user_defined(117, known=True))
        self.assertFalse(is_user_defined(23, known=False))

    def test_grouped_hex(self):
        self.assertEqual(grouped_hex(bytes([0, 0, 0, 7, 0, 0, 0, 3, 0x62])), '0x00000007 00000003 62')
        self.assertEqual(grouped_hex(bytes(12), limit=8), '0x00000000 00000000 ...')

    def test_printable_text(self):
        self.assertEqual(printable_text(b'bolt\x00\x00'), 'bolt')
        self.assertIsNone(printable_text(PART))           # decodes, but is not text
        self.assertIsNone(printable_text(b'\xff\xfe'))


class ParserTest(unittest.TestCase):
    def test_user_defined_shown_by_size(self):
        self.assertEqual(parser_text(TLV(type_id=117, value=PART)),
                         'Type117 (user-defined, 48 bytes)')

    def test_hex_mode_shows_the_bytes(self):
        out = parser_text(TLV(type_id=117, value=PART), show_hex=True)
        self.assertTrue(out.startswith('Type117 (user-defined, 48 bytes) 0x00000007 00000003 626f6c74'), out)

    def test_text_is_not_guessed_in_the_user_range(self):
        self.assertEqual(parser_text(TLV(type_id=200, value=b'hello\x00')),
                         'Type200 (user-defined, 6 bytes)')

    def test_below_the_user_range_plain_text_still_shows(self):
        self.assertEqual(parser_text(TLV(type_id=14, value=b'report.txt\x00')), 'Type14 "report.txt"')
        self.assertEqual(parser_text(TLV(type_id=23, value=PART)), 'Type23 (unknown type, 48 bytes)')

    def test_known_types_unchanged(self):
        from umm.types.builtin import IntType
        self.assertEqual(parser_text(IntType().make_tlv(5)), 'Int 5')


class ConsoleTest(unittest.TestCase):
    def test_user_defined_with_hex_for_the_tooltip(self):
        d = format_tlv(TLV(type_id=117, value=PART))
        self.assertEqual((d['type_name'], d['value']), ('Type117', '(user-defined, 48 bytes)'))
        self.assertTrue(d['hex'].startswith('0x00000007 00000003 626f6c74'))
        self.assertNotIn('\x00', d['value'])

    def test_plain_text_below_the_user_range(self):
        d = format_tlv(TLV(type_id=14, value=b'report.txt\x00'))
        self.assertEqual(d['value'], 'report.txt')
        self.assertNotIn('hex', d)


if __name__ == '__main__':
    unittest.main()
