"""
Bridge behaviour across two (and three) live routers.

Every test runs twice: on Python routers and on C routers (skipped unless
umm-c is built).  The bridge itself runs in-process.

    python3 -m unittest tests.test_bridge -v

The bridge forwards what it is asked to — by its options (forwards_to_a /
forwards_to_b) or by a ForwardRequest from any agent — and never cares who
asked.  Copies arrive on the receiving router's channel 7 with the source
router's RouterId in front.
"""

from __future__ import annotations

import json
import os
import socket
import struct
import subprocess
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from umm.agent import UMMAgent                                    # noqa: E402
from umm.core.messages import Channel                             # noqa: E402
from umm.core.tlv import (TLV_ROUTER_ID, decode_all, split_source_router,   # noqa: E402
                          META_SOURCE_ROUTER)
from umm.modules.bridge import (BridgeModule, ST_FORWARD_REQ,     # noqa: E402
                                ST_FORWARD_ACK, ST_FORWARD_CANCEL, ST_STATUS,
                                ST_STATUS_REPLY)
from umm.types.builtin import IntType, RouterIdType               # noqa: E402

from test_slow_subscriber import _RouterThread, _wait_until       # noqa: E402
from test_size_limits import C_ROUTER                             # noqa: E402
from test_basic_checks import _CRouterProc                        # noqa: E402

BRIDGE = int(Channel.BRIDGE)
A_ID, B_ID, C_ID = (1, 1), (1, 2), (1, 3)
SETTLE = 3.0


def _rid(site_node) -> int:
    return (site_node[0] << 16) | site_node[1]


def _ints(msg) -> list:
    return [IntType().unpack(t.value) for t in decode_all(msg.tdata.value) if t.type_id == 2]


def _tag(msg):
    return split_source_router(decode_all(msg.tdata.value))[1]


def _i(v):
    return IntType().make_tlv(v)


class _BridgeFixture:

    def make_router(self, site_node, port=0):
        return _RouterThread(port=port, router_id=_rid(site_node))

    def setUp(self) -> None:
        import logging
        logging.getLogger('umm').setLevel(logging.CRITICAL)
        self.agents, self.bridges, self.routers, self.procs = [], [], {}, []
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
        for p in self.procs:
            p.kill()
            p.wait()
        for r in self.routers.values():
            r.stop()

    def _router(self, name, site_node, port=0):
        r = self.make_router(site_node, port)
        r.start()
        self.routers[name] = r
        return r

    def bridge(self, ra=None, rb=None, start=True, **kw) -> BridgeModule:
        ra, rb = ra or self.ra, rb or self.rb
        kw.setdefault('reconnect_delay', 0.5)
        b = BridgeModule(host_a='127.0.0.1', port_a=ra.port,
                         host_b='127.0.0.1', port_b=rb.port, **kw)
        self.bridges.append(b)
        if start:
            b.start()
            self.assertTrue(_wait_until(lambda: b.status()['sides']['B']['connected'], 5.0),
                            "bridge did not connect to B")
            time.sleep(0.5)
        return b

    def agent(self, router, name) -> UMMAgent:
        a = UMMAgent(host='127.0.0.1', port=router.port, process_name=name)
        self.assertTrue(a.connect())
        self.agents.append(a)
        return a

    def watch(self, router, mtype, subtype=0, channel=BRIDGE, name='Watch'):
        got = []
        self.agent(router, name).register(mtype, subtype, lambda m: got.append(m),
                                          channel=channel)
        return got

    def active(self, bridge):
        return [f for f in bridge.status()['forwards'] if f['active']]


class BridgeTests(_BridgeFixture):

    # ── forwards from the bridge's options ────────────────────────────────────

    def test_option_forward_to_a(self) -> None:
        self.bridge(forwards_to_a=[(500, 1)])
        got = self.watch(self.ra, 500)
        local = self.watch(self.ra, 500, channel=1, name='Local')   # app bus on A
        pub = self.agent(self.rb, 'PubB')
        time.sleep(0.5)
        pub.send(500, 1, [_i(7)])
        pub.send(500, 2, [_i(8)])                                   # not forwarded
        self.assertTrue(_wait_until(lambda: got, SETTLE))
        time.sleep(0.5)
        self.assertEqual([(m.subtype, _tag(m), _ints(m), m.channel) for m in got],
                         [(1, B_ID, [7], BRIDGE)])
        self.assertEqual(local, [])                                 # never on A's app bus

    def test_source_router_comes_last_and_named(self) -> None:
        """The copy is the message as sent, then RouterId[source-router]: a
        subscriber's positional criteria line up with the original fields,
        and a keyed criterion picks the source router out wherever it is."""
        from umm.types._base import MatchOp
        from umm.core.tlv import TLV
        import struct
        self.bridge(forwards_to_a=[(500, 1)])
        over, from_b, from_c = [], [], []
        w = self.agent(self.ra, 'Crit')
        w.register(500, 1, over.append, channel=BRIDGE,
                   match_tlvs=[IntType().make_subscription_tlv(5, MatchOp.GT)])
        src = lambda sn: TLV(type_id=TLV_ROUTER_ID, value=struct.pack('!HH', *sn),
                             meta=META_SOURCE_ROUTER)
        w.register(500, 1, from_b.append, channel=BRIDGE, match_tlvs=[src(B_ID)])
        w.register(500, 1, from_c.append, channel=BRIDGE, match_tlvs=[src((1, 3))])
        pub = self.agent(self.rb, 'PubB')
        time.sleep(0.5)
        pub.send(500, 1, [_i(3), _i(9)])
        pub.send(500, 1, [_i(7), _i(9)])
        self.assertTrue(_wait_until(lambda: len(from_b) == 2, SETTLE))
        time.sleep(0.5)
        tlvs = decode_all(from_b[0].tdata.value)
        self.assertEqual((tlvs[-1].type_id, tlvs[-1].meta), (TLV_ROUTER_ID, META_SOURCE_ROUTER))
        self.assertEqual(_ints(from_b[0]), [3, 9])
        self.assertEqual([_ints(m) for m in over], [[7, 9]])
        self.assertEqual(from_c, [])

    def test_option_forward_to_b_any_subtype(self) -> None:
        self.bridge(forwards_to_b=[(500, 0)])
        got = self.watch(self.rb, 500)
        pub = self.agent(self.ra, 'PubA')
        time.sleep(0.5)
        pub.send(500, 1, [_i(1)])
        pub.send(500, 2, [_i(2)])
        self.assertTrue(_wait_until(lambda: len(got) == 2, SETTLE))
        self.assertEqual(sorted(_ints(m)[0] for m in got), [1, 2])
        self.assertTrue(all(_tag(m) == A_ID for m in got))

    def test_overlapping_forwards_send_one_copy(self) -> None:
        self.bridge(forwards_to_a=[(500, 0), (500, 1)])
        got = self.watch(self.ra, 500)
        pub = self.agent(self.rb, 'PubB')
        time.sleep(0.5)
        pub.send(500, 1, [_i(1)])
        self.assertTrue(_wait_until(lambda: got, SETTLE))
        time.sleep(0.5)
        self.assertEqual(len(got), 1)

    def test_next_sender_is_not_taken_for_a_repeat(self) -> None:
        """A router reuses attach ids and each connection numbers its messages
        from 1, so one sender after another can send a message with the same
        origin and number: it is still a new message, and must cross."""
        self.bridge(forwards_to_a=[(500, 0)])
        got = self.watch(self.ra, 500)
        time.sleep(0.3)
        for n in (1, 2, 3):
            pub = self.agent(self.rb, f'Pub{n}')
            time.sleep(0.3)
            pub.send(500, 1, [_i(n)])
            time.sleep(0.3)
            pub.disconnect()
            time.sleep(0.3)
        self.assertTrue(_wait_until(lambda: len(got) == 3, SETTLE), f"got {len(got)} of 3")
        self.assertEqual(sorted(_ints(m)[0] for m in got), [1, 2, 3])

    # ── ForwardRequests: from anyone, not tied to who sent them ───────────────

    def test_request_outlives_its_sender(self) -> None:
        br = self.bridge()
        got = self.watch(self.ra, 600)
        asker = self.agent(self.ra, 'Asker')
        acks = []
        asker.register(11, ST_FORWARD_ACK, lambda m: acks.append(m))
        time.sleep(0.3)
        asker.send(11, ST_FORWARD_REQ, [_i(600), _i(1)])
        self.assertTrue(_wait_until(lambda: acks, SETTLE))
        self.assertEqual(_ints(acks[0]), [_rid(B_ID)])
        asker.disconnect()                       # the forward does not care
        self.agents.remove(asker)
        time.sleep(0.5)
        pub = self.agent(self.rb, 'PubB')
        time.sleep(0.3)
        pub.send(600, 1, [_i(5)])
        self.assertTrue(_wait_until(lambda: got, SETTLE), "forward ended with its sender")
        self.assertEqual(len(self.active(br)), 1)

    def test_send_tool_and_parser(self) -> None:
        """Ask with the send tool, watch with a plain parser on channel 7."""
        env = dict(os.environ, PYTHONPATH=ROOT)
        parser = subprocess.Popen(
            [sys.executable, '-m', 'umm.modules.parser', '--router', '127.0.0.1', '--port',
             str(self.ra.port), '--channel', '7', '--mtype', '5001', '--no-color'],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.procs.append(parser)
        self.bridge()
        r = subprocess.run([sys.executable, '-m', 'umm.tools.send', '--router', '127.0.0.1',
                            '--port', str(self.ra.port), 'Bridge,ForwardRequest', 'Int', '5001',
                            'Int', '102'], cwd=ROOT, env=env, capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        pump = self.agent(self.rb, 'Pump')
        time.sleep(0.5)
        pump.send(5001, 102, [_i(3)])
        time.sleep(1.5)
        parser.terminate()
        out = parser.communicate(timeout=10)[0]
        lines = [l for l in out.splitlines() if 'RouterId[source-router] 1.2' in l]
        self.assertEqual(len(lines), 1, out)
        self.assertIn('Int 3  RouterId[source-router] 1.2', lines[0])   # fields, then source

    def test_lifetime_renew_and_expiry(self) -> None:
        br = self.bridge()
        asker = self.agent(self.ra, 'Asker')
        asker.send(11, ST_FORWARD_REQ, [_i(600), _i(1), _i(2)])        # two seconds
        self.assertTrue(_wait_until(lambda: self.active(br), SETTLE))
        time.sleep(1.2)
        asker.send(11, ST_FORWARD_REQ, [_i(600), _i(1), _i(3)])        # renewed: three more
        time.sleep(1.5)
        self.assertEqual(len(self.active(br)), 1, "renewal was not taken")
        self.assertTrue(_wait_until(lambda: not br.status()['forwards'], 5.0),
                        "the forward did not expire")

    def test_cancel_by_anyone_but_not_options(self) -> None:
        br = self.bridge(forwards_to_a=[(700, 0)])
        asker, other = self.agent(self.ra, 'Asker'), self.agent(self.ra, 'Other')
        asker.send(11, ST_FORWARD_REQ, [_i(600), _i(1)])
        self.assertTrue(_wait_until(lambda: len(br.status()['forwards']) == 2, SETTLE))
        other.send(11, ST_FORWARD_CANCEL, [_i(600), _i(1)])            # someone else
        other.send(11, ST_FORWARD_CANCEL, [_i(700), _i(0)])            # an option: stays
        self.assertTrue(_wait_until(lambda: len(br.status()['forwards']) == 1, SETTLE))
        time.sleep(0.5)
        self.assertEqual([(f['mtype'], f['from']) for f in br.status()['forwards']],
                         [(700, 'program')])

    def test_request_on_side_b_forwards_to_b(self) -> None:
        self.bridge(mtype_b=111)
        got = self.watch(self.rb, 650)
        asker = self.agent(self.rb, 'AskerB')
        asker.send(111, ST_FORWARD_REQ, [_i(650), _i(0)])
        pub = self.agent(self.ra, 'PubA')
        time.sleep(1.0)
        pub.send(650, 9, [_i(4)])
        self.assertTrue(_wait_until(lambda: got, SETTLE))
        self.assertEqual(_tag(got[0]), A_ID)

    def test_status(self) -> None:
        self.bridge(forwards_to_a=[(500, 1)])
        asker = self.agent(self.ra, 'Asker')
        replies = []
        asker.register(11, ST_STATUS_REPLY, lambda m: replies.append(m))
        time.sleep(0.3)
        asker.send(11, ST_STATUS)
        self.assertTrue(_wait_until(lambda: replies, SETTLE))
        doc = json.loads(decode_all(replies[0].tdata.value)[0].value.rstrip(b'\x00'))
        self.assertEqual(doc['forwards'][0]['mtype'], 500)
        self.assertTrue(doc['sides']['B']['connected'])

    # ── staying up ────────────────────────────────────────────────────────────

    def test_router_b_restart_resumes_forwarding(self) -> None:
        br = self.bridge(forwards_to_a=[(500, 1)])
        got = self.watch(self.ra, 500)
        port = self.rb.port
        self.rb.stop()
        self.assertTrue(_wait_until(lambda: not br.status()['sides']['B']['connected'], 5.0))
        self.rb = self._router('B', B_ID, port=port)
        self.assertTrue(_wait_until(lambda: br.status()['sides']['B']['connected'], 8.0),
                        "bridge did not reconnect")
        pub = self.agent(self.rb, 'PubB')
        time.sleep(1.0)
        pub.send(500, 1, [_i(1)])
        self.assertTrue(_wait_until(lambda: got, SETTLE),
                        "forwarding did not resume after router B restart")

    def test_says_when_the_link_goes_and_returns(self) -> None:
        br = self.bridge(mtype_a=5522)
        lost, back = (self.watch(self.ra, 5522, st, channel=1) for st in (109, 110))
        with mock.patch('umm.modules.bridge.LINK_AGAIN', 1.5):
            port = self.rb.port
            self.rb.stop()
            self.assertTrue(_wait_until(lambda: len(lost) > 1, 8.0), "not said, and said again")
        self.assertEqual(back, [])
        self.assertEqual(lost[0].tdata.value, lost[1].tdata.value)       # since when, and why
        self.assertIn(b'was lost', lost[0].tdata.value)
        self.assertTrue(br.status()['down_since'])
        self.rb = self._router('B', B_ID, port=port)
        self.assertTrue(_wait_until(lambda: back, 8.0))
        time.sleep(1.2)
        self.assertEqual((len(back), br.status()['down_since']), (1, None))

    def test_keepalive_is_set(self) -> None:
        br = self.bridge(keepalive=4)
        sock = br._sides['B'].agent._writer.get_extra_info('socket')
        self.assertNotEqual(sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE), 0)

    def test_ring_of_three_routers_does_not_loop(self) -> None:
        rc = self._router('C', C_ID)
        both = dict(forwards_to_a=[(800, 1)], forwards_to_b=[(800, 1)])
        self.bridge(self.ra, self.rb, **both)
        self.bridge(self.rb, rc, **both)
        self.bridge(rc, self.ra, **both)
        got = {n: self.watch(r, 800, name=f'Sub{n}')
               for n, r in (('A', self.ra), ('B', self.rb), ('C', rc))}
        pubs = {n: self.agent(r, f'Pub{n}') for n, r in (('A', self.ra), ('B', self.rb),
                                                         ('C', rc))}
        time.sleep(1.0)
        for n, p in pubs.items():
            p.send(800, 1, [_i(ord(n))])
        self.assertTrue(_wait_until(lambda: all(len(v) >= 2 for v in got.values()), SETTLE))
        time.sleep(1.0)                             # anything still circulating?
        for name, msgs in got.items():
            self.assertEqual(sorted(chr(_ints(m)[0]) for m in msgs),
                             sorted(set('ABC') - {name}), f"router {name}")

    def test_old_options_still_accepted(self) -> None:
        r = subprocess.run([sys.executable, '-m', 'umm.modules.bridge', '--router-b',
                            '127.0.0.1:1', '--hb-interval', '10', '--help'], cwd=ROOT,
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0)
        self.assertNotIn('--forward-to-a', r.stdout)

    def test_forward_options_refused_with_the_replacement(self) -> None:
        r = subprocess.run([sys.executable, '-m', 'umm.modules.bridge', '--router-b',
                            '127.0.0.1:1', '--forward-to-a', '5001,0'], cwd=ROOT,
                           capture_output=True, text=True, timeout=20)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('[startup.bridge-pi]\n  Bridge,ForwardRequest', r.stderr)

    def test_outgoing_request_forwards_this_routers_messages(self) -> None:
        from umm.core.tlv import TLV
        from umm.core.meta import BOOL_META_OUTGOING
        br = self.bridge()
        out = TLV(type_id=7, value=b'\x00\x00\x00\x01', meta=BOOL_META_OUTGOING)  # as Bool writes it
        got_b = self.watch(self.rb, 900)
        got_a = self.watch(self.ra, 900, name='OnA')
        asker = self.agent(self.ra, 'Asker')
        asker.send(11, ST_FORWARD_REQ, [_i(900), _i(0), out])       # asked on A, A → B
        self.assertTrue(_wait_until(lambda: self.active(br), SETTLE))
        self.assertEqual([f['to'] for f in br.status()['forwards']], ['B'])
        self.agent(self.ra, 'PubA').send(900, 1, [_i(1)])
        self.assertTrue(_wait_until(lambda: got_b, SETTLE))
        self.assertEqual(got_a, [])
        asker.send(11, ST_FORWARD_CANCEL, [_i(900), _i(0), out])
        self.assertTrue(_wait_until(lambda: not br.status()['forwards'], SETTLE))


    # ── Int[channel]: copies delivered straight onto the app bus ─────────────

    def _ch(self, n):
        from umm.core.tlv import TLV
        from umm.core.meta import INT_META_CHANNEL
        return TLV(type_id=2, value=struct.pack('!i', n), meta=INT_META_CHANNEL)

    def test_channel_1_delivers_onto_the_app_bus(self) -> None:
        br = self.bridge()
        on_1 = self.watch(self.ra, 950, channel=1, name='On1')
        on_7 = self.watch(self.ra, 950, name='On7')
        asker = self.agent(self.ra, 'Asker')
        asker.send(11, ST_FORWARD_REQ, [_i(950), _i(0), self._ch(1)])
        self.assertTrue(_wait_until(lambda: self.active(br), SETTLE))
        self.assertEqual(br.status()['forwards'][0]['channel'], 1)
        self.agent(self.rb, 'PubB').send(950, 3, [_i(42)])
        self.assertTrue(_wait_until(lambda: on_1, SETTLE), "nothing on channel 1")
        time.sleep(0.3)
        self.assertEqual(on_7, [])
        self.assertEqual(on_1[0].channel, 1)
        self.assertEqual(_ints(on_1[0]), [42])            # Int[channel] was not taken as seconds
        self.assertIsNotNone(split_source_router(decode_all(on_1[0].tdata.value))[1])

    def test_a_system_channel_is_refused(self) -> None:
        br = self.bridge()
        asker = self.agent(self.ra, 'Asker')
        for bad in (0, 2, 5, 6, 9, 256):            # 9: the protected channel
            asker.send(11, ST_FORWARD_REQ, [_i(951), _i(0), self._ch(bad)])
        asker.send(11, ST_FORWARD_REQ, [_i(952), _i(0), self._ch(11)])
        self.assertTrue(_wait_until(lambda: self.active(br), SETTLE))
        time.sleep(0.3)
        self.assertEqual([(f['mtype'], f['channel']) for f in br.status()['forwards']], [(952, 11)])

    def test_both_ways_onto_channel_1_does_not_loop(self) -> None:
        from umm.core.tlv import TLV
        from umm.core.meta import BOOL_META_OUTGOING
        out = TLV(type_id=7, value=b'\x00\x00\x00\x01', meta=BOOL_META_OUTGOING)
        br = self.bridge()
        on_a = self.watch(self.ra, 953, channel=1, name='OnA')
        on_b = self.watch(self.rb, 953, channel=1, name='OnB')
        asker = self.agent(self.ra, 'Asker')
        asker.send(11, ST_FORWARD_REQ, [_i(953), _i(0), self._ch(1)])        # B -> A
        asker.send(11, ST_FORWARD_REQ, [_i(953), _i(0), self._ch(1), out])   # A -> B
        self.assertTrue(_wait_until(lambda: len(self.active(br)) == 2, SETTLE))
        self.agent(self.ra, 'PubA').send(953, 1, [_i(7)])
        self.assertTrue(_wait_until(lambda: on_b, SETTLE))
        time.sleep(0.8)
        self.assertEqual(len(on_b), 1)                    # once across
        self.assertEqual(len(on_a), 1)                    # the original only: never back


    def test_says_why_it_cannot_reach_a_router(self) -> None:
        with socket.socket() as sk:                       # a port nobody listens on
            sk.bind(('127.0.0.1', 0))
            port = sk.getsockname()[1]
        br = BridgeModule(host_a='127.0.0.1', port_a=self.ra.port, host_b='127.0.0.1',
                          port_b=port, reconnect_delay=0.2)
        self.bridges.append(br)
        br.start()
        self.assertTrue(_wait_until(lambda: br.status()['sides']['B']['error'], 5.0))
        side = br.status()['sides']['B']
        self.assertFalse(side['connected'])
        self.assertIn('refused', side['error'].lower())
        self.assertEqual(br.status()['sides']['A']['error'], '')


class OnlyIndexTests(_BridgeFixture):
    """ForwardRequest with Int[index]: one camera's messages, of several."""

    _ch = BridgeTests._ch

    def request(self, agent, subtype, index=None, seconds=0):
        from umm.core.meta import INT_META_INDEX
        tlvs = [_i(5510), _i(109)] + ([_i(seconds)] if seconds else [])
        if index is not None:
            tlvs.append(IntType().make_tlv(index, meta=INT_META_INDEX))
        agent.send(11, subtype, tlvs)
        time.sleep(0.6)

    def test_one_of_several(self):
        from umm.core.meta import INT_META_INDEX
        b = self.bridge()
        asker, far = self.agent(self.ra, 'Asker'), self.agent(self.rb, 'Cameras')
        got = self.watch(self.ra, 5510, 109)
        time.sleep(0.3)

        def sent():
            del got[:]
            for n in (1, 2, 3):
                far.send(5510, 109, [IntType().make_tlv(n, meta=INT_META_INDEX), _i(n)])
            time.sleep(0.8)
            return [_ints(m)[0] for m in got]
        self.assertEqual(sent(), [])
        self.request(asker, ST_FORWARD_REQ, 2)
        self.assertEqual(sent(), [2])
        self.request(asker, ST_FORWARD_REQ, 3, seconds=60)
        self.assertEqual(sent(), [2, 3])
        self.assertEqual([(f['index'], f['channel']) for f in b.status()['forwards']], [(2, 7), (3, 7)])
        self.request(asker, ST_FORWARD_REQ)                   # and all of them: each once
        self.assertEqual(sent(), [1, 2, 3])
        self.request(asker, ST_FORWARD_CANCEL)
        self.assertEqual(sent(), [2, 3])
        self.request(asker, ST_FORWARD_CANCEL, 2)
        self.request(asker, ST_FORWARD_CANCEL, 3)
        self.assertEqual((sent(), b.status()['forwards']), ([], []))

    def test_video_stays_on_its_channel(self):
        """What is sent on channel 10 is forwarded too: to 7, or as if sent there."""
        self.bridge()
        asker, far = self.agent(self.ra, 'Asker'), self.agent(self.rb, 'Cameras')
        heard = {ch: self.watch(self.ra, 5510, 109, channel=ch, name=f'W{ch}') for ch in (1, 7, 10)}
        self.request(asker, ST_FORWARD_REQ)
        for channel in (1, 10):
            far.send(5510, 109, [_i(channel)], channel=channel)
        self.assertTrue(_wait_until(lambda: len(heard[7]) == 2, SETTLE))
        asker.send(11, ST_FORWARD_REQ, [_i(5510), _i(109), self._ch(1)])
        time.sleep(0.6)
        for channel in (1, 10):
            far.send(5510, 109, [_i(channel)], channel=channel)
        self.assertTrue(_wait_until(lambda: heard[1] and heard[10], SETTLE))
        self.assertEqual([[_ints(m)[0] for m in heard[ch]] for ch in (1, 7, 10)], [[1], [1, 10], [10]])

    def test_it_expires(self):
        b = self.bridge()
        self.request(self.agent(self.ra, 'Asker'), ST_FORWARD_REQ, 4, seconds=1)
        self.assertTrue(_wait_until(lambda: not b.status()['forwards'], 5.0))


class PythonRouterOnlyIndexTest(OnlyIndexTests, unittest.TestCase):
    pass


@unittest.skipUnless(os.path.exists(C_ROUTER), 'C router not built (make -C umm-c)')
class CRouterOnlyIndexTest(OnlyIndexTests, unittest.TestCase):
    def make_router(self, site_node, port=0):
        return _CRouterProc(port=port, router_id=f'{site_node[0]}.{site_node[1]}')


class PythonRouterBridgeTest(BridgeTests, unittest.TestCase):
    pass


@unittest.skipUnless(os.path.isfile(C_ROUTER), "C router not built (make -C umm-c)")
class CRouterBridgeTest(BridgeTests, unittest.TestCase):

    def make_router(self, site_node, port=0):
        return _CRouterProc(port=port, router_id=f'{site_node[0]}.{site_node[1]}')


if __name__ == '__main__':
    unittest.main()
