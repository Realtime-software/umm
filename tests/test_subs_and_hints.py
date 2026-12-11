"""The parser's subs/who from the router's ListSubs table, and the send
tool's hint when a subtype's name is only known in an example project."""
import io
import json
import struct
import unittest
from contextlib import redirect_stdout
from unittest import mock

from umm.core.messages import UMMMsg, UMMSubType
from umm.core.tlv import TLV, TLV_STRING
from umm.modules.parser import ParserModule, _handle_parser_cmd
from umm.tools import send


def list_subs_reply(subs):
    msg = UMMMsg(mtype=1, subtype=int(UMMSubType.LIST_SUBS_RESPONSE), channel=8)
    text = json.dumps({'router_id': 1, 'subscriptions': subs}).encode() + b'\x00'
    msg.tdata.value = TLV(type_id=TLV_STRING, value=text).encode()
    return msg


class ParserSubsTest(unittest.TestCase):
    def setUp(self):
        self.p = ParserModule(host='localhost', port=1)
        reply = list_subs_reply([
            {'reg_id': 1, 'attach_id': 4, 'agent_name': 'Listener', 'agent_mtype': 5503,
             'channel': 1, 'mtype': 5500, 'subtype': 101, 'match_hex': ''},
            {'reg_id': 2, 'attach_id': 4, 'agent_name': 'Listener', 'agent_mtype': 5503,
             'channel': 1, 'mtype': 20, 'subtype': 0, 'match_hex': ''},
        ])
        # the router answers the ListSubs question at once
        self.p._client = mock.Mock()
        self.p._client.send.side_effect = lambda **kw: self.p._on_list_subs(reply)

    def run_cmd(self, line):
        out = io.StringIO()
        with redirect_stdout(out):
            _handle_parser_cmd(self.p, line)
        return out.getvalue()

    def test_who_finds_an_agent_that_subscribed_before_the_parser(self):
        out = self.run_cmd('who 5500 101')
        self.assertIn('Listener', out)
        self.assertNotIn('Nobody', out)
        self.assertNotIn('did not answer', out)

    def test_who_matches_a_subtype_wildcard(self):
        self.assertIn('Listener', self.run_cmd('who 20 7'))

    def test_subs_lists_the_router_table(self):
        out = self.run_cmd('subs 5500')
        self.assertIn('Listener', out)
        self.assertIn('reg=  1', out)

    def test_no_answer_says_so(self):
        self.p._client.send.side_effect = None
        with mock.patch.object(self.p._subs_fresh, 'wait', return_value=False):
            self.assertIn('did not answer', self.run_cmd('who 1 1'))


class SendHintTest(unittest.TestCase):
    def test_project_with_the_name_is_suggested(self):
        self.assertEqual(send._project_with_name(5001, 'PumpCommand'),
                         'examples/tankLevel/tank.conf')
        self.assertIsNone(send._project_with_name(5001, 'NoSuchName'))


if __name__ == '__main__':
    unittest.main()
