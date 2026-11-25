"""
umm.modules.relay — umm_relay
=============================
Passes messages on: what arrives as (channel, mtype, subtype) is published
again as (to-channel, to-mtype, to-subtype), its fields, time and tier
unchanged.  A general-purpose agent — one use is putting what a bridge
brings (channel 7) on the app bus under a local mtype.

A relay is given by named Ints (meta words), in any order:

    Int[channel]     where it arrives       optional, default 1
    Int[mtype]       its mtype              required
    Int[subtype]     its subtype            optional, default 0 = any
    Int[to-channel]  where to send it       optional, default 1
    Int[to-mtype]    the mtype to send as   required, not the same as mtype
    Int[to-subtype]  the subtype to send as optional, default: as it arrived

Relays come from the options, or from a request by any agent:

    101 RelayRequest  in   the named Ints · [Int seconds] (0 / none = until cancelled)
    102 RelayAck      out  the relay, as named Ints
    103 RelayCancel   in   the named Ints, as in the request
    104 Status        in   —
    105 StatusReply   out  Char JSON: the relays
    106 RelayRefused  out  Char why (no mtype, the same mtype, a bad channel)

    --relay 7:5001 1:5002        # channel 7's 5001 → 5002 on the app bus
    --relay 5001,102 5002,1      # 5001,102 → 5002,1, both on channel 1

The to-mtype must differ from the mtype, and the relay never receives what
it sent itself, so a relay cannot feed itself.  A bridge never forwards a
message that carries a source-router (one it brought), so relaying a
bridge's copies cannot loop back over the bridge either.

The relayed message keeps the relayed tier of the one it came from
(MsgFlag.RELAY_TIER), so the router judges it by the lower of that and the
relay's own.  Sealed fields are bound to their mtype and subtype: a sealed
message relayed under another mtype cannot be opened.

Running standalone::

    python -m umm.modules.relay --relay 7:5001 1:5002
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
from ..core.tlv import TLV, TLV_INT, TLV_STRING, decode_all
from ..mixins import HeartbeatMixin, ShutdownMixin, VersionMixin

logger = logging.getLogger(__name__)

ST_REQUEST, ST_ACK, ST_CANCEL, ST_STATUS, ST_STATUS_REPLY, ST_REFUSED = range(101, 107)

FIELDS = {INT_META_CHANNEL: 'channel', INT_META_MTYPE: 'mtype', INT_META_SUBTYPE: 'subtype',
          INT_META_TO_CHANNEL: 'to_channel', INT_META_TO_MTYPE: 'to_mtype',
          INT_META_TO_SUBTYPE: 'to_subtype'}
META_OF = {v: k for k, v in FIELDS.items()}


@dataclass(frozen=True)
class Spec:
    """One relay: from (channel, mtype, subtype) to (to_channel, to_mtype, to_subtype)."""
    mtype:      int
    to_mtype:   int
    channel:    int = 1
    subtype:    int = 0                  # 0 = any
    to_channel: int = 1
    to_subtype: Optional[int] = None     # None = as it arrived

    def check(self) -> Optional[str]:
        """Why this relay is refused, or None."""
        if not self.mtype or not self.to_mtype:
            return "an mtype and a to-mtype are both needed"
        if self.mtype == self.to_mtype:
            return f"to-mtype must differ from mtype ({self.mtype})"
        if not 0 <= self.channel <= 255:
            return f"channel {self.channel} is not 0-255"
        if not 1 <= self.to_channel <= 255:
            return f"to-channel {self.to_channel} is not 1-255"
        return None

    def ints(self) -> List[TLV]:
        out = [_int(getattr(self, name), META_OF[name])
               for name in ('channel', 'mtype', 'subtype', 'to_channel', 'to_mtype')]
        if self.to_subtype is not None:
            out.append(_int(self.to_subtype, INT_META_TO_SUBTYPE))
        return out

    def text(self) -> str:
        st = f",{self.to_subtype}" if self.to_subtype is not None else ''
        return (f"{self.channel}:{self.mtype},{self.subtype} → "
                f"{self.to_channel}:{self.to_mtype}{st}")


def parse_end(text: str) -> Tuple[int, int, Optional[int]]:
    """'[CHANNEL:]MTYPE[,SUBTYPE]' → (channel, mtype, subtype or None)."""
    ch, _, rest = text.rpartition(':')
    mt, _, st = rest.partition(',')
    try:
        return (int(ch, 0) if ch else 1), int(mt, 0), (int(st, 0) if st else None)
    except ValueError:
        raise ValueError(f"{text!r}: give [CHANNEL:]MTYPE[,SUBTYPE], e.g. 7:5001 or 5001,102")


def parse_option(src: str, dst: str) -> Spec:
    ch, mt, st = parse_end(src)
    tch, tmt, tst = parse_end(dst)
    spec = Spec(mt, tmt, ch, st or 0, tch, tst)
    why = spec.check()
    if why:
        raise ValueError(f"--relay {src} {dst}: {why}")
    return spec


def parse_request(msg: UMMMsg) -> Tuple[Spec, int]:
    """The relay a request names, and its seconds (unnamed Int; 0 = until cancelled)."""
    got: Dict[str, int] = {}
    seconds = 0
    for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
        if t.type_id != TLV_INT or len(t.value) < 4:
            continue
        v = struct.unpack('!i', t.value[:4])[0]
        if t.meta in FIELDS:
            got[FIELDS[t.meta]] = v
        elif t.meta == 0:
            seconds = max(0, v)
    return Spec(mtype=got.get('mtype', 0), to_mtype=got.get('to_mtype', 0),
                channel=got.get('channel', 1), subtype=got.get('subtype', 0),
                to_channel=got.get('to_channel', 1),
                to_subtype=got.get('to_subtype')), seconds


def capability(mtype: int, name: str):
    def i(n, d, req=False):
        return TLVSpec(TLV_INT, n, d, required=req)
    named = [i('channel', 'Int[channel]: where it arrives (default 1).'),
             i('mtype', 'Int[mtype]: its mtype.', True),
             i('subtype', 'Int[subtype]: its subtype (default 0 = any).'),
             i('to-channel', 'Int[to-channel]: where to send it (default 1).'),
             i('to-mtype', 'Int[to-mtype]: the mtype to send as (not mtype).', True),
             i('to-subtype', 'Int[to-subtype]: the subtype to send as (default: as it '
                             'arrived).')]
    return make_capability(
        what='Relay', instance=name, mtype=mtype,
        description='Passes messages on under another mtype (and channel, subtype): '
                    'fields, time and tier unchanged.',
        subtypes=[
            SubtypeSpec(ST_REQUEST, 'RelayRequest', 'Relay these messages; named Ints, any '
                        'order, and an unnamed Int seconds (optional).', 'in',
                        input_tlvs=named + [i('seconds', 'For this long (0 = until '
                                                         'cancelled).')],
                        response_subtype=ST_ACK),
            SubtypeSpec(ST_ACK, 'RelayAck', 'A relay is in place (named Ints).', 'out',
                        output_tlvs=named, responds_to=ST_REQUEST),
            SubtypeSpec(ST_CANCEL, 'RelayCancel', 'Stop a relay made by request (named '
                        'Ints, as in the request).', 'in', input_tlvs=named),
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
    origin:  str                      # 'options' or 'request'
    expires: Optional[float] = None
    reg_id:  Optional[int] = None

    def describe(self) -> dict:
        s = self.spec
        left = None if self.expires is None else max(0, round(self.expires - time.monotonic()))
        return {'channel': s.channel, 'mtype': s.mtype, 'subtype': s.subtype,
                'to_channel': s.to_channel, 'to_mtype': s.to_mtype,
                'to_subtype': s.to_subtype, 'origin': self.origin, 'seconds_left': left}


class RelayAgent(VersionMixin, ShutdownMixin, HeartbeatMixin):

    def __init__(self, args) -> None:
        self.args = args
        self.mtype = args.type
        self.agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                              agent_mtype=self.mtype, reconnect=True)
        apply_permanent(self.agent, args)
        self._lock = threading.RLock()
        self._relays: Dict[Spec, Relay] = {}
        self._recent = collections.deque(maxlen=512)
        for src, dst in args.relay:
            spec = parse_option(src, dst)
            self._relays[spec] = Relay(spec, 'options')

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
                                       lambda m, s=s: self._relay(s, m), channel=s.channel)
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
                r = Relay(spec, 'request', expires)
                self._relays[spec] = r
                self._activate(r)
            elif r.origin == 'request':
                r.expires = expires                       # a repeat renews it
            return r

    def cancel(self, spec: Spec) -> bool:
        with self._lock:
            r = self._relays.get(spec)
            if r is None or r.origin != 'request':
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
        ident = (msg.origin.router, msg.origin.id, msg.msg_id,
                 s.to_channel, s.to_mtype, to_subtype)
        if ident in self._recent:
            return
        self._recent.append(ident)
        tlvs = decode_all(msg.tdata.value) if msg.tdata.value else None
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
        spec, seconds = parse_request(msg)
        why = spec.check()
        if why:
            await self._refuse(msg, why)
            return
        self.add(spec, seconds)
        await self.agent.asend(self.mtype, ST_ACK, spec.ints(), channel=reply_channel(msg))

    async def _on_cancel(self, msg: UMMMsg) -> None:
        spec, _ = parse_request(msg)
        if not self.cancel(spec):
            logger.info("RelayCancel %s — no such request (relays from the options stay)",
                        spec.text())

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
    p.add_argument('--relay', nargs=2, action='append', default=[],
                   metavar=('FROM', 'TO'),
                   help='Relay FROM to TO while running, each [CHANNEL:]MTYPE[,SUBTYPE] '
                        '(channel default 1; FROM subtype default any, TO subtype default '
                        'as it arrived), e.g. --relay 7:5001 1:5002; repeatable')
    args = parse_standard(p, argv)
    logger.setLevel(logging.INFO)
    try:
        for src, dst in args.relay:
            parse_option(src, dst)
    except ValueError as exc:
        p.error(str(exc))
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
