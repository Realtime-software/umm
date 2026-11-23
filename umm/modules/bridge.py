"""
umm.modules.bridge
==================
UMM Bridge — connects two UMM routers so that agents on either side can
receive messages published on the other.

The bridge is a layer on top of UMM messaging: it is an ordinary agent on
each router, configured entirely by the messages it receives.  The routers
need no knowledge of it.

Remote subscriptions
--------------------
An agent asks for another router's messages by subscribing on channel 7
(BRIDGE) with a RouterId TLV *first* in its match criteria, followed by any
ordinary criteria::

    from umm.types.builtin import RouterIdType, IntType
    from umm.types._base import MatchOp

    agent.register(
        mtype      = 100,
        subtype    = 1,
        channel    = 7,                                    # Channel.BRIDGE
        callback   = on_msg,
        match_tlvs = [RouterIdType.make_tlv(1, 2),         # from router 1.2
                      IntType().make_subscription_tlv(80, MatchOp.GT)],
    )

The bridge mirrors the subscription — minus the RouterId — onto the far
router's app bus (channel 1).  Each matching message is sent back on channel
7 with the far router's RouterId TLV in front of the original payload, so the
requester's criteria line up exactly and it can see where the message came
from.  RouterId 0.0 means "whichever router is across this bridge".

A subscription on any other channel N is mirrored on channel N and answered
on channel N (channel 0 is mirrored on 0 and answered on 7).  Channel 7 is
recommended: it keeps remote traffic off the local app bus.

How the bridge tracks subscriptions
-----------------------------------
The router's own subscription table is the truth.  The bridge listens for
(UMM, REGISTER), (UMM, UNREGISTER) and AGENT_DETACHED notifications; each one
prompts it to ask the router for that agent's subscriptions (LIST_SUBS with
an Int(attach_id) filter) and bring its mirrors into line.  It also re-reads
the whole table on every (re)connect and periodically, so it recovers from
anything it missed.  Agents with identical remote subscriptions share one
mirror on the far router.

ForwardRequest
--------------
An agent can instead send (bridge mtype, ForwardRequest=101) with
Int(mtype) Int(subtype); matching app-bus messages from the far router then
arrive on channel 7, tagged the same way.  ForwardCancel (108) with the same
payload stops it, and so does the requester detaching.  A repeated request
is ignored.

Loops
-----
A message whose first TLV is already a RouterId has been bridged once and is
never forwarded again.  Every forward is therefore a single hop, so parallel
bridges and rings of routers cannot loop or multiply messages.

Tiers (security)
----------------
On a router with ``[permissions]``, a message is checked against its
sender's tier.  A bridge forwards other agents' messages, so it must not
lend them its own tier: it keeps track of each agent's tier on each router
(ListAgents, and AgentFacts as identities are proven) and marks every
forwarded message with the tier its original sender had there
(MsgFlag.RELAY_TIER).  The receiving router uses the lower of that and the
bridge's own tier.  So the bridge's identity on a router (``--identity-a``,
``--identity-b``) is the most that router trusts anything from the other
side: with none, everything forwarded counts as open.

Liveness
--------
Each side pings itself through its router — (bridge mtype, Heartbeat=105) on
the HEARTBEAT channel — whenever that side has been quiet for
``hb_interval`` seconds.  If the echo does not come back within
``hb_timeout`` the connection is dropped and re-established.

Running standalone::

    python -m umm.modules.bridge \\
        --router-a localhost:5300 \\
        --router-b 192.168.1.2:5300
"""

from __future__ import annotations

import json
import logging
import queue
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

from ..agent import UMMAgent, reply_channel
from ..capability import CapabilityMixin, make_capability, SubtypeSpec
from ..core.tlv import (
    TLV, TLVBuffer, decode_all,
    TLV_INT, TLV_STRING, TLV_JSON, TLV_SUBSPEC, TLV_ROUTER_ID, TLV_ATTID,
)
from ..core.messages import (MType, UMMSubType, UMMMsg, UMM_VERSION_STR, Channel,
                             relay_tier, with_relay_tier)
from ..mixins import DebugMixin, VersionMixin, ShutdownMixin, HeartbeatMixin

logger = logging.getLogger(__name__)

# ── subtype constants (mtype = the bridge's mtype on each side) ──────────────

ST_FORWARD_REQ    = 101   # Agent→Bridge: Int(mtype) Int(subtype) — forward these from the far router
ST_FORWARD_ACK    = 102   # Bridge→Agent: Int(far_router_id)
ST_STATUS         = 103
ST_STATUS_REPLY   = 104
ST_HEARTBEAT      = 105   # Bridge→itself via its router: liveness probe
ST_ROUTER_SEEN    = 106   # Bridge→*: Int(site) Int(node) Char(side)
ST_ROUTER_GONE    = 107   # Bridge→*: Int(site) Int(node)
ST_FORWARD_CANCEL = 108   # Agent→Bridge: Int(mtype) Int(subtype) — stop a ForwardRequest

SEEN_TTL           = 60.0   # seconds before a quiet source router is reported gone
HB_INTERVAL        = 10.0   # seconds of quiet before a side is pinged
HB_TIMEOUT         = 30.0   # seconds to wait for the echo before reconnecting
RECONCILE_INTERVAL = 30.0   # full re-read of both subscription tables
RECONNECT_DELAY    = 5.0
QUERY_TIMEOUT      = 3.0    # LIST_SUBS reply
DEBOUNCE           = 0.2    # let a burst of notifications settle

BRIDGE_CH = int(Channel.BRIDGE)
APP_CH    = int(Channel.APP)
ANY_ROUTER = (0, 0)

BRIDGE_CAPABILITY = make_capability(
    what        = 'Bridge',
    mtype       = MType.BRIDGE,
    description = 'Inter-router bridge. Remote subscriptions (RouterId TLV first, '
                  'channel 7) and ForwardRequests are mirrored on the far router; '
                  'matches come back on channel=BRIDGE(7) prefixed with the source '
                  "router's RouterId TLV.",
    subtypes    = [
        SubtypeSpec(subtype=ST_FORWARD_REQ, name='ForwardRequest', direction='in',
                    description='Forward app-bus messages of Int(mtype) Int(subtype) '
                                '(0 = any) from the far router. They arrive on '
                                'channel=BRIDGE(7), prefixed with the source RouterId. '
                                'Repeats are ignored; ends on ForwardCancel or when '
                                'the requester detaches.',
                    response_subtype=ST_FORWARD_ACK),
        SubtypeSpec(subtype=ST_FORWARD_ACK, name='ForwardAck', direction='out',
                    description='Ack for ForwardRequest. Payload: Int(far_router_id) '
                                '(0 if the far router is not connected).',
                    responds_to=ST_FORWARD_REQ),
        SubtypeSpec(subtype=ST_FORWARD_CANCEL, name='ForwardCancel', direction='in',
                    description='Stop a ForwardRequest. Payload: Int(mtype) Int(subtype).'),
        SubtypeSpec(subtype=ST_STATUS, name='Status', direction='in',
                    description='Request bridge status.',
                    response_subtype=ST_STATUS_REPLY),
        SubtypeSpec(subtype=ST_STATUS_REPLY, name='StatusReply', direction='out',
                    description='Bridge status (JSON): connections, mirrors, '
                                'forwards, routers seen, heartbeat.',
                    responds_to=ST_STATUS),
        SubtypeSpec(subtype=ST_ROUTER_SEEN, name='RouterSeen', direction='out',
                    description='Int(site) Int(node) Char(side) — a router whose '
                                'traffic is now crossing the bridge.'),
        SubtypeSpec(subtype=ST_ROUTER_GONE, name='RouterGone', direction='out',
                    description=f'Int(site) Int(node) — no traffic from that router '
                                f'for {SEEN_TTL:g}s.'),
        SubtypeSpec(subtype=ST_HEARTBEAT, name='Heartbeat', direction='internal',
                    description='Bridge liveness probe, sent to itself through each '
                                'router on the HEARTBEAT channel when that side is '
                                'quiet; no echo within the timeout forces a reconnect.'),
        SubtypeSpec(subtype=110, name='RemoteSubscribe', direction='info',
                    description='Subscribe on channel=BRIDGE(7) with a RouterId TLV '
                                '(type 17, site(2)+node(2)) FIRST in match_tlvs, then '
                                'any criteria. 0.0 = whichever router is across the '
                                'bridge. Matches arrive on channel 7 prefixed with the '
                                'source RouterId.'),
    ],
    author = 'Philip Braham',
)


# ── helpers ───────────────────────────────────────────────────────────────────

def strip_router_id_tlv(match_bytes: bytes) -> Tuple[Optional[Tuple[int, int]], bytes]:
    """
    Scan match_bytes for a TLV_ROUTER_ID TLV.

    Returns (router_id_tuple, stripped_bytes) where:
      - router_id_tuple is (site, node) if a RouterId TLV was found, else None
      - stripped_bytes is match_bytes with the RouterId TLV removed

    (0, 0) is a valid wildcard meaning "any remote router".
    """
    if not match_bytes:
        return None, match_bytes
    try:
        tlvs = decode_all(match_bytes)
    except Exception:
        return None, match_bytes

    router_id: Optional[Tuple[int, int]] = None
    kept: List[TLV] = []
    for tlv in tlvs:
        if tlv.type_id == TLV_ROUTER_ID and len(tlv.value) >= 4 and router_id is None:
            router_id = struct.unpack_from('!HH', tlv.value)
        else:
            kept.append(tlv)

    if router_id is None:
        return None, match_bytes
    if kept:
        buf = TLVBuffer()
        buf.add_all(kept)
        return router_id, buf.encode()
    return router_id, b''


def parse_register_msg(msg: UMMMsg) -> Optional[Tuple[int, int, int, int, bytes]]:
    """
    Extract (reg_id, mtype, subtype, channel, match_bytes) from a
    (UMM, REGISTER) message as published by the router.

    The TData contains a TLV_SUBSPEC whose value is:
        mtype(4) subtype(4) match_tlv_bytes

    The subscription channel comes from the message header (msg.channel).
    Note that the router replaces reg_id with the *listener's* registration
    on delivery, so it does not identify the registering agent's
    subscription; use msg.origin for the agent and LIST_SUBS for the detail.

    Returns None if the message cannot be parsed.
    """
    if not msg.tdata.value:
        return None
    try:
        for tlv in decode_all(msg.tdata.value):
            if tlv.type_id == TLV_SUBSPEC and len(tlv.value) >= 8:
                sub_mtype, sub_subtype = struct.unpack_from('!ii', tlv.value, 0)
                return msg.reg_id, sub_mtype, sub_subtype, msg.channel, tlv.value[8:]
    except Exception as exc:
        logger.warning("Bridge: could not parse Register message: %s", exc)
    return None


_RANK = {'open': 0, 'authenticated': 1, 'privileged': 2}


def _router_tuple(router_id: int) -> Tuple[int, int]:
    return (router_id >> 16) & 0xFFFF, router_id & 0xFFFF


def _int_tlv(v: int) -> TLV:
    return TLV(type_id=TLV_INT, value=struct.pack('!i', v))


def _ints(msg: UMMMsg) -> List[int]:
    out: List[int] = []
    if msg.tdata.value:
        for t in decode_all(msg.tdata.value):
            if t.type_id == TLV_INT and len(t.value) >= 4:
                out.append(struct.unpack_from('!i', t.value)[0])
    return out


def channels_for(sub_channel: int) -> Tuple[int, int]:
    """(channel mirrored on the far router, channel answered on locally)."""
    if sub_channel == BRIDGE_CH:
        return APP_CH, BRIDGE_CH
    if sub_channel == 0:
        return 0, BRIDGE_CH
    return sub_channel, sub_channel


# ── wanted forwards and far-side mirrors ─────────────────────────────────────

@dataclass(frozen=True)
class Want:
    """One thing an agent on a source side wants from the far side."""
    kind:        str                 # 'sub' (remote subscription) or 'fwd' (ForwardRequest)
    attach_id:   int                 # requesting agent on the source router
    far_channel: int
    mtype:       int
    subtype:     int
    match:       bytes               # criteria for the far router (RouterId stripped)
    fwd_channel: int                 # channel the copies are published on locally
    target:      Tuple[int, int]     # RouterId asked for; (0, 0) = any

    @property
    def far_spec(self) -> Tuple[int, int, int, bytes]:
        return (self.far_channel, self.mtype, self.subtype, self.match)


@dataclass
class Mirror:
    """One registration the bridge holds on a far router."""
    reg_id:   int
    channels: Set[int] = field(default_factory=set)   # local channels to forward on
    users:    int = 0


# ── one side of the bridge ────────────────────────────────────────────────────

class RouterSide:
    """The bridge's agent on one router."""

    def __init__(self, label: str, host: str, port: int, mtype: int,
                 name: str, reconnect_delay: float, identity: Optional[str] = None,
                 key_file: Optional[str] = None) -> None:
        self.identity, self.key_file = identity, key_file
        # Each agent's tier on this router (attach id → tier), for marking
        # the messages forwarded from it.
        self.tiers: Dict[int, str] = {}
        self._tiers_lock = threading.Lock()
        self._tiers_asked = 0.0
        self.label  = label
        self.host   = host
        self.port   = port
        self.mtype  = mtype
        self.name   = name
        self.reconnect_delay = reconnect_delay
        self.agent: Optional[UMMAgent] = None
        self.on_reconnect: Optional[Callable[[], None]] = None

        # LIST_SUBS request/response (only the worker thread queries)
        self._q_lock   = threading.Lock()
        self._q_event  = threading.Event()
        self._q_filter: Optional[int] = None
        self._q_result: Optional[dict] = None
        # Asked on the SERVICE channel (8), so this housekeeping stays off the
        # app bus: the router answers there.
        self._q_channel = int(Channel.SERVICE)

    # ── connection ────────────────────────────────────────────────────────────

    def reachable(self) -> bool:
        try:
            with socket.create_connection((self.host, self.port), timeout=1.0):
                return True
        except OSError:
            return False

    def connect(self) -> bool:
        """Connect a fresh agent.  Returns False (and leaves nothing running)
        if the router cannot be reached."""
        agent = UMMAgent(
            host            = self.host,
            port            = self.port,
            process_name    = f'{self.name}-{self.label}',
            agent_mtype     = self.mtype,
            reconnect       = True,
            reconnect_delay = self.reconnect_delay,
            on_reconnect    = lambda: self.on_reconnect and self.on_reconnect(),
        )
        if self.identity:
            agent.use_identity(self.identity, key_file=self.key_file)
        try:
            ok = agent.connect()
        except Exception as exc:
            logger.warning("Bridge side %s: connect to %s:%d failed: %s",
                           self.label, self.host, self.port, exc)
            ok = False
        if not ok:
            try:
                agent.reconnect = False
                agent.disconnect()
            except Exception:
                pass
            return False
        self.agent = agent
        # Answers to our LIST_SUBS queries, which we ask on SERVICE.  (The
        # agent re-sends every registration itself after a reconnect, so this
        # is done once.)
        agent.register(int(MType.UMM), int(UMMSubType.LIST_SUBS_RESPONSE),
                       self._on_list_subs, channel=int(Channel.SERVICE))
        agent.register(int(MType.UMM), int(UMMSubType.LIST_AGENTS_RESPONSE),
                       self._on_list_agents, channel=int(Channel.SERVICE))
        agent.register(int(MType.UMM), int(UMMSubType.AGENT_FACTS), self._on_facts)
        logger.info("Bridge side %s connected to %s:%d%s", self.label, self.host, self.port,
                    f" as {self.identity}" if self.identity else '')
        self.refresh_tiers()
        return True

    # ── who has which tier on this router ─────────────────────────────────────

    def refresh_tiers(self) -> None:
        """Ask for the agent list (on SERVICE); the answer refills the cache."""
        self._tiers_asked = time.monotonic()
        try:
            self.agent.send(int(MType.UMM), int(UMMSubType.LIST_AGENTS),
                            channel=int(Channel.SERVICE))
        except Exception as exc:
            logger.debug("Bridge side %s: ListAgents not sent: %s", self.label, exc)

    def _on_list_agents(self, msg: UMMMsg) -> None:
        if msg.origin.id != 0:                 # only the router's own answer
            return
        try:
            doc = json.loads(decode_all(msg.tdata.value)[0].value.rstrip(b'\x00'))
        except Exception:
            return
        tiers = {}
        for a in doc.get('agents', []):
            aid = a.get('attach_id')
            if not aid:
                continue
            tiers[aid] = ('privileged' if a.get('via') == 'link-control'
                          else (a.get('facts') or {}).get('tier') or 'open')
        with self._tiers_lock:
            self.tiers = tiers

    def _on_facts(self, msg: UMMMsg) -> None:
        """AgentFacts (UMM, 117): AttId, then Char key=value — an identity proven."""
        try:
            tlvs = decode_all(msg.tdata.value)
            aid = struct.unpack('!II', tlvs[0].value[:8])[1]
            tier = 'open'
            for t in tlvs[1:]:
                k, _, v = t.value.rstrip(b'\x00').decode('utf-8', 'replace').partition('=')
                if k == 'tier' and v:
                    tier = v
        except Exception:
            return
        with self._tiers_lock:
            self.tiers[aid] = tier

    def forget(self, aid: int) -> None:
        with self._tiers_lock:
            self.tiers.pop(aid, None)

    def tier_of(self, aid: int) -> str:
        """An agent's tier here; unknown counts as open (and asks again)."""
        with self._tiers_lock:
            t = self.tiers.get(aid)
        if t is None:
            if time.monotonic() - self._tiers_asked > 2.0:
                self.refresh_tiers()
            return 'open'
        return t

    @property
    def connected(self) -> bool:
        a = self.agent
        return bool(a and a._connected and a._loop and a._loop.is_running())

    @property
    def router_id(self) -> int:
        return self.agent.router_id if self.agent else 0

    def close(self) -> None:
        if self.agent:
            self.agent.reconnect = False
            try:
                self.agent.disconnect()
            except Exception:
                pass

    def drop_connection(self) -> None:
        """Abort the socket so the agent's reconnect loop takes over."""
        a = self.agent
        if a and a._loop and a._writer is not None:
            w = a._writer
            a._loop.call_soon_threadsafe(lambda: w.transport.abort())

    def send_async(self, mtype: int, subtype: int, tlvs: Optional[List[TLV]],
                   channel: int, flags: int = 0) -> None:
        """Send without waiting — safe from any thread, including another
        side's event loop.  Sends from one thread keep their order."""
        a = self.agent
        if not a or not a._loop or not a._loop.is_running():
            return
        import asyncio
        fut = asyncio.run_coroutine_threadsafe(
            a._async_send(mtype, subtype, tlvs, flags, channel=channel), a._loop)

        def _done(f):
            exc = f.exception()
            if exc is not None:
                logger.debug("Bridge side %s: send failed: %s", self.label, exc)
        fut.add_done_callback(_done)

    # ── LIST_SUBS ─────────────────────────────────────────────────────────────

    def query_subs(self, attach_id: Optional[int] = None) -> Optional[List[dict]]:
        """The router's subscriptions — one agent's, or all.  None if no reply."""
        if not self.connected:
            return None
        with self._q_lock:
            self._q_filter = attach_id
            self._q_result = None
            self._q_event.clear()
            tlvs = [_int_tlv(attach_id)] if attach_id is not None else None
            try:
                self.agent.send(int(MType.UMM), int(UMMSubType.LIST_SUBS), tlvs,
                                channel=self._q_channel)
            except Exception as exc:
                logger.debug("Bridge side %s: LIST_SUBS send failed: %s", self.label, exc)
                return None
            if not self._q_event.wait(QUERY_TIMEOUT):
                logger.warning("Bridge side %s: no LIST_SUBS reply", self.label)
                return None
            rows = self._q_result.get('subscriptions', [])
        if attach_id is not None:   # a router without the filter returns everything
            rows = [r for r in rows if r.get('attach_id') == attach_id]
        return rows

    def _on_list_subs(self, msg: UMMMsg) -> None:
        try:
            data = None
            for tlv in decode_all(msg.tdata.value):
                if tlv.type_id in (TLV_JSON, TLV_STRING):
                    data = json.loads(tlv.value.rstrip(b'\x00').decode('utf-8'))
                    break
        except Exception as exc:
            logger.warning("Bridge side %s: bad LIST_SUBS reply: %s", self.label, exc)
            return
        if not isinstance(data, dict) or self._q_event.is_set():
            return
        # Only the router's own answer counts: any agent could publish a
        # (UMM, LIST_SUBS_RESPONSE) to mislead the bridge.
        if getattr(msg.origin, 'id', 0) != 0:
            return
        # Replies go to every listener: take the one that answers our question.
        # A reply without "attach_id" is a full table (also what a router
        # without the filter sends), which answers any question.
        if 'attach_id' in data and data['attach_id'] != self._q_filter:
            return
        self._q_result = data
        self._q_event.set()


# ── liveness ──────────────────────────────────────────────────────────────────

class SideHeartbeat:
    """
    Pings one side through its own router when that side has been quiet, and
    forces a reconnect if the echo does not come back in time.  Any traffic
    the bridge receives on the side counts as proof of life.
    """

    def __init__(self, side: RouterSide, interval: float, timeout: float) -> None:
        self.side      = side
        self.interval  = interval
        self.timeout   = timeout
        self.seq       = 0
        self.last_activity = time.monotonic()
        self.last_echo: Optional[float] = None
        self.ping_sent_at  = 0.0
        self.waiting   = False
        self.forced_reconnects = 0

    def note_activity(self) -> None:
        self.last_activity = time.monotonic()
        self.waiting = False

    def on_echo(self, msg: UMMMsg) -> None:
        self.last_echo = time.monotonic()
        self.note_activity()

    def reset(self) -> None:
        self.note_activity()

    def tick(self) -> None:
        if not self.side.connected:
            return
        now = time.monotonic()
        if self.waiting:
            if now - self.ping_sent_at > self.timeout:
                self.forced_reconnects += 1
                self.waiting = False
                logger.warning("Bridge side %s: no heartbeat echo for %.0fs — reconnecting",
                               self.side.label, self.timeout)
                self.side.drop_connection()
        elif now - self.last_activity > self.interval:
            self.seq = (self.seq + 1) & 0x7FFFFFFF
            self.side.send_async(self.side.mtype, ST_HEARTBEAT, [_int_tlv(self.seq)],
                                 int(Channel.HEARTBEAT))
            self.ping_sent_at = now
            self.waiting = True

    def status(self) -> dict:
        now = time.monotonic()
        alive = max(self.last_activity, self.last_echo or 0.0)
        return {
            'interval':          self.interval,
            'timeout':           self.timeout,
            'last_echo_age':     round(now - self.last_echo, 2) if self.last_echo else None,
            'quiet_for':         round(now - self.last_activity, 2),
            'waiting_echo':      self.waiting,
            'forced_reconnects': self.forced_reconnects,
            'healthy':           self.side.connected and (now - alive) < self.interval + self.timeout,
        }


# ── bridge module ─────────────────────────────────────────────────────────────

class BridgeModule(CapabilityMixin, DebugMixin, VersionMixin, ShutdownMixin, HeartbeatMixin):
    """
    UMM Bridge between router A and router B (symmetric).

    Responds to GetCapability, GetVersion, SetDebug and Status on both sides,
    and to Shutdown on side A, like any other standard UMM agent.
    """

    CAPABILITY = BRIDGE_CAPABILITY

    def __init__(self,
                 host_a:      str   = 'localhost', port_a:    int   = 5300,
                 host_b:      str   = 'localhost', port_b:    int   = 5301,
                 mtype_a:     int   = MType.BRIDGE,
                 mtype_b:     int   = 111,
                 debug:       bool  = False,
                 hb_interval: float = HB_INTERVAL,
                 hb_timeout:  float = HB_TIMEOUT,
                 name:        str   = 'UMMBridge',
                 reconnect_delay:    float = RECONNECT_DELAY,
                 reconcile_interval: float = RECONCILE_INTERVAL,
                 identity_a: Optional[str] = None, key_file_a: Optional[str] = None,
                 identity_b: Optional[str] = None, key_file_b: Optional[str] = None) -> None:
        self.host_a, self.port_a, self.mtype_a = host_a, port_a, mtype_a
        self.host_b, self.port_b, self.mtype_b = host_b, port_b, mtype_b
        self._debug_startup     = debug
        self.reconcile_interval = reconcile_interval

        self._sides: Dict[str, RouterSide] = {
            'A': RouterSide('A', host_a, port_a, mtype_a, name, reconnect_delay,
                            identity_a, key_file_a),
            'B': RouterSide('B', host_b, port_b, mtype_b, name, reconnect_delay,
                            identity_b, key_file_b),
        }
        self._hb: Dict[str, SideHeartbeat] = {
            k: SideHeartbeat(s, hb_interval, hb_timeout) for k, s in self._sides.items()}
        for label, side in self._sides.items():
            side.on_reconnect = (lambda l=label, sd=side: (sd.refresh_tiers(),
                                                           self._jobs.put(('connected', l, None))))

        # wanted[source side][key] → Want.  Changed only by the worker thread.
        self._wanted: Dict[str, Dict[tuple, Want]] = {'A': {}, 'B': {}}
        # mirrors[far side][far_spec] → Mirror.  Replaced (not mutated) by the
        # worker; read by forwarding callbacks on the far side's loop thread.
        self._mirrors: Dict[str, Dict[tuple, Mirror]] = {'A': {}, 'B': {}}
        # source router (site, node) → (last seen monotonic, side label)
        self._seen: Dict[Tuple[int, int], Tuple[float, str]] = {}
        self._seen_lock = threading.Lock()

        self._jobs: 'queue.Queue' = queue.Queue()
        self._running = False
        self._handlers_done: Set[str] = set()

    # ── lifecycle ─────────────────────────────────────────────────────────────

    def start(self) -> None:
        """Connect side A (required) and start everything else; returns."""
        side_a = self._sides['A']
        if not side_a.connect():
            raise RuntimeError(
                f"Bridge: could not connect to Router A ({self.host_a}:{self.port_a})")
        self._running = True
        self._side_ready('A')
        self.register_shutdown_handler(side_a.agent, self.mtype_a)

        for target, name in ((self._worker, 'bridge-worker'),
                             (self._heartbeat_loop, 'bridge-heartbeat'),
                             (self._connect_b, 'bridge-connect-b')):
            threading.Thread(target=target, name=name, daemon=True).start()
        logger.info("UMM Bridge running: %s:%d (mtype=%d) ↔ %s:%d (mtype=%d)",
                    self.host_a, self.port_a, self.mtype_a,
                    self.host_b, self.port_b, self.mtype_b)

    def run(self) -> None:
        """Start and block until side A's agent stops."""
        self.start()
        try:
            self._sides['A'].agent.run()
        finally:
            self.stop()

    def stop(self) -> None:
        self._running = False
        self._jobs.put(None)
        for side in self._sides.values():
            side.close()

    def _connect_b(self) -> None:
        """Wait for router B, then connect.  After that the agent's own
        reconnect loop handles outages."""
        side = self._sides['B']
        while self._running:
            if side.reachable() and side.connect():
                self._side_ready('B')
                return
            time.sleep(side.reconnect_delay)

    def _side_ready(self, label: str) -> None:
        if label not in self._handlers_done:
            self._register_side_handlers(self._sides[label])
            self._handlers_done.add(label)
        self._jobs.put(('connected', label, None))

    @staticmethod
    def _other(label: str) -> str:
        return 'B' if label == 'A' else 'A'

    # ── handlers on each side ────────────────────────────────────────────────

    def _register_side_handlers(self, side: RouterSide) -> None:
        """Subscriptions the bridge holds on one router.  Registered once: the
        agent re-sends them itself whenever it reconnects."""
        agent, mtype, label = side.agent, side.mtype, side.label
        hb = self._hb[label]

        # Who wants what — all channels, since REGISTER carries the
        # subscription's channel in its header.
        agent.register(int(MType.UMM), int(UMMSubType.REGISTER),
                       lambda m, l=label: self._on_register(l, m), channel=0)
        agent.register(int(MType.UMM), int(UMMSubType.UNREGISTER),
                       lambda m, l=label: self._on_unregister(l, m), channel=0)
        agent.register(int(MType.UMM), int(UMMSubType.AGENT_DETACHED),
                       lambda m, l=label: self._on_detached(l, m))

        # Liveness echo of our own pings.
        agent.register(mtype, ST_HEARTBEAT, hb.on_echo,
                       channel=int(Channel.HEARTBEAT), dont_send_self=False)

        # Bridge services.
        # Requests on the app bus and the SERVICE channel; replies go back
        # where the request was asked.
        agent.register_request(mtype, ST_STATUS,
                               lambda m, s=side: self._handle_status(m, s), dont_send_self=False)
        agent.register_request(mtype, ST_FORWARD_REQ,
                               lambda m, l=label: self._on_forward_msg(l, m, True),
                               dont_send_self=False)
        agent.register_request(mtype, ST_FORWARD_CANCEL,
                               lambda m, l=label: self._on_forward_msg(l, m, False),
                               dont_send_self=False)

        # Standard agent behaviours.
        try:
            self.register_capability_handler(agent, mtype_override=mtype)
        except TypeError:
            self.register_capability_handler(agent)
        agent.register(mtype=mtype, subtype=2,
                       callback=lambda m, a=agent, mt=mtype: self._on_get_version(a, mt, m),
                       dont_send_self=False)
        self.register_debug_handler(agent, mtype, debug=self._debug_startup)
        self.register_heartbeat_handler(agent, mtype)   # supervisor pings

    def _on_get_version(self, agent: UMMAgent, mtype: int, msg: UMMMsg) -> None:
        from ..core.messages import MetaSubType
        version_data = {
            "system": UMM_VERSION_STR.split()[2] if ' ' in UMM_VERSION_STR else '?',
            "group":  getattr(self, 'GROUP_VERSION', '0.0.0'),
            "agent":  getattr(self, 'AGENT_VERSION', '0.0.0'),
            "build":  getattr(self, 'BUILD', 'dev'),
        }
        tlvs = [
            _int_tlv(mtype),
            TLV(type_id=16, value=struct.pack('!III', 0, 0, msg.msg_id)),
            TLV(type_id=TLV_STRING, value=json.dumps(version_data).encode() + b'\x00'),
        ]
        agent.send(int(MType.UMM), int(MetaSubType.VERSION), tlvs,
                   channel=int(Channel.META))

    # ── notifications (run on a side's event loop — never block) ─────────────

    def _on_register(self, label: str, msg: UMMMsg) -> None:
        self._hb[label].note_activity()
        parsed = parse_register_msg(msg)
        if parsed is None:
            return
        rid, _ = strip_router_id_tlv(parsed[4])
        if rid is not None:
            self._jobs.put(('reconcile', label, msg.origin.id))

    def _on_unregister(self, label: str, msg: UMMMsg) -> None:
        self._hb[label].note_activity()
        aid = msg.origin.id
        # The notification does not say which subscription went, only whose.
        if any(w.kind == 'sub' and w.attach_id == aid
               for w in list(self._wanted[label].values())):
            self._jobs.put(('reconcile', label, aid))

    def _on_detached(self, label: str, msg: UMMMsg) -> None:
        self._hb[label].note_activity()
        try:
            for tlv in decode_all(msg.tdata.value):
                if tlv.type_id == TLV_ATTID and len(tlv.value) >= 8:
                    aid = struct.unpack_from('!II', tlv.value)[1]
                    self._sides[label].forget(aid)
                    self._jobs.put(('detached', label, aid))
                    return
        except Exception:
            pass

    def _on_forward_msg(self, label: str, msg: UMMMsg, add: bool) -> None:
        self._hb[label].note_activity()
        ints = _ints(msg)
        mtype   = ints[0] if len(ints) > 0 else 0
        subtype = ints[1] if len(ints) > 1 else 0
        self._jobs.put(('fwd_add' if add else 'fwd_cancel', label,
                        (msg.origin.id, mtype, subtype, reply_channel(msg, APP_CH))))

    # ── worker: the only thread that changes wanted/mirrors ───────────────────

    def _next_full(self) -> float:
        """When the next periodic full re-read is due (never, if the interval is 0)."""
        if self.reconcile_interval <= 0:
            return float('inf')
        return time.monotonic() + self.reconcile_interval

    def _worker(self) -> None:
        next_full = self._next_full()
        while self._running:
            timeout = (None if next_full == float('inf')
                       else max(0.0, next_full - time.monotonic()))
            try:
                job = self._jobs.get(timeout=timeout)
            except queue.Empty:
                job = ('full', None, None)
            if job is None:
                return
            batch = [job]
            time.sleep(DEBOUNCE)                      # let a burst arrive
            while True:
                try:
                    j = self._jobs.get_nowait()
                except queue.Empty:
                    break
                if j is None:
                    return
                batch.append(j)
            try:
                if self._process(batch):
                    next_full = self._next_full()
            except Exception:
                logger.exception("Bridge worker error")

    def _process(self, batch: list) -> bool:
        """Apply a batch of jobs.  Returns True if it included a full re-read."""
        full: Set[str] = set()
        agents: Set[Tuple[str, int]] = set()
        far_sync: Set[str] = set()

        for kind, label, arg in batch:
            if kind == 'full':
                full.update(('A', 'B'))
            elif kind == 'connected':
                full.add(label)                       # its agents' wants
                far_sync.add(label)                   # mirrors held on it
                self._hb[label].reset()
            elif kind == 'reconcile':
                agents.add((label, arg))
            elif kind == 'detached':
                self._drop_forwards(label, arg)
                agents.add((label, arg))
                far_sync.add(self._other(label))
            elif kind == 'fwd_add':
                self._add_forward(label, *arg[:3])
                far_sync.add(self._other(label))
            elif kind == 'fwd_cancel':
                self._cancel_forward(label, *arg[:3])
                far_sync.add(self._other(label))

        for label in sorted(full):
            self._reconcile(label, None)
            far_sync.add(self._other(label))     # also repairs any missed sync
        for label, aid in sorted(agents):
            if label not in full and self._reconcile(label, aid):
                far_sync.add(self._other(label))
        for far in sorted(far_sync):
            self._sync_far(far)

        # Acknowledge forward requests once their mirrors exist.
        for kind, label, arg in batch:
            if kind == 'fwd_add':
                side, far = self._sides[label], self._sides[self._other(label)]
                rid = far.router_id if far.connected else 0
                side.send_async(side.mtype, ST_FORWARD_ACK, [_int_tlv(rid)], arg[3])
        return bool(full)

    def _reconcile(self, label: str, attach_id: Optional[int]) -> bool:
        """Bring remote-subscription wants for *label* (one agent, or all) in
        line with the router's table.  Returns True if anything changed."""
        rows = self._sides[label].query_subs(attach_id)
        if rows is None:
            return False
        own = self._sides[label].agent.attach_id.id if self._sides[label].agent else -1
        fresh: Dict[tuple, Want] = {}
        for row in rows:
            aid = row.get('attach_id')
            if aid == own:
                continue
            try:
                match = bytes.fromhex(row.get('match_hex', ''))
            except ValueError:
                continue
            target, stripped = strip_router_id_tlv(match)
            if target is None:
                continue
            far_ch, fwd_ch = channels_for(int(row.get('channel', APP_CH)))
            fresh[('sub', aid, row.get('reg_id'))] = Want(
                'sub', aid, far_ch, int(row['mtype']), int(row['subtype']),
                stripped, fwd_ch, tuple(target))

        wanted = dict(self._wanted[label])
        stale = [k for k, w in wanted.items()
                 if w.kind == 'sub' and (attach_id is None or w.attach_id == attach_id)]
        before = {k: wanted[k] for k in stale}
        for k in stale:
            del wanted[k]
        wanted.update(fresh)
        self._wanted[label] = wanted
        return before != fresh

    def _add_forward(self, label: str, aid: int, mtype: int, subtype: int) -> None:
        key = ('fwd', aid, mtype, subtype)
        if key in self._wanted[label]:
            return                                    # repeat — already forwarding
        wanted = dict(self._wanted[label])
        wanted[key] = Want('fwd', aid, APP_CH, mtype, subtype, b'', BRIDGE_CH, ANY_ROUTER)
        self._wanted[label] = wanted
        logger.info("Bridge %s: ForwardRequest attach=%d mtype=%d subtype=%d",
                    label, aid, mtype, subtype)

    def _cancel_forward(self, label: str, aid: int, mtype: int, subtype: int) -> None:
        wanted = dict(self._wanted[label])
        if wanted.pop(('fwd', aid, mtype, subtype), None) is not None:
            self._wanted[label] = wanted

    def _drop_forwards(self, label: str, aid: int) -> None:
        wanted = {k: w for k, w in self._wanted[label].items()
                  if not (w.kind == 'fwd' and w.attach_id == aid)}
        if len(wanted) != len(self._wanted[label]):
            self._wanted[label] = wanted

    def _sync_far(self, far: str) -> None:
        """Make the registrations held on router *far* match what the other
        side wants from it."""
        side = self._sides[far]
        if not side.connected:
            return                                    # done again on reconnect
        far_tuple = _router_tuple(side.router_id)
        src = self._other(far)

        desired: Dict[tuple, Set[int]] = {}
        users: Dict[tuple, int] = {}
        for w in self._wanted[src].values():
            if w.target not in (ANY_ROUTER, far_tuple):
                continue                              # asks for a router not across this bridge
            desired.setdefault(w.far_spec, set()).add(w.fwd_channel)
            users[w.far_spec] = users.get(w.far_spec, 0) + 1

        current = self._mirrors[far]
        updated: Dict[tuple, Mirror] = {}
        for spec, mirror in current.items():
            if spec in desired:
                updated[spec] = Mirror(mirror.reg_id, desired[spec], users[spec])
            else:
                self._unregister(side, mirror.reg_id)
                logger.info("Bridge: dropped mirror on %s mtype=%d subtype=%d ch=%d",
                            far, spec[1], spec[2], spec[0])
        for spec, chans in desired.items():
            if spec in updated:
                continue
            reg_id = self._register_mirror(side, spec)
            if reg_id is not None:
                updated[spec] = Mirror(reg_id, chans, users[spec])
                logger.info("Bridge: mirrored on %s mtype=%d subtype=%d ch=%d",
                            far, spec[1], spec[2], spec[0])
        self._mirrors[far] = updated

    def _register_mirror(self, side: RouterSide, spec: tuple) -> Optional[int]:
        channel, mtype, subtype, match = spec
        try:
            tlvs = decode_all(match) if match else None
            return side.agent.register(
                mtype, subtype,
                lambda m, f=side.label, s=spec: self._forward(f, s, m),
                match_tlvs=tlvs, channel=channel)
        except Exception as exc:
            logger.warning("Bridge: could not mirror on %s: %s", side.label, exc)
            return None

    @staticmethod
    def _unregister(side: RouterSide, reg_id: int) -> None:
        try:
            side.agent.unregister(reg_id)
        except Exception:
            pass
        # If the write could not happen the agent would otherwise re-send the
        # registration after its next reconnect.
        side.agent._registrations.pop(reg_id, None)

    # ── forwarding (runs on the far side's event loop) ───────────────────────

    def _forward(self, far: str, spec: tuple, msg: UMMMsg) -> None:
        self._hb[far].note_activity()
        mirror = self._mirrors[far].get(spec)
        if mirror is None:
            return
        try:
            tlvs = decode_all(msg.tdata.value) if msg.tdata.value else []
        except Exception as exc:
            logger.warning("Bridge: undecodable message mtype=%d from %s: %s",
                           msg.mtype, far, exc)
            return
        if tlvs and tlvs[0].type_id == TLV_ROUTER_ID:
            return            # already bridged once — single hop only, so no loops

        far_side = self._sides[far]
        site, node = _router_tuple(far_side.router_id)
        tag = TLV(type_id=TLV_ROUTER_ID, value=struct.pack('!HH', site, node))
        src = self._sides[self._other(far)]
        # The original sender's tier on its own router, never more than any
        # tier the message already carries (security: no laundering).
        tier = (far_side.tier_of(msg.origin.id)
                if msg.origin.router == far_side.router_id else 'open')
        carried = relay_tier(msg.flags)
        if carried and _RANK[carried] < _RANK[tier]:
            tier = carried
        flags = with_relay_tier(0, tier)
        for ch in sorted(mirror.channels):
            src.send_async(msg.mtype, msg.subtype, [tag] + tlvs, ch, flags)
        self._note_router((site, node), far)

    # ── routers seen ─────────────────────────────────────────────────────────

    def _note_router(self, router: Tuple[int, int], via: str) -> None:
        with self._seen_lock:
            is_new = router not in self._seen
            self._seen[router] = (time.monotonic(), via)
        if is_new:
            logger.info("Router seen: %d.%d via side %s", router[0], router[1], via)
            self._publish_router_event(ST_ROUTER_SEEN, router, via)

    def _publish_router_event(self, subtype: int, router: Tuple[int, int],
                              via: Optional[str]) -> None:
        tlvs = [_int_tlv(router[0]), _int_tlv(router[1])]
        if via is not None:
            tlvs.append(TLV(type_id=TLV_STRING, value=via.encode() + b'\x00'))
        for side in self._sides.values():
            side.send_async(side.mtype, subtype, tlvs, APP_CH)

    def _heartbeat_loop(self) -> None:
        last_expiry = time.monotonic()
        while self._running:
            time.sleep(0.25)
            for hb in self._hb.values():
                try:
                    hb.tick()
                except Exception:
                    logger.exception("Bridge heartbeat error")
            if time.monotonic() - last_expiry > SEEN_TTL / 4:
                last_expiry = time.monotonic()
                now = time.monotonic()
                with self._seen_lock:
                    gone = [r for r, (t, _) in self._seen.items() if now - t > SEEN_TTL]
                    for r in gone:
                        del self._seen[r]
                for r in gone:
                    logger.info("Router gone (no traffic): %d.%d", *r)
                    self._publish_router_event(ST_ROUTER_GONE, r, None)

    # ── status ───────────────────────────────────────────────────────────────

    def status(self) -> dict:
        sides = {}
        for label, s in self._sides.items():
            sides[label] = {
                'address':   f"{s.host}:{s.port}",
                'mtype':     s.mtype,
                'connected': s.connected,
                'router_id': '%d.%d' % _router_tuple(s.router_id) if s.connected else None,
            }
        def count(label, kind):
            return sum(1 for w in self._wanted[label].values() if w.kind == kind)
        with self._seen_lock:
            seen = {'%d.%d' % r: {'via': v, 'age': round(time.monotonic() - t, 1)}
                    for r, (t, v) in self._seen.items()}
        return {
            'sides':     sides,
            'mirrors':   {k: len(v) for k, v in self._mirrors.items()},
            'remote_subscriptions': {k: count(k, 'sub') for k in ('A', 'B')},
            'forward_requests':     {k: count(k, 'fwd') for k in ('A', 'B')},
            'seen_routers': seen,
            'heartbeat': {k: hb.status() for k, hb in self._hb.items()},
            # older field names
            'router_a':    sides['A']['address'],
            'router_b':    sides['B']['address'],
            'a_to_b_subs': len(self._mirrors['B']),
            'b_to_a_subs': len(self._mirrors['A']),
        }

    def _handle_status(self, msg: UMMMsg, side: RouterSide) -> None:
        payload = json.dumps(self.status(), indent=2).encode() + b'\x00'
        side.send_async(side.mtype, ST_STATUS_REPLY,
                        [TLV(type_id=TLV_STRING, value=payload)], reply_channel(msg, APP_CH))


# ── CLI ───────────────────────────────────────────────────────────────────────

def _main() -> None:
    import argparse
    logging.basicConfig(
        level  = logging.WARNING,
        format = '%(asctime)s %(levelname)-7s %(name)s: %(message)s',
    )
    ap = argparse.ArgumentParser(description='UMM Bridge — connects two UMM routers')
    ap.add_argument('--version',  action='store_true', help='Show version and exit')
    ap.add_argument('--router-a', default='localhost:5300', metavar='HOST:PORT',
                    help='Router A address (default: localhost:5300)')
    ap.add_argument('--router-b', required=True, metavar='HOST:PORT',
                    help='Router B address (required)')
    ap.add_argument('--mtype-a',  type=int, default=MType.BRIDGE, metavar='N',
                    help=f'mtype on Router A (default: {MType.BRIDGE})')
    ap.add_argument('--mtype-b',  type=int, default=111, metavar='N',
                    help='mtype on Router B (default: 111)')
    ap.add_argument('--name',        default='UMMBridge', metavar='NAME',
                    help='Process name prefix (default: UMMBridge)')
    ap.add_argument('--hb-interval', type=float, default=HB_INTERVAL, metavar='SECS',
                    help=f'Quiet seconds before a side is pinged (default: {HB_INTERVAL})')
    ap.add_argument('--hb-timeout',  type=float, default=HB_TIMEOUT,  metavar='SECS',
                    help=f'Seconds to wait for the echo before reconnecting (default: {HB_TIMEOUT})')
    ap.add_argument('--reconcile-interval', type=float, default=RECONCILE_INTERVAL,
                    metavar='SECS', dest='reconcile_interval',
                    help=f'Seconds between full re-reads of both subscription tables, a '
                         f'safety net behind the immediate per-agent updates '
                         f'(default: {RECONCILE_INTERVAL:g}; 0 = never)')
    ap.add_argument('--identity-a', metavar='NAME',
                    help='Prove this identity to router A (point --router-a at its '
                         'authenticated port, 5310): the most A trusts what comes from B')
    ap.add_argument('--key-file-a', metavar='FILE', help='Its key (default keys/NAME.key)')
    ap.add_argument('--identity-b', metavar='NAME',
                    help='Prove this identity to router B (point --router-b at its '
                         'authenticated port): the most B trusts what comes from A')
    ap.add_argument('--key-file-b', metavar='FILE', help='Its key (default keys/NAME.key)')
    ap.add_argument('--debug',       action='store_true', help='Verbose logging')
    args = ap.parse_args()

    if args.version:
        print(UMM_VERSION_STR)
        return
    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    def parse_addr(s: str) -> Tuple[str, int]:
        parts = s.rsplit(':', 1)
        return parts[0], int(parts[1]) if len(parts) > 1 else 5300

    host_a, port_a = parse_addr(args.router_a)
    host_b, port_b = parse_addr(args.router_b)

    bridge = BridgeModule(host_a=host_a, port_a=port_a,
                          host_b=host_b, port_b=port_b,
                          mtype_a=args.mtype_a,
                          mtype_b=args.mtype_b,
                          debug=args.debug,
                          hb_interval=args.hb_interval,
                          hb_timeout=args.hb_timeout,
                          reconcile_interval=args.reconcile_interval,
                          name=args.name,
                          identity_a=args.identity_a, key_file_a=args.key_file_a,
                          identity_b=args.identity_b, key_file_b=args.key_file_b)
    try:
        bridge.run()
    except KeyboardInterrupt:
        print("\nBridge stopped.")


if __name__ == '__main__':
    _main()
