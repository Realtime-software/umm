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
- Requests: RelayAck, RelayRefused (one Msg, the same mtype, the retired
  named Ints, with the replacement), Status, RelayCancel; the send tool can
  make one.
- A relay never relays what it sent itself (5001→5002 and 5002→5001).
- As two messages: tests in the first (matched by the router), values set
  from the second, channels in their headers, a lookup table made of several
  relays, references in RelayAck and for RelayCancel, and requests refused.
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
from umm.core.tlv import (TLV, TLV_INT, TLV_ROUTER_ID, TLV_STRING, decode_all,   # noqa: E402
                          META_SOURCE_ROUTER)
from umm.modules.relay import (ST_REQUEST, ST_ACK, ST_CANCEL,     # noqa: E402
                               ST_STATUS, ST_STATUS_REPLY, ST_REFUSED)
from umm.types._base import MatchOp                               # noqa: E402
from umm.types.builtin import FloatType, IntType                  # noqa: E402

from test_bridge import _BridgeFixture, _ints, _i, SETTLE         # noqa: E402
from test_slow_subscriber import _wait_until                      # noqa: E402
from test_size_limits import C_ROUTER                             # noqa: E402
from test_basic_checks import _CRouterProc                        # noqa: E402

RELAY = 21


def _n(v, meta):
    return TLV(type_id=TLV_INT, value=struct.pack('!i', v), meta=meta)


def _named(src, dst):
    """'[CH:]MTYPE[,SUBTYPE]' pair → a RelayRequest's two Msgs."""
    def msg(t):
        ch, _, rest = t.rpartition(':')
        mt, _, st = rest.partition(',')
        return TLV(type_id=11, value=struct.pack('!iiHH', int(mt), int(st or 0),
                                                 int(ch or 1), 0))
    return [msg(src), msg(dst)]


def _req(line):
    """A request's fields, written as the send tool takes them."""
    import contextlib
    import io
    from umm.tools import send
    with contextlib.redirect_stdout(io.StringIO()):
        return send.parse_message('21,101 ' + line)[2]


def _fields(msg):
    """(type, meta, value) of each field, values unpacked."""
    from umm.core.registry import registry
    return [(t.type_id, t.meta, registry.get_by_id(t.type_id).unpack(t.value))
            for t in decode_all(msg.tdata.value)]


def _text(msg) -> str:
    return decode_all(msg.tdata.value)[0].value.rstrip(b'\x00').decode()


class LoopCheckTests(unittest.TestCase):
    """A relay may not send what it catches; the same mtype elsewhere is fine."""

    def test_same_mtype_on_another_channel_is_fine(self):
        from umm.modules.relay import Spec
        self.assertIsNone(Spec(mtype=5500, subtype=101, channel=7, to_mtype=5500,
                               to_subtype=101, to_channel=1).check())
        self.assertIsNone(Spec(mtype=5500, subtype=101, to_mtype=5500, to_subtype=102).check())

    def test_the_very_message_it_catches_is_refused(self):
        from umm.modules.relay import Spec
        for spec in (Spec(mtype=5500, subtype=101, to_mtype=5500),
                     Spec(mtype=5500, subtype=0, to_mtype=5500, to_subtype=3),
                     Spec(mtype=5500, subtype=101, channel=0, to_mtype=5500, to_channel=4)):
            self.assertIn('would catch what it sends', spec.check() or '', spec)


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

        asker.send(RELAY, ST_REQUEST, _req('Msg{5001,0}'))                    # one Msg
        asker.send(RELAY, ST_REQUEST, _req('Msg{5001,0} Msg{5001,3}'))        # the same mtype
        asker.send(RELAY, ST_REQUEST, [_n(7, INT_META_CHANNEL), _n(5001, INT_META_MTYPE),
                                       _n(5002, INT_META_TO_MTYPE)])         # retired form
        self.assertTrue(_wait_until(lambda: len(replies[ST_REFUSED]) == 3, SETTLE))
        why = [_text(m) for m in replies[ST_REFUSED]]
        self.assertIn('two Msgs', why[0])
        self.assertIn('would catch what it sends', why[1])
        self.assertIn('no longer given by named Ints', why[2])
        self.assertIn('Relay,RelayRequest Msg{5001,0,7} Msg{5002,0}', why[2])

        req = _req('Msg{5001,0} Msg{5002,9,3}')
        asker.send(RELAY, ST_REQUEST, req)
        self.assertTrue(_wait_until(lambda: replies[ST_ACK], SETTLE))
        ack = decode_all(replies[ST_ACK][0].tdata.value)
        self.assertEqual([struct.unpack_from('!iiH', t.value) for t in ack[1:]],
                         [(5001, 0, 1), (5002, 9, 3)])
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

    def ask(self, *lines, subtype=None):
        """RelayRequests (or, with subtype=107, RelayReplaces) written as for
        the send tool; the acks."""
        acks = []
        asker = self.agent(self.ra, 'Asker')
        asker.register(RELAY, ST_ACK, acks.append)
        time.sleep(0.3)
        for line in lines:
            asker.send(RELAY, subtype or ST_REQUEST, _req(line))
        self.assertTrue(_wait_until(lambda: len(acks) == len(lines), SETTLE))
        time.sleep(0.3)
        return asker, acks

    def test_msg_form_lookup_table(self):
        self.relay(self.ra)
        self.ask('Msg{5001,101 Int[index] 0} Msg{5100,101 Int[index] 2}',
                 'Msg{5001,101 Int[index] 1} Msg{5100,101 Int[index] 3}')
        got = self.watch(self.ra, 5100, channel=1, name='W')
        pub = self.agent(self.ra, 'Pub')
        time.sleep(0.5)
        for n in (0, 1, 5):
            pub.send(5001, 101, _req(f'Int[index] {n} Bool true'))
        self.assertTrue(_wait_until(lambda: len(got) == 2, SETTLE))
        time.sleep(0.5)
        self.assertEqual(sorted(_fields(m) for m in got),
                         [[(2, 4, 2), (7, 0, True)], [(2, 4, 3), (7, 0, True)]])
        self.assertEqual({m.subtype for m in got}, {101})

    def test_senders_that_come_and_go_are_each_relayed(self):
        # runumm start send: a new sender each time, which may get the same
        # attach slot and message number; the second is not taken for a repeat
        self.relay(self.ra, ('5001', '5002'))
        got = self.watch(self.ra, 5002, channel=1, name='W')
        for n in range(2):
            pub = self.agent(self.ra, 'Once')
            time.sleep(0.3)
            pub.send(5001, 101, [_i(7)])
            self.assertTrue(_wait_until(lambda: len(got) == n + 1, SETTLE), f"send {n + 1} not relayed")
            pub.disconnect()
            time.sleep(0.5)

    def test_msg_form_tests_values_and_channels(self):
        self.relay(self.ra)
        # above 90 on channel 3: sent as 5101,7 on channel 4, with Bool[alarm] added
        self.ask('Msg{5000,102,3 Float >= 90} Msg{5101,7,4 Bool[alarm] true}')
        got = self.watch(self.ra, 5101, channel=4, name='W')
        pub = self.agent(self.ra, 'Pub')
        time.sleep(0.5)
        for level in (85.0, 95.0):
            pub.send(5000, 102, _req(f'Float {level} Int 1'), channel=3)
        pub.send(5000, 102, _req('Float 99'))                       # channel 1: not caught
        self.assertTrue(_wait_until(lambda: got, SETTLE))
        time.sleep(0.5)
        self.assertEqual([(m.subtype, m.channel, _fields(m)) for m in got],
                         [(7, 4, [(6, 0, 95.0), (2, 0, 1), (7, 2, True)])])

    def test_replace_sends_only_what_it_says(self):
        # the caught message's fields stay behind, but for those copied:
        # 'copy', '<-' (converted), and {Type[meta]} in a text
        self.relay(self.ra)
        asker, _ = self.ask('Msg{5000,102 Float >= 90} Msg{5101,7 Char[text] "level {Float} at {Char[1002]}, {{ok}}" '
                            'Int <- Float Char[1002] copy Bool[alarm] true}', subtype=107)
        got = self.watch(self.ra, 5101, channel=1, name='W')
        pub = self.agent(self.ra, 'Pub')
        time.sleep(0.5)
        pub.send(5000, 102, [FloatType().make_tlv(95.5), _i(1),
                             TLV(type_id=TLV_STRING, value=b'tank A\x00', meta=1002)])
        pub.send(5000, 102, [FloatType().make_tlv(96.0), _i(2)])    # no Char[1002]: not sent
        self.assertTrue(_wait_until(lambda: got, SETTLE))
        time.sleep(0.8)
        self.assertEqual([(m.subtype, _fields(m)) for m in got],
                         [(7, [(8, 11, 'level 95.5 at tank A, {ok}'), (2, 0, 96),
                               (8, 1002, 'tank A'), (7, 2, True)])])
        # RelayCancel with the two Msgs cancels a replacement too
        asker.send(RELAY, ST_CANCEL, _req('Msg{5000,102 Float >= 90} Msg{5101,7 Char[text] '
                                          '"level {Float} at {Char[1002]}, {{ok}}" Int <- Float '
                                          'Char[1002] copy Bool[alarm] true}'))
        time.sleep(0.5)
        got.clear()
        pub.send(5000, 102, [FloatType().make_tlv(97.0),
                             TLV(type_id=TLV_STRING, value=b'x\x00', meta=1002)])
        time.sleep(1.0)
        self.assertEqual(got, [], "replaced after RelayCancel by its Msgs")

    def test_replace_refusals(self):
        self.relay(self.ra)
        refused = []
        asker = self.agent(self.ra, 'Asker')
        asker.register(RELAY, ST_REFUSED, refused.append)
        time.sleep(0.3)
        asker.send(RELAY, ST_REQUEST, _req('Msg{5000,102} Msg{5101,7 Char[1002] copy}'))
        asker.send(RELAY, 107, _req('Msg{5000,102} Msg{5101,7 Char[text] "{nosuchname}"}'))
        self.assertTrue(_wait_until(lambda: len(refused) == 2, SETTLE))
        why = ' | '.join(_text(m) for m in refused)
        self.assertIn('is for RelayReplace', why)
        self.assertIn('{Type[number]}', why)

    def test_msg_form_ack_cancel_and_refusals(self):
        self.relay(self.ra)
        asker, acks = self.ask('Msg{5001,0} Msg{5002,0}')
        ack = decode_all(acks[0].tdata.value)
        self.assertEqual([t.type_id for t in ack], [TLV_INT, 11, 11])
        ref = IntType().unpack(ack[0].value)
        self.assertEqual(struct.unpack_from('!iiH', ack[2].value), (5002, 0, 1))
        got = self.watch(self.ra, 5002, channel=1, name='W')
        pub = self.agent(self.ra, 'Pub')
        time.sleep(0.5)
        pub.send(5001, 9, [_i(1)])
        self.assertTrue(_wait_until(lambda: got, SETTLE))
        self.assertEqual(got[0].subtype, 9)                         # as it arrived

        asker.send(RELAY, ST_CANCEL, [_i(ref)])
        time.sleep(0.5)
        got.clear()
        pub.send(5001, 9, [_i(2)])
        time.sleep(1.0)
        self.assertEqual(got, [], "relayed after RelayCancel by reference")

        refused = []
        asker.register(RELAY, ST_REFUSED, refused.append)
        time.sleep(0.3)
        for line in ('Msg{5001,0}', 'Msg{5001,0} Msg{5002,0} Int[to-mtype] 5003',
                     'Msg{5001,0} Msg{5002,0 Int > 3}', 'Msg{5001,0} Msg{5001,0}'):
            # (the second: named Ints are refused, Msgs or not)
            asker.send(RELAY, ST_REQUEST, _req(line))
        self.assertTrue(_wait_until(lambda: len(refused) == 4, SETTLE))
        why = [_text(m) for m in refused]
        self.assertIn('two Msgs', why[0])
        self.assertIn('no longer given by named Ints', why[1])
        self.assertIn('values to send, not tests', why[2])
        self.assertIn('would catch what it sends', why[3])

    def test_msg_form_from_the_send_tool(self):
        self.relay(self.ra)
        got = self.watch(self.ra, 5102, channel=1, name='W')
        r = subprocess.run([sys.executable, '-m', 'umm.tools.send', '--router', '127.0.0.1',
                            '--port', str(self.ra.port),
                            'Relay,RelayRequest Msg{5101,1 Int 5} Msg{5102,2 Int 6}'],
                           cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        pub = self.agent(self.ra, 'Pub')
        time.sleep(0.5)
        pub.send(5101, 1, [_i(4)])
        pub.send(5101, 1, [_i(5)])
        self.assertTrue(_wait_until(lambda: got, SETTLE), r.stdout)
        time.sleep(0.5)
        self.assertEqual([(m.subtype, _ints(m)) for m in got], [(2, [6])])

    def test_send_tool_request_with_names(self):
        self.relay(self.ra)
        got = self.watch(self.ra, 5102, channel=1, name='W')
        r = subprocess.run([sys.executable, '-m', 'umm.tools.send', '--router', '127.0.0.1',
                            '--port', str(self.ra.port), 'Relay,RelayRequest',
                            'Msg{5101,0}', 'Msg{5102,0}'],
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


    def test_runumm_check_refuses_the_retired_form(self):
        import tempfile
        from pathlib import Path
        import umm_ctl
        d = Path(tempfile.mkdtemp())
        (d / 'umm.conf').write_text(
            '[agent.umm-relay]\nmodule = umm.modules.relay\n'
            'startup_msg = Relay,RelayRequest Int[channel] 7 Int[mtype] 5001 Int[to-mtype] 5002\n'
            'startup_msg_2 = Relay,RelayRequest Msg{5001,101} Msg{5100,101}\n')
        issues = umm_ctl.parse_config(d / 'umm.conf')._startup_msg_issues()
        bad = [i for i in issues if 'named Ints' in i]
        self.assertEqual(len(bad), 1, issues)
        self.assertIn('Relay,RelayRequest Msg{5001,0,7} Msg{5002,0}', bad[0])

    def test_relay_option_refused_with_the_replacement(self):
        r = subprocess.run([sys.executable, '-m', 'umm.modules.relay', '--relay', '5001', '5002'],
                           cwd=ROOT, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('[startup.umm-relay]\n  Relay,RelayRequest', r.stderr)

    def test_startup_messages_resent_on_every_attach(self):
        """The supervisor's OnAttach: sent when the agent attaches, again after
        it restarts, and to one already attached when it starts."""
        from umm.agent import UMMAgent
        from umm.modules.onattach import OnAttach
        line = 'Relay,RelayRequest Msg{5201,0} Msg{5202,0}'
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

    def test_new_startup_lines_go_to_a_running_agent(self):
        """Settings read again (ReloadSettings): a line added since is sent at
        once to the agent already attached; the lines it had are not resent."""
        from umm.agent import UMMAgent
        from umm.modules.onattach import OnAttach
        one = 'Relay,RelayRequest Msg{5211,0} Msg{5212,0}'
        two = 'Relay,RelayRequest Msg{5213,0} Msg{5214,0}'
        self.relay(self.ra, name='RelayZ')
        sup = UMMAgent(host='127.0.0.1', port=self.ra.port, process_name='Sup')
        sup.connect()
        self.agents.append(sup)
        oa = OnAttach(sup, {'RelayZ': [one]})
        oa.start()
        self.assertEqual(oa.replace({'RelayZ': [one]}), {})
        added = oa.replace({'RelayZ': [one, two]})
        self.assertEqual(added, {'RelayZ': [two]})
        self.assertEqual(oa.send_now(added), ['RelayZ'])
        got = self.watch(self.ra, 5214, channel=1, name='W')
        pub = self.agent(self.ra, 'Pub')
        deadline = time.time() + 12
        while time.time() < deadline and not got:
            pub.send(5213, 1, [_i(5)])
            _wait_until(lambda: got, 1.0)
        self.assertTrue(got, "the new line was not sent to the running relay")

    def test_real_supervisor_sends_startup_messages(self):
        """The supervisor process itself, as runumm starts it — it holds its own
        AgentAttached subscription, which the startup messages must share."""
        import tempfile
        d = tempfile.mkdtemp()
        conf = os.path.join(d, 'supervisor.conf')
        open(conf, 'w').write('# nothing to start\n')
        msgs = os.path.join(d, 'startup-messages')
        open(msgs, 'w').write('RelayY\tRelay,RelayRequest Msg{5301,0} Msg{5302,0}\n')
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
