"""Tests for umm_system (umm/modules/system.py): reading a question, and the
answers to Info, Disk and Load, which come out the same on every system.
These run on whichever system runs them: macOS, Linux or Windows."""

import json
import os
import struct
import sys
import threading
import unittest

from umm.core.meta import (CHAR_META_OS, CHAR_META_PATH, CHAR_META_TEXT,
                           FLOAT_META_LOAD, INT_META_CPUS, INT_META_FREE,
                           INT_META_TOTAL, INT_META_UPTIME, MetaRegistry)
from umm.core.tlv import TLV, TLV_FLOAT, TLV_INT, TLV_STRING, decode_all
from umm.modules import system


def char(s, meta=0):
    return TLV(type_id=TLV_STRING, value=s.encode() + b'\x00', meta=meta)


def num(v, meta=0):
    return TLV(type_id=TLV_INT, value=struct.pack('!i', v), meta=meta)


class Msg:
    def __init__(self, *tlvs, channel=1):
        self.tdata = TLV(type_id=0, value=b''.join(t.encode() for t in tlvs))
        self.channel = channel


def values(tlvs):
    """{meta: value} for an answer's fields, and its request id as 'rid'."""
    out = {}
    for t in tlvs:
        if t.type_id == TLV_INT:
            v = struct.unpack('!i', t.value)[0]
        elif t.type_id == TLV_FLOAT:
            v = struct.unpack('!d', t.value)[0]
        else:
            v = t.value.rstrip(b'\x00').decode()
        out[(t.type_id, t.meta) if t.meta else 'rid'] = v
    return out


class FakeAgent:
    def __init__(self):
        self.sent, self.event = [], threading.Event()

    def send(self, mtype, subtype, tlvs, channel=1):
        self.sent.append((mtype, subtype, tlvs, channel))
        self.event.set()


class QuestionTest(unittest.TestCase):
    def test_request_id_and_path(self):
        self.assertEqual(system.question(Msg(num(7), char('/tmp', CHAR_META_PATH))), (7, '/tmp'))
        self.assertEqual(system.question(Msg(char('/tmp'))), (0, '/tmp'))   # no meta word
        self.assertEqual(system.question(Msg()), (0, ''))


class AnswerTest(unittest.TestCase):
    def test_info(self):
        v = values(system.info_tlvs(3))
        self.assertEqual(v['rid'], 3)
        here = 'windows' if os.name == 'nt' else 'macos' if sys.platform == 'darwin' else 'linux'
        self.assertEqual(v[(TLV_STRING, CHAR_META_OS)], here)
        self.assertGreater(v[(TLV_INT, INT_META_CPUS)], 0)
        self.assertGreater(v[(TLV_INT, INT_META_TOTAL)], 0)         # memory, MB

    def test_disk_main(self):
        v = values(system.disk_tlvs(0, ''))
        self.assertEqual(v[(TLV_STRING, CHAR_META_TEXT)], 'ok')
        self.assertEqual(v[(TLV_STRING, CHAR_META_PATH)], system.main_disk())
        total, free = v[(TLV_INT, INT_META_TOTAL)], v[(TLV_INT, INT_META_FREE)]
        self.assertGreater(total, 0)
        self.assertTrue(0 <= free <= total)

    def test_disk_missing_says_why(self):
        v = values(system.disk_tlvs(5, os.path.join(os.sep, 'no', 'such', 'disk here')))
        self.assertEqual(v['rid'], 5)
        self.assertEqual(v[(TLV_INT, INT_META_TOTAL)], 0)
        self.assertNotEqual(v[(TLV_STRING, CHAR_META_TEXT)], 'ok')

    @unittest.skipUnless(os.name == 'nt', 'Windows drive letters')
    def test_drive_letter_alone(self):
        self.assertEqual(system.disk('C:')[0], 'C:\\')

    def test_load(self):
        v = values(system.load_tlvs(9, sample=0.2))
        self.assertEqual(v['rid'], 9)
        self.assertTrue(0.0 <= v[(TLV_FLOAT, FLOAT_META_LOAD)] <= 100.0)
        self.assertTrue(0 < v[(TLV_INT, INT_META_FREE)] <= v[(TLV_INT, INT_META_TOTAL)])
        self.assertGreater(v[(TLV_INT, INT_META_UPTIME)], 0)


class AgentTest(unittest.TestCase):
    def test_answers_on_the_question_channel(self):
        a = FakeAgent()
        s = system.System(a, 26)
        s.on_disk(Msg(num(4), channel=62))
        mtype, subtype, tlvs, ch = a.sent[0]
        self.assertEqual((mtype, subtype, ch), (26, system.ST_DISK_ANSWER, 62))
        self.assertEqual(values(tlvs)['rid'], 4)

    def test_load_answers_from_its_own_thread(self):
        a = FakeAgent()
        system.System(a, 26).on_load(Msg(num(8)))
        self.assertTrue(a.event.wait(5))
        self.assertEqual(a.sent[0][1], system.ST_LOAD_ANSWER)


class NamesTest(unittest.TestCase):
    def test_meta_words_and_capability(self):
        reg = MetaRegistry()
        names = {name for _m, name in reg.entries_for_type(TLV_INT)}
        self.assertTrue({'cpus', 'total', 'free', 'uptime'} <= names)
        self.assertIn('os', {name for _m, name in reg.entries_for_type(TLV_STRING)})
        self.assertIn('load', {name for _m, name in reg.entries_for_type(TLV_FLOAT)})
        cap = json.loads(system.capability(26, 'umm_system').to_json())
        pairs = {s['name']: s.get('response_subtype') for s in cap['subtypes']}
        self.assertEqual(pairs['Info'], 102)       # U's ask waits for one subtype up
        self.assertEqual(pairs['Disk'], 104)
        self.assertEqual(pairs['Load'], 106)


if __name__ == '__main__':
    unittest.main()
