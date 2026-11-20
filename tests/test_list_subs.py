"""
LIST_SUBS (UMM 114 → 115), with and without the per-agent filter, and
RouterId matching — identical on the Python and C routers.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from umm.agent import UMMAgent                                    # noqa: E402
from umm.core.messages import MType, UMMSubType                   # noqa: E402
from umm.core.tlv import TLV_JSON, decode_all                     # noqa: E402
from umm.types._base import MatchOp                               # noqa: E402
from umm.types.builtin import IntType, RouterIdType               # noqa: E402

from test_slow_subscriber import _RouterThread, _wait_until       # noqa: E402
from test_size_limits import C_ROUTER, _AgentsMixin               # noqa: E402
from test_basic_checks import _CRouterProc                        # noqa: E402


def list_subs(agent: UMMAgent, attach_id=None, timeout: float = 3.0) -> dict:
    """Ask the router for its subscription table (optionally one agent's)."""
    box, ev = [], threading.Event()

    def on_resp(msg):
        for tlv in decode_all(msg.tdata.value):
            if tlv.type_id == TLV_JSON:
                box.append(json.loads(tlv.value.rstrip(b'\x00').decode()))
                ev.set()

    rid = agent.register(int(MType.UMM), int(UMMSubType.LIST_SUBS_RESPONSE), on_resp)
    tlvs = [IntType().make_tlv(attach_id)] if attach_id is not None else None
    agent.send(int(MType.UMM), int(UMMSubType.LIST_SUBS), tlvs)
    ev.wait(timeout)
    agent.unregister(rid)
    if not box:
        raise AssertionError("no LIST_SUBS_RESPONSE")
    return box[0]


def _spec(entry: dict) -> tuple:
    return (entry['agent_name'], entry['channel'], entry['mtype'],
            entry['subtype'], entry['match_hex'])


class _Scenario(_AgentsMixin):
    """Same agents and subscriptions on whichever router setUp starts."""

    def _populate(self):
        a = self._agent(self.port, 'Alpha')
        a.register(500, 1, lambda m: None)
        a.register(500, 2, lambda m: None, channel=7,
                   match_tlvs=[RouterIdType.make_tlv(1, 2),
                               IntType().make_subscription_tlv(5, MatchOp.GT)])
        b = self._agent(self.port, 'Beta')
        b.register(600, 0, lambda m: None, channel=0)
        q = self._agent(self.port, 'Asker')
        time.sleep(0.3)
        return a, b, q

    def test_full_table(self) -> None:
        a, b, q = self._populate()
        data = list_subs(q)
        self.assertNotIn('attach_id', data)
        specs = {_spec(e) for e in data['subscriptions']}
        self.assertIn(('Alpha', 1, 500, 1, ''), specs)
        self.assertIn(('Beta', 0, 600, 0, ''), specs)
        routerid_rows = [e for e in data['subscriptions']
                         if e['agent_name'] == 'Alpha' and e['subtype'] == 2]
        self.assertEqual(len(routerid_rows), 1)
        self.assertEqual(routerid_rows[0]['channel'], 7)
        self.assertTrue(routerid_rows[0]['match_hex'].startswith('00000011'),
                        "RouterId TLV should be first in match bytes")
        for e in data['subscriptions']:
            self.assertEqual(set(e), {'reg_id', 'attach_id', 'agent_name',
                                      'agent_mtype', 'channel', 'mtype',
                                      'subtype', 'match_hex'})

    def test_filtered_by_agent(self) -> None:
        a, b, q = self._populate()
        data = list_subs(q, attach_id=b.attach_id.id)
        self.assertEqual(data['attach_id'], b.attach_id.id)
        self.assertEqual([_spec(e) for e in data['subscriptions']],
                         [('Beta', 0, 600, 0, '')])
        self.assertEqual(list_subs(q, attach_id=9999)['subscriptions'], [])

    def test_routerid_wildcard_and_exact_match(self) -> None:
        got_any, got_12, got_13 = [], [], []
        s = self._agent(self.port, 'Sub')
        s.register(700, 1, lambda m: got_any.append(m), channel=7,
                   match_tlvs=[RouterIdType.make_tlv(0, 0)])
        s.register(700, 1, lambda m: got_12.append(m), channel=7,
                   match_tlvs=[RouterIdType.make_tlv(1, 2)])
        s.register(700, 1, lambda m: got_13.append(m), channel=7,
                   match_tlvs=[RouterIdType.make_tlv(1, 3)])
        p = self._agent(self.port, 'Pub')
        time.sleep(0.3)
        p.send(700, 1, [RouterIdType.make_tlv(1, 2), IntType().make_tlv(1)],
               channel=7)
        self.assertTrue(_wait_until(lambda: got_any and got_12, 2.0))
        time.sleep(0.2)
        self.assertEqual((len(got_any), len(got_12), len(got_13)), (1, 1, 0))


class PythonListSubsTest(_Scenario, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.rt = _RouterThread()
        self.rt.start()
        self.port = self.rt.port

    def tearDown(self):
        super().tearDown()
        self.rt.stop()


@unittest.skipUnless(os.path.isfile(C_ROUTER), "C router not built (make -C umm-c)")
class CListSubsTest(_Scenario, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.rt = _CRouterProc()
        self.rt.start()
        self.port = self.rt.port

    def tearDown(self):
        super().tearDown()
        self.rt.stop()


@unittest.skipUnless(os.path.isfile(C_ROUTER), "C router not built (make -C umm-c)")
class SameAnswerBothRoutersTest(unittest.TestCase):
    """The two routers give the same table for the same agents."""

    def _table(self, router) -> list:
        sc = _Scenario()
        sc.port = router.port
        sc.agents, sc.socks = [], []
        sc.assertTrue = self.assertTrue
        try:
            sc._populate()
            q = sc.agents[-1]
            rows = list_subs(q)['subscriptions']
            return sorted((_spec(e), e['reg_id']) for e in rows
                          if e['agent_name'] != 'Asker')
        finally:
            sc.tearDown()

    def test_same_table(self) -> None:
        py = _RouterThread(); py.start()
        c = _CRouterProc(); c.start()
        try:
            self.assertEqual(self._table(py), self._table(c))
        finally:
            py.stop(); c.stop()


if __name__ == '__main__':
    unittest.main()
