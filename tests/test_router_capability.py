"""
The routers' own capability replies (UMM, 51 → 52) — and that what each
router advertises is what it actually does.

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
from umm.core.messages import Channel, MType, UMMSubType          # noqa: E402
from umm.core.tlv import TLV_INT, TLV_STRING, TLV_JSON, decode_all  # noqa: E402
from umm.types.builtin import IntType                             # noqa: E402

from test_slow_subscriber import _RouterThread, _wait_until       # noqa: E402
from test_size_limits import C_ROUTER                             # noqa: E402
from test_basic_checks import _CRouterProc                        # noqa: E402

UMM = int(MType.UMM)
SPEC_KEYS = {'subtype', 'name', 'description', 'direction', 'input_tlvs',
             'output_tlvs', 'response_subtype', 'responds_to', 'notes'}


def router_capability(agent: UMMAgent, payload=None, timeout: float = 2.0):
    """Send a capability query; return the router's descriptor, or None."""
    got, ev = [], threading.Event()

    def on_resp(msg):
        tlvs = decode_all(msg.tdata.value)
        if not tlvs or tlvs[0].type_id != TLV_INT:
            return
        if IntType().unpack(tlvs[0].value) != UMM:
            return                                     # some other agent's
        for t in tlvs[1:]:
            if t.type_id in (TLV_STRING, TLV_JSON):
                got.append(json.loads(t.value.rstrip(b'\x00').decode()))
                ev.set()

    rid = agent.register(UMM, int(UMMSubType.CAPABILITY_RESPONSE), on_resp,
                         channel=int(Channel.META))
    agent.send(UMM, int(UMMSubType.CAPABILITY_QUERY), payload)
    ev.wait(timeout)
    time.sleep(0.2)                                    # catch duplicates
    agent.unregister(rid)
    return got


class _CapabilityTests:

    def make_router(self):
        raise NotImplementedError

    def setUp(self):
        import logging
        logging.getLogger('umm').setLevel(logging.CRITICAL)
        self.rt = self.make_router()
        self.rt.start()
        self.agent = UMMAgent(host='127.0.0.1', port=self.rt.port, process_name='Asker')
        self.assertTrue(self.agent.connect())

    def tearDown(self):
        self.agent.disconnect()
        self.rt.stop()

    def cap(self):
        replies = router_capability(self.agent, [IntType().make_tlv(UMM)])
        self.assertEqual(len(replies), 1, f"expected one router reply, got {len(replies)}")
        return replies[0]

    # ── answering ─────────────────────────────────────────────────────────────

    def test_targeted_query(self) -> None:
        cap = self.cap()
        self.assertEqual(cap['what'], 'Router')
        self.assertEqual(cap['mtype'], UMM)
        self.assertTrue(cap['subtypes'])
        for s in cap['subtypes']:
            self.assertEqual(set(s), SPEC_KEYS, f"subtype {s.get('subtype')}")
            self.assertIn(s['direction'], ('in', 'out'))

    def test_broadcast_query(self) -> None:
        self.assertEqual(len(router_capability(self.agent)), 1)

    def test_query_for_another_mtype_is_ignored(self) -> None:
        self.assertEqual(router_capability(self.agent, [IntType().make_tlv(5)]), [])

    # ── honesty ───────────────────────────────────────────────────────────────

    def test_requests_and_replies_point_at_each_other(self) -> None:
        subs = {s['subtype']: s for s in self.cap()['subtypes']}
        for st, s in subs.items():
            if s['response_subtype'] is not None:
                r = subs.get(s['response_subtype'])
                self.assertIsNotNone(r, f"{s['name']} replies on unadvertised {s['response_subtype']}")
                self.assertEqual(r['direction'], 'out')
                self.assertEqual(r['responds_to'], st)
            if s['responds_to'] is not None:
                q = subs.get(s['responds_to'])
                self.assertIsNotNone(q, f"{s['name']} answers unadvertised {s['responds_to']}")
                self.assertEqual(q['response_subtype'], st)

    def test_every_advertised_request_gets_its_reply(self) -> None:
        """Send each advertised request that needs no payload and check the
        advertised reply arrives."""
        cap = self.cap()
        checked = 0
        for s in cap['subtypes']:
            if s['direction'] != 'in' or s['response_subtype'] is None:
                continue
            if any(t['required'] for t in s['input_tlvs']):
                continue                       # needs a payload (e.g. MatchQuery)
            got, ev = [], threading.Event()
            rid = self.agent.register(
                UMM, s['response_subtype'],
                lambda m, g=got, e=ev: (g.append(m), e.set()), channel=0)
            self.agent.send(UMM, s['subtype'])
            ev.wait(2.0)
            self.agent.unregister(rid)
            self.assertTrue(got, f"{s['name']} ({s['subtype']}) advertised a reply "
                                 f"on {s['response_subtype']} but none arrived")
            checked += 1
        self.assertGreaterEqual(checked, 3)

    def test_version_request_sends_only_a_version_reply(self) -> None:
        got = {54: [], 56: []}
        regs = [self.agent.register(UMM, st, lambda m, st=st: got[st].append(m), channel=0)
                for st in got]
        self.agent.send(UMM, int(UMMSubType.VERSION_REQUEST))
        self.assertTrue(_wait_until(lambda: got[54], 2.0), "no VersionResponse")
        time.sleep(0.3)
        for r in regs:
            self.agent.unregister(r)
        self.assertEqual(got[56], [], "VersionRequest also produced a StatusResponse")
        tlv_types = [t.type_id for t in decode_all(got[54][0].tdata.value)]
        self.assertEqual(tlv_types, [TLV_INT, 16, TLV_STRING])   # Int, MsgRef, Char

    def test_list_subs_filter_is_described(self) -> None:
        subs = {s['subtype']: s for s in self.cap()['subtypes']}
        ls = subs[int(UMMSubType.LIST_SUBS)]
        self.assertEqual(ls['response_subtype'], int(UMMSubType.LIST_SUBS_RESPONSE))
        self.assertEqual([(t['type_id'], t['required']) for t in ls['input_tlvs']],
                         [(TLV_INT, False)])


class PythonRouterCapabilityTest(_CapabilityTests, unittest.TestCase):
    def make_router(self):
        return _RouterThread()


@unittest.skipUnless(os.path.isfile(C_ROUTER), "C router not built (make -C umm-c)")
class CRouterCapabilityTest(_CapabilityTests, unittest.TestCase):
    def make_router(self):
        return _CRouterProc()

    def test_shared_messages_described_identically(self) -> None:
        """Where both routers handle a message, they describe it the same."""
        py = _RouterThread(); py.start()
        try:
            a = UMMAgent(host='127.0.0.1', port=py.port, process_name='Asker')
            a.connect()
            py_cap = router_capability(a, [IntType().make_tlv(UMM)])[0]
            a.disconnect()
        finally:
            py.stop()
        c_subs = {s['subtype']: s for s in self.cap()['subtypes']}
        py_subs = {s['subtype']: s for s in py_cap['subtypes']}
        for st in sorted(set(c_subs) & set(py_subs)):
            if st == int(UMMSubType.LIST_SUBS_RESPONSE):
                # the C router may truncate a large table; noted in its text
                keys = ('name', 'direction', 'response_subtype', 'responds_to')
            else:
                keys = ('name', 'direction', 'description', 'response_subtype',
                        'responds_to', 'input_tlvs', 'output_tlvs')
            for k in keys:
                self.assertEqual(c_subs[st][k], py_subs[st][k], f"subtype {st} field {k}")
        self.assertTrue(set(c_subs) <= set(py_subs),
                        f"C router advertises {sorted(set(c_subs) - set(py_subs))} "
                        f"that the Python router does not")


if __name__ == '__main__':
    unittest.main()
