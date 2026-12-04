"""
umm.modules.relay — umm_relay
=============================
Passes messages on: what arrives as one (channel, mtype, subtype) is
published again as another, its time and tier unchanged, and its fields
too, but for any values the relay was asked to set.  A general-purpose agent — one use is putting what a bridge
brings (channel 7) on the app bus under a local mtype.

A relay is given as two messages - a pattern for what to catch and a
template for what to send - as Msg fields, written in braces by the send tool:

    Relay,RelayRequest Msg{5001,101} Msg{5100,101}
    Relay,RelayRequest Msg{5001,102,7} Msg{5002,102}          # channel 7 -> 1
    Relay,RelayRequest Msg{5000,102 Float[level] >= 90} Msg{5100,101 Int[index] 1 Bool true}

The first gives the channel (default 1), mtype and subtype (0 = any) it
arrives on, and any fields are tests on its content: the router does the
matching, as for any subscription, so only matching messages reach the relay.
A field without an operator must be equal.  The second gives the channel,
mtype and subtype to send as (subtype 0: as it arrived), and any fields are
values: each replaces the incoming field of the same type and meta word (the
first such for the first, and so on), or is added if there is none; the
other fields go on unchanged.  Several relays with different tests make a
lookup table:

    Relay,RelayRequest Msg{5001,101 Int[index] 0} Msg{5100,101 Int[index] 2}
    Relay,RelayRequest Msg{5001,101 Int[index] 1} Msg{5100,101 Int[index] 3}

A relay changes no value it cannot see: a Sealed field is a field like any
other, and a template cannot reach inside it.  (Sent on under another mtype
or subtype, a sealed field cannot be opened, as sealing binds it to them.)

An unnamed Int is how long the relay lasts, in seconds (0 or none: until
cancelled).  The older form, a relay given by named Ints (Int[mtype],
Int[to-mtype] ...), is refused, with the same relay as two messages.

Relays are made by requests from any agent (a timer's requests are the
model).  The ones a system always wants go in a [startup.umm-relay] section
of umm.conf or umm.local.conf, one message per line, which the supervisor
sends each time the relay attaches, so they come back after a restart::

    [startup.umm-relay]
    Relay,RelayRequest Msg{5001,0,7} Msg{5002,0}

The messages:

    101 RelayRequest  in   two Msgs · [Int seconds] (0 / none = until cancelled)
    102 RelayAck      out  Int reference · the two Msgs
    103 RelayCancel   in   Int reference, or the two Msgs as in the request
    104 Status        in   —
    105 StatusReply   out  Char JSON: the relays
    106 RelayRefused  out  Char why (not two Msgs, no mtype, the same mtype, a bad
                           channel, a test in the second Msg, named Ints)

A relay may not send the very message it catches (the same mtype is fine on
another channel, or as a subtype it does not catch), and the relay never receives what
it sent itself, so a relay cannot feed itself.  A bridge never forwards a
message that carries a source-router (one it brought), so relaying a
bridge's copies cannot loop back over the bridge either.

The relayed message keeps the relayed tier of the one it came from
(MsgFlag.RELAY_TIER), so the router judges it by the lower of that and the
relay's own.  Sealed fields are bound to their mtype and subtype: a sealed
message relayed under another mtype cannot be opened.

Running standalone::

    python -m umm.modules.relay
    python -m umm.tools.send 'Relay,RelayRequest Msg{5001,0} Msg{5002,0}'
"""

from __future__ import annotations

import collections
import json
import logging
import struct
import sys
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from ..agent import UMMAgent, UMMConnectionError, reply_channel
from ..capability import (make_capability, register_capability_handler,
                          SubtypeSpec, TLVSpec)
from ..cli import standard_parser, parse_standard, apply_permanent
from ..core.messages import MType, MsgFlag, UMMMsg
from ..core.meta import (INT_META_CHANNEL, INT_META_MTYPE, INT_META_SUBTYPE,
                         INT_META_TO_CHANNEL, INT_META_TO_MTYPE, INT_META_TO_SUBTYPE)
from ..core.registry import registry
from ..core.tlv import TLV, TLVBuffer, TLV_INT, TLV_MSG, TLV_STRING, decode_all
from ..mixins import HeartbeatMixin, ShutdownMixin, VersionMixin

logger = logging.getLogger(__name__)

ST_REQUEST, ST_ACK, ST_CANCEL, ST_STATUS, ST_STATUS_REPLY, ST_REFUSED = range(101, 107)

# The retired form's named Ints, recognised only to say how to write them now
OLD_FIELDS = {INT_META_CHANNEL: 'channel', INT_META_MTYPE: 'mtype',
              INT_META_SUBTYPE: 'subtype', INT_META_TO_CHANNEL: 'to_channel',
              INT_META_TO_MTYPE: 'to_mtype', INT_META_TO_SUBTYPE: 'to_subtype'}


@dataclass(frozen=True)
class Spec:
    """One relay: from (channel, mtype, subtype) to (to_channel, to_mtype, to_subtype)."""
    mtype:      int
    to_mtype:   int
    channel:    int = 1
    subtype:    int = 0                  # 0 = any
    to_channel: int = 1
    to_subtype: Optional[int] = None     # None = as it arrived
    match:      bytes = b''              # tests on the content (encoded fields)
    template:   bytes = b''              # values to set (encoded fields)

    def check(self) -> Optional[str]:
        """Why this relay is refused, or None."""
        if not self.mtype or not self.to_mtype:
            return "both messages need an mtype"
        if any(t.match for t in self.template_fields()):
            return "the second message's fields are values to send, not tests"
        if not 0 <= self.channel <= 255:
            return f"the channel caught on, {self.channel}, is not 0-255"
        if not 1 <= self.to_channel <= 255:
            return f"the channel to send on, {self.to_channel}, is not 1-255"
        if self.catches_its_own():
            st = self.to_subtype or self.subtype
            what = f"{self.mtype},{st}" if st else f"{self.mtype}, any subtype"
            return (f"it would catch what it sends ({what}, on channel {self.to_channel}): "
                    f"change the mtype, the subtype or the channel")
        return None

    def catches_its_own(self) -> bool:
        """Would what this relay sends be caught by it again?  The same mtype
        is fine on another channel (a bridge's channel 7 to channel 1) or as
        another subtype, but not as the very message it catches."""
        sent_subtype = self.to_subtype or self.subtype
        return (self.mtype == self.to_mtype
                and self.channel in (0, self.to_channel)
                and (self.subtype == 0 or sent_subtype == self.subtype))

    def match_fields(self) -> List[TLV]:
        return decode_all(self.match) if self.match else []

    def template_fields(self) -> List[TLV]:
        return decode_all(self.template) if self.template else []

    def msgs(self) -> List[TLV]:
        """The relay as its two messages."""
        return [TLV(type_id=TLV_MSG, value=struct.pack('!iiHH', self.mtype, self.subtype,
                                                       self.channel, 0) + self.match),
                TLV(type_id=TLV_MSG, value=struct.pack('!iiHH', self.to_mtype,
                                                       self.to_subtype or 0,
                                                       self.to_channel, 0) + self.template)]

    def apply(self, fields: List[TLV]) -> List[TLV]:
        """The fields to send: the template's values in place of the incoming
        ones of the same type and meta word, or added; the rest unchanged."""
        out, used = list(fields), set()
        for t in self.template_fields():
            k = next((i for i, f in enumerate(out) if i not in used
                      and f.type_id == t.type_id and f.meta == t.meta), None)
            if k is None:
                out.append(t)
                used.add(len(out) - 1)
            else:
                out[k] = t
                used.add(k)
        return out

    def text(self) -> str:
        st = f",{self.to_subtype}" if self.to_subtype is not None else ''
        m = f" {fields_text(self.match_fields())}" if self.match else ''
        t = f" {fields_text(self.template_fields())}" if self.template else ''
        return (f"{self.channel}:{self.mtype},{self.subtype}{m} → "
                f"{self.to_channel}:{self.to_mtype}{st}{t}")


_OPS = {1: '!=', 2: '>', 3: '<', 4: '>=', 5: '<=', 6: 'contains', 18: 'word', 0xFFFFFFFF: 'ignore'}


def fields_text(fields: List[TLV]) -> str:
    """Fields as the send tool writes them: 'Int[index] 2 Float > 80'."""
    from ..core.meta import meta_registry
    out = []
    for t in fields:
        h = registry.get_by_id(t.type_id)
        name = h.TYPE_NAME if h else f'T{t.type_id}'
        meta = f"[{meta_registry.name(t.type_id, t.meta) or t.meta}]" if t.meta else ''
        try:
            value = h.to_text(h.unpack(t.value)) if h and t.value else t.value.hex()
        except Exception:
            value = t.value.hex()
        op = _OPS.get(t.match, f'{{{t.match}}}' if t.match else '')
        out.append(' '.join(x for x in (name + meta, op, value) if x))
    return ' '.join(out)




@dataclass
class Request:
    """What a RelayRequest or RelayCancel says."""
    spec:    Optional[Spec] = None
    seconds: int = 0                     # the unnamed Int: seconds, or (cancel) a reference
    error:   Optional[str] = None


def _head(mtype: int, subtype: int, channel: int) -> str:
    return f"{mtype},{subtype}" + (f",{channel}" if channel != 1 else '')


def old_form(got: Dict[str, int]) -> str:
    """Why a relay given by named Ints is refused, and the same relay as two
    messages."""
    new = (f"Relay,RelayRequest Msg{{{_head(got.get('mtype', 0), got.get('subtype', 0), got.get('channel', 1))}}} "
           f"Msg{{{_head(got.get('to_mtype', 0), got.get('to_subtype', 0), got.get('to_channel', 1))}}}")
    return (f"a relay is no longer given by named Ints (Int[mtype], Int[to-mtype] ...): "
            f"give it as two messages, what to catch and what to send: {new}")


def parse_fields(fields: List[TLV]) -> Request:
    """The relay a request's fields name - two Msgs - and its unnamed Int
    (seconds; 0 = until cancelled)."""
    old: Dict[str, int] = {}
    seconds = 0
    msgs = []
    for t in fields:
        if t.type_id == TLV_MSG:
            msgs.append(t)
            continue
        if t.type_id != TLV_INT or len(t.value) < 4:
            continue
        v = struct.unpack('!i', t.value[:4])[0]
        if t.meta in OLD_FIELDS:
            old[OLD_FIELDS[t.meta]] = v
        elif t.meta == 0:
            seconds = max(0, v)
    if old:
        return Request(error=old_form(old))
    if not msgs:
        return Request(seconds=seconds)
    if len(msgs) != 2:
        return Request(error=f"give two Msgs - what to catch, and what to send - "
                             f"not {len(msgs)}")
    heads = []
    for m in msgs:
        if len(m.value) < 12:
            return Request(error="a Msg is too short to be a message")
        heads.append(struct.unpack_from('!iiHH', m.value))
    (mt, st, ch, _), (tmt, tst, tch, _) = heads
    try:
        decode_all(msgs[0].value[12:])
        decode_all(msgs[1].value[12:])
    except Exception:
        return Request(error="a Msg's fields cannot be read")
    return Request(Spec(mtype=mt, to_mtype=tmt, channel=ch, subtype=st, to_channel=tch,
                        # 0 keeps the subtype it arrived with (0 is "any" in a
                        # subscription, never a subtype to send as)
                        to_subtype=tst or None, match=msgs[0].value[12:],
                        template=msgs[1].value[12:]), seconds)


def parse_request(msg: UMMMsg) -> Request:
    return parse_fields(decode_all(msg.tdata.value) if msg.tdata.value else [])


def capability(mtype: int, name: str):
    def i(n, d, req=False):
        return TLVSpec(TLV_INT, n, d, required=req)
    msgs = [TLVSpec(TLV_MSG, 'Msg', 'What to catch: mtype,subtype[,channel] (subtype 0 = '
                    'any, channel 1 if not given), and tests on its fields.', required=True),
            TLVSpec(TLV_MSG, 'Msg', 'What to send: mtype,subtype[,channel] (subtype 0 = as '
                    'it arrived), and values to set in its fields.', required=True)]
    return make_capability(
        what='Relay', instance=name, mtype=mtype,
        description='Passes messages on under another mtype (and channel, subtype), '
                    'time and tier unchanged: those matching a pattern message, with '
                    'the values of a template message set in them.',
        subtypes=[
            SubtypeSpec(ST_REQUEST, 'RelayRequest', 'Relay these messages: two Msgs - '
                        'what to catch (mtype,subtype[,channel] and tests on its fields) '
                        'and what to send (mtype,subtype[,channel] and values to set); and '
                        'an unnamed Int seconds (optional).',
                        'in', input_tlvs=msgs + [i('seconds', 'For this long (0 = until '
                                                              'cancelled).')],
                        response_subtype=ST_ACK),
            SubtypeSpec(ST_ACK, 'RelayAck', 'A relay is in place: Int reference, then its '
                        'two Msgs.', 'out',
                        output_tlvs=[i('reference', 'For RelayCancel.', True)] + msgs,
                        responds_to=ST_REQUEST),
            SubtypeSpec(ST_CANCEL, 'RelayCancel', 'Stop a relay made by request: Int '
                        'reference, or its two Msgs as in the request.', 'in',
                        input_tlvs=[i('reference', 'From the RelayAck.')] + msgs),
            SubtypeSpec(ST_STATUS, 'Status', 'Ask for the relays.', 'in',
                        response_subtype=ST_STATUS_REPLY),
            SubtypeSpec(ST_STATUS_REPLY, 'StatusReply', 'JSON: the relays.', 'out',
                        output_tlvs=[TLVSpec(TLV_STRING, 'status', 'JSON.')],
                        responds_to=ST_STATUS),
            SubtypeSpec(ST_REFUSED, 'RelayRefused', 'A request refused, and why.', 'out',
                        output_tlvs=[TLVSpec(TLV_STRING, 'reason', 'Why.')]),
        ],
        author='Philip Braham',
    )


@dataclass
class Relay:
    spec:    Spec
    origin:  str = 'request'
    expires: Optional[float] = None
    reg_id:  Optional[int] = None
    ref:     int = 0

    def describe(self) -> dict:
        s = self.spec
        left = None if self.expires is None else max(0, round(self.expires - time.monotonic()))
        d = {'ref': self.ref, 'channel': s.channel, 'mtype': s.mtype, 'subtype': s.subtype,
             'to_channel': s.to_channel, 'to_mtype': s.to_mtype,
             'to_subtype': s.to_subtype, 'origin': self.origin, 'seconds_left': left}
        if s.match:
            d['tests'] = fields_text(s.match_fields())
        if s.template:
            d['values'] = fields_text(s.template_fields())
        return d


class RelayAgent(VersionMixin, ShutdownMixin, HeartbeatMixin):

    def __init__(self, args) -> None:
        self.args = args
        self.mtype = args.type
        self.agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                              agent_mtype=self.mtype, reconnect=True)
        apply_permanent(self.agent, args)
        self._lock = threading.RLock()
        self._relays: Dict[Spec, Relay] = {}
        self._next_ref = 1
        self._recent = collections.deque(maxlen=512)

    def start(self) -> None:
        a = self.agent
        a.connect()
        a.register_request(self.mtype, ST_REQUEST, self._on_request)
        a.register_request(self.mtype, ST_CANCEL, self._on_cancel)
        a.register_request(self.mtype, ST_STATUS, self._on_status)
        register_capability_handler(a, capability(self.mtype, self.args.name))
        self.register_version_handler(a, self.mtype)
        self.register_shutdown_handler(a, self.mtype)
        self.register_heartbeat_handler(a, self.mtype)
        with self._lock:
            for r in self._relays.values():
                self._activate(r)
        threading.Thread(target=self._housekeeping, name='relay-expiry', daemon=True).start()
        print(f"umm_relay: {len(self._relays)} relay(s)", flush=True)

    def run(self) -> None:
        self.agent.run()

    # ── relays ────────────────────────────────────────────────────────────────

    def _activate(self, r: Relay) -> None:
        s = r.spec
        # dont_send_self (the default): the relay never receives what it sent
        r.reg_id = self.agent.register(s.mtype, s.subtype,
                                       lambda m, s=s: self._relay(s, m),
                                       match_tlvs=s.match_fields() or None, channel=s.channel)
        logger.info("Relaying %s (%s)", s.text(), r.origin)

    def _deactivate(self, r: Relay) -> None:
        if r.reg_id is None:
            return
        try:
            self.agent.unregister(r.reg_id)
        except Exception:
            pass
        self.agent._registrations.pop(r.reg_id, None)      # not re-made on reconnect
        r.reg_id = None

    def add(self, spec: Spec, seconds: int) -> Relay:
        with self._lock:
            expires = time.monotonic() + seconds if seconds > 0 else None
            r = self._relays.get(spec)
            if r is None:
                r = Relay(spec, 'request', expires, ref=self._next_ref)
                self._next_ref += 1
                self._relays[spec] = r
                self._activate(r)
            else:
                r.expires = expires                       # a repeat renews it
            return r

    def cancel(self, spec: Optional[Spec], ref: int = 0) -> bool:
        with self._lock:
            if spec is None:
                spec = next((k for k, r in self._relays.items() if r.ref == ref), None)
            r = self._relays.get(spec) if spec is not None else None
            if r is None:
                return False
            self._deactivate(r)
            del self._relays[spec]
            logger.info("Stopped relaying %s", spec.text())
            return True

    def _housekeeping(self) -> None:
        while True:
            time.sleep(1.0)
            now = time.monotonic()
            with self._lock:
                for r in [r for r in self._relays.values()
                          if r.expires is not None and r.expires <= now]:
                    self._deactivate(r)
                    del self._relays[r.spec]
                    logger.info("Relay %s expired", r.spec.text())

    async def _relay(self, s: Spec, msg: UMMMsg) -> None:
        to_subtype = msg.subtype if s.to_subtype is None else s.to_subtype
        # two relays that overlap (5001,0 and 5001,102 → 5002) send it once
        # (relays that set different values each send theirs).  The time it
        # was sent is part of it: a sender that comes and goes (runumm start
        # send) may get the same attach slot and message number again.
        tm = (msg.tm.secs, msg.tm.ms) if msg.tm else None
        ident = (msg.origin.router, msg.origin.id, msg.msg_id, tm,
                 s.to_channel, s.to_mtype, to_subtype, s.template)
        if ident in self._recent:
            return
        self._recent.append(ident)
        tlvs = decode_all(msg.tdata.value) if msg.tdata.value else []
        if s.template:
            tlvs = s.apply(tlvs)
        await self.agent._async_send(s.to_mtype, to_subtype, tlvs or None,
                                     msg.flags & int(MsgFlag.RELAY_TIER),
                                     channel=s.to_channel, tm=msg.tm)

    # ── requests ─────────────────────────────────────────────────────────────

    async def _refuse(self, msg: UMMMsg, why: str) -> None:
        logger.info("RelayRequest refused: %s", why)
        await self.agent.asend(self.mtype, ST_REFUSED,
                               [TLV(type_id=TLV_STRING, value=why.encode() + b'\x00')],
                               channel=reply_channel(msg))

    async def _on_request(self, msg: UMMMsg) -> None:
        req = parse_request(msg)
        spec = req.spec
        why = req.error or ("give two Msgs - what to catch, and what to send"
                            if spec is None else spec.check())
        if why:
            await self._refuse(msg, why)
            return
        r = self.add(spec, req.seconds)
        await self.agent.asend(self.mtype, ST_ACK, [_int(r.ref)] + spec.msgs(),
                               channel=reply_channel(msg))

    async def _on_cancel(self, msg: UMMMsg) -> None:
        req = parse_request(msg)
        if req.error:
            logger.info("RelayCancel refused: %s", req.error)
        elif not self.cancel(req.spec, ref=req.seconds):
            logger.info("RelayCancel %s — no such relay",
                        req.spec.text() if req.spec else f"reference {req.seconds}")

    async def _on_status(self, msg: UMMMsg) -> None:
        with self._lock:
            doc = {'relays': [r.describe() for r in sorted(
                self._relays.values(), key=lambda r: (r.spec.channel, r.spec.mtype,
                                                      r.spec.subtype, r.spec.to_mtype))]}
        await self.agent.asend(self.mtype, ST_STATUS_REPLY,
                               [TLV(type_id=TLV_STRING,
                                    value=json.dumps(doc, indent=2).encode() + b'\x00')],
                               channel=reply_channel(msg))


def _int(n: int, meta: int = 0) -> TLV:
    return TLV(type_id=TLV_INT, value=struct.pack('!i', n), meta=meta)


def main(argv=None) -> int:
    p = standard_parser("Pass messages on under another mtype, channel or subtype "
                        "(umm_relay).", default_type=int(MType.RELAY), default_name='umm_relay')
    import argparse
    p.add_argument('--relay', nargs='*', action='append', help=argparse.SUPPRESS)
    args = parse_standard(p, argv)
    logger.setLevel(logging.INFO)
    if args.relay:
        p.error("--relay is no longer an option: relays are RelayRequests.  Give them in "
                "a [startup.umm-relay] section of umm.conf, one per line, e.g.\n"
                "  [startup.umm-relay]\n  Relay,RelayRequest Msg{5001,0,7} Msg{5002,0}\n"
                "(the old form, startup_msg = Relay,RelayRequest ..., works too)")
    svc = RelayAgent(args)
    try:
        svc.start()
    except UMMConnectionError as exc:
        print(f"umm_relay: {exc}", file=sys.stderr)
        return 1
    try:
        svc.run()
    except KeyboardInterrupt:
        pass
    return 0


def _main() -> None:
    sys.exit(main())


if __name__ == '__main__':
    _main()
