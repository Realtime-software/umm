"""Tests for umm_dialog (umm/modules/dialog.py): reading an Alert, the macOS
script and its answer, and the one-at-a-time queue, with a stand-in for the
window so no screen is needed."""

import struct
import threading
import unittest

from umm.core.meta import (CHAR_META_BOX, CHAR_META_BUTTON, CHAR_META_ICON,
                           CHAR_META_SUBJECT, CHAR_META_TEXT, INT_META_INDEX,
                           INT_META_TIMEOUT)
from umm.core.tlv import TLV, TLV_INT, TLV_STRING, decode_all
from umm.modules import dialog


def char(s, meta=0):
    return TLV(type_id=TLV_STRING, value=s.encode() + b'\x00', meta=meta)


def num(v, meta=0):
    return TLV(type_id=TLV_INT, value=struct.pack('!i', v), meta=meta)


class Msg:
    def __init__(self, *tlvs, channel=1):
        self.tdata = TLV(type_id=0, value=b''.join(t.encode() for t in tlvs))
        self.channel = channel


class FieldsTest(unittest.TestCase):
    def test_just_a_message(self):
        a = dialog.alert_fields(Msg(char('Backup done')))
        self.assertEqual((a.text, a.title, a.buttons, a.box), ('Backup done', '', [], None))
        self.assertEqual(a.shown_buttons(), ['OK'])

    def test_everything_by_name(self):
        a = dialog.alert_fields(Msg(char('Disk space', CHAR_META_SUBJECT),
                                    char('Clear it?', CHAR_META_TEXT),
                                    char('Yes', CHAR_META_BUTTON), char('No', CHAR_META_BUTTON),
                                    char('', CHAR_META_BOX), char('Warning', CHAR_META_ICON),
                                    num(30, INT_META_TIMEOUT), channel=8))
        self.assertEqual((a.title, a.text, a.buttons, a.box, a.icon, a.timeout, a.channel),
                         ('Disk space', 'Clear it?', ['Yes', 'No'], '', 'warning', 30, 8))

    def test_refused(self):
        for tlvs, why in (([], 'needs'),
                          ([char('x')] + [char(b, CHAR_META_BUTTON) for b in 'ABCD'], 'at most 3'),
                          ([char('x'), char('Yes', CHAR_META_BUTTON),
                            char('yes', CHAR_META_BUTTON)], 'same label'),
                          ([char('x'), char('smile', CHAR_META_ICON)], 'info, warning'),
                          ([char('x'), num(-1, INT_META_TIMEOUT)], 'timeout')):
            with self.assertRaises(ValueError) as e:
                dialog.alert_fields(Msg(*tlvs))
            self.assertIn(why, str(e.exception))


class MacTest(unittest.TestCase):
    def test_no_message_text_in_the_script(self):
        a = dialog.Alert('rm -rf "x" & do shell script', 'T"itle', ['Go"'], box='b"',
                         icon='stop', timeout=5)
        script = '\n'.join(dialog.mac_script(a))
        for bit in ('rm -rf', 'do shell script', 'T"itle', 'Go"', 'b"'):
            self.assertNotIn(bit, script)
        self.assertIn('default answer', script)
        self.assertIn('with icon stop', script)
        self.assertIn('giving up after', script)
        self.assertEqual(dialog.mac_args(a), ['rm -rf "x" & do shell script', 'T"itle', 'b"',
                                              '5', 'Go"'])

    def test_when_it_was_sent(self):
        import time
        t = time.mktime((2026, 12, 17, 16, 31, 5, 0, 0, -1))
        a = dialog.Alert('Free on /: 900 MB', sent=t)
        self.assertEqual(a.stamp(), 'Sent Thu 17 Dec 2026, 16:31:05')
        self.assertEqual(dialog.mac_args(a)[0], 'Free on /: 900 MB\n\nSent Thu 17 Dec 2026, 16:31:05')
        self.assertEqual(dialog.Alert('Hi').shown_text(), 'Hi')

    def test_sent_time_from_the_header(self):
        from umm.core.messages import UTime
        m = Msg(char('Hi'))
        m.tm = UTime(secs=1797000000, ms=500)
        self.assertEqual(dialog.alert_fields(m).sent, 1797000000.5)

    def test_plain_alert_has_no_extras(self):
        script = '\n'.join(dialog.mac_script(dialog.Alert('Hi')))
        for bit in ('default answer', 'with icon', 'giving up', 'with title'):
            self.assertNotIn(bit, script)

    def test_results(self):
        a = dialog.Alert('Clear it?', buttons=['Yes', 'No'])
        r = dialog.mac_result(a, 'No\nfalse\n\n')
        self.assertEqual((r.button, r.index, r.text), ('No', 2, 'pressed'))
        boxed = dialog.Alert('Name?', buttons=['OK', 'Cancel'], box='', timeout=9)
        r = dialog.mac_result(boxed, 'OK\nfalse\nPump 3\n')
        self.assertEqual((r.button, r.box, r.index), ('OK', 'Pump 3', 1))
        r = dialog.mac_result(boxed, '-128\nfalse\n')
        self.assertEqual((r.button, r.index), ('Cancel', 2))
        r = dialog.mac_result(boxed, '\ntrue\nhalf\n')
        self.assertEqual((r.button, r.box, r.index, r.text), ('', 'half', 0, 'timed out'))
        r = dialog.mac_result(dialog.Alert('Hi'), '-128\nfalse\n')
        self.assertEqual((r.index, r.text), (0, 'closed'))


class Agent:
    def __init__(self):
        self.sent, self.ev = [], threading.Event()

    def send(self, mtype, subtype, tlvs, channel=1):
        self.sent.append((mtype, subtype, decode_all(b''.join(t.encode() for t in tlvs)),
                          channel))
        self.ev.set()


class QueueTest(unittest.TestCase):
    def answer(self, agent):
        self.assertTrue(agent.ev.wait(5))
        agent.ev.clear()
        mt, st, tlvs, ch = agent.sent[-1]
        by = {t.meta: t for t in tlvs}
        return (st, ch, by[CHAR_META_BUTTON].value.rstrip(b'\x00').decode(),
                struct.unpack('!i', by[INT_META_INDEX].value)[0],
                by[CHAR_META_TEXT].value.rstrip(b'\x00').decode())

    def test_answers_on_the_alerts_channel(self):
        agent = Agent()
        d = dialog.Dialog(agent, 25, shower=lambda a: dialog.Result(a.shown_buttons()[0],
                                                                     '', 1))
        d.on_alert(Msg(char('Hi'), channel=62))
        self.assertEqual(self.answer(agent), (102, 62, 'OK', 1, 'pressed'))
        d.on_alert(Msg(char('x'), char('smile', CHAR_META_ICON)))
        st, ch, button, index, text = self.answer(agent)
        self.assertEqual((button, index), ('', 0))
        self.assertIn('info, warning', text)
        d.stop()

    def test_one_at_a_time_and_a_limit(self):
        agent, gate, showing = Agent(), threading.Event(), []

        def shower(a):
            showing.append(a.text)
            gate.wait(5)
            return dialog.Result('OK', '', 1)
        d = dialog.Dialog(agent, 25, shower=shower)
        for i in range(dialog.MAX_WAITING):
            d.on_alert(Msg(char(f'n{i}')))
        d.on_alert(Msg(char('one too many')))
        self.assertIn('already waiting', self.answer(agent)[4])
        for _ in range(100):
            if showing:
                break
            threading.Event().wait(0.02)
        self.assertEqual(showing, ['n0'])
        gate.set()
        for _ in range(250):
            if len(agent.sent) >= dialog.MAX_WAITING + 1:
                break
            threading.Event().wait(0.02)
        self.assertEqual(len(agent.sent), dialog.MAX_WAITING + 1)
        self.assertEqual(len(showing), dialog.MAX_WAITING)
        d.stop()

    def test_a_failing_window_still_answers(self):
        agent = Agent()

        def shower(a):
            raise RuntimeError('no display')
        d = dialog.Dialog(agent, 25, shower=shower)
        d.on_alert(Msg(char('Hi')))
        self.assertIn('no display', self.answer(agent)[4])
        d.stop()



class StartsWithUmmTest(unittest.TestCase):
    def test_in_core_and_only_where_the_router_is(self):
        import os
        from pathlib import Path
        from unittest import mock
        import umm_ctl
        conf = Path(__file__).resolve().parent.parent / 'umm.conf'
        for router, starts in (('', True), ('192.0.2.1', False)):
            with mock.patch.dict(os.environ, {'UMM_ROUTER': router}):
                cfg = umm_ctl.parse_config(conf, None)
            self.assertEqual('dialog' in [a.name for a in cfg.get_auto()], starts, router)
            self.assertIn('core', cfg.agents['dialog'].groups)


class CapabilityTest(unittest.TestCase):
    def test_buttons_repeat_up_to_three_and_icons_are_a_choice(self):
        import json
        cap = json.loads(dialog.capability(25, 'umm_dialog').to_json())
        fields = {t['meta']: t for t in cap['subtypes'][0]['input_tlvs']}
        self.assertTrue(fields[14]['repeated'])
        self.assertEqual(fields[14]['most'], 3)
        self.assertEqual(fields[16]['choices'], ['info', 'warning', 'stop'])
        self.assertNotIn('most', fields[11])          # left out when it is 0


if __name__ == '__main__':
    unittest.main()
