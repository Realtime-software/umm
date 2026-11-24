"""
umm.modules.relay — umm_relay
=============================
Puts messages that a bridge brought from another router onto this router's
app bus, as if they had been sent here, so agents that want them need know
nothing about bridges.

A bridge publishes what it forwards on channel 7, with the source router's
RouterId in front of the original fields (§8.10 of Volume 2).  A *relay*
for (mtype, subtype) subscribes to those copies, takes the RouterId off and
publishes the rest, unchanged, on channel 1.  A relay comes from one of two
places, as a bridge's forwards do:

- **The relay agent's options**::

      --relay 5001,102            # any router's 5001,102
      --relay 5001,0@1.2          # router 1.2's 5001 messages only

- **A RelayRequest** from any agent:

      101 RelayRequest  in   Int mtype · Int subtype (0 = any) · [RouterId from]
                             · [Int seconds] (0 / none = until cancelled)
      102 RelayAck      out  Int mtype · Int subtype
      103 RelayCancel   in   Int mtype · Int subtype · [RouterId from]
      104 Status        in   —
      105 StatusReply   out  Char JSON: the relays

What it republishes keeps its mtype, subtype, fields and time, and is
marked in the header:

- MsgFlag.RELAYED, so no bridge forwards it again — forwards and relays
  both ways cannot loop;
- the bridge's relayed tier (MsgFlag.RELAY_TIER), so the router judges it
  by the lower of the original sender's tier and the relay's own.

Its Origin is the relay.  Run one relay per message type: two would
publish each message twice.

Running standalone::

    python -m umm.modules.relay --relay 5001,102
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
from ..core.messages import Channel, MType, MsgFlag, UMMMsg
from ..core.tlv import TLV, TLV_INT, TLV_ROUTER_ID, TLV_STRING, decode_all
from ..mixins import HeartbeatMixin, ShutdownMixin, VersionMixin
from ..types.builtin import RouterIdType

logger = logging.getLogger(__name__)

ST_REQUEST, ST_ACK, ST_CANCEL, ST_STATUS, ST_STATUS_REPLY = 101, 102, 103, 104, 105
BRIDGE_CH, APP_CH = int(Channel.BRIDGE), int(Channel.APP)

Source = Optional[Tuple[int, int]]           # (site, node), None = any router


def parse_relay(text: str) -> Tuple[int, int, Source]:
    """'5001,102' → (5001, 102, None); '5001,0@1.2' → (5001, 0, (1, 2))."""
    spec, _, frm = text.partition('@')
    mt, _, st = spec.partition(',')
    try:
        mtype, subtype = int(mt, 0), int(st, 0) if st else 0
        source = tuple(int(x) for x in frm.split('.')) if frm else None
    except ValueError:
        raise ValueError(f"{text!r}: give MTYPE,SUBTYPE or MTYPE,SUBTYPE@SITE.NODE")
    if source is not None and len(source) != 2:
        raise ValueError(f"{text!r}: the router is SITE.NODE, e.g. 1.2")
    return mtype, subtype, source


def capability(mtype: int, name: str):
    mt = TLVSpec(TLV_INT, 'mtype', 'The message type.')
    st = TLVSpec(TLV_INT, 'subtype', 'The subtype (0 = any).')
    frm = TLVSpec(TLV_ROUTER_ID, 'from', 'Only from this router.', required=False)
    return make_capability(
        what='Relay', instance=name, mtype=mtype,
        description='Puts messages a bridge brought from another router (channel 7) on '
                    'this app bus, without the RouterId, marked RELAYED so no bridge '
                    'forwards them again.',
        subtypes=[
            SubtypeSpec(ST_REQUEST, 'RelayRequest', 'Relay these messages to the app bus.',
                        'in', input_tlvs=[mt, st, frm,
                                          TLVSpec(TLV_INT, 'seconds', 'For this long '
                                                  '(0 = until cancelled).', required=False)],
                        response_subtype=ST_ACK),
            SubtypeSpec(ST_ACK, 'RelayAck', 'A relay is in place.', 'out',
                        output_tlvs=[mt, st], responds_to=ST_REQUEST),
            SubtypeSpec(ST_CANCEL, 'RelayCancel', 'Stop a relay made by request.', 'in',
                        input_tlvs=[mt, st, frm]),
            SubtypeSpec(ST_STATUS, 'Status', 'Ask for the relays.', 'in',
                        response_subtype=ST_STATUS_REPLY),
            SubtypeSpec(ST_STATUS_REPLY, 'StatusReply', 'JSON: the relays.', 'out',
                        output_tlvs=[TLVSpec(TLV_STRING, 'status', 'JSON.')],
                        responds_to=ST_STATUS),
        ],
        author='Philip Braham',
    )


@dataclass
class Relay:
    mtype:   int
    subtype: int
    source:  Source
    origin:  str                      # 'options' or 'request'
    expires: Optional[float] = None   # monotonic; None = until cancelled
    reg_id:  Optional[int] = None

    @property
    def key(self):
        return (self.mtype, self.subtype, self.source)

    def describe(self) -> dict:
        left = None if self.expires is None else max(0, round(self.expires - time.monotonic()))
        return {'mtype': self.mtype, 'subtype': self.subtype,
                'from': '%d.%d' % self.source if self.source else 'any',
                'origin': self.origin, 'seconds_left': left}


class RelayAgent(VersionMixin, ShutdownMixin, HeartbeatMixin):

    def __init__(self, args) -> None:
        self.args = args
        self.mtype = args.type
        self.agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                              agent_mtype=self.mtype, reconnect=True)
        apply_permanent(self.agent, args)
        self._lock = threading.RLock()
        self._relays: Dict[tuple, Relay] = {}
        self._recent = collections.deque(maxlen=256)
        for text in args.relay:
            mt, st, src = parse_relay(text)
            r = Relay(mt, st, src, 'options')
            self._relays[r.key] = r

    # ── lifecycle ─────────────────────────────────────────────────────────────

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
        match = [RouterIdType.make_tlv(*r.source)] if r.source else None
        r.reg_id = self.agent.register(r.mtype, r.subtype, self._relay, match_tlvs=match,
                                       channel=BRIDGE_CH)
        logger.info("Relaying %d,%d from %s (%s)", r.mtype, r.subtype,
                    '%d.%d' % r.source if r.source else 'any router', r.origin)

    def _deactivate(self, r: Relay) -> None:
        if r.reg_id is None:
            return
        try:
            self.agent.unregister(r.reg_id)
        except Exception:
            pass
        self.agent._registrations.pop(r.reg_id, None)      # not re-made on reconnect
        r.reg_id = None

    def add(self, mtype: int, subtype: int, source: Source, seconds: int) -> Relay:
        with self._lock:
            expires = time.monotonic() + seconds if seconds > 0 else None
            r = self._relays.get((mtype, subtype, source))
            if r is None:
                r = Relay(mtype, subtype, source, 'request', expires)
                self._relays[r.key] = r
                self._activate(r)
            elif r.origin == 'request':
                r.expires = expires                       # a repeat renews it
            return r

    def cancel(self, mtype: int, subtype: int, source: Source) -> bool:
        with self._lock:
            r = self._relays.get((mtype, subtype, source))
            if r is None or r.origin != 'request':
                return False
            self._deactivate(r)
            del self._relays[r.key]
            logger.info("Stopped relaying %d,%d", mtype, subtype)
            return True

    def _housekeeping(self) -> None:
        while True:
            time.sleep(1.0)
            now = time.monotonic()
            with self._lock:
                for r in [r for r in self._relays.values()
                          if r.expires is not None and r.expires <= now]:
                    self._deactivate(r)
                    del self._relays[r.key]
                    logger.info("Relay %d,%d expired", r.mtype, r.subtype)

    # ── the relaying itself (on the event loop) ───────────────────────────────

    async def _relay(self, msg: UMMMsg) -> None:
        try:
            tlvs = decode_all(msg.tdata.value) if msg.tdata.value else []
        except Exception:
            return
        if not tlvs or tlvs[0].type_id != TLV_ROUTER_ID:
            return                       # not a bridge's copy
        ident = (msg.origin.router, msg.origin.id, msg.msg_id)
        if ident in self._recent:        # two relays that overlap (5001,0 and 5001,102)
            return
        self._recent.append(ident)
        flags = int(MsgFlag.RELAYED) | (msg.flags & int(MsgFlag.RELAY_TIER))
        await self.agent._async_send(msg.mtype, msg.subtype, tlvs[1:] or None, flags,
                                     channel=APP_CH, tm=msg.tm)

    # ── requests ─────────────────────────────────────────────────────────────

    @staticmethod
    def _parse(msg: UMMMsg):
        ints: List[int] = []
        source: Source = None
        for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
            if t.type_id == TLV_INT and len(t.value) >= 4:
                ints.append(struct.unpack('!i', t.value[:4])[0])
            elif t.type_id == TLV_ROUTER_ID and len(t.value) >= 4:
                source = struct.unpack('!HH', t.value[:4])
        return ints + [0, 0, 0], source

    async def _on_request(self, msg: UMMMsg) -> None:
        ints, source = self._parse(msg)
        mtype, subtype, seconds = ints[0], ints[1], max(0, ints[2])
        if mtype == 0:
            return                       # "everything" is not a relay
        self.add(mtype, subtype, source, seconds)
        await self.agent.asend(self.mtype, ST_ACK, [_int(mtype), _int(subtype)],
                               channel=reply_channel(msg))

    async def _on_cancel(self, msg: UMMMsg) -> None:
        ints, source = self._parse(msg)
        if not self.cancel(ints[0], ints[1], source):
            logger.info("RelayCancel %d,%d — no such request (relays from the options stay)",
                        ints[0], ints[1])

    async def _on_status(self, msg: UMMMsg) -> None:
        with self._lock:
            doc = {'relays': [r.describe() for r in sorted(self._relays.values(),
                                                           key=lambda r: (r.mtype, r.subtype))]}
        await self.agent.asend(self.mtype, ST_STATUS_REPLY,
                               [TLV(type_id=TLV_STRING,
                                    value=json.dumps(doc, indent=2).encode() + b'\x00')],
                               channel=reply_channel(msg))


def _int(n: int) -> TLV:
    return TLV(type_id=TLV_INT, value=struct.pack('!i', n))


def main(argv=None) -> int:
    p = standard_parser("Put messages a bridge brought from another router on this app bus "
                        "(umm_relay).", default_type=int(MType.RELAY), default_name='umm_relay')
    p.add_argument('--relay', action='append', default=[], metavar='MTYPE,SUBTYPE[@SITE.NODE]',
                   help='Relay these from channel 7 to the app bus while running (subtype 0 '
                        '= any; @SITE.NODE = only from that router); repeatable')
    args = parse_standard(p, argv)
    logger.setLevel(logging.INFO)
    try:
        for text in args.relay:
            parse_relay(text)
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
