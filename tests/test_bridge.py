"""
Bridge behaviour across two (and three) live routers.

Every test runs twice: on Python routers and on C routers (skipped unless
umm-c is built).  The bridge itself always runs in-process.

    python3 -m unittest discover -s tests -v

How a remote subscription looks to an agent
-------------------------------------------
Subscribe on channel 7 (BRIDGE) with a RouterId TLV first, then any content
criteria.  Matching messages published on the far router's app bus arrive on
channel 7 with the source router's RouterId TLV in front of the original
payload.
"""

from __future__ import annotations

import os
import signal
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from umm.agent import UMMAgent                                    # noqa: E402
from umm.core.messages import Channel                             # noqa: E402
from umm.core.tlv import TLV_ROUTER_ID, decode_all                # noqa: E402
from umm.modules.bridge import (BridgeModule, ST_FORWARD_REQ,     # noqa: E402
                                ST_FORWARD_ACK, ST_FORWARD_CANCEL)
from umm.types._base import MatchOp                               # noqa: E402
from umm.types.builtin import IntType, RouterIdType               # noqa: E402

from test_slow_subscriber import _RouterThread, _wait_until, _free_port  # noqa: E402
from test_size_limits import C_ROUTER                             # noqa: E402
from test_basic_checks import _CRouterProc                        # noqa: E402

BRIDGE = int(Channel.BRIDGE)
A_ID, B_ID, C_ID = (1, 1), (1, 2), (1, 3)
SETTLE = 3.0          # generous upper bound for the bridge to reconcile


def _rid(site_node) -> int:
    return (site_node[0] << 16) | site_node[1]


def _ints(msg) -> list:
    """Int values of a message, skipping a leading RouterId tag."""
    tlvs = decode_all(msg.tdata.value)
    return [IntType().unpack(t.value) for t in tlvs if t.type_id == 2]


def _tag(msg):
    tlvs = decode_all(msg.tdata.value)
    if tlvs and tlvs[0].type_id == TLV_ROUTER_ID:
        return RouterIdType().unpack(tlvs[0].value)
    return None


class _BridgeFixture:
    """Routers, a bridge between A and B, and agent bookkeeping."""

    # ── router factory (overridden for the C router) ──────────────────────────
    def make_router(self, site_node, port=0):
        return _RouterThread(port=port, router_id=_rid(site_node))

    def setUp(self) -> None:
        import logging
        logging.getLogger('umm').setLevel(logging.CRITICAL)
        self.agents, self.bridges, self.routers = [], [], {}
        self.ra = self._router('A', A_ID)
        self.rb = self._router('B', B_ID)

    def tearDown(self) -> None:
        for a in self.agents:
            try:
                a.disconnect()
            except Exception:
                pass
        for b in self.bridges:
            b.stop()
        for r in self.routers.values():
            r.stop()

    def _router(self, name, site_node, port=0):
        r = self.make_router(site_node, port)
        r.start()
        self.routers[name] = r
        return r

    def bridge(self, ra=None, rb=None, start=True, **kw) -> BridgeModule:
        ra = ra or self.ra
        rb = rb or self.rb
        kw.setdefault('hb_interval', 1.0)
        kw.setdefault('hb_timeout', 2.0)
        kw.setdefault('reconnect_delay', 0.5)
        kw.setdefault('reconcile_interval', 2.0)
        b = BridgeModule(host_a='127.0.0.1', port_a=ra.port,
                         host_b='127.0.0.1', port_b=rb.port, **kw)
        self.bridges.append(b)
        if start:
            b.start()
            self.assertTrue(_wait_until(lambda: b.status()['sides']['B']['connected'], 5.0),
                            "bridge did not connect to B")
        return b

    def agent(self, router, name, **kw) -> UMMAgent:
        a = UMMAgent(host='127.0.0.1', port=router.port, process_name=name, **kw)
        self.assertTrue(a.connect())
        self.agents.append(a)
        return a

    def remote_sub(self, agent, mtype, subtype, site_node, criteria=(),
                   channel=BRIDGE):
        got = []
        reg = agent.register(mtype, subtype, lambda m: got.append(m),
                             channel=channel,
                             match_tlvs=[RouterIdType.make_tlv(*site_node)] + list(criteria))
        return got, reg

    def publish(self, agent, mtype, subtype, values):
        for v in values:
            agent.send(mtype, subtype, [IntType().make_tlv(v)])

    def mirrors(self, bridge, side) -> int:
        return bridge.status()['mirrors'][side]


class BridgeTests(_BridgeFixture):

    # ── remote subscriptions ──────────────────────────────────────────────────

    def test_remote_subscription_delivers_tagged_on_bridge_channel(self) -> None:
        br = self.bridge()
        sub = self.agent(self.ra, 'SubA')
        got, _ = self.remote_sub(sub, 500, 1, B_ID)
        local = []
        sub.register(500, 1, lambda m: local.append(m))           # A's app bus
        pub = self.agent(self.rb, 'PubB')
        self.assertTrue(_wait_until(lambda: self.mirrors(br, 'B') == 1, SETTLE))

        self.publish(pub, 500, 1, [1, 2, 3])
        self.assertTrue(_wait_until(lambda: len(got) == 3, SETTLE), f"got {len(got)}")
        self.assertEqual([_ints(m) for m in got], [[1], [2], [3]])
        self.assertTrue(all(_tag(m) == B_ID for m in got))
        self.assertTrue(all(m.channel == BRIDGE for m in got))
        time.sleep(0.3)
        self.assertEqual(local, [], "remote traffic leaked onto A's app bus")

    def test_content_criteria_after_routerid(self) -> None:
        self.bridge()
        sub = self.agent(self.ra, 'SubA')
        got, _ = self.remote_sub(sub, 500, 1, B_ID,
                                 [IntType().make_subscription_tlv(5, MatchOp.GT)])
        pub = self.agent(self.rb, 'PubB')
        time.sleep(SETTLE / 2)
        self.publish(pub, 500, 1, [3, 7, 4, 9])
        self.assertTrue(_wait_until(lambda: len(got) == 2, SETTLE))
        self.assertEqual([_ints(m) for m in got], [[7], [9]])

    def test_wildcard_and_wrong_router(self) -> None:
        br = self.bridge()
        sub = self.agent(self.ra, 'SubA')
        anyr, _ = self.remote_sub(sub, 500, 1, (0, 0))
        wrong, _ = self.remote_sub(sub, 500, 2, C_ID)               # not B
        pub = self.agent(self.rb, 'PubB')
        self.assertTrue(_wait_until(lambda: self.mirrors(br, 'B') == 1, SETTLE),
                        "only the wildcard subscription should be mirrored")
        self.publish(pub, 500, 1, [1])
        self.publish(pub, 500, 2, [2])
        self.assertTrue(_wait_until(lambda: len(anyr) == 1, SETTLE))
        time.sleep(0.3)
        self.assertEqual(wrong, [])

    def test_reverse_direction(self) -> None:
        self.bridge()
        sub = self.agent(self.rb, 'SubB')
        got, _ = self.remote_sub(sub, 501, 1, A_ID)
        pub = self.agent(self.ra, 'PubA')
        time.sleep(SETTLE / 2)
        self.publish(pub, 501, 1, [5])
        self.assertTrue(_wait_until(lambda: len(got) == 1, SETTLE))
        self.assertEqual(_tag(got[0]), A_ID)

    def test_subscriptions_made_before_bridge_starts(self) -> None:
        sub = self.agent(self.ra, 'SubA')
        got, _ = self.remote_sub(sub, 500, 1, B_ID)
        time.sleep(0.3)
        br = self.bridge()
        pub = self.agent(self.rb, 'PubB')
        self.assertTrue(_wait_until(lambda: self.mirrors(br, 'B') == 1, SETTLE))
        self.publish(pub, 500, 1, [1])
        self.assertTrue(_wait_until(lambda: len(got) == 1, SETTLE))

    # ── unsubscribing and leaving ─────────────────────────────────────────────

    def test_unsubscribe_stops_forwarding(self) -> None:
        br = self.bridge()
        sub = self.agent(self.ra, 'SubA')
        got, reg = self.remote_sub(sub, 500, 1, B_ID)
        pub = self.agent(self.rb, 'PubB')
        self.assertTrue(_wait_until(lambda: self.mirrors(br, 'B') == 1, SETTLE))
        sub.unregister(reg)
        self.assertTrue(_wait_until(lambda: self.mirrors(br, 'B') == 0, SETTLE),
                        "mirror not removed after unsubscribe")
        self.publish(pub, 500, 1, [1])
        time.sleep(0.5)
        self.assertEqual(got, [])

    def test_unrelated_unregister_leaves_mirror_alone(self) -> None:
        br = self.bridge()
        sub = self.agent(self.ra, 'SubA')
        got, _ = self.remote_sub(sub, 500, 1, B_ID)
        other = self.agent(self.ra, 'Other')
        pub = self.agent(self.rb, 'PubB')
        self.assertTrue(_wait_until(lambda: self.mirrors(br, 'B') == 1, SETTLE))
        for _ in range(3):                                       # churn
            r = other.register(42, 1, lambda m: None)
            other.unregister(r)
        r = sub.register(43, 1, lambda m: None)                  # same agent, local
        sub.unregister(r)
        time.sleep(1.0)
        self.assertEqual(self.mirrors(br, 'B'), 1)
        self.publish(pub, 500, 1, [1])
        self.assertTrue(_wait_until(lambda: len(got) == 1, SETTLE))

    def test_shared_spec_two_requesters(self) -> None:
        br = self.bridge()
        s1 = self.agent(self.ra, 'S1')
        s2 = self.agent(self.ra, 'S2')
        g1, r1 = self.remote_sub(s1, 500, 1, B_ID)
        g2, _ = self.remote_sub(s2, 500, 1, B_ID)
        pub = self.agent(self.rb, 'PubB')
        time.sleep(SETTLE / 2)
        self.assertEqual(self.mirrors(br, 'B'), 1, "identical specs share one mirror")
        self.publish(pub, 500, 1, [1])
        self.assertTrue(_wait_until(lambda: len(g1) == 1 and len(g2) == 1, SETTLE))
        time.sleep(0.3)
        self.assertEqual((len(g1), len(g2)), (1, 1), "duplicate forwarding")
        s1.unregister(r1)
        time.sleep(SETTLE / 2)
        self.publish(pub, 500, 1, [2])
        self.assertTrue(_wait_until(lambda: len(g2) == 2, SETTLE))
        self.assertEqual(len(g1), 1)

    def test_requester_disconnect_removes_mirror(self) -> None:
        br = self.bridge()
        sub = self.agent(self.ra, 'SubA')
        self.remote_sub(sub, 500, 1, B_ID)
        self.assertTrue(_wait_until(lambda: self.mirrors(br, 'B') == 1, SETTLE))
        sub.disconnect()
        self.agents.remove(sub)
        self.assertTrue(_wait_until(lambda: self.mirrors(br, 'B') == 0, SETTLE))

    # ── resilience ────────────────────────────────────────────────────────────

    def test_router_b_restart_resumes_forwarding(self) -> None:
        br = self.bridge()
        sub = self.agent(self.ra, 'SubA')
        got, _ = self.remote_sub(sub, 500, 1, B_ID)
        self.assertTrue(_wait_until(lambda: self.mirrors(br, 'B') == 1, SETTLE))

        port = self.rb.port
        self.rb.stop()
        self.assertTrue(_wait_until(
            lambda: not br.status()['sides']['B']['connected'], 5.0))
        self.rb = self._router('B', B_ID, port=port)
        self.assertTrue(_wait_until(
            lambda: br.status()['sides']['B']['connected'], 8.0), "bridge did not reconnect")
        pub = self.agent(self.rb, 'PubB')
        time.sleep(1.0)
        self.publish(pub, 500, 1, [1])
        self.assertTrue(_wait_until(lambda: len(got) == 1, SETTLE),
                        "forwarding did not resume after router B restart")

    def test_heartbeat_round_trip(self) -> None:
        br = self.bridge(hb_interval=0.5, hb_timeout=2.0)
        time.sleep(2.0)                            # quiet: pings must flow
        hb = br.status()['heartbeat']['B']
        self.assertIsNotNone(hb['last_echo_age'], "no heartbeat echo received")
        self.assertLess(hb['last_echo_age'], 1.5)
        self.assertTrue(hb['healthy'])
        self.assertEqual(hb['forced_reconnects'], 0)

    # ── ForwardRequest ────────────────────────────────────────────────────────

    def test_forward_request_cancel_and_dedupe(self) -> None:
        br = self.bridge()
        fa = self.agent(self.ra, 'FwdA')
        acks, got = [], []
        fa.register(11, ST_FORWARD_ACK, lambda m: acks.append(_ints(m)))
        fa.register(600, 1, lambda m: got.append(m), channel=BRIDGE)
        pub = self.agent(self.rb, 'PubB')
        req = [IntType().make_tlv(600), IntType().make_tlv(1)]
        fa.send(11, ST_FORWARD_REQ, req)
        fa.send(11, ST_FORWARD_REQ, req)                         # repeat
        self.assertTrue(_wait_until(lambda: len(acks) == 2, SETTLE))
        self.assertEqual(acks[0], [_rid(B_ID)])
        self.assertTrue(_wait_until(lambda: self.mirrors(br, 'B') == 1, SETTLE))

        self.publish(pub, 600, 1, [1])
        self.assertTrue(_wait_until(lambda: len(got) == 1, SETTLE))
        time.sleep(0.3)
        self.assertEqual(len(got), 1, "repeated request forwarded twice")
        self.assertEqual(_tag(got[0]), B_ID)

        fa.send(11, ST_FORWARD_CANCEL, req)
        self.assertTrue(_wait_until(lambda: self.mirrors(br, 'B') == 0, SETTLE))
        self.publish(pub, 600, 1, [2])
        time.sleep(0.5)
        self.assertEqual(len(got), 1)

    def test_forward_request_ends_when_requester_leaves(self) -> None:
        br = self.bridge()
        fa = self.agent(self.ra, 'FwdA')
        fa.send(11, ST_FORWARD_REQ, [IntType().make_tlv(600), IntType().make_tlv(1)])
        self.assertTrue(_wait_until(lambda: self.mirrors(br, 'B') == 1, SETTLE))
        fa.disconnect()
        self.agents.remove(fa)
        self.assertTrue(_wait_until(lambda: self.mirrors(br, 'B') == 0, SETTLE))

    # ── loops ─────────────────────────────────────────────────────────────────

    def test_ring_of_three_routers_does_not_loop(self) -> None:
        """A–B–C–A with app-bus (channel 1) wildcard subscriptions on every
        router: each publish reaches each neighbour exactly once."""
        rc = self._router('C', C_ID)
        self.bridge(self.ra, self.rb)
        self.bridge(self.rb, rc)
        self.bridge(rc, self.ra)
        got = {}
        for name, r in (('A', self.ra), ('B', self.rb), ('C', rc)):
            ag = self.agent(r, f'Sub{name}')
            got[name], _ = self.remote_sub(ag, 800, 1, (0, 0), channel=1)
        pubs = {n: self.agent(r, f'Pub{n}')
                for n, r in (('A', self.ra), ('B', self.rb), ('C', rc))}
        time.sleep(SETTLE)
        for n, p in pubs.items():
            self.publish(p, 800, 1, [ord(n)])
        self.assertTrue(_wait_until(lambda: all(len(v) >= 2 for v in got.values()),
                                    SETTLE))
        time.sleep(1.0)                             # anything still circulating?
        for name, msgs in got.items():
            sources = sorted(chr(_ints(m)[0]) for m in msgs)
            self.assertEqual(sources, sorted(set('ABC') - {name}),
                             f"router {name} received {sources}")

    # ── housekeeping stays off the app bus ────────────────────────────────────

    def test_list_subs_answered_on_service_not_bridge(self) -> None:
        """LIST_SUBS asked on SERVICE is answered on SERVICE; asked on the
        bridge channel it is an ordinary message (that channel keeps its own
        meanings) and nothing answers it."""
        from umm.core.messages import UMMSubType, Channel as Ch
        a = self.agent(self.ra, 'Asker')
        got = {}
        for ch in (1, BRIDGE, int(Ch.SERVICE)):
            a.register(1, int(UMMSubType.LIST_SUBS_RESPONSE),
                       lambda m, ch=ch: got.setdefault(ch, []).append(m), channel=ch)
        time.sleep(0.3)
        a.send(1, int(UMMSubType.LIST_SUBS), channel=BRIDGE)
        time.sleep(0.8)
        self.assertEqual(got, {}, "LIST_SUBS on the bridge channel was answered")
        a.send(1, int(UMMSubType.LIST_SUBS), channel=int(Ch.SERVICE))
        self.assertTrue(_wait_until(lambda: int(Ch.SERVICE) in got, 3.0), "no reply on SERVICE")
        time.sleep(0.5)
        self.assertEqual(set(got), {int(Ch.SERVICE)}, f"reply also went to {set(got)}")
        self.assertEqual(got[int(Ch.SERVICE)][0].origin.id, 0, "the reply is not from the router")

    def test_bridge_keeps_its_queries_off_the_app_bus(self) -> None:
        """With a remote subscription in place and the safety-net re-read
        running every second, nothing about LIST_SUBS appears on channel 1."""
        from umm.core.messages import UMMSubType
        app = []
        watch = self.agent(self.ra, 'AppWatcher')
        for st in (UMMSubType.LIST_SUBS, UMMSubType.LIST_SUBS_RESPONSE):
            watch.register(1, int(st), lambda m: app.append(m), channel=1)
        br = self.bridge(reconcile_interval=1.0)
        sub = self.agent(self.ra, 'SubA')
        got, _ = self.remote_sub(sub, 500, 1, B_ID)
        self.assertTrue(_wait_until(lambda: self.mirrors(br, 'B') >= 1, SETTLE))
        time.sleep(2.5)                             # two or more full re-reads
        self.assertEqual(app, [], "bridge LIST_SUBS traffic appeared on the app bus")
        pub = self.agent(self.rb, 'PubB')           # and the bridge still works
        self.publish(pub, 500, 1, [7])
        self.assertTrue(_wait_until(lambda: got, SETTLE))

    def test_bridge_ignores_list_subs_replies_from_agents(self) -> None:
        """Only the router's own LIST_SUBS reply is believed."""
        import threading
        from umm.modules.bridge import RouterSide
        from umm.core.messages import AttachId
        from umm.core.tlv import TLV
        side = RouterSide.__new__(RouterSide)
        side.label, side._q_event, side._q_filter, side._q_result = 'A', threading.Event(), None, None

        class Fake:
            def __init__(self, origin_id):
                self.origin = AttachId(router=1, id=origin_id)
                payload = TLV(type_id=18, value=b'{"subscriptions": []}\x00')
                self.tdata = TLV(type_id=11, value=payload.encode())
        side._on_list_subs(Fake(5))                 # an agent's forgery
        self.assertFalse(side._q_event.is_set())
        side._on_list_subs(Fake(0))                 # the router
        self.assertTrue(side._q_event.is_set())


class PythonRouterBridgeTest(BridgeTests, unittest.TestCase):
    pass


@unittest.skipUnless(os.path.isfile(C_ROUTER), "C router not built (make -C umm-c)")
class CRouterBridgeTest(BridgeTests, unittest.TestCase):

    def make_router(self, site_node, port=0):
        return _CRouterProc(port=port, router_id=f'{site_node[0]}.{site_node[1]}')

    def test_heartbeat_detects_frozen_router(self) -> None:
        """Router B stops responding but keeps its socket open (SIGSTOP):
        the heartbeat must notice and force a reconnect."""
        br = self.bridge(hb_interval=0.5, hb_timeout=1.5)
        time.sleep(1.0)
        self.rb.proc.send_signal(signal.SIGSTOP)
        try:
            self.assertTrue(_wait_until(
                lambda: br.status()['heartbeat']['B']['forced_reconnects'] >= 1, 6.0),
                "frozen router B was not detected")
        finally:
            self.rb.proc.send_signal(signal.SIGCONT)
        self.assertTrue(_wait_until(
            lambda: br.status()['heartbeat']['B']['healthy'], 8.0),
            "bridge did not recover after router B resumed")


if __name__ == '__main__':
    unittest.main()
