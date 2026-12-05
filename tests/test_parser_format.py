"""The parser shows a relay's copy fields as they are written.

A RelayReplace template's ``Type[meta] copy`` and ``Type[meta] <- Type[meta]``
travel as match word MWORD_COPY with the source field's type and meta as the
value; the parser used to read those 8 bytes as a value of the field's type.
"""
import contextlib
import io
import unittest

from umm.modules.parser import MessageFormatter
from umm.tools import send


def fields(line):
    with contextlib.redirect_stdout(io.StringIO()):
        _, _, tlvs = send.parse_message(line)
    return tlvs


class CopyFieldTest(unittest.TestCase):

    def setUp(self):
        self.fmt = MessageFormatter()

    def show(self, line):
        return '  '.join(self.fmt._format_one(t, False) for t in fields(line))

    def test_copy_same_field(self):
        out = self.show('Relay,RelayReplace Msg{5000,102 Float[level] >= 90} '
                        'Msg{5100,101 Int[index] 1 Bool true Float[level] copy}')
        self.assertIn('Float[level] copy', out)
        self.assertNotIn('e-3', out)              # no double read from the copy marker

    def test_copy_from_another_field(self):
        out = self.show('Relay,RelayReplace Msg{2000,103} '
                        'Msg{5100,101 Int[index] <- Int[1001] Bool true}')
        self.assertIn('Int[index] <- Int[1001]', out)

    def test_ordinary_values_unchanged(self):
        out = self.show('Relay,RelayRequest Msg{5000,102 Float[level] >= 90} '
                        'Msg{5100,101 Int[index] 1 Bool true}')
        self.assertIn('Float[level]{>=} 90', out)
        self.assertIn('Int[index] 1', out)


if __name__ == '__main__':
    unittest.main()
