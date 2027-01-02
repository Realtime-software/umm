"""
umm.modules.bridge
==================
UMM Bridge — joins two routers, A and B, by forwarding chosen messages from
one to the other.  It is an ordinary agent on each router (mtype 11 on A,
111 on B by default); the routers know nothing about it.

What it forwards is a list of *forwards*, each "bring (mtype, subtype) from
one router's app bus to the other" (subtype 0 = any).  Forwards are made by
messages — a timer's requests are the model — and never depend on who
asked:

- **A ForwardRequest** sent to the bridge on either router —
  ``Int(mtype) Int(subtype) [Int(seconds)] [Bool[outgoing] true]`` —
  fetches: the far router's messages come to the router it was sent on,
  like a subscription made across the bridge.  With Bool[outgoing] true
  it sends instead: that router's messages go to the far one, so one end
  can set up both directions.  It lasts that many seconds (0 or none =
  until cancelled).  Any agent may send one and any agent may cancel one
  (ForwardCancel, same fields); repeating a request renews it.
  Int[index] narrows it to the messages that carry that Int[index] (one
  camera's, of several): the far router sends the bridge no others.

- The forwards a system always wants go in a [startup.bridge-pi] section
  (one message per line, named after the bridge's [agent.NAME]): the
  supervisor sends them each time the bridge attaches, so they come back
  after a restart::

      [startup.bridge-pi]
      Bridge,ForwardRequest Int 9300 Int 0
      Bridge,ForwardRequest Int 9300 Int 101 Bool[outgoing] true

Each forwarded copy is published on the destination router's channel 7
(BRIDGE), or on the channel the ForwardRequest's Int[channel] gives: 1, the
app bus, delivers it to the agents there as if sent there, with no relay
rule (7 to 255 are allowed too, but not 9, the protected channel;
0 and 2-6 are the system's and refused).
Its fields are as sent, followed by the source router's RouterId, named
"source-router" (meta 1).  Receivers that match or read fields by position
see the message as it was sent; one that cares where it came from looks at
the named field.  Anything subscribed there receives it — a parser with
``--channel 7``, an agent subscribing on channel 7 — and the relay
(umm_relay) can pass it on to the app bus.  A message that already carries
a source-router is never forwarded again, wherever it is published: every
forward is one hop, so rings of routers, and relays, cannot loop.

Who may ask the bridge for what is a matter for [permissions] (e.g.
``11,101 = authenticated``), not for the bridge.  A project that wants its
own forwards to end with it runs its own bridge (its own mtypes).

Tiers (security): a forwarded copy is marked with its original sender's tier
on the source router (MsgFlag.RELAY_TIER); the destination router uses the
lower of that and the bridge's own tier there, set by ``--identity-a`` /
``--identity-b``.  The bridge keeps each agent's tier from ListAgents and
AgentFacts.  What it brings from router B counts as tier open unless it
proved an identity to B (only a Restricted router checks identities), and
what it brings from A counts as tier open with ``--open-a`` (A is in Open
mode, so it checks nobody): an Open router cannot raise anyone's tier.

Liveness: TCP keepalive on both connections (``--keepalive`` seconds), so
a vanished router or network is noticed without any messages on the bus;
the connection is then re-made and the forwards re-established.

When the connection to router B goes it says so on router A, LinkLost, and
again every minute until LinkBack, so an agent that starts later hears of it
too.  (RouterGone is only that no forwarded message has come for a while.)

Running standalone::

    python -m umm.modules.bridge --router-a localhost:5300 \\
        --router-b 192.168.1.2:5300
"""

from __future__ import annotations

import collections
import errno
import json
import logging
import socket
import struct
import sys
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from ..agent import UMMAgent, reply_channel
from ..capability import CapabilityMixin, BRIDGE_CAPABILITY
from ..core.tlv import (TLV, decode_all, TLV_INT, TLV_STRING, source_router_tlv,
                        split_source_router)
from ..core.messages import (MType, UMMSubType, UMMMsg, UMM_VERSION_STR, Channel,
                             relay_tier, with_relay_tier)
from ..mixins import DebugMixin, VersionMixin, ShutdownMixin, HeartbeatMixin

logger = logging.getLogger(__name__)

# ── subtypes (mtype = the bridge's mtype on each side) ───────────────────────

ST_FORWARD_REQ    = 101   # in:  Int(mtype) Int(subtype) [Int(seconds)]
ST_FORWARD_ACK    = 102   # out: Int(far router id) — reply to 101
ST_STATUS         = 103
ST_STATUS_REPLY   = 104
#                   105   (retired: the old heartbeat ping)
ST_ROUTER_SEEN    = 106   # out: Int(site) Int(node) Char(side)
ST_ROUTER_GONE    = 107   # out: Int(site) Int(node)
ST_FORWARD_CANCEL = 108   # in:  Int(mtype) Int(subtype)
ST_LINK_LOST      = 109   # out: UTime[start] Char[text] - no connection to the far router
ST_LINK_BACK      = 110   # out: UTime[start]

SEEN_TTL        = 60.0    # seconds before a quiet source router is reported gone
KEEPALIVE       = 10.0    # TCP keepalive idle seconds
RECONNECT_DELAY = 5.0
LINK_FIRST      = 30.0    # seconds the far router has to answer at all, at the start
LINK_AGAIN      = 60.0    # seconds between saying that it still does not

BRIDGE_CH = int(Channel.BRIDGE)
APP_CH    = int(Channel.APP)
VIDEO_CH          = int(Channel.VIDEO)     # forwarded too: a camera's pictures

# BRIDGE_CAPABILITY is in umm/capability.py, so the parser and the console
# name the bridge's messages from the same description it answers with.

_RANK = {'open': 0, 'authenticated': 1, 'privileged': 2}


def _router_tuple(router_id: int) -> Tuple[int, int]:
    return (router_id >> 16) & 0xFFFF, router_id & 0xFFFF


def _int_tlv(v: int) -> TLV:
    return TLV(type_id=TLV_INT, value=struct.pack('!i', v))


def _utime_start(t: float) -> TLV:
    from ..core.meta import UTIME_META_START
    from ..types.builtin import UTimeType
    return UTimeType().make_tlv(t, meta=UTIME_META_START)


def _text_tlv(text: str) -> TLV:
    from ..core.meta import CHAR_META_TEXT
    return TLV(type_id=TLV_STRING, value=text.encode() + b'\x00', meta=CHAR_META_TEXT)


def _outgoing(msg: UMMMsg) -> bool:
    """Bool[outgoing] true: forward this router's messages to the far router."""
    from ..core.meta import BOOL_META_OUTGOING
    for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
        if t.type_id == 7 and t.meta == BOOL_META_OUTGOING:
            return any(t.value)                      # Bool is 4 bytes; any non-zero is true
    return False


def _ints(msg: UMMMsg) -> List[int]:
    """The Ints given by position: mtype, subtype, seconds (Int[channel] and
    Int[index] are not)."""
    from ..core.meta import INT_META_CHANNEL, INT_META_INDEX
    out: List[int] = []
    if msg.tdata.value:
        for t in decode_all(msg.tdata.value):
            if t.type_id == TLV_INT and len(t.value) >= 4 and t.meta not in (INT_META_CHANNEL, INT_META_INDEX):
                out.append(struct.unpack_from('!i', t.value)[0])
    return out


def _named_int(msg: UMMMsg, meta: int) -> Optional[int]:
    for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
        if t.type_id == TLV_INT and t.meta == meta and len(t.value) >= 4:
            return struct.unpack_from('!i', t.value)[0]
    return None


def _channel(msg: UMMMsg) -> Optional[int]:
    """Int[channel]: the channel forwarded copies are published on (None: not given)."""
    from ..core.meta import INT_META_CHANNEL
    return _named_int(msg, INT_META_CHANNEL)


def _index(msg: UMMMsg) -> Optional[int]:
    """Int[index]: forward only the messages that carry it (None: all of them)."""
    from ..core.meta import INT_META_INDEX
    return _named_int(msg, INT_META_INDEX)


def channel_ok(ch: int) -> bool:
    """A channel copies may be delivered on: 1 (the app bus, where agents
    listen) or 7 and up (7, the bridge's own, is the default).  0 is not a
    channel to send on, and 2-6 are the system's (confirmations, debug,
    capabilities, heartbeats, the supervisor).  Nor is 9, the protected
    channel: what a bridge copies has been on an open one."""
    return ch == APP_CH or (BRIDGE_CH <= ch <= 255 and ch != int(Channel.PROTECTED))



def set_keepalive(agent: UMMAgent, seconds: float) -> None:
    """TCP keepalive on an agent's connection: a dead peer or network is
    noticed in about 2 × seconds, with nothing sent on the bus."""
    try:
        sock = agent._writer.get_extra_info('socket') if agent._writer else None
    except Exception:
        sock = None
    if sock is None or seconds <= 0 or sock.family not in (socket.AF_INET, socket.AF_INET6):
        return
    idle, intvl = max(1, int(seconds)), max(1, int(seconds / 3))
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        idle_opt = getattr(socket, 'TCP_KEEPIDLE', None) or getattr(socket, 'TCP_KEEPALIVE', 0x10)
        sock.setsockopt(socket.IPPROTO_TCP, idle_opt, idle)
        if hasattr(socket, 'TCP_KEEPINTVL'):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, intvl)
        if hasattr(socket, 'TCP_KEEPCNT'):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        if hasattr(socket, 'TCP_USER_TIMEOUT'):          # Linux: unacknowledged data too
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, (idle + 3 * intvl) * 1000)
    except OSError as exc:
        logger.debug("keepalive not set: %s", exc)


# ── one router ────────────────────────────────────────────────────────────────

class RouterSide:
    """The bridge's agent on one router."""

    def __init__(self, label: str, host: str, port: int, mtype: int, name: str,
                 reconnect_delay: float, identity: Optional[str] = None,
                 key_file: Optional[str] = None, keepalive: float = KEEPALIVE) -> None:
        self.label, self.host, self.port, self.mtype = label, host, port, mtype
        self.name, self.reconnect_delay, self.keepalive = name, reconnect_delay, keepalive
        self.identity, self.key_file = identity, key_file
        self.trusted = True          # pass on its agents' tiers (set by the bridge)
        self.agent: Optional[UMMAgent] = None
        self.on_reconnect = None
        self.error = ''                 # why the router cannot be reached, if it cannot
        # Each agent's tier on this router (attach id → tier), to mark copies
        self.tiers: Dict[int, str] = {}
        self._tiers_lock = threading.Lock()
        self._tiers_asked = 0.0

    def reachable(self) -> bool:
        try:
            with socket.create_connection((self.host, self.port), timeout=1.0):
                self.error = ''
                return True
        except OSError as exc:
            why = exc.strerror or str(exc) or exc.__class__.__name__
            if (sys.platform == 'darwin' and exc.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH,
                                                          errno.EPERM, errno.EACCES)
                    and not self.host.startswith(('127.', 'localhost', '::1'))):
                why += (' (on a Mac, allow Local Network for the app that started UMM: '
                        'System Settings, Privacy & Security, Local Network)')
            if why != self.error:                   # say it once, and again if it changes
                logger.warning("Bridge side %s: cannot reach %s:%d: %s",
                               self.label, self.host, self.port, why)
            self.error = why
            return False

    def connect(self) -> bool:
        agent = UMMAgent(host=self.host, port=self.port,
                         process_name=f'{self.name}-{self.label}', agent_mtype=self.mtype,
                         reconnect=True, reconnect_delay=self.reconnect_delay,
                         on_reconnect=self._reconnected)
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
        set_keepalive(agent, self.keepalive)
        agent.register(int(MType.UMM), int(UMMSubType.LIST_AGENTS_RESPONSE),
                       self._on_list_agents, channel=int(Channel.SERVICE))
        agent.register(int(MType.UMM), int(UMMSubType.AGENT_FACTS), self._on_facts)
        agent.register(int(MType.UMM), int(UMMSubType.AGENT_DETACHED), self._on_detached)
        logger.info("Bridge side %s connected to %s:%d%s", self.label, self.host, self.port,
                    f" as {self.identity}" if self.identity else '')
        self.refresh_tiers()
        return True

    def _reconnected(self) -> None:
        set_keepalive(self.agent, self.keepalive)
        self.refresh_tiers()
        if self.on_reconnect:
            self.on_reconnect()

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

    def send_async(self, mtype: int, subtype: int, tlvs: Optional[List[TLV]],
                   channel: int, flags: int = 0) -> None:
        """Send without waiting — safe from any thread, including the other
        side's event loop.  Sends from one thread keep their order."""
        a = self.agent
        if not a or not a._loop or not a._loop.is_running():
            return
        import asyncio
        fut = asyncio.run_coroutine_threadsafe(
            a._async_send(mtype, subtype, tlvs, flags, channel=channel), a._loop)
        fut.add_done_callback(lambda f: f.exception() and logger.debug(
            "Bridge side %s: send failed: %s", self.label, f.exception()))

    # who has which tier on this router
    def refresh_tiers(self) -> None:
        self._tiers_asked = time.monotonic()
        try:
            self.agent.send(int(MType.UMM), int(UMMSubType.LIST_AGENTS),
                            channel=int(Channel.SERVICE))
        except Exception as exc:
            logger.debug("Bridge side %s: ListAgents not sent: %s", self.label, exc)

    def _on_list_agents(self, msg: UMMMsg) -> None:
        if msg.origin.id != 0:
            return
        try:
            doc = json.loads(decode_all(msg.tdata.value)[0].value.rstrip(b'\x00'))
        except Exception:
            return
        tiers = {a['attach_id']: ('privileged' if a.get('via') == 'link-control'
                                  else (a.get('facts') or {}).get('tier') or 'open')
                 for a in doc.get('agents', []) if a.get('attach_id')}
        with self._tiers_lock:
            self.tiers = tiers

    def _on_facts(self, msg: UMMMsg) -> None:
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

    def _on_detached(self, msg: UMMMsg) -> None:
        try:
            for t in decode_all(msg.tdata.value):
                if len(t.value) >= 8:
                    with self._tiers_lock:
                        self.tiers.pop(struct.unpack_from('!II', t.value)[1], None)
                    return
        except Exception:
            pass

    def tier_of(self, aid: int) -> str:
        with self._tiers_lock:
            t = self.tiers.get(aid)
        if t is None:
            if time.monotonic() - self._tiers_asked > 2.0:
                self.refresh_tiers()
            return 'open'
        return t


# ── the forwards ──────────────────────────────────────────────────────────────

@dataclass
class Forward:
    to:      str                    # 'A' or 'B': where the copies are published
    mtype:   int
    subtype: int                    # 0 = any
    source:  str                    # 'program' (made by an embedding program) or 'request'
    expires: Optional[float] = None  # monotonic time; None = until cancelled
    reg_ids: tuple = ()              # the bridge's subscriptions on the other side
    channel: int = BRIDGE_CH         # where the copies are published: 7, or 1 (the app bus)
    index:   Optional[int] = None    # only messages with this Int[index]; None = all

    @property
    def key(self) -> Tuple[str, int, int, Optional[int]]:
        return (self.to, self.mtype, self.subtype, self.index)

    def describe(self) -> dict:
        left = None if self.expires is None else max(0, round(self.expires - time.monotonic()))
        return {'to': self.to, 'mtype': self.mtype, 'subtype': self.subtype,
                'channel': self.channel, 'index': self.index,
                'from': self.source, 'seconds_left': left, 'active': bool(self.reg_ids)}


class BridgeModule(CapabilityMixin, DebugMixin, VersionMixin, ShutdownMixin, HeartbeatMixin):
    """Joins router A and router B; forwards what its options and
    ForwardRequests ask for, on channel 7, tagged with the source RouterId."""

    CAPABILITY = BRIDGE_CAPABILITY

    def __init__(self,
                 host_a: str = 'localhost', port_a: int = 5300,
                 host_b: str = 'localhost', port_b: int = 5301,
                 mtype_a: int = MType.BRIDGE, mtype_b: int = 111,
                 debug: bool = False, name: str = 'UMMBridge',
                 reconnect_delay: float = RECONNECT_DELAY,
                 keepalive: float = KEEPALIVE,
                 # forwards a program embedding the bridge makes at start (and
                 # tests); a running system makes them with ForwardRequests
                 forwards_to_a: Optional[List[Tuple[int, int]]] = None,
                 forwards_to_b: Optional[List[Tuple[int, int]]] = None,
                 identity_a: Optional[str] = None, key_file_a: Optional[str] = None,
                 identity_b: Optional[str] = None, key_file_b: Optional[str] = None,
                 open_a: bool = False) -> None:
        self.host_a, self.port_a, self.mtype_a = host_a, port_a, mtype_a
        self.host_b, self.port_b, self.mtype_b = host_b, port_b, mtype_b
        self._debug_startup = debug
        self._sides: Dict[str, RouterSide] = {
            'A': RouterSide('A', host_a, port_a, mtype_a, name, reconnect_delay,
                            identity_a, key_file_a, keepalive),
            'B': RouterSide('B', host_b, port_b, mtype_b, name, reconnect_delay,
                            identity_b, key_file_b, keepalive),
        }
        # Whose tiers the bridge passes on.  Router B: only if the bridge
        # proved an identity to it (so B checks identities: Restricted).
        # Router A, the bridge's own: unless --open-a says it is in Open mode.
        self._sides['A'].trusted = bool(identity_a) or not open_a
        self._sides['B'].trusted = bool(identity_b)
        self._lock = threading.RLock()
        self._forwards: Dict[Tuple[str, int, int, Optional[int]], Forward] = {}
        for to, specs in (('A', forwards_to_a or []), ('B', forwards_to_b or [])):
            for mt, st in specs:
                f = Forward(to, mt, st, 'program')
                self._forwards[f.key] = f
        self._seen: Dict[Tuple[int, int], Tuple[float, str]] = {}
        self._recent: Dict[str, collections.deque] = {'A': collections.deque(maxlen=256),
                                                      'B': collections.deque(maxlen=256)}
        self._running = False
        self._ready: set = set()
        self._linked = False                           # router B, as last announced or seen
        self._down_since: Optional[float] = None       # wall clock, while there is no link
        self._lost_said = 0.0                          # monotonic, when LinkLost last went

    @staticmethod
    def _other(label: str) -> str:
        return 'B' if label == 'A' else 'A'

    # ── lifecycle ─────────────────────────────────────────────────────────────

    def start(self) -> None:
        side_a = self._sides['A']
        if not side_a.connect():
            raise RuntimeError(
                f"Bridge: could not connect to Router A ({self.host_a}:{self.port_a})")
        self._running = True
        self._side_ready('A')
        self.register_shutdown_handler(side_a.agent, self.mtype_a)
        threading.Thread(target=self._housekeeping, name='bridge-housekeeping',
                         daemon=True).start()
        threading.Thread(target=self._connect_b, name='bridge-connect-b', daemon=True).start()
        logger.info("UMM Bridge running: %s:%d (mtype=%d) ↔ %s:%d (mtype=%d), %d forward(s)",
                    self.host_a, self.port_a, self.mtype_a, self.host_b, self.port_b,
                    self.mtype_b, len(self._forwards))

    def run(self) -> None:
        self.start()
        try:
            self._sides['A'].agent.run()
        finally:
            self.stop()

    def stop(self) -> None:
        self._running = False
        for side in self._sides.values():
            side.close()

    def _connect_b(self) -> None:
        side = self._sides['B']
        while self._running:
            if side.reachable() and side.connect():
                self._side_ready('B')
                return
            time.sleep(side.reconnect_delay)

    def _side_ready(self, label: str) -> None:
        side = self._sides[label]
        if label not in self._ready:
            self._ready.add(label)
            self._linked = self._linked or label == 'B'
            self._register_handlers(side)
        # forwards whose messages come from this side can now subscribe here
        with self._lock:
            for f in list(self._forwards.values()):
                if self._other(f.to) == label:
                    self._activate(f)

    def _register_handlers(self, side: RouterSide) -> None:
        agent, mtype, label = side.agent, side.mtype, side.label
        agent.register_request(mtype, ST_STATUS,
                               lambda m, s=side: self._on_status(m, s), dont_send_self=False)
        agent.register_request(mtype, ST_FORWARD_REQ,
                               lambda m, l=label: self._on_forward_request(l, m),
                               dont_send_self=False)
        agent.register_request(mtype, ST_FORWARD_CANCEL,
                               lambda m, l=label: self._on_forward_cancel(l, m),
                               dont_send_self=False)
        try:
            self.register_capability_handler(agent, mtype_override=mtype)
        except TypeError:
            self.register_capability_handler(agent)
        agent.register(mtype=mtype, subtype=2,
                       callback=lambda m, a=agent, mt=mtype: self._on_get_version(a, mt, m),
                       dont_send_self=False)
        self.register_debug_handler(agent, mtype, debug=self._debug_startup)
        self.register_heartbeat_handler(agent, mtype)   # answers the supervisor

    def _on_get_version(self, agent: UMMAgent, mtype: int, msg: UMMMsg) -> None:
        from ..core.messages import MetaSubType
        version_data = {
            "system": UMM_VERSION_STR.split()[2] if ' ' in UMM_VERSION_STR else '?',
            "group":  getattr(self, 'GROUP_VERSION', '0.0.0'),
            "agent":  getattr(self, 'AGENT_VERSION', '0.0.0'),
            "build":  getattr(self, 'BUILD', 'dev'),
        }
        agent.send(int(MType.UMM), int(MetaSubType.VERSION), [
            _int_tlv(mtype), TLV(type_id=16, value=struct.pack('!III', 0, 0, msg.msg_id)),
            TLV(type_id=TLV_STRING, value=json.dumps(version_data).encode() + b'\x00')],
            channel=int(Channel.META))

    # ── forwards ─────────────────────────────────────────────────────────────

    def _activate(self, f: Forward) -> None:
        """Subscribe on the source side for f (if that side is connected)."""
        src = self._sides[self._other(f.to)]
        if f.reg_ids or not src.connected:
            return
        only = None
        if f.index is not None:
            from ..core.meta import INT_META_INDEX
            from ..types._base import MatchOp
            from ..types.builtin import IntType
            only = [IntType().make_subscription_tlv(f.index, MatchOp.EQ, meta=INT_META_INDEX)]
        try:
            f.reg_ids = tuple(src.agent.register(f.mtype, f.subtype,
                                                 lambda m, ff=f: self._forward(ff, m),
                                                 channel=ch, match_tlvs=only)
                              for ch in (APP_CH, VIDEO_CH))
            logger.info("Bridge: forwarding %d,%d from %s to %s (%s)", f.mtype, f.subtype,
                        src.label, f.to, f.source)
        except Exception as exc:
            logger.warning("Bridge: could not subscribe on %s for %d,%d: %s",
                           src.label, f.mtype, f.subtype, exc)

    def _deactivate(self, f: Forward) -> None:
        src = self._sides[self._other(f.to)]
        for reg_id in f.reg_ids:
            try:
                src.agent.unregister(reg_id)
            except Exception:
                pass
            src.agent._registrations.pop(reg_id, None)    # not re-sent on reconnect
        f.reg_ids = ()

    def add_forward(self, to: str, mtype: int, subtype: int, seconds: int = 0,
                    source: str = 'request', channel: int = BRIDGE_CH,
                    index: Optional[int] = None) -> Forward:
        with self._lock:
            f = self._forwards.get((to, mtype, subtype, index))
            expires = time.monotonic() + seconds if seconds > 0 else None
            if f is None:
                f = Forward(to, mtype, subtype, source, expires, channel=channel, index=index)
                self._forwards[f.key] = f
                self._activate(f)
            elif f.source == 'request':
                f.expires = expires                       # a repeat renews it,
                f.channel = channel                       # and says where the copies go
            return f

    def cancel_forward(self, to: str, mtype: int, subtype: int,
                       index: Optional[int] = None) -> bool:
        with self._lock:
            f = self._forwards.get((to, mtype, subtype, index))
            if f is None or f.source != 'request':
                return False
            self._deactivate(f)
            del self._forwards[f.key]
            logger.info("Bridge: stopped forwarding %d,%d to %s", mtype, subtype, to)
            return True

    def _on_forward_request(self, label: str, msg: UMMMsg) -> None:
        ints = _ints(msg) + [0, 0, 0]
        mtype, subtype, seconds = ints[0], ints[1], max(0, ints[2])
        if mtype == 0:
            return                                       # "everything" is not a forward
        channel = _channel(msg)
        if channel is None:
            channel = BRIDGE_CH
        elif not channel_ok(channel):
            logger.warning("Bridge: ForwardRequest %d,%d refused: Int[channel] %d is the "
                           "system's; give 1 (the app bus) or 7 to 255, but not 9", mtype, subtype, channel)
            return
        to = self._other(label) if _outgoing(msg) else label
        self.add_forward(to, mtype, subtype, seconds, channel=channel, index=_index(msg))
        far = self._sides[self._other(label)]
        side = self._sides[label]
        side.send_async(side.mtype, ST_FORWARD_ACK,
                        [_int_tlv(far.router_id if far.connected else 0)],
                        reply_channel(msg, APP_CH))

    def _on_forward_cancel(self, label: str, msg: UMMMsg) -> None:
        ints = _ints(msg) + [0, 0]
        to = self._other(label) if _outgoing(msg) else label
        if not self.cancel_forward(to, ints[0], ints[1], _index(msg)):
            logger.info("Bridge: ForwardCancel %d,%d to %s — no such request (forwards from "
                        "the bridge's options stay)", ints[0], ints[1], label)

    # ── forwarding (on the source side's event loop: never block) ────────────

    def _forward(self, f: Forward, msg: UMMMsg) -> None:
        src, dst = self._sides[self._other(f.to)], self._sides[f.to]
        try:
            tlvs = decode_all(msg.tdata.value) if msg.tdata.value else []
        except Exception as exc:
            logger.warning("Bridge: undecodable message mtype=%d from %s: %s",
                           msg.mtype, src.label, exc)
            return
        if split_source_router(tlvs)[1] is not None:
            return            # already bridged once — one hop only, so no loops
        # two forwards that overlap (5001,0 and 5001,102) see one message twice.
        # The sender's timestamp is part of what makes it the same message: a
        # router reuses attach ids, and message ids start again with each
        # connection, so without it a new sender's first messages would match
        # an old sender's and be dropped.
        ident = (msg.origin.router, msg.origin.id, msg.msg_id, msg.tm.pack(), f.channel)
        recent = self._recent[f.to]
        if ident in recent:
            return
        recent.append(ident)
        site, node = _router_tuple(src.router_id)
        tag = source_router_tlv(site, node)
        tier = (src.tier_of(msg.origin.id) if msg.origin.router == src.router_id else 'open')
        carried = relay_tier(msg.flags)
        if carried and _RANK[carried] < _RANK[tier]:
            tier = carried
        if not src.trusted:
            # Nothing says that router checks who its agents are (an Open-mode
            # router checks nobody), so what comes from it counts as tier open
            tier = 'open'
        # as if sent there: video stays on the video channel
        ch = VIDEO_CH if f.channel == APP_CH and msg.channel == VIDEO_CH else f.channel
        dst.send_async(msg.mtype, msg.subtype, tlvs + [tag], ch,
                       with_relay_tier(0, tier))
        self._note_router((site, node), src.label)

    # ── routers seen, expiry ─────────────────────────────────────────────────

    def _note_router(self, router: Tuple[int, int], via: str) -> None:
        with self._lock:
            new = router not in self._seen
            self._seen[router] = (time.monotonic(), via)
        if new:
            logger.info("Router seen: %d.%d via side %s", router[0], router[1], via)
            self._publish_router_event(ST_ROUTER_SEEN, router, via)

    def _publish_router_event(self, subtype: int, router: Tuple[int, int],
                              via: Optional[str]) -> None:
        tlvs = [_int_tlv(router[0]), _int_tlv(router[1])]
        if via is not None:
            tlvs.append(TLV(type_id=TLV_STRING, value=via.encode() + b'\x00'))
        for side in self._sides.values():
            side.send_async(side.mtype, subtype, tlvs, APP_CH)

    def _watch_link(self, now: float) -> None:
        """Say on router A when the connection to router B goes or returns."""
        a, b = self._sides['A'], self._sides['B']
        if b.connected:
            if self._lost_said:
                a.send_async(a.mtype, ST_LINK_BACK, [_utime_start(time.time())], APP_CH)
            self._linked, self._down_since, self._lost_said = True, None, 0.0
            return
        if self._down_since is None:
            self._down_since, self._down_at = time.time(), now
        if self._lost_said:
            due = now - self._lost_said >= LINK_AGAIN
        else:
            due = self._linked or now - self._down_at >= LINK_FIRST
        if due and a.connected:
            self._lost_said = now
            why = (f"the connection to {b.host}:{b.port} was lost" if self._linked else
                   f"{b.host}:{b.port} does not answer" + (f" ({b.error})" if b.error else ''))
            a.send_async(a.mtype, ST_LINK_LOST, [_utime_start(self._down_since), _text_tlv(why)], APP_CH)

    def _housekeeping(self) -> None:
        while self._running:
            time.sleep(1.0)
            now = time.monotonic()
            self._watch_link(now)
            with self._lock:
                expired = [f for f in self._forwards.values()
                           if f.expires is not None and f.expires <= now]
                for f in expired:
                    self._deactivate(f)
                    del self._forwards[f.key]
                    logger.info("Bridge: forward %d,%d to %s expired", f.mtype, f.subtype, f.to)
                gone = [r for r, (t, _) in self._seen.items() if now - t > SEEN_TTL]
                for r in gone:
                    del self._seen[r]
            for r in gone:
                logger.info("Router gone (no traffic): %d.%d", *r)
                self._publish_router_event(ST_ROUTER_GONE, r, None)

    # ── status ───────────────────────────────────────────────────────────────

    def status(self) -> dict:
        sides = {label: {'address': f"{s.host}:{s.port}", 'mtype': s.mtype,
                         'connected': s.connected,
                         'router_id': '%d.%d' % _router_tuple(s.router_id) if s.connected
                         else None,
                         'identity': s.identity,
                         'error': '' if s.connected else s.error}
                 for label, s in self._sides.items()}
        with self._lock:
            forwards = [f.describe() for f in sorted(self._forwards.values(),
                                                     key=lambda x: (x.to, x.mtype, x.subtype,
                                                                    -1 if x.index is None else x.index))]
            seen = {'%d.%d' % r: {'via': v, 'age': round(time.monotonic() - t, 1)}
                    for r, (t, v) in self._seen.items()}
        return {'sides': sides, 'forwards': forwards, 'seen_routers': seen,
                'down_since': self._down_since,
                'keepalive': self._sides['A'].keepalive}

    def _on_status(self, msg: UMMMsg, side: RouterSide) -> None:
        payload = json.dumps(self.status()).encode() + b'\x00'
        side.send_async(side.mtype, ST_STATUS_REPLY, [TLV(type_id=TLV_STRING, value=payload)],
                        reply_channel(msg, APP_CH))


# ── CLI ───────────────────────────────────────────────────────────────────────

def _main() -> None:
    import argparse
    logging.basicConfig(level=logging.WARNING,
                        format='%(asctime)s %(levelname)-7s %(name)s: %(message)s')
    ap = argparse.ArgumentParser(description='UMM Bridge — joins two routers')
    ap.add_argument('--version', action='store_true', help='Show version and exit')
    ap.add_argument('--router-a', default='localhost:5300', metavar='HOST[:PORT]',
                    help='Router A address (default: localhost:5300)')
    ap.add_argument('--router-b', required=True, metavar='HOST[:PORT]',
                    help='Router B address (required; the port defaults to 5300, '
                         'give 5310 with --identity-b)')
    ap.add_argument('--mtype-a', type=int, default=MType.BRIDGE, metavar='N',
                    help=f'mtype on Router A (default: {MType.BRIDGE})')
    ap.add_argument('--mtype-b', type=int, default=111, metavar='N',
                    help='mtype on Router B (default: 111)')
    # Retired: forwards are ForwardRequests (startup_msg lines in umm.conf)
    for old in ('--forward-to-a', '--forward-to-b'):
        ap.add_argument(old, action='append', default=[], help=argparse.SUPPRESS)
    ap.add_argument('--name', default='UMMBridge', metavar='NAME',
                    help='Process name prefix (default: UMMBridge)')
    ap.add_argument('--keepalive', type=float, default=KEEPALIVE, metavar='SECS',
                    help=f'TCP keepalive: notice a vanished router or network in about twice '
                         f'this (default: {KEEPALIVE:g}; 0 = off)')
    ap.add_argument('--identity-a', metavar='NAME',
                    help='Prove this identity to router A (point --router-a at its '
                         'authenticated port, 5310): the most A trusts what comes from B')
    ap.add_argument('--key-file-a', metavar='FILE', help='Its key (default keys/NAME.key)')
    ap.add_argument('--identity-b', metavar='NAME',
                    help='Prove this identity to router B (point --router-b at its '
                         'authenticated port): the most B trusts what comes from A')
    ap.add_argument('--key-file-b', metavar='FILE', help='Its key (default keys/NAME.key)')
    ap.add_argument('--open-a', action='store_true',
                    help='Router A is in Open mode (it checks no identities): what comes '
                         'from it counts as tier open.  runumm gives it in Open mode.  '
                         'What comes from B counts as tier open unless --identity-b')
    # Options of the earlier bridge, still accepted so old configurations start
    for old in ('--hb-interval', '--hb-timeout', '--reconcile-interval'):
        ap.add_argument(old, type=float, default=None, help=argparse.SUPPRESS)
    ap.add_argument('--debug', action='store_true', help='Verbose logging')
    args = ap.parse_args()

    if args.version:
        print(UMM_VERSION_STR)
        return
    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)
    if any(v is not None for v in (args.hb_interval, args.hb_timeout, args.reconcile_interval)):
        logger.warning("--hb-interval, --hb-timeout and --reconcile-interval are no longer "
                       "used: the bridge uses TCP keepalive (--keepalive) and forwards only "
                       "what ForwardRequests ask for")

    def parse_addr(s: str) -> Tuple[str, int]:
        parts = s.rsplit(':', 1)
        return parts[0], int(parts[1]) if len(parts) > 1 else 5300

    if args.forward_to_a or args.forward_to_b:
        ap.error("--forward-to-a and --forward-to-b are no longer options: forwards are "
                 "ForwardRequests.  Give them in a [startup.NAME] section of umm.conf, one "
                 "per line, e.g.\n  [startup.bridge-pi]\n  Bridge,ForwardRequest Int 5001 Int 0\n"
                 "  Bridge,ForwardRequest Int 9300 Int 101 Bool[outgoing] true")
    host_a, port_a = parse_addr(args.router_a)
    host_b, port_b = parse_addr(args.router_b)
    bridge = BridgeModule(host_a=host_a, port_a=port_a, host_b=host_b, port_b=port_b,
                          mtype_a=args.mtype_a, mtype_b=args.mtype_b, debug=args.debug,
                          name=args.name, keepalive=args.keepalive,
                          identity_a=args.identity_a, key_file_a=args.key_file_a,
                          identity_b=args.identity_b, key_file_b=args.key_file_b,
                          open_a=args.open_a)
    try:
        bridge.run()
    except KeyboardInterrupt:
        print("\nBridge stopped.")


if __name__ == '__main__':
    _main()
