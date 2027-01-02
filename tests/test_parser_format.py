"""The parser shows a relay's copy fields as they are written.

A RelayReplace template's ``Type[meta] copy`` and ``Type[meta] <- Type[meta]``
travel as match word MWORD_COPY with the source field's type and meta as the
value; the parser used to read those 8 bytes as a value of the field's type.
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.modules.parser import MessageFormatter
from umm.tools import send
from umm.agent import UMMAgent
from umm.core.tlv import TLV, TLV_RAW, TLV_MSG
from router_procs import free_port, wait_until
from test_ruby_agent import wait_listening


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
                        'Msg{5100,101 Int[index] <- Int[1999] Bool true}')
        self.assertIn('Int[index] <- Int[1999]', out)

    def test_ordinary_values_unchanged(self):
        out = self.show('Relay,RelayRequest Msg{5000,102 Float[level] >= 90} '
                        'Msg{5100,101 Int[index] 1 Bool true}')
        self.assertIn('Float[level]{>=} 90', out)
        self.assertIn('Int[index] 1', out)


class OneLineTest(unittest.TestCase):
    """A message is one line, and as wide as it is counted, whatever its text."""

    def test_line_breaks_are_shown(self):
        from umm.core.messages import UMMMsg
        from umm.core.tlv import TLV_STRING
        text = TLV(type_id=TLV_STRING, value='{\n  "a": 1\r\n}\t\x1b[2J caf\u00e9\0'.encode())
        msg = UMMMsg(mtype=5522, subtype=104, tdata=TLV(type_id=TLV_MSG, value=text.encode()))
        f = MessageFormatter()
        f.use_color, f.truncate = False, False
        line = f.format(msg)
        self.assertIn('{\\n  "a": 1\\r\\n}\\t\\x1b[2J caf\u00e9', line)
        f.truncate = True
        with mock.patch('umm.modules.parser.shutil.get_terminal_size', lambda *a: os.terminal_size((100, 24))):
            line = f.format(msg)
        self.assertEqual((len(line), line[-1]), (100, '\u2026'))


class LongRawTest(unittest.TestCase):
    """Pictures, sound and video: the size, unless --hex asks for all of it."""
    VIDEO = bytes(range(256)) * 700

    def raw(self, value):
        return TLV(type_id=TLV_RAW, value=value)

    def test_only_the_size(self):
        one = MessageFormatter()._format_one
        self.assertEqual(one(self.raw(self.VIDEO), False), 'Raw 179200 bytes')
        self.assertEqual(one(self.raw(b'\x01\xff' * 32), False), 'Raw ' + '01ff' * 32)
        self.assertEqual(one(self.raw(self.VIDEO), True), 'Raw ' + self.VIDEO.hex())
        inside = TLV(type_id=TLV_MSG, value=send.inner_message(5510, 109, [self.raw(self.VIDEO)]))
        self.assertIn('Raw 179200 bytes', one(inside, False))

    def test_a_saved_file_is_small_and_a_recording_whole(self):
        port = free_port()
        with tempfile.TemporaryDirectory() as d:
            def run(module, *a, out=subprocess.DEVNULL):
                p = subprocess.Popen([sys.executable, '-u', '-m', module, '--port', str(port), *a], cwd=ROOT,
                                     stdout=out, stderr=subprocess.STDOUT)
                self.addCleanup(lambda: (p.kill(), p.wait()))
                return p
            run('umm.router')
            self.assertTrue(wait_listening(port))
            text, rec = Path(d) / 'text', Path(d) / 'rec.jsonl'
            with open(text, 'wb') as f:
                run('umm.modules.parser', '--router', '127.0.0.1', '--mtype', '5510', '--record', str(rec), out=f)
            agent = UMMAgent(host='127.0.0.1', port=port, process_name='Test')
            self.assertTrue(agent.connect())
            self.addCleanup(agent.disconnect)

            def heard():
                agent.send(5510, 109, [self.raw(self.VIDEO)])
                return 'Raw 179200 bytes' in text.read_text()
            self.assertTrue(wait_until(heard, 15))
            self.assertLess(max(map(len, text.read_text().splitlines())), 400)
            self.assertTrue(wait_until(lambda: rec.read_text().count('\n') > 1, 5))
            saved = json.loads(rec.read_text().splitlines()[1])
            self.assertIn(self.VIDEO.hex(), saved['tlvs_hex'])


if __name__ == '__main__':
    unittest.main()
