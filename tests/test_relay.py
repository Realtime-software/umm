"""
The relay (umm_relay): passes messages on under another mtype (and channel
or subtype), fields, time and tier unchanged.

    python3 -m unittest tests.test_relay -v

On Python routers and C routers (skipped unless built); relay agents run as
processes, the bridge in-process.

- Options: subtype kept unless a to-subtype is given; channel 7 → 1.
- With a bridge: the copy's fields are as sent with RouterId[source-router]
  last, so positional criteria on the relayed mtype line up; a relayed copy
  is never forwarded back over the bridge.
- Requests with named Ints: RelayAck, RelayRefused (no to-mtype, the same
  mtype), Status, RelayCancel; the send tool can make one.
- A relay never relays what it sent itself (5001→5002 and 5002→5001).
"""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from umm.core.messages import MsgFlag                             # noqa: E402
from umm.core.meta import (INT_META_MTYPE, INT_META_TO_MTYPE,     # noqa: E402
                           INT_META_CHANNEL, INT_META_TO_CHANNEL, INT_META_TO_SUBTYPE)
from umm.core.tlv import (TLV, TLV_INT, TLV_ROUTER_ID, decode_all,   # noqa: E402
                          META_SOURCE_ROUTER)
from umm.modules.relay import (ST_REQUEST, ST_ACK, ST_CANCEL,     # noqa: E402
                               ST_STATUS, ST_STATUS_REPLY, ST_REFUSED)
from umm.types._base import MatchOp                               # noqa: E402
from umm.types.builtin import IntType                             # noqa: E402

from test_bridge import _BridgeFixture, _ints, _i, SETTLE         # noqa: E402
from test_slow_subscriber import _wait_until                      # noqa: E402
from test_size_limits import C_ROUTER                             # noqa: E402
from test_basic_checks import _CRouterProc                        # noqa: E402

RELAY = 21


def _n(v, meta):
    return TLV(type_id=TLV_INT, value=struct.pack('!i', v), meta=meta)


def _named(src, dst):
    """'[CH:]MTYPE[,SUBTYPE]' pair → a RelayRequest's named Ints."""
    from umm.core.meta import INT_META_SUBTYPE
    def end(t):
        ch, _, rest = t.rpartition(':')
        mt, _, st = rest.partition(',')
        return int(ch or 1), int(mt), (int(st) if st else None)
    ch, mt, st = end(src)
    tch, tmt, tst = end(dst)
    out = [_n(ch, INT_META_CHANNEL), _n(mt, INT_META_MTYPE), _n(tch, INT_META_TO_CHANNEL),
           _n(tmt, INT_META_TO_MTYPE)]
    if st is not None:
        out.append(_n(st, INT_META_SUBTYPE))
    if tst is not None:
        out.append(_n(tst, INT_META_TO_SUBTYPE))
    return out


def _text(msg) -> str:
    return decode_all(msg.tdata.value)[0].value.rstrip(b'\x00').decode()


class RelayTests(_BridgeFixture):

    def relay(self, router, *pairs, name='umm_relay'):
        """A relay agent on router, given each (FROM, TO) — '[CH:]MTYPE[,SUBTYPE]' —
        by a RelayRequest."""
        args = [sys.executable, '-m', 'umm.modules.relay', '--router', '127.0.0.1',
                '--port', str(router.port), '--name', name]
        p = subprocess.Popen(args, cwd=ROOT, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True)
        self.procs.append(p)
        self.assertIn('umm_relay', p.stdout.readline(), "relay did not start")
        p.stdout.close()
        time.sleep(0.5)
        if pairs:
            acks = []
            asker = self.agent(router, 'Setup')
            asker.register(RELAY, ST_ACK, acks.append)
            time.sleep(0.3)
            for src, dst in pairs:
                asker.send(RELAY, ST_REQUEST, _named(src, dst))
            self.assertTrue(_wait_until(lambda: len(acks) == len(pairs), SETTLE))
            time.sleep(0.3)
        return p

    def test_subtype_kept_or_changed(self):
        # to-subtype 0 keeps the subtype, as no to-subtype does
        self.relay(self.ra, ('5001', '5002'), ('5001,7', '5003,1'), ('5001', '5004,0'))
        to2 = self.watch(self.ra, 5002, channel=1, name='W2')
        to3 = self.watch(self.ra, 5003, channel=1, name='W3')
        to4 = self.watch(self.ra, 5004, channel=1, name='W4')
        pub = self.agent(self.ra, 'Pub')
        time.sleep(0.5)
        pub.send(5001, 7, [_i(4), _i(5)])
        pub.send(5001, 8, [_i(6)])
        self.assertTrue(_wait_until(lambda: len(to2) == 2 and to3 and len(to4) == 2, SETTLE))
        time.sleep(0.5)
        self.assertEqual(sorted((m.subtype, tuple(_ints(m))) for m in to2),
                         [(7, (4, 5)), (8, (6,))])
        self.assertEqual(sorted(m.subtype for m in to4), [7, 8])
        self.assertEqual([(m.subtype, _ints(m), m.channel) for m in to3], [(1, [4, 5], 1)])

    def test_bridged_copy_relayed_to_the_app_bus(self):
        self.bridge(forwards_to_a=[(500, 1)])
        self.relay(self.ra, ('7:500', '1:600'))
        local = self.watch(self.ra, 600, channel=1, name='Local')
        over5 = []
        self.agent(self.ra, 'Crit').register(
            600, 1, over5.append, match_tlvs=[IntType().make_subscription_tlv(5, MatchOp.GT)])
        same_mtype = self.watch(self.ra, 500, channel=1, name='Same')
        copies = self.watch(self.ra, 500, name='Ch7')
        pub = self.agent(self.rb, 'PubB')
        time.sleep(0.5)
        pub.send(500, 1, [_i(3), _i(8)])
        pub.send(500, 1, [_i(7), _i(8)])
        self.assertTrue(_wait_until(lambda: len(local) == 2, SETTLE), "not relayed")
        time.sleep(0.5)
        self.assertEqual([_ints(m) for m in local], [[3, 8], [7, 8]])
        self.assertEqual([_ints(m) for m in over5], [[7, 8]])    # positions line up
        last = decode_all(local[0].tdata.value)[-1]
        self.assertEqual((last.type_id, last.meta), (TLV_ROUTER_ID, META_SOURCE_ROUTER))
        self.assertEqual(local[0].flags & MsgFlag.RELAY_TIER,
                         copies[0].flags & MsgFlag.RELAY_TIER)
        self.assertNotEqual(local[0].flags & MsgFlag.RELAY_TIER, 0)
        self.assertEqual(same_mtype, [])

    def test_relayed_copy_not_forwarded_back(self):
        self.bridge(forwards_to_a=[(500, 1)], forwards_to_b=[(600, 1)])
        self.relay(self.ra, ('7:500', '1:600'))
        relayed = self.watch(self.ra, 600, channel=1, name='Local')
        back = self.watch(self.rb, 600, name='BackOnB')
        pub_b, pub_a = self.agent(self.rb, 'PubB'), self.agent(self.ra, 'PubA')
        time.sleep(0.5)
        pub_b.send(500, 1, [_i(1)])
        self.assertTrue(_wait_until(lambda: relayed, SETTLE))
        pub_a.send(600, 1, [_i(2)])                             # a local 600 still crosses
        self.assertTrue(_wait_until(lambda: back, SETTLE))
        time.sleep(1.0)
        self.assertEqual([_ints(m)[0] for m in back], [2])

    def test_requests(self):
        self.relay(self.ra)
        replies = {ST_ACK: [], ST_REFUSED: [], ST_STATUS_REPLY: []}
        asker = self.agent(self.ra, 'Asker')
        for st, lst in replies.items():
            asker.register(RELAY, st, lst.append)
        moved = self.watch(self.ra, 5002, channel=3, name='W')
        pub = self.agent(self.ra, 'Pub')
        time.sleep(0.5)

        asker.send(RELAY, ST_REQUEST, [_n(5001, INT_META_MTYPE)])                # no to-mtype
        asker.send(RELAY, ST_REQUEST, [_n(5001, INT_META_MTYPE), _n(5001, INT_META_TO_MTYPE)])
        self.assertTrue(_wait_until(lambda: len(replies[ST_REFUSED]) == 2, SETTLE))
        self.assertIn('to-mtype', _text(replies[ST_REFUSED][0]))
        self.assertIn('differ', _text(replies[ST_REFUSED][1]))

        req = [_n(5002, INT_META_TO_MTYPE), _n(3, INT_META_TO_CHANNEL),
               _n(9, INT_META_TO_SUBTYPE), _n(5001, INT_META_MTYPE)]       # any order
        asker.send(RELAY, ST_REQUEST, req)
        self.assertTrue(_wait_until(lambda: replies[ST_ACK], SETTLE))
        ack = {t.meta: IntType().unpack(t.value)
               for t in decode_all(replies[ST_ACK][0].tdata.value)}
        self.assertEqual(ack[INT_META_MTYPE], 5001)
        self.assertEqual(ack[INT_META_CHANNEL], 1)
        time.sleep(0.3)
        pub.send(5001, 4, [_i(1)])
        self.assertTrue(_wait_until(lambda: moved, SETTLE))
        self.assertEqual((moved[0].subtype, moved[0].channel), (9, 3))

        asker.send(RELAY, ST_STATUS)
        self.assertTrue(_wait_until(lambda: replies[ST_STATUS_REPLY], SETTLE))
        doc = json.loads(_text(replies[ST_STATUS_REPLY][0]))
        self.assertEqual([(r['mtype'], r['to_mtype'], r['to_channel'], r['to_subtype'])
                          for r in doc['relays']], [(5001, 5002, 3, 9)])

        asker.send(RELAY, ST_CANCEL, req)
        time.sleep(0.5)
        moved.clear()
        pub.send(5001, 4, [_i(2)])
        time.sleep(1.0)
        self.assertEqual(moved, [], "relayed after RelayCancel")

    def test_send_tool_request_with_names(self):
        self.relay(self.ra)
        got = self.watch(self.ra, 5102, channel=1, name='W')
        r = subprocess.run([sys.executable, '-m', 'umm.tools.send', '--router', '127.0.0.1',
                            '--port', str(self.ra.port), 'Relay,RelayRequest',
                            'Int[mtype]', '5101', 'Int[to-mtype]', '5102'],
                           cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        pub = self.agent(self.ra, 'Pub')
        time.sleep(0.5)
        pub.send(5101, 1, [_i(5)])
        self.assertTrue(_wait_until(lambda: got, SETTLE), r.stdout)

    def test_never_relays_its_own_output(self):
        self.relay(self.ra, ('5001', '5002'), ('5002', '5001'))
        a = self.watch(self.ra, 5001, channel=1, name='WA')
        b = self.watch(self.ra, 5002, channel=1, name='WB')
        pub = self.agent(self.ra, 'Pub')
        time.sleep(0.5)
        pub.send(5001, 1, [_i(1)])
        self.assertTrue(_wait_until(lambda: b, SETTLE))
        time.sleep(1.0)
        self.assertEqual((len(a), len(b)), (1, 1))


    def test_relay_option_refused_with_the_replacement(self):
        r = subprocess.run([sys.executable, '-m', 'umm.modules.relay', '--relay', '5001', '5002'],
                           cwd=ROOT, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('startup_msg = Relay,RelayRequest', r.stderr)

    def test_startup_messages_resent_on_every_attach(self):
        """The supervisor's OnAttach: sent when the agent attaches, again after
        it restarts, and to one already attached when it starts."""
        from umm.agent import UMMAgent
        from umm.modules.onattach import OnAttach
        line = 'Relay,RelayRequest Int[mtype] 5201 Int[to-mtype] 5202'
        first = self.relay(self.ra, name='RelayX')                  # attached before
        sup = UMMAgent(host='127.0.0.1', port=self.ra.port, process_name='Sup')
        sup.connect()
        self.agents.append(sup)
        OnAttach(sup, {'RelayX': [line]}).start()
        got = self.watch(self.ra, 5202, channel=1, name='W')
        pub = self.agent(self.ra, 'Pub')

        def works(n):
            deadline = time.time() + 12
            while time.time() < deadline:
                pub.send(5201, 1, [_i(n)])
                if _wait_until(lambda: any(_ints(m) == [n] for m in got), 1.0):
                    return True
            return False

        self.assertTrue(works(1), "not sent to an agent already attached")
        first.kill(); first.wait()
        time.sleep(1.0)
        self.relay(self.ra, name='RelayX')                          # a restart
        self.assertTrue(works(2), "not sent again after the restart")

    def test_real_supervisor_sends_startup_messages(self):
        """The supervisor process itself, as runumm starts it — it holds its own
        AgentAttached subscription, which the startup messages must share."""
        import tempfile
        d = tempfile.mkdtemp()
        conf = os.path.join(d, 'supervisor.conf')
        open(conf, 'w').write('# nothing to start\n')
        msgs = os.path.join(d, 'startup-messages')
        open(msgs, 'w').write('RelayY\tRelay,RelayRequest Int[mtype] 5301 Int[to-mtype] 5302\n')
        sup = subprocess.Popen([sys.executable, '-m', 'umm.modules.supervisor', '--router',
                                '127.0.0.1', '--port', str(self.ra.port), '--config', conf,
                                '--startup-messages', msgs], cwd=ROOT,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(sup)
        time.sleep(2.0)
        got = self.watch(self.ra, 5302, channel=1, name='W')
        pub = self.agent(self.ra, 'Pub')

        def works(n):
            deadline = time.time() + 15
            while time.time() < deadline:
                pub.send(5301, 1, [_i(n)])
                if _wait_until(lambda: any(_ints(m) == [n] for m in got), 1.0):
                    return True
            return False

        first = self.relay(self.ra, name='RelayY')                  # attaches after
        self.assertTrue(works(1), "the supervisor sent nothing when the agent attached")
        first.kill(); first.wait()
        time.sleep(1.0)
        self.relay(self.ra, name='RelayY')
        self.assertTrue(works(2), "the supervisor sent nothing after the restart")


class RunummBridgeNameTest(unittest.TestCase):

    def test_bridge_started_with_its_configured_name(self):
        """startup_msg lines are matched by name, so the bridge must attach as
        NAME-A, not the default UMMBridge-A."""
        import tempfile
        from pathlib import Path
        import umm_ctl
        d = Path(tempfile.mkdtemp())
        (d / 'umm.conf').write_text('[agent.bridge-x]\nmodule = umm.modules.bridge\n'
                                    'name = BridgeX\noptions = --router-b 10.0.0.1:5300\n')
        cfg = umm_ctl.parse_config(d / 'umm.conf')
        cfg.pid_dir = d / '.pids'
        cmd = umm_ctl.ProcessManager(cfg).build_command(cfg.agents['bridge-x'])
        self.assertEqual(cmd[cmd.index('--name') + 1], 'BridgeX')


class PythonRouterRelayTest(RelayTests, unittest.TestCase):
    pass


@unittest.skipUnless(os.path.isfile(C_ROUTER), "C router not built (make -C umm-c)")
class CRouterRelayTest(RelayTests, unittest.TestCase):

    def make_router(self, site_node, port=0):
        return _CRouterProc(port=port, router_id=f'{site_node[0]}.{site_node[1]}')


if __name__ == '__main__':
    unittest.main()
