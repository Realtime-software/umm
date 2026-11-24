"""
The relay (umm_relay): what a bridge brings to channel 7, put on the app bus
without the RouterId, marked RELAYED so no bridge forwards it again.

    python3 -m unittest tests.test_relay -v

Two live routers, a bridge between them (in-process) and relay agents (as
processes), on Python routers and on C routers (skipped unless built).

- A relay from the options: a local agent on channel 1 gets the remote
  message with its original fields; the channel-7 copy is still there.
- Forwards both ways and relays on both routers: each message arrives once
  on the other router and never comes back — no loop, no echo.
- RelayRequest / RelayCancel / Status, and a relay from one router only.
- The bridge's relayed tier is carried; a channel-7 message that is not a
  bridge's copy (no RouterId) is not relayed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from umm.core.messages import MsgFlag                             # noqa: E402
from umm.modules.relay import (ST_REQUEST, ST_ACK, ST_CANCEL,     # noqa: E402
                               ST_STATUS, ST_STATUS_REPLY)
from umm.types.builtin import RouterIdType                        # noqa: E402

from test_bridge import (_BridgeFixture, _ints, _i, BRIDGE, A_ID, B_ID,   # noqa: E402
                         SETTLE)
from test_slow_subscriber import _wait_until                      # noqa: E402
from test_size_limits import C_ROUTER                             # noqa: E402
from test_basic_checks import _CRouterProc                        # noqa: E402

RELAY = 21
MT = 500


class RelayTests(_BridgeFixture):

    def relay(self, router, *specs):
        args = [sys.executable, '-m', 'umm.modules.relay', '--router', '127.0.0.1',
                '--port', str(router.port)]
        for s in specs:
            args += ['--relay', s]
        p = subprocess.Popen(args, cwd=ROOT, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True)
        self.procs.append(p)
        self.assertIn('umm_relay', p.stdout.readline(), "relay did not start")
        time.sleep(0.5)
        return p

    def test_option_relay_puts_it_on_the_app_bus(self):
        self.bridge(forwards_to_a=[(MT, 1)])
        self.relay(self.ra, f'{MT},1')
        local = self.watch(self.ra, MT, 1, channel=1, name='Local')
        copies = self.watch(self.ra, MT, 1, name='Ch7')
        pub = self.agent(self.rb, 'PubB')
        time.sleep(0.5)
        pub.send(MT, 1, [_i(7), _i(8)])
        self.assertTrue(_wait_until(lambda: local, SETTLE), "nothing relayed to the app bus")
        time.sleep(0.5)
        self.assertEqual(len(local), 1)
        m = local[0]
        self.assertEqual(_ints(m), [7, 8])                     # RouterId gone, fields as sent
        self.assertTrue(m.flags & MsgFlag.RELAYED)
        self.assertEqual(m.flags & MsgFlag.RELAY_TIER, copies[0].flags & MsgFlag.RELAY_TIER)
        self.assertNotEqual(m.flags & MsgFlag.RELAY_TIER, 0)
        self.assertEqual(len(copies), 1)                        # the copy is still on 7

    def test_both_ways_does_not_loop(self):
        self.bridge(forwards_to_a=[(MT, 1)], forwards_to_b=[(MT, 1)])
        self.relay(self.ra, f'{MT},1')
        self.relay(self.rb, f'{MT},1')
        a_local = self.watch(self.ra, MT, 1, channel=1, name='LocalA')
        b_local = self.watch(self.rb, MT, 1, channel=1, name='LocalB')
        b_ch7 = self.watch(self.rb, MT, 1, name='Ch7B')
        pub = self.agent(self.rb, 'PubB')
        time.sleep(0.5)
        pub.send(MT, 1, [_i(1)])
        self.assertTrue(_wait_until(lambda: a_local, SETTLE))
        time.sleep(2.0)
        self.assertEqual(len(a_local), 1, "relayed more than once on A")
        self.assertEqual(len(b_local), 1, "B's own message came back to B's app bus")
        self.assertEqual(b_ch7, [], "the relayed message was forwarded back to B")

    def test_request_cancel_status_and_source(self):
        self.bridge(forwards_to_a=[(MT, 0)])
        self.relay(self.ra)
        local = self.watch(self.ra, MT, 0, channel=1, name='Local')
        acks, status = [], []
        asker = self.agent(self.ra, 'Asker')
        asker.register(RELAY, ST_ACK, acks.append)
        asker.register(RELAY, ST_STATUS_REPLY, status.append)
        pub = self.agent(self.rb, 'PubB')
        time.sleep(0.5)

        # only from router 1.9: B (1.2) is not relayed
        asker.send(RELAY, ST_REQUEST, [_i(MT), _i(2), RouterIdType.make_tlv(1, 9)])
        self.assertTrue(_wait_until(lambda: acks, SETTLE), "no RelayAck")
        self.assertEqual(_ints(acks[0]), [MT, 2])
        time.sleep(0.3)
        pub.send(MT, 2, [_i(1)])
        time.sleep(1.0)
        self.assertEqual(local, [])

        # from router 1.2, for any subtype
        asker.send(RELAY, ST_REQUEST, [_i(MT), _i(0), RouterIdType.make_tlv(*B_ID)])
        time.sleep(0.5)
        pub.send(MT, 3, [_i(2)])
        self.assertTrue(_wait_until(lambda: local, SETTLE))
        self.assertEqual(_ints(local[0]), [2])

        asker.send(RELAY, ST_STATUS)
        self.assertTrue(_wait_until(lambda: status, SETTLE))
        doc = json.loads(_text(status[0]))
        froms = sorted(r['from'] for r in doc['relays'])
        self.assertEqual(froms, ['1.2', '1.9'])

        asker.send(RELAY, ST_CANCEL, [_i(MT), _i(0), RouterIdType.make_tlv(*B_ID)])
        time.sleep(0.5)
        local.clear()
        pub.send(MT, 3, [_i(3)])
        time.sleep(1.0)
        self.assertEqual(local, [], "relayed after RelayCancel")

    def test_only_a_bridges_copy_is_relayed(self):
        self.relay(self.ra, f'{MT},1')
        local = self.watch(self.ra, MT, 1, channel=1, name='Local')
        pub = self.agent(self.ra, 'Pub')
        time.sleep(0.5)
        pub.send(MT, 1, [_i(5)], channel=BRIDGE)               # no RouterId in front
        time.sleep(1.0)
        self.assertEqual(local, [])

    def test_bridge_skips_relayed_messages(self):
        self.bridge(forwards_to_b=[(MT, 1)])
        got = self.watch(self.rb, MT, 1)
        pub = self.agent(self.ra, 'Pub')
        time.sleep(0.5)
        pub.send(MT, 1, [_i(1)], flags=int(MsgFlag.RELAYED))
        pub.send(MT, 1, [_i(2)])
        self.assertTrue(_wait_until(lambda: got, SETTLE))
        time.sleep(0.5)
        self.assertEqual([_ints(m)[0] for m in got], [2])


def _text(msg) -> str:
    from umm.core.tlv import decode_all
    return decode_all(msg.tdata.value)[0].value.rstrip(b'\x00').decode()


class PythonRouterRelayTest(RelayTests, unittest.TestCase):
    pass


@unittest.skipUnless(os.path.isfile(C_ROUTER), "C router not built (make -C umm-c)")
class CRouterRelayTest(RelayTests, unittest.TestCase):

    def make_router(self, site_node, port=0):
        return _CRouterProc(port=port, router_id=f'{site_node[0]}.{site_node[1]}')


if __name__ == '__main__':
    unittest.main()
