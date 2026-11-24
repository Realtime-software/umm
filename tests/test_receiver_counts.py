"""
Receiver counts: who receives a message, by kind — critical (attached with
PERM_KEEP_CONN), non-critical, observers (MONITOR).  So a sender can tell
whether anything but observers got it.

    python3 -m unittest tests.test_receiver_counts -v

- A message sent with MsgFlag.SEND_RCVS gets RECEIVER_COUNT (119) back to
  the sender: MsgRef Int(critical) Int(non-critical) Int(observers).  An
  agent counts once however many of its subscriptions match.
- RECEIVER_QUERY (120) Int mtype, Int subtype [, Int channel] [fields]:
  who would receive it — RECEIVER_COUNTS (121), nothing delivered; asked on
  SERVICE it is answered there.  Fields are matched against subscriptions'
  criteria.
- Neither 119 nor 121 may be sent by an agent.
- Console tabs attach as observers.

On the Python router and the C router (skipped unless built: make -C umm-c).
"""

from __future__ import annotations

import struct
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.agent import UMMAgent                                   # noqa: E402
from umm.core.messages import (UMMSubType as S, Channel, AttachFlag,   # noqa: E402
                               MsgFlag)
from umm.core.tlv import TLV, TLV_INT, TLV_MSGREF, decode_all     # noqa: E402
from umm.types.builtin import IntType                            # noqa: E402
from umm.types._base import MatchOp                               # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402

C_ROUTER = ROOT / 'umm-c' / 'build' / 'umm_router_bin'
MT, ST = 9400, 7
SVC = int(Channel.SERVICE)


def _int(n):
    return TLV(type_id=TLV_INT, value=struct.pack('!i', n))


def _ints(msg):
    return [struct.unpack('!i', t.value[:4])[0] for t in decode_all(msg.tdata.value)
            if t.type_id == TLV_INT]


def _wait(cond, secs=4.0):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


class _RouterTest:
    router_cmd: list = []

    def setUp(self):
        self.port = free_port()
        self.router = subprocess.Popen(self.router_cmd + ['--port', str(self.port)], cwd=ROOT,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertTrue(wait_listening(self.port), "router did not start")
        self.agents = []
        self.got = {}

    def tearDown(self):
        for a in self.agents:
            try:
                a.disconnect()
            except Exception:
                pass
        self.router.kill()
        self.router.wait()

    def agent(self, name, flags=0):
        a = UMMAgent(host='127.0.0.1', port=self.port, process_name=name, flags=flags)
        a.connect()
        self.agents.append(a)
        return a

    def receivers(self):
        """Two critical, one non-critical (subscribed twice), two observers."""
        for name, flags, n in (('Crit1', AttachFlag.PERM_KEEP_CONN, 1),
                               ('Crit2', AttachFlag.PERM_KEEP_CONN, 1),
                               ('Plain', 0, 2),
                               ('Watch1', AttachFlag.MONITOR, 1),
                               ('Watch2', AttachFlag.MONITOR | AttachFlag.PERM_KEEP_CONN, 1)):
            a = self.agent(name, int(flags))
            for _ in range(n):
                a.register(MT, ST, lambda m, name=name: self.got.setdefault(name, []).append(m))
        time.sleep(0.4)

    def sender(self):
        s = self.agent('Sender')
        counts = []
        s.register(1, int(S.RECEIVER_COUNT), counts.append)
        time.sleep(0.3)
        return s, counts

    # ── SEND_RCVS ─────────────────────────────────────────────────────────────

    def test_send_rcvs_counts_by_kind(self):
        self.receivers()
        s, counts = self.sender()
        s.send(MT, ST, [_int(5)], flags=int(MsgFlag.SEND_RCVS))
        self.assertTrue(_wait(lambda: counts), "no RECEIVER_COUNT")
        self.assertEqual(_ints(counts[0]), [2, 1, 2])
        ref = [t for t in decode_all(counts[0].tdata.value) if t.type_id == TLV_MSGREF][0]
        rid, aid, _ = struct.unpack('!III', ref.value)
        self.assertEqual(aid, s.attach_id.id)
        self.assertTrue(_wait(lambda: self.got.get('Plain') and self.got.get('Crit1')),
                        "the message itself was not delivered")

    def test_only_observers(self):
        a = self.agent('Watch', int(AttachFlag.MONITOR))
        a.register(MT, ST, lambda m: None)
        time.sleep(0.3)
        s, counts = self.sender()
        s.send(MT, ST, flags=int(MsgFlag.SEND_RCVS))
        self.assertTrue(_wait(lambda: counts))
        self.assertEqual(_ints(counts[0]), [0, 0, 1])

    def test_no_count_without_the_flag(self):
        self.receivers()
        s, counts = self.sender()
        s.send(MT, ST)
        time.sleep(0.6)
        self.assertEqual(counts, [])

    def test_nobody(self):
        s, counts = self.sender()
        s.send(MT, ST, flags=int(MsgFlag.SEND_RCVS))
        self.assertTrue(_wait(lambda: counts))
        self.assertEqual(_ints(counts[0]), [0, 0, 0])

    # ── RECEIVER_QUERY ────────────────────────────────────────────────────────

    def _query(self, tlvs, channel=1):
        q = self.agent('Asker')
        got = {}
        for ch in (1, SVC):
            q.register(1, int(S.RECEIVER_COUNTS),
                       lambda m, ch=ch: got.setdefault(ch, []).append(_ints(m)), channel=ch)
        time.sleep(0.3)
        q.send(1, int(S.RECEIVER_QUERY), tlvs, channel=channel)
        self.assertTrue(_wait(lambda: got.get(channel)), "no RECEIVER_COUNTS")
        time.sleep(0.3)
        return got

    def test_query_counts_and_delivers_nothing(self):
        self.receivers()
        got = self._query([_int(MT), _int(ST)])
        self.assertEqual(got[1][0], [MT, ST, 1, 2, 1, 2])
        self.assertEqual(self.got, {}, "the query delivered a message")

    def test_query_on_service_answered_there(self):
        self.receivers()
        got = self._query([_int(MT), _int(ST), _int(1)], channel=SVC)
        self.assertEqual(got[SVC][0], [MT, ST, 1, 2, 1, 2])
        self.assertNotIn(1, got)

    def test_query_other_channel(self):
        self.receivers()
        got = self._query([_int(MT), _int(ST), _int(5)])
        self.assertEqual(got[1][0], [MT, ST, 5, 0, 0, 0])

    def test_query_with_fields(self):
        a = self.agent('Big', int(AttachFlag.PERM_KEEP_CONN))
        a.register(MT, ST, lambda m: None,
                   match_tlvs=[IntType().make_subscription_tlv(10, MatchOp.GT)])
        b = self.agent('Any')
        b.register(MT, ST, lambda m: None)
        time.sleep(0.3)
        got = self._query([_int(MT), _int(ST), _int(1), _int(50)])
        self.assertEqual(got[1][0], [MT, ST, 1, 1, 1, 0])
        got2 = self._query([_int(MT), _int(ST), _int(1), _int(3)])
        self.assertIn([MT, ST, 1, 0, 1, 0], got2[1])

    # ── router-only ───────────────────────────────────────────────────────────

    def test_agents_may_not_send_counts(self):
        w = self.agent('Watch', int(AttachFlag.MONITOR))
        seen = []
        for st in (S.RECEIVER_COUNT, S.RECEIVER_COUNTS):
            w.register(1, int(st), seen.append)
        time.sleep(0.3)
        s = self.agent('Forger')
        for st in (S.RECEIVER_COUNT, S.RECEIVER_COUNTS):
            s.send(1, int(st), [_int(1), _int(2), _int(3)])
        time.sleep(0.6)
        self.assertEqual(seen, [])


class PythonRouterTest(_RouterTest, unittest.TestCase):
    router_cmd = [sys.executable, '-m', 'umm.router']


@unittest.skipUnless(C_ROUTER.exists(), "C router not built (make -C umm-c)")
class CRouterTest(_RouterTest, unittest.TestCase):
    router_cmd = [str(C_ROUTER)]


class ConsoleObserverTest(unittest.TestCase):

    def test_console_tabs_attach_as_observers(self):
        src = (ROOT / 'umm_gui' / 'server.py').read_text()
        self.assertIn('flags=int(AttachFlag.MONITOR) |', src)


if __name__ == '__main__':
    unittest.main()
