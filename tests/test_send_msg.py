"""The send tool: a message inside a message ('->' or 'Msg'), and a bad
field reported without ending an interactive session."""
import struct
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.agent import UMMAgent                       # noqa: E402
from umm.core.tlv import decode_all, TLV_MSG         # noqa: E402
from umm.tools import send                           # noqa: E402
from umm_gui import server                           # noqa: E402
from router_procs import free_port                   # noqa: E402
from test_ruby_agent import wait_listening           # noqa: E402


def inner(tlv):
    mtype, subtype, channel, flags = struct.unpack_from('!iiHH', tlv.value)
    return mtype, subtype, channel, list(decode_all(tlv.value[12:]))


class TestParse(unittest.TestCase):
    def test_arrow_and_msg_build_the_same_field(self):
        a = send.parse_message('2,101 UTime 5 Int 0 -> 20,1 Int 3')[2]
        b = send.parse_message('2,101 UTime 5 Int 0 Msg 20,1 Int 3')[2]
        self.assertEqual([(t.type_id, t.value) for t in a], [(t.type_id, t.value) for t in b])
        self.assertEqual(a[-1].type_id, TLV_MSG)
        mtype, subtype, channel, fields = inner(a[-1])
        self.assertEqual((mtype, subtype, channel), (20, 1, 1))
        self.assertEqual([(f.type_id, f.value) for f in fields], [(2, struct.pack('!i', 3))])

    def test_nests(self):
        tlvs = send.parse_message('20,1 Int 1 -> 20,2 Int 2 -> 20,3 Int 3')[2]
        _, sub2, _, f2 = inner(tlvs[1])
        _, sub3, _, f3 = inner(f2[1])
        self.assertEqual((sub2, sub3), (2, 3))
        self.assertEqual(f3[0].value, struct.pack('!i', 3))

    def test_meta_and_case(self):
        t = send.parse_message('20,1 msg[7] 20,2')[2][0]
        self.assertEqual((t.type_id, t.meta), (TLV_MSG, 7))

    def test_errors_are_value_errors(self):
        for line in ('20,1 Int 0 Msg', '20,1 Msg Int 3', '20,1 Bogus 3', '20,1 Int x'):
            with self.subTest(line=line), self.assertRaises(ValueError):
                send.parse_message(line)

    def test_value_straight_after_the_meta(self):
        spaced = send.parse_message('21,101 Int[channel] 7 Int[mtype] 5000 Int[to-mtype] 15000')[2]
        glued = send.parse_message('21,101 int[channel]7 int[mtype]5000 int[to-mtype]15000')[2]
        self.assertEqual([(t.meta, t.value) for t in glued], [(t.meta, t.value) for t in spaced])
        a = send.parse_message('20,1 Float[] > 80')[2][0]
        b = send.parse_message('20,1 Float[]>80')[2][0]
        self.assertEqual((a.match, a.value), (b.match, b.value))

    def test_braces_let_fields_and_more_msgs_follow(self):
        tlvs = send.parse_message('2,101 UTime 0.5 Msg{20,1 Int 1} Msg {20,2 Int 2 } Int 3')[2]
        self.assertEqual([t.type_id for t in tlvs], [9, TLV_MSG, TLV_MSG, 2])
        self.assertEqual(inner(tlvs[1])[:2], (20, 1))
        self.assertEqual(inner(tlvs[2])[3][0].value, struct.pack('!i', 2))
        self.assertEqual(tlvs[3].value, struct.pack('!i', 3))

    def test_braces_nest_and_close_together(self):
        for line in ('20,1 Msg{20,2 Msg{20,3 Int 3}} Int 9', '20,1 Msg { 20,2 Msg {20,3 Int 3 } } Int 9',
                     '20,1 Msg{20,2 -> 20,3 Int 3} Int 9'):
            with self.subTest(line=line):
                tlvs = send.parse_message(line)[2]
                self.assertEqual([t.type_id for t in tlvs], [TLV_MSG, 2])
                _, sub2, _, f2 = inner(tlvs[0])
                _, sub3, _, f3 = inner(f2[0])
                self.assertEqual((sub2, sub3, f3[0].value), (2, 3, struct.pack('!i', 3)))

    def test_brace_meta_quotes_and_empty(self):
        t = send.parse_message('20,1 Msg[7]{20,2}')[2][0]
        self.assertEqual((t.meta, inner(t)[:2], inner(t)[3]), (7, (20, 2), []))
        t = send.parse_message('20,1 Msg{20,2 Char "a}b"}')[2][0]
        self.assertEqual(inner(t)[3][0].value.rstrip(b'\0'), b'a}b')

    def test_brace_errors(self):
        for line, text in (('20,1 Msg{20,2 Int 1', "no closing '}'"),
                           ('20,1 Msg{20,2}}', "more '}' than open"),
                           ('20,1 Msg{}', 'needs a message in its braces'),
                           ('20,1 Msg{Int 1}', 'needs mtype,subtype first')):
            with self.subTest(line=line), self.assertRaises(ValueError) as cm:
                send.parse_message(line)
            self.assertIn(text, str(cm.exception))

    def test_timer_request_layout_unchanged(self):
        self.assertEqual(send.inner_message(5000, 101, []),
                         struct.pack('!iiHH', 5000, 101, 1, 0))

    def test_console_builds_and_shows_it(self):
        enc = server.build_tlvs([{'type_id': 11, 'value': '20,1 Int 3'}])
        shown = server.format_tlv(list(decode_all(enc))[0])
        self.assertEqual(shown['type_name'], 'Msg')
        self.assertEqual([c['value'] for c in shown['children']], ['3'])
        with self.assertRaises(ValueError):
            server.build_tlvs([{'type_id': 11, 'value': ''}])


    def test_typographic_quotes(self):
        """A Mac turns "text" into \u201ctext\u201d as you type: they count as quotes."""
        def text(line):
            return send.parse_message(line)[2][0].value
        self.assertEqual(text('20,1 Char \u201cTest message"'), b'Test message\x00')
        self.assertEqual(text('20,1 Char \u201cTest message\u201d'), b'Test message\x00')
        self.assertEqual(text('20,1 Char \u2018a b\u2019'), b'a b\x00')
        self.assertEqual(text('20,1 Char don\u2019t'), 'don\u2019t\x00'.encode())
        # inside plain quotes they are only text
        self.assertEqual(text('20,1 Char "He said \u201chi\u201d"'),
                         'He said \u201chi\u201d\x00'.encode())
        _, _, _, fields = inner(send.parse_message('2,101 UTime 5 Msg{20,1 Char \u201ca b\u201d}')[2][-1])
        self.assertEqual(fields[0].value, b'a b\x00')


class TestSendIt(unittest.TestCase):
    def test_interactive_session_survives_a_bad_line_and_sends_a_msg(self):
        port = free_port()
        router = subprocess.Popen([sys.executable, '-m', 'umm.router', '--port', str(port)],
                                  cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertTrue(wait_listening(port))
            got = []
            agent = UMMAgent(host='127.0.0.1', port=port, process_name='SendMsgTest')
            agent.connect()
            try:
                agent.register(mtype=20, subtype=7, callback=lambda m: got.append(
                    list(decode_all(m.tdata.value))))
                time.sleep(0.5)
                r = subprocess.run(
                    [sys.executable, '-m', 'umm.tools.send', '--router', '127.0.0.1',
                     '--port', str(port), '--interactive'],
                    cwd=ROOT, input='20,7 Bogus 3\n20,7 Int 1 -> 20,1 Int 3\nquit\n',
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
                deadline = time.time() + 5
                while not got and time.time() < deadline:
                    time.sleep(0.1)
            finally:
                agent.disconnect()
            self.assertIn("unknown field type 'Bogus'", r.stdout)
            self.assertIn('Sent', r.stdout)
            self.assertEqual(len(got), 1)
            self.assertEqual(got[0][1].type_id, TLV_MSG)
            self.assertEqual(inner(got[0][1])[:2], (20, 1))
        finally:
            router.kill()
            router.wait()


if __name__ == '__main__':
    unittest.main()
