"""
umm.router
==========
The UMM Router.

Listens on a TCP port.  Every connecting client gets an AttachId.
Clients then:
  1. Send MTUMMAttach    → router confirms with MTUMMAttachConfirm
  2. Send MTUMMRegister  → subscription stored in CLookup
  3. Send normal messages → router matches and delivers to subscribers
  4. Send MTUMMDetach    → cleanup

All messages are UMMMsg structs with TLV payloads.

Run from the command line::

    python -m umm.router --port 5000 --name PlantA

Or embed in a larger application::

    from umm.router import UMMRouter
    router = UMMRouter(port=5000, name="PlantA")
    asyncio.run(router.serve())
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import struct
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

from .core.tlv import (
    TLV, TLVBuffer, decode_one, decode_all,
    TLV_TERM, TLV_INT, TLV_STRING, TLV_JSON, TLV_MSG, TLV_SUBSPEC, TLV_MSGREF, TLV_BOOL,
    TLV_ATTID,
    HEADER_SIZE, MWORD_IGNORE_MATCH, META_NONE,
)
from .core.messages import (
    UMMMsg, AttachId, VersionId, UTime, LogId,
    MType, UMMSubType, SType, MetaSubType, ReservedSubType, Channel,
    DebugLevel,
    AttachFlag, DetachFlag, AttachConfFlag, RequestFlag, MsgFlag,
    FIXED_HEADER_SIZE, MAX_ATTACHES, MAX_REGISTRATIONS, MAX_MSG_SIZE,
    UMM_VERSION_STR, VERSION_MAJOR, VERSION_MINOR, DEFAULT_PORT,
)
from .core.registry import registry as _global_registry

logger = logging.getLogger(__name__)


# ── attach status flags ───────────────────────────────────────────────────────

EAS_UNUSED         = 0x00
EAS_INUSE          = 0x01
EAS_UNCLEARED_STATS= 0x02
EAS_DETACHED       = 0x04
EAS_OFFLINE        = 0x08
EAS_REATTACH       = 0x10
EAS_RUNNING        = 0x20

MAX_ACCOUNTS       = 100
MAX_REGISTRATION   = MAX_REGISTRATIONS
PLUGIN_MATCH_TIMEOUT = 5.0     # seconds a sender waits for a match plugin's answer

# Outbound flow control (see _ClientConn).  Both are overridable per router
# with --max-queue / --write-timeout.
DEFAULT_MAX_QUEUE     = 10000   # messages waiting for one client
DEFAULT_WRITE_TIMEOUT = 30.0    # seconds a client may go without reading; 0 = off
DEFAULT_MAX_OFFLINE_QUEUE = 10000   # messages kept for an offline permanent agent

# Basic message checks (see UMMRouter._check_msg).  'enforce' drops a failing
# message and tells the sender; 'warn' only logs it.
CHECK_MODES = ('enforce', 'warn')

# (UMM, subtype) messages that only the router itself sends on the app bus.
# Other channels reuse these numbers for other protocols (heartbeat ping/pong,
# meta version/capability replies), so the rule applies to channel APP only.
ROUTER_ONLY_SUBTYPES = frozenset(int(s) for s in (
    UMMSubType.INIT, UMMSubType.ATTACH_CONFIRM,
    UMMSubType.AGENT_ATTACHED, UMMSubType.AGENT_DETACHED,
    UMMSubType.AGENT_REATTACHED,
    UMMSubType.STATUS_RESPONSE, UMMSubType.MATCH_RESULT,
    UMMSubType.SYS_ERROR, UMMSubType.SYS_INFO, UMMSubType.SYS_WARN,
    UMMSubType.SYS_DENIED,
    UMMSubType.LIST_AGENTS_RESPONSE, UMMSubType.LIST_TYPES_RESPONSE,
    UMMSubType.LIST_SUBS_RESPONSE, UMMSubType.AGENT_FACTS,
    UMMSubType.MESSAGE_DENIED, UMMSubType.RECEIVER_COUNT, UMMSubType.RECEIVER_COUNTS,
    UMMSubType.PROTECTED_ACCESS,
))

# Read-only questions the router also answers on the SERVICE channel (8),
# which has the same meanings as the app bus: asked there, answered there
# (CapabilityResponse excepted: always META, where every agent answers
# capability queries).  Every other channel keeps its own meanings, so the
# router reads nothing of its own there.
QUERY_SUBTYPES = frozenset(int(s) for s in (
    UMMSubType.CAPABILITY_QUERY, UMMSubType.VERSION_REQUEST,
    UMMSubType.STATUS_REQUEST, UMMSubType.MATCH_QUERY,
    UMMSubType.LIST_AGENTS, UMMSubType.LIST_TYPES, UMMSubType.LIST_SUBS,
    UMMSubType.RECEIVER_QUERY,
))

_PROTECTED = int(Channel.PROTECTED)
# channels a subscription on ALL does not hear: one is private, one is large
_APART = frozenset((_PROTECTED, int(Channel.VIDEO)))


def _listen_channels(channel: int) -> tuple:
    """The subscription channels a message on *channel* goes to: its own, and
    ALL (0) - but never ALL for the protected channel, or for video."""
    return (channel,) if channel == 0 or channel in _APART else (channel, 0)


def _counted(msg) -> bool:
    """SEND_RCVS asked for — not on the router's own mtype, whose flags
    field means other things there (ATTACH: the attach flags)."""
    return bool(msg.flags & MsgFlag.SEND_RCVS) and msg.mtype != MType.UMM


# Link connections (see umm_link and core/linkpath): owner-only Unix sockets
# in the router's link directory, or on Windows two 127.0.0.1 ports guarded
# by a token in link.json there.  Devices a link plug-in relays connect on
# the link one; the plug-in itself on the control one, the only place
# AttachFacts is accepted.  Device bytes never reach the control connection,
# so a device cannot set facts about itself.
from .core import linkpath as _linkpath
LINK_SOCKET         = _linkpath.LINK_SOCKET
LINK_CONTROL_SOCKET = _linkpath.LINK_CONTROL_SOCKET
LINK_TOKEN_TIMEOUT  = 5.0      # seconds a loopback link connection has to send its token
VIA_TCP, VIA_LINK, VIA_LINK_CONTROL = 'tcp', 'link', 'link-control'
_WRITE_BATCH_BYTES    = 64 * 1024


# ── data structures ───────────────────────────────────────────────────────────

@dataclass
class AccountInfo:
    mtype:   int = 0
    subtype: int = 0
    count:   int = 0


@dataclass
class RegEntry:
    """One registered subscription."""
    reg_id:    int
    attach_id: int
    msg:       UMMMsg          # original registration message
    flags:     int = 0
    channel:   int = 1         # logical channel (Channel enum); 1=APP, 0=ALL wildcard


@dataclass
class AttachInfo:
    """Per-client state."""
    attach_id:    int
    status:       int = EAS_UNUSED
    attach_flags: int = 0
    login:        Optional[LogId] = None
    writer:       Optional[asyncio.StreamWriter] = None
    agent_mtype:  int = 0    # primary mtype declared by agent in ATTACH
    reg_list:     Dict[int, RegEntry] = field(default_factory=dict)
    accounts:     List[AccountInfo]   = field(default_factory=list)
    queue:        List[bytes]         = field(default_factory=list)   # offline queue (permanent agents)
    remote_router_id: int = 0
    out_conn:     Optional['_ClientConn'] = None   # live connection's outbound queue
    offline_dropped: int = 0   # offline-queue messages discarded at the cap
    attached:     bool = False  # ATTACH accepted on this connection
    violations:   int  = 0      # messages that failed the basic checks
    via:          str  = VIA_TCP  # how it connected: tcp, link, link-control
    facts:        Dict[str, str] = field(default_factory=dict)  # set by a link plug-in

    def is_online(self) -> bool:
        return bool(self.status & EAS_INUSE) and not bool(self.status & EAS_OFFLINE)

    def is_permanent(self) -> bool:
        return bool(self.attach_flags & AttachFlag.PERM_KEEP_CONN)


# ── CLookup ───────────────────────────────────────────────────────────────────

class CLookup:
    """
    Subscription store.

    Organised as a three-level dict:
        _table[channel][mtype][subtype] = list[RegEntry]

    channel=1  application bus (APP, default).  channel=0 is the subscription wildcard.
    mtype=0 and subtype=0 are wildcards (match everything / all of mtype).
    """

    def __init__(self) -> None:
        # _table[channel][mtype][subtype] → list of RegEntry
        self._table: Dict[int, Dict[int, Dict[int, List[RegEntry]]]] = {}

    def add(self, entry: RegEntry) -> None:
        ch      = entry.channel
        mtype   = entry.msg.mtype
        subtype = entry.msg.subtype
        (self._table
             .setdefault(ch, {})
             .setdefault(mtype, {})
             .setdefault(subtype, [])
             .append(entry))
        logger.debug("Registered ch=%d mtype=%d subtype=%d attach=%d reg=%d",
                     ch, mtype, subtype, entry.attach_id, entry.reg_id)

    def remove(self, attach_id: int, reg_id: int) -> bool:
        for ch_dict in self._table.values():
            for mtype_dict in ch_dict.values():
                for subtype_list in mtype_dict.values():
                    for i, e in enumerate(subtype_list):
                        if e.attach_id == attach_id and e.reg_id == reg_id:
                            subtype_list.pop(i)
                            return True
        return False

    def remove_all_for(self, attach_id: int) -> None:
        for ch_dict in self._table.values():
            for mtype_dict in ch_dict.values():
                for subtype_list in mtype_dict.values():
                    subtype_list[:] = [e for e in subtype_list
                                       if e.attach_id != attach_id]

    def find_matches(self, msg: UMMMsg) -> List[RegEntry]:
        """
        Return all RegEntry objects whose subscription criteria are
        satisfied by *msg*.

        Channel matching: subscription channel=0 (ALL) is a wildcard (matches any
        channel). Subscription channel>=1 must match msg.channel exactly.
        """
        candidates: List[RegEntry] = []

        # Collect from exact channel match AND from channel=0 (wildcard)
        for ch in _listen_channels(msg.channel):
            ch_dict = self._table.get(ch, {})

            def _collect(mtype: int, subtype: int) -> None:
                entries = ch_dict.get(mtype, {}).get(subtype, [])
                candidates.extend(entries)

            _collect(msg.mtype,  msg.subtype)
            _collect(msg.mtype,  0)
            _collect(0, 0)

        if not candidates:
            return []

        matched = []
        seen = set()
        for entry in candidates:
            if id(entry) in seen:
                continue
            seen.add(id(entry))
            if self._matches(msg, entry):
                matched.append(entry)
        return matched

    def _matches(self, msg: UMMMsg, entry: RegEntry) -> bool:
        """
        Check mtype / subtype AND TLV content match.
        entry.channel=0 (ALL) is a wildcard (matches any channel).
        entry.channel>=1 must equal msg.channel (already filtered by caller).
        """
        sub_msg = entry.msg

        # mtype=0 → match all
        if sub_msg.mtype != 0 and sub_msg.mtype != msg.mtype:
            return False
        # subtype=0 → match all of this mtype
        if sub_msg.subtype != 0 and sub_msg.subtype != msg.subtype:
            return False

        # TLV content match
        sub_tdata = sub_msg.tdata
        msg_tdata = msg.tdata

        # If subscription has no data (TLV_TERM), match on mtype/subtype only
        if sub_tdata.type_id == TLV_TERM or not sub_tdata.value:
            return True

        # Decode both TLV payloads and match element-by-element
        try:
            sub_tlvs = decode_all(sub_tdata.value)
            msg_tlvs = decode_all(msg_tdata.value)
        except Exception:
            return False

        # Match each subscription condition.  A condition whose meta is 0 is
        # matched POSITIONALLY (condition N against message field N) exactly as
        # before.  A condition with a non-zero meta is matched by KEY: it is
        # tested against the message field carrying the same (type_id, meta).
        # Several conditions sharing one (type, meta) therefore AND together
        # against that single field — e.g. a range expressed as
        #   Int meta=K >= lo   and   Int meta=K <= hi.
        # All conditions must pass (a single registration is a conjunction).
        pos = 0
        for sub_tlv in sub_tlvs:
            if sub_tlv.type_id == TLV_TERM:
                break
            if sub_tlv.match == MWORD_IGNORE_MATCH:
                pos += 1        # positional wildcard — skip this slot, always passes
                continue
            if sub_tlv.meta == META_NONE:
                if pos >= len(msg_tlvs):
                    return False
                if not _global_registry.match(msg_tlvs[pos], sub_tlv):
                    return False
                pos += 1
            else:
                target = next((m for m in msg_tlvs
                               if m.type_id == sub_tlv.type_id
                               and m.meta == sub_tlv.meta), None)
                if target is None or not _global_registry.match(target, sub_tlv):
                    return False

        return True

    def find_candidates_split(
        self,
        msg: 'UMMMsg',
        plugin_type_ids: Set[int],
    ) -> Tuple[List['RegEntry'], List['RegEntry']]:
        """
        Like find_matches() but separates immediately-matched entries from
        those that need async plugin evaluation.

        Returns (sync_matches, plugin_pending).

        For each candidate entry:
        - Non-plugin TLVs are checked synchronously as usual.
        - If any non-plugin check fails → entry is excluded.
        - If all pass and the entry contains plugin-owned TLVs → plugin_pending.
        - If all pass and no plugin TLVs → sync_matches.
        """
        candidates: List[RegEntry] = []

        # channel=0 subscriptions are wildcards — collect from both
        for ch in _listen_channels(msg.channel):
            ch_dict = self._table.get(ch, {})

            def _collect(mtype: int, subtype: int) -> None:
                candidates.extend(ch_dict.get(mtype, {}).get(subtype, []))

            _collect(msg.mtype, msg.subtype)
            _collect(msg.mtype, 0)
            _collect(0, 0)

        # Deduplicate (same entry may appear via both channel paths)
        seen: set = set()
        deduped: List[RegEntry] = []
        for e in candidates:
            if id(e) not in seen:
                seen.add(id(e))
                deduped.append(e)
        candidates = deduped

        sync_matches:   List[RegEntry] = []
        plugin_pending: List[RegEntry] = []

        for entry in candidates:
            passed, has_plugin = self._sync_check(msg, entry, plugin_type_ids)
            if not passed:
                continue
            if has_plugin:
                plugin_pending.append(entry)
            else:
                sync_matches.append(entry)

        return sync_matches, plugin_pending

    def _sync_check(
        self,
        msg: 'UMMMsg',
        entry: 'RegEntry',
        plugin_type_ids: Set[int],
    ) -> Tuple[bool, bool]:
        """
        Check one entry against *msg*, skipping plugin-owned TLVs.

        Returns (passed, has_plugin):
          passed     — True if all non-plugin checks pass
          has_plugin — True if the entry contains at least one plugin-owned TLV
                       (caller should send those to the plugin)
        """
        sub_msg = entry.msg

        if sub_msg.mtype != 0 and sub_msg.mtype != msg.mtype:
            return False, False
        if sub_msg.subtype != 0 and sub_msg.subtype != msg.subtype:
            return False, False

        sub_tdata = sub_msg.tdata
        msg_tdata = msg.tdata

        if sub_tdata.type_id == TLV_TERM or not sub_tdata.value:
            return True, False

        try:
            sub_tlvs = list(decode_all(sub_tdata.value))
            msg_tlvs = list(decode_all(msg_tdata.value if msg_tdata.value else b''))
        except Exception:
            return False, False

        has_plugin = False
        pos = 0
        for sub_tlv in sub_tlvs:
            if sub_tlv.type_id == TLV_TERM:
                break
            if sub_tlv.match == MWORD_IGNORE_MATCH:
                pos += 1        # positional wildcard — skip this slot, always passes
                continue
            # Resolve which message field this condition tests: positionally
            # when meta==0 (unchanged), or by (type_id, meta) key otherwise.
            if sub_tlv.meta == META_NONE:
                if pos >= len(msg_tlvs):
                    return False, False
                target = msg_tlvs[pos]
                pos += 1
            else:
                target = next((m for m in msg_tlvs
                               if m.type_id == sub_tlv.type_id
                               and m.meta == sub_tlv.meta), None)
                if target is None:
                    return False, False
            if sub_tlv.type_id in plugin_type_ids:
                has_plugin = True
                continue        # defer to plugin
            if not _global_registry.match(target, sub_tlv):
                return False, False

        return True, has_plugin


# ── Plugin support ────────────────────────────────────────────────────────────

class _PluginConn:
    """One connected match plugin."""
    def __init__(self, name: str, type_ids: List[int],
                 writer: asyncio.StreamWriter) -> None:
        self.name     = name
        self.type_ids = type_ids
        self.writer   = writer

    async def send(self, obj: dict) -> None:
        line = (json.dumps(obj) + '\n').encode()
        self.writer.write(line)
        await self.writer.drain()

    def close(self) -> None:
        try:
            self.writer.close()
        except Exception:
            pass


@dataclass
class _PendingPluginReq:
    """Inflight async plugin match request."""
    msg:            'UMMMsg'
    from_attach:    int
    entries:        List['RegEntry']
    sync_delivered: int
    needs_confirm:  bool
    delivered_to:   List[int] = field(default_factory=list)   # attach ids (SEND_RCVS)
    # Set for MATCH_QUERY dry-runs — deliver a second MATCH_RESULT instead
    dry_run:               bool = False
    dry_run_req_msg_id:    int  = 0
    dry_run_q_mtype:       int  = 0
    dry_run_q_subtype:     int  = 0
    dry_run_channel:       int  = 1
    # Plugins still to answer, and the subscriptions (plugin keys) they matched
    waiting:        int = 1
    matched:        Set[int] = field(default_factory=set)
    # Resolved once every plugin has answered: the sender waits for it, so its
    # next message cannot overtake this one (Volume 2, 1.3)
    done:           Optional['asyncio.Future'] = None


def router_subtypes() -> List[dict]:
    """
    The router's own messages (mtype 1), as advertised in its capability reply.

    Built with the same SubtypeSpec/TLVSpec classes agents use.  Every request
    listed here is one the router handles, and every reply one it sends —
    tests/test_router_capability.py checks this.  The C router advertises the
    subset it implements with identical wording (umm-c/src/umm_router.c,
    ROUTER_SUBTYPES); keep the two in step.
    """
    from dataclasses import asdict
    from .capability import SubtypeSpec as S, TLVSpec as T

    INT, CHAR, ATTID, LOGID, MSGREF, JSON, SUBSPEC = 2, 8, 12, 15, 16, 18, 19
    lifecycle = [T(ATTID, 'attach_id', "The agent's attach id."),
                 T(INT, 'agent_mtype', "The agent's primary mtype (0 if unknown)."),
                 T(CHAR, 'process_name', "The agent's process name.", required=False)]
    specs = [
        S(0, 'Init', 'Sent once when a connection opens, before Attach.', 'out',
          output_tlvs=[T(ATTID, 'attach_id', 'The attach id assigned to this connection.')]),
        S(1, 'Attach', 'Join the bus. Must be the first message on a connection; header flags '
                       'carry the attach flags. A repeat on the same connection is ignored.', 'in',
          input_tlvs=[T(LOGID, 'login', 'Process name, login and password, null-separated.'),
                      T(INT, 'agent_mtype', "The agent's primary mtype.", required=False)],
          response_subtype=2),
        S(2, 'AttachConfirm', 'Attach accepted.', 'out',
          output_tlvs=[T(ATTID, 'attach_id', 'The attach id assigned.'),
                       T(INT, 'confirm_flag', 'Attach-confirm flag (also in the header flags).')],
          responds_to=1),
        S(3, 'Detach', 'Leave the bus; the router releases the subscriptions.', 'in'),
        S(4, 'Register', 'Add a subscription. The header channel is the subscription channel '
                         '(0 = all) and the header reg_id names it. Recognised on any channel.', 'in',
          input_tlvs=[T(SUBSPEC, 'subscription', 'mtype, subtype and optional match criteria.')]),
        S(5, 'Unregister', 'Remove the subscription named by the header reg_id. '
                           'Recognised on any channel.', 'in'),
        S(7, 'AgentAttached', 'Published on the app bus when an agent joins.', 'out',
          output_tlvs=lifecycle),
        S(8, 'AgentDetached', 'Published on the app bus when an agent leaves.', 'out',
          output_tlvs=lifecycle),
        S(9, 'AgentReattached', 'Published on the app bus when a permanent agent reconnects.', 'out',
          output_tlvs=lifecycle),
        S(12, 'SetLogLevel', "Set the router's log level and the threshold for its debug output "
                             "on the DEBUG channel.", 'in',
          input_tlvs=[T(INT, 'level', 'DebugLevel: 0 debug, 1 info, 2 warn, 3 error.')]),
        S(51, 'CapabilityQuery', 'Ask for capability descriptors: Int(mtype) for one agent type, '
                                 'no payload for every agent.', 'in',
          input_tlvs=[T(INT, 'mtype', 'Target mtype (omit to ask every agent).', required=False)],
          response_subtype=52),
        S(52, 'CapabilityResponse', 'A capability descriptor, on the META channel.', 'out',
          output_tlvs=[T(INT, 'mtype', 'The responding agent type.'),
                       T(CHAR, 'capability', 'JSON capability descriptor.')],
          responds_to=51),
        S(53, 'VersionRequest', "Ask for the router's version.", 'in', response_subtype=54),
        S(54, 'VersionResponse', "The router's version.", 'out',
          output_tlvs=[T(INT, 'mtype', 'Always 1 (the router).'),
                       T(MSGREF, 'request', 'Correlates the reply with the request.'),
                       T(CHAR, 'version', 'JSON version document.')],
          responds_to=53),
        S(55, 'StatusRequest', "Ask for the router's subscription table.", 'in',
          response_subtype=56),
        S(56, 'StatusResponse', 'The subscription table.', 'out',
          output_tlvs=[T(CHAR, 'status', 'JSON subscription table.')], responds_to=55),
        S(57, 'MatchQuery', 'Ask who would receive a hypothetical message; nothing is delivered.',
          'in', input_tlvs=[T(SUBSPEC, 'message', 'mtype, subtype and payload to test.')],
          response_subtype=58),
        S(58, 'MatchResult', 'The subscriptions the hypothetical message would match.', 'out',
          output_tlvs=[T(CHAR, 'matches', 'JSON list of matching subscriptions.')],
          responds_to=57),
        S(59, 'SystemShutdown', 'Shut the system down. Trusted agents only; others receive '
                                'SysDenied.', 'in',
          input_tlvs=[T(INT, 'delay', 'Seconds before shutdown.'),
                      T(CHAR, 'message', 'Reason, broadcast to agents.', required=False)]),
        S(60, 'ProtectedAccess', 'Whether an agent may use the protected channel (9), sent to it '
                                 'alone if the answer given in AttachConfirm changes.', 'out',
          output_tlvs=[T(CHAR, 'answer', 'protected=yes, or protected=no, and why.')]),
        S(100, 'SysError', 'An error sent to one client — including why one of its messages '
                           'was refused by the basic checks.', 'out',
          output_tlvs=[T(CHAR, 'text', 'The error.')]),
        S(103, 'SysDenied', 'A request refused, e.g. SystemShutdown from an untrusted agent.', 'out',
          output_tlvs=[T(CHAR, 'text', 'Why.')]),
        S(110, 'ListAgents', 'Ask for the attached agents.', 'in', response_subtype=111),
        S(111, 'ListAgentsResponse', 'The attached agents.', 'out',
          output_tlvs=[T(CHAR, 'agents', 'JSON list of attached agents.')], responds_to=110),
        S(112, 'ListTypes', 'Ask for the registered TLV types.', 'in', response_subtype=113),
        S(113, 'ListTypesResponse', 'The registered TLV types and their operators.', 'out',
          output_tlvs=[T(CHAR, 'types', 'JSON type list.')], responds_to=112),
        S(114, 'ListSubs', 'Ask for the subscription table, or one agent\'s subscriptions.', 'in',
          input_tlvs=[T(INT, 'attach_id', 'Only this agent\'s subscriptions; echoed in the reply.',
                        required=False)],
          response_subtype=115),
        S(115, 'ListSubsResponse', 'Subscriptions: reg_id, attach_id, agent_name, agent_mtype, '
                                   'channel, mtype, subtype, match_hex.', 'out',
          output_tlvs=[T(JSON, 'subscriptions', 'JSON subscription table.')], responds_to=114),
        S(119, 'ReceiverCount', 'Sent to the sender of a message sent with SEND_RCVS: its '
                                'receivers by kind (MONITOR = observer, PERM_KEEP_CONN = critical).',
          'out',
          output_tlvs=[T(MSGREF, 'message', 'The message counted.'),
                       T(INT, 'critical', 'Receivers attached with PERM_KEEP_CONN.'),
                       T(INT, 'non_critical', 'Other receivers.'),
                       T(INT, 'observers', 'Receivers attached with MONITOR.')]),
        S(120, 'ReceiverQuery', 'Ask who would receive a message, by kind; nothing is '
                                'delivered. Any further TLVs are the message fields.', 'in',
          input_tlvs=[T(INT, 'mtype', 'The message type.'),
                      T(INT, 'subtype', 'The subtype.'),
                      T(INT, 'channel', 'The channel (default 1).', required=False)],
          response_subtype=121),
        S(121, 'ReceiverCounts', 'Who would receive the message, by kind.', 'out',
          output_tlvs=[T(INT, 'mtype', 'As asked.'), T(INT, 'subtype', 'As asked.'),
                       T(INT, 'channel', 'As asked.'),
                       T(INT, 'critical', 'Receivers attached with PERM_KEEP_CONN.'),
                       T(INT, 'non_critical', 'Other receivers.'),
                       T(INT, 'observers', 'Receivers attached with MONITOR.')],
          responds_to=120),
    ]
    from .capability import compact
    return compact([asdict(s) for s in specs])


def router_notes(max_queue: int, write_timeout: float, max_msg_size: int,
                 checks: str) -> str:
    """Router behaviour a client may want to know, for the capability notes."""
    return (f"Basic message checks: {checks} (only Attach/Detach before Attach; "
            f"router-only messages refused on the app bus; refusals answered with SysError). "
            f"Largest payload {max_msg_size} bytes. A receiver may fall {max_queue} messages "
            f"or {write_timeout:g}s behind before it is disconnected (MONITOR agents drop the "
            f"oldest instead). Router debug output, when enabled, is (UMM, 1) on the DEBUG channel. "
            f"Channel 9 is protected: only identities on the protected line of [permissions] may "
            f"send or subscribe there, and a subscription on channel 0 does not receive it.")


class _ClientConn:
    """
    Outbound side of one client TCP connection.

    Delivery never writes to the socket directly.  It appends the encoded
    message to this connection's FIFO and returns immediately; a dedicated
    writer task (UMMRouter._writer_loop) drains the FIFO to the socket and is
    the only code that ever waits on ``drain()``.  A subscriber that stops
    reading therefore delays only its own messages — never the publisher, the
    other subscribers, or the router's read loops.

    Order is preserved per client: messages leave in the order they were
    queued.

    ``attach_id`` is mutable because a returning permanent agent's connection
    is migrated onto its old attach slot during ATTACH.
    """

    def __init__(self, writer: asyncio.StreamWriter, attach_id: int) -> None:
        self.writer    = writer
        self.attach_id = attach_id
        self.queue: deque = deque()
        self.wakeup    = asyncio.Event()
        self.closed    = False
        self.dropped   = 0          # messages discarded (MONITOR drop-oldest)
        self.task: Optional[asyncio.Future] = None

    def close(self) -> None:
        """Stop the writer task; anything still queued is the caller's to keep."""
        self.closed = True
        self.wakeup.set()


# ── Router ────────────────────────────────────────────────────────────────────

class UMMRouter:
    """
    The UMM Router.

    Parameters
    ----------
    port : int
        TCP port to listen on.  Default 5300.
    host : str
        Bind address.  Default '' (all interfaces).
    router_id : int
        Numeric identity of this router (used in AttachId.router).
    name : str
        Human-readable name for logging / type-directory.
    type_dirs : list[str]
        Extra directories to scan for TLV type plugins.
    max_queue : int
        Most messages that may wait for one client.  When a client falls this
        far behind: a MONITOR agent loses its oldest queued message; any other
        agent is disconnected (a permanent agent keeps its backlog in its
        offline queue, as for any other disconnect).
    write_timeout : float
        Seconds a client may leave a write pending (i.e. read nothing) before
        it is disconnected.  Catches hung agents whose traffic is too light
        to fill the queue.  0 disables the timeout.
    max_msg_size : int
        Largest TData value accepted from a client.  A client that declares
        more is disconnected (the stream cannot be resynchronised).
    max_offline_queue : int
        Most messages kept for a permanent agent while it is offline; beyond
        this the oldest are discarded.
    checks : str
        'enforce' (default) drops messages that fail the basic checks and
        sends the sender a SYS_ERROR saying why; 'warn' only logs them.  See
        _check_msg.  The version check and origin stamping apply in both.
    """

    def __init__(self,
                 port:          int   = DEFAULT_PORT,
                 host:          str   = '',
                 router_id:     int   = 1,
                 name:          str   = 'UMMRouter',
                 type_dirs:     Optional[List[str]] = None,
                 plugin_port:   int   = 0,
                 max_queue:     int   = DEFAULT_MAX_QUEUE,
                 write_timeout: float = DEFAULT_WRITE_TIMEOUT,
                 max_msg_size:  int   = MAX_MSG_SIZE,
                 max_offline_queue: int = DEFAULT_MAX_OFFLINE_QUEUE,
                 checks:        str   = 'enforce',
                 link_dir:      Optional[str] = None,
                 permissions=None) -> None:
        self.port      = port
        self.host      = host
        self.router_id = router_id
        self.name      = name
        self.max_queue     = max(1, int(max_queue))
        self.write_timeout = float(write_timeout)
        self.max_msg_size  = max(0, int(max_msg_size))
        self.max_offline_queue = max(1, int(max_offline_queue))
        if checks not in CHECK_MODES:
            raise ValueError(f"checks must be one of {CHECK_MODES}, not {checks!r}")
        self.checks = checks
        # Plugin port: 0 = auto (agent_port + 1), -1 = disabled
        self.plugin_port = plugin_port if plugin_port != 0 else port + 1
        # Link directory: where the link sockets live (None = no link sockets)
        self.link_dir = link_dir
        # Who may send what (umm.core.permissions.Permissions); None = anyone
        self.permissions = permissions if (permissions is not None and permissions.active) else None
        # The identities allowed on the protected channel (9).  None unless
        # listed: with no list, as in Open mode, nobody may use it.
        self.protected = frozenset(permissions.protected) if permissions is not None else frozenset()
        self._link_servers: List[asyncio.AbstractServer] = []

        self._registry = _global_registry
        if type_dirs:
            for d in type_dirs:
                self._registry.add_search_dir(d)

        self._attaches:     Dict[int, AttachInfo] = {}
        self._lookup:       CLookup               = CLookup()
        self._next_attach:  int                   = 1
        self._msg_id:       int                   = 1
        self._server:       Optional[asyncio.AbstractServer] = None
        self._plugin_server: Optional[asyncio.AbstractServer] = None

        # type_id → _PluginConn
        self._plugins:      Dict[int, _PluginConn] = {}
        # req_id → _PendingPluginReq
        self._plugin_reqs:  Dict[int, _PendingPluginReq] = {}
        self._plugin_req_counter: int = 0

        # Callbacks registered by embedded modules (e.g. type directory)
        self._mtype_handlers: Dict[int, Callable] = {}

        # Runtime debug publishing (enabled via SetDebug on mtype=UMM)
        self._debug_enabled: bool = False
        self._debug_min_level: int = 0   # bus gate: DebugLevel below this dropped

    # ── server lifecycle ──────────────────────────────────────────────────────

    async def serve(self) -> None:
        """Start the router and serve forever."""
        self._server = await asyncio.start_server(
            self._handle_client, self.host, self.port
        )
        addr = self._server.sockets[0].getsockname()
        site = (self.router_id >> 16) & 0xFFFF
        node = self.router_id & 0xFFFF
        logger.info("UMM Router '%s' listening on %s:%d (id=%d.%d)",
                    self.name, addr[0] or '*', addr[1], site, node)

        if self.plugin_port > 0:
            self._plugin_server = await asyncio.start_server(
                self._handle_plugin_client, self.host, self.plugin_port
            )
            paddr = self._plugin_server.sockets[0].getsockname()
            logger.info("Plugin port listening on %s:%d", paddr[0] or '*', paddr[1])

        if self.link_dir:
            await self._start_link_sockets()

        async with self._server:
            await self._server.serve_forever()

    async def _start_link_sockets(self) -> None:
        """Open the link connections: owner-only Unix sockets in link_dir, or
        (Windows) 127.0.0.1 ports whose token is in link_dir/link.json."""
        from .core.private import make_private
        os.makedirs(self.link_dir, mode=0o700, exist_ok=True)
        make_private(self.link_dir, directory=True)
        if _linkpath.loopback():
            await self._start_link_loopback()
            return
        for name, via in ((LINK_SOCKET, VIA_LINK), (LINK_CONTROL_SOCKET, VIA_LINK_CONTROL)):
            path = os.path.join(self.link_dir, name)
            if os.path.exists(path):
                os.unlink(path)            # left by a router that did not stop cleanly
            server = await asyncio.start_unix_server(
                lambda r, w, via=via: self._handle_client(r, w, via), path=path)
            make_private(path)
            self._link_servers.append(server)
        logger.info("Link sockets in %s", self.link_dir)

    async def _start_link_loopback(self) -> None:
        """The link connections as two 127.0.0.1 ports.  Anyone on this
        machine can reach a port, so each connection must first send the
        token, which only this user can read (link.json, made private)."""
        import hmac
        token = _linkpath.new_token().encode('ascii')
        ports = {}

        async def guarded(reader, writer, via):
            try:
                line = await asyncio.wait_for(reader.readexactly(len(token) + 1),
                                              LINK_TOKEN_TIMEOUT)
            except (asyncio.TimeoutError, asyncio.IncompleteReadError, OSError):
                line = b''
            if line[-1:] != b'\n' or not hmac.compare_digest(line[:-1], token):
                logger.warning("Link connection on the %s port without the link token: "
                               "closed", via)
                writer.close()
                return
            await self._handle_client(reader, writer, via)

        for which, via in (('link', VIA_LINK), ('control', VIA_LINK_CONTROL)):
            server = await asyncio.start_server(
                lambda r, w, via=via: guarded(r, w, via), host='127.0.0.1', port=0)
            ports[which] = server.sockets[0].getsockname()[1]
            self._link_servers.append(server)
        self._link_file = _linkpath.write_info(self.link_dir, ports['link'],
                                               ports['control'], token.decode('ascii'))
        logger.info("Link ports 127.0.0.1:%d and :%d (token in %s)",
                    ports['link'], ports['control'], self._link_file)

    def stop(self) -> None:
        for s in self._link_servers:
            s.close()
        if getattr(self, '_link_file', None):
            try:
                os.unlink(self._link_file)     # its token dies with this router
            except OSError:
                pass
        if self._plugin_server:
            self._plugin_server.close()
        if self._server:
            self._server.close()

    # ── client connection handler ─────────────────────────────────────────────

    async def _handle_client(self,
                              reader: asyncio.StreamReader,
                              writer: asyncio.StreamWriter,
                              via: str = VIA_TCP) -> None:
        addr = writer.get_extra_info('peername') or via
        attach_id = self._alloc_attach(writer)
        self._attaches[attach_id].via = via
        logger.info("Client connected from %s → attach_id=%d", addr, attach_id)

        conn = _ClientConn(writer, attach_id)
        self._attaches[attach_id].out_conn = conn
        conn.task = asyncio.ensure_future(self._writer_loop(conn))

        # Send INIT message so the client knows its attach ID
        await self._send_init(attach_id)

        try:
            await self._read_loop(reader, attach_id, conn)
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        except Exception as exc:
            logger.exception("Error in client %d loop: %s", attach_id, exc)
        finally:
            # A returning permanent agent is migrated onto its old slot during
            # ATTACH, so the slot to clean up is wherever the connection is now.
            attach_id = conn.attach_id
            logger.info("Client %d disconnected", attach_id)
            info = self._attaches.get(attach_id)
            # If the slot has already been released and handed to a new
            # connection (clean DETACH, then a fast reconnect), it is no longer
            # ours to tear down.
            # A slot already marked UNUSED was cleaned up by _svc_detach.
            ours = (info is not None and info.status != EAS_UNUSED
                    and info.out_conn in (conn, None))
            if ours:
                # Publish lifecycle notification for unexpected disconnects
                # (clean detach already published in _svc_detach)
                if not (info.status & EAS_DETACHED):
                    await self._publish_lifecycle(UMMSubType.AGENT_DETACHED,
                                                  attach_id)
                await self._handle_disconnect(attach_id)
            conn.close()
            writer.close()

    async def _read_loop(self, reader: asyncio.StreamReader,
                         attach_id: int,
                         conn: Optional[_ClientConn] = None) -> None:
        """Read and dispatch messages from one client.

        Network/framing errors (IncompleteReadError, struct.error on the
        fixed header) terminate the loop — the connection is unrecoverable.

        Dispatch errors (bad message content, handler bugs) are logged and
        skipped — the connection stays open so the client can keep running.
        """
        from .core.tlv import _padded_len
        while True:
            # ── framing — errors here are fatal for this connection ────────
            try:
                header_bytes = await reader.readexactly(FIXED_HEADER_SIZE)
                msg = UMMMsg.decode(header_bytes)
                if not msg.version.is_valid():
                    # Not a UMM peer (or out of step) — nothing after this
                    # can be trusted to be framed correctly.
                    raise ValueError(
                        "bad version bytes %r — not a UMM message"
                        % header_bytes[:2])

                tlv_header = await reader.readexactly(HEADER_SIZE)
                tlv_type, tlv_match, tlv_meta, tlv_len = struct.unpack("!IIII", tlv_header)

                # The length is the peer's claim — check it before reading,
                # or a bad header makes us wait for (and buffer) up to 4 GB.
                if tlv_len > self.max_msg_size:
                    raise ValueError(
                        f"message mtype={msg.mtype} subtype={msg.subtype} "
                        f"declares {tlv_len} bytes, limit is {self.max_msg_size}")

                padded = _padded_len(tlv_len)
                tlv_value = await reader.readexactly(padded)
                tlv_value = tlv_value[:tlv_len]

                msg.tdata = TLV(type_id=tlv_type, value=tlv_value, match=tlv_match, meta=tlv_meta)
            except (asyncio.IncompleteReadError, ConnectionResetError):
                # Clean EOF or peer reset — normal disconnect
                return
            except Exception as exc:
                # Unrecoverable framing error — stream is out of sync
                logger.error("Client %d: framing error, closing connection: %s",
                             attach_id, exc)
                return

            # A permanent agent's re-attach moves this connection onto its old
            # slot; attribute everything after that to the old slot.
            if conn is not None:
                attach_id = conn.attach_id

            # ── stamp sender ───────────────────────────────────────────────
            # The router, not the client, says who sent a message: whatever
            # the client put in attach_id/origin is replaced with the
            # connection's own identity.  (Confirmations are routed by origin,
            # so a forged or stale origin would misdirect them.)
            info = self._attaches.get(attach_id)
            msg.attach_id = AttachId(router=self.router_id, id=attach_id)
            msg.origin    = AttachId(router=self.router_id, id=attach_id)

            # ── basic checks ───────────────────────────────────────────────
            if info is not None:
                problem = self._check_msg(info, msg)
                if problem is not None:
                    self._report_violation(info, attach_id, msg, problem)
                    if self.checks == 'enforce':
                        continue

            # ── the protected channel: listed identities only, to send or to
            #    subscribe (a REGISTER travels on the channel it asks for) ───
            if msg.channel == _PROTECTED and info is not None and not (
                    msg.mtype == MType.UMM and msg.subtype == UMMSubType.UNREGISTER):
                why = self._protected_refusal(info, msg)
                if why is not None:
                    await self._deny_message(info, attach_id, msg, why)
                    continue

            # ── permissions — the sender's tier against [permissions] ──────
            if self.permissions is not None and info is not None:
                if not self.permissions.allows(self._msg_tier(info, msg), msg.mtype,
                                               msg.subtype):
                    await self._deny_message(info, attach_id, msg)
                    continue

            # ── dispatch — errors here are non-fatal ───────────────────────
            try:
                await self._dispatch(msg, attach_id)
            except Exception as exc:
                logger.error(
                    "Client %d: dispatch error mtype=%d subtype=%d — %s",
                    attach_id, msg.mtype, msg.subtype, exc,
                )
                logger.debug("Dispatch traceback:", exc_info=True)

    # ── basic checks ──────────────────────────────────────────────────────────

    def _check_msg(self, info: AttachInfo, msg: UMMMsg) -> Optional[str]:
        """Return why *msg* should be refused, or None if it is acceptable.

        Not authentication — any agent may still attach and leave freely.
        These catch messages that only a confused tool or a spoofing client
        would send:

        * Anything but ATTACH or DETACH before the connection has attached.
        * Router-only (UMM, subtype) messages on the app bus — lifecycle
          events, ATTACH_CONFIRM, router responses and errors.  The
          supervisor and watchdog act on lifecycle events.
        """
        is_umm_app = msg.mtype == MType.UMM and msg.channel == Channel.APP
        if not info.attached:
            if not (is_umm_app and msg.subtype in (UMMSubType.ATTACH,
                                                   UMMSubType.DETACH)):
                return "not attached — send ATTACH first"
        if is_umm_app and msg.subtype in ROUTER_ONLY_SUBTYPES:
            try:
                name = UMMSubType(msg.subtype).name
            except ValueError:
                name = str(msg.subtype)
            return f"(UMM, {name}) may only be sent by the router"
        return None

    def _report_violation(self, info: AttachInfo, attach_id: int,
                          msg: UMMMsg, problem: str) -> None:
        """Log a failed check (rate-limited) and, in enforce mode, tell the
        sender why its message was dropped."""
        info.violations += 1
        n = info.violations
        name = info.login.process_name if info.login else 'anon'
        action = 'dropped' if self.checks == 'enforce' else 'allowed (warn mode)'
        if n <= 10 or n % 100 == 0:
            logger.warning("Client %d (%s): message mtype=%d subtype=%d ch=%d "
                           "%s: %s [%d so far]", attach_id, name, msg.mtype,
                           msg.subtype, msg.channel, action, problem, n)
            self._rdebug(int(DebugLevel.WARN),
                         f"Client {attach_id} ({name}): mtype={msg.mtype} "
                         f"subtype={msg.subtype} {action}: {problem}")
            if self.checks == 'enforce':
                asyncio.ensure_future(self._send_error(
                    attach_id,
                    f"message mtype={msg.mtype} subtype={msg.subtype} "
                    f"ch={msg.channel} refused: {problem}"))

    # ── message dispatch ──────────────────────────────────────────────────────

    async def _dispatch(self, msg: UMMMsg, from_attach: int) -> None:
        """Route an incoming message."""
        logger.debug("DISPATCH mtype=%d subtype=%d from=%d reg=%d tdata_type=%d tdata_len=%d",
                     msg.mtype, msg.subtype, from_attach, msg.reg_id,
                     msg.tdata.type_id, len(msg.tdata.value))
        if msg.mtype == MType.UMM:
            await self._process_umm(msg, from_attach)
        else:
            await self._process_msg(msg, from_attach)

    async def _process_umm(self, msg: UMMMsg, from_attach: int) -> None:
        """
        Handle UMM control messages (mtype=1).

        Subtypes 1–99 (router control) are handled by the router AND dispatched
        normally through the subscription system — any agent subscribing to
        mtype=1 receives them just like any other message.

        Subtypes 100+ (system messages) are NOT consumed by the router; they
        are dispatched through the subscription system only.  The router handles
        a specific subset (LIST_AGENTS) but still delivers them to subscribers.
        """
        st = msg.subtype

        # Messages on infrastructure channels (channel > 0) that are NOT
        # router control subtypes are agent-to-agent responses (version,
        # capability, debug, heartbeat etc.) that happen to use mtype=UMM.
        # Dispatch them directly without router interception.
        #
        # Exception: REGISTER and UNREGISTER must always go through the router
        # control path regardless of channel, because for a Register message the
        # channel field carries the *subscription* channel, not a routing channel.
        # A subscription on ch=3 still arrives as a Register message on ch=3,
        # and the router must intercept it to store the subscription entry.
        # ATTACH and DETACH are only recognised on the app bus: their numbers
        # (1 and 3) are reused off it — the bridge's heartbeat PING is
        # (UMM, 1) on the HEARTBEAT channel and must not be read as ATTACH.
        _ALWAYS_CONTROL = {
            int(UMMSubType.REGISTER),
            int(UMMSubType.UNREGISTER),
        }
        # The read-only questions (QUERY_SUBTYPES) are also answered on the
        # SERVICE channel, the reply going back there, so a tool can keep its
        # housekeeping off the app bus.  Other channels keep their own
        # meanings: nothing of the router's is read there.
        service_query = (msg.channel == int(Channel.SERVICE)
                         and st in QUERY_SUBTYPES)
        if msg.channel != 1 and st not in _ALWAYS_CONTROL and not service_query:
            await self._process_msg(msg, from_attach)
            return

        # ── Router control (subtypes 1–99): router acts, then also dispatches ──
        if   st == UMMSubType.ATTACH:
            await self._svc_attach(msg, from_attach)
        elif st == UMMSubType.DETACH:
            await self._svc_detach(msg, from_attach)
        elif st == UMMSubType.REGISTER:
            await self._svc_register(msg, from_attach)
        elif st == UMMSubType.UNREGISTER:
            await self._svc_unregister(msg, from_attach)
        elif st == UMMSubType.VERSION or st == UMMSubType.VERSION_REQUEST:
            await self._svc_version(msg, from_attach)
        elif st == UMMSubType.SHUTDOWN:
            logger.warning("Shutdown requested by attach_id=%d", from_attach)
        elif st == int(ReservedSubType.SET_DEBUG):
            await self._svc_set_debug(msg)
        elif st == int(ReservedSubType.SET_LOG_LEVEL):
            await self._svc_set_log_level(msg)
        elif st == UMMSubType.CAPABILITY_QUERY:
            await self._svc_capability_query(msg, from_attach)
        elif st == UMMSubType.STATUS_REQUEST:
            await self._svc_status(from_attach, msg.reg_id, channel=msg.channel or 1)
        elif st == UMMSubType.MATCH_QUERY:
            await self._svc_match_query(msg, from_attach)
        elif st == UMMSubType.RECEIVER_QUERY:
            await self._svc_receiver_query(msg, from_attach)
        elif st == UMMSubType.SYSTEM_SHUTDOWN:
            await self._svc_system_shutdown(msg, from_attach)
        elif 1 <= st <= 99:
            # Reserved router-control subtype — not yet implemented
            pass

        # ── System messages (subtypes 100+): router handles select subtypes ──
        elif st == UMMSubType.LIST_AGENTS:
            await self._svc_list_agents(from_attach, msg.reg_id, channel=msg.channel or 1)
        elif st == UMMSubType.LIST_TYPES:
            await self._svc_list_types(from_attach, channel=msg.channel or 1)
        elif st == UMMSubType.LIST_SUBS:
            await self._svc_list_subs(from_attach, msg)
        elif st == UMMSubType.ATTACH_FACTS:
            await self._svc_attach_facts(msg, from_attach)
            return              # announced as AGENT_FACTS, not passed on as sent
        # All other 100+ subtypes fall through to normal pub/sub dispatch below

        # ALSO dispatch through normal subscription system so any agent
        # subscribing to mtype=1 (or wildcard 0,0) sees control messages
        # just like any other message. Stamp origin so subscribers know
        # who sent it.
        stamped = UMMMsg(
            version   = msg.version,
            attach_id = msg.attach_id,
            origin    = AttachId(router=self.router_id, id=from_attach),
            tm        = msg.tm,
            flags     = msg.flags,
            reg_id    = msg.reg_id,
            msg_id    = msg.msg_id,
            mtype     = msg.mtype,
            subtype   = msg.subtype,
            channel   = msg.channel,
            tdata     = msg.tdata,
        )
        await self._process_msg(stamped, from_attach)

    async def _process_msg(self, msg: UMMMsg, from_attach: int) -> None:
        """Route a normal (non-UMM-control) message to subscribers."""
        if self._plugins:
            sync_matches, plugin_pending = self._lookup.find_candidates_split(
                msg, set(self._plugins.keys()))
        else:
            sync_matches = self._lookup.find_matches(msg)
            plugin_pending = []

        if msg.channel == _PROTECTED:
            # Checked again at delivery: what matters is who is there now
            def may(entry):
                there = self._attaches.get(entry.attach_id)
                return there is not None and self._protected_refusal(there) is None
            sync_matches = [e for e in sync_matches if may(e)]
            plugin_pending = [e for e in plugin_pending if may(e)]

        logger.debug("msg mtype=%d subtype=%d from=%d → %d sync + %d plugin",
                     msg.mtype, msg.subtype, from_attach,
                     len(sync_matches), len(plugin_pending))
        if self._debug_enabled:
            self._rdebug(int(DebugLevel.DEBUG),
                         f"Dispatch: mtype={msg.mtype} subtype={msg.subtype} "
                         f"ch={msg.channel} from={from_attach} "
                         f"→ {len(sync_matches)+len(plugin_pending)} subscriber(s)")
        delivered = 0
        delivered_to: List[int] = []
        for entry in sync_matches:
            # Don't send to self if DONT_SEND_SELF
            if (entry.attach_id == from_attach and
                    entry.flags & RequestFlag.DONT_SEND_SELF):
                continue
            # Stamp the reg_id from the matching subscription
            msg.reg_id = entry.reg_id
            msg.attach_id = AttachId(router=self.router_id, id=entry.attach_id)
            await self._deliver(entry.attach_id, msg)
            delivered += 1
            delivered_to.append(entry.attach_id)

        # Send confirmation(s) if the sender requested them
        needs_confirm = bool(msg.flags & (MsgFlag.CONFIRM_RTR | MsgFlag.CONFIRM_RCV))

        if plugin_pending:
            await self._dispatch_plugin_match(
                msg, from_attach, plugin_pending, delivered, needs_confirm, delivered_to)
        else:
            if needs_confirm and from_attach != 0:
                await self._send_confirm(msg, delivered)
            if _counted(msg) and from_attach != 0:
                await self._send_receiver_count(msg, from_attach, delivered_to)

    # ── UMM control handlers ──────────────────────────────────────────────────

    async def _svc_capability_query(self, msg: UMMMsg,
                                     from_attach: int) -> None:
        """
        Respond to a capability query targeted at the router (mtype=1).

        Responds if:
          - The query has no Int payload (broadcast — all agents respond)
          - The query has Int(1) payload (targeted at mtype=1)

        Response goes through _process_msg so any subscriber to
        (UMM, CAPABILITY_RESPONSE) receives it with the correct reg_id.
        """
        import struct as _struct, json as _json

        # Check if this is a targeted query — if so, only respond if target==1
        if msg.tdata.value:
            try:
                for tlv in decode_all(msg.tdata.value):
                    if tlv.type_id == TLV_INT and len(tlv.value) >= 4:
                        target = _struct.unpack('!i', tlv.value[:4])[0]
                        if target != MType.UMM:
                            return   # targeted at a different mtype
                        break
            except Exception:
                pass

        cap = {
            "what":        "Router",
            "instance":    self.name,
            "mtype":       MType.UMM,
            "version":     f"{VERSION_MAJOR}.{VERSION_MINOR}",
            "description": (
                f"UMM message router '{self.name}'. "
                "Manages agent attach/detach, subscription registration, "
                "and message delivery. Publishes lifecycle events and "
                "responds to system queries."
            ),
            "attach_id":   f"{self.router_id}.0",
            "subtypes":    router_subtypes(),
            "author":      "Philip Braham",
            "notes":       router_notes(self.max_queue, self.write_timeout,
                                        self.max_msg_size, self.checks),
        }

        json_bytes = _json.dumps(cap).encode('utf-8') + b'\x00'

        buf = TLVBuffer()
        # Int(mtype=1) so the requester knows who responded
        buf.add(TLV(type_id=TLV_INT,
                    value=_struct.pack('!i', MType.UMM)))
        buf.add(TLV(type_id=TLV_STRING, value=json_bytes))

        resp = self._make_router_msg(0, UMMSubType.CAPABILITY_RESPONSE, buf,
                                     channel=int(Channel.META))
        await self._process_msg(resp, 0)

    async def _svc_version(self, msg: UMMMsg, from_attach: int) -> None:
        """
        Respond to a VersionRequest (UMMSubType.VERSION_REQUEST=53, or legacy -1).

        Response on (MType.UMM=1, UMMSubType.VERSION_RESPONSE=54), channel=1:
            Int(source_mtype=1)  MsgRef(msg_id)  Char(json_version)

        JSON format matches all other agents (VersionMixin):
            {"system": "1.2", "group": "1.0.0", "agent": "1.0.0", "build": "python"}
        """
        import json as _json, struct as _struct

        version_json = _json.dumps({
            "system": UMM_VERSION_STR.split()[2].lstrip('v') if ' ' in UMM_VERSION_STR else f"{VERSION_MAJOR}.{VERSION_MINOR}",
            "group":  f"{VERSION_MAJOR}.{VERSION_MINOR}.0",
            "agent":  f"{VERSION_MAJOR}.{VERSION_MINOR}.0",
            "build":  "python",
        })

        buf = TLVBuffer()
        # Int(source_mtype) — identifies the router
        buf.add(TLV(type_id=TLV_INT,
                    value=_struct.pack('!i', MType.UMM)))
        # MsgRef(msg_id) — correlates to the original request
        buf.add(TLV(type_id=16,   # TLV_MSGREF
                    value=_struct.pack('!III',
                                       msg.origin.router,
                                       msg.origin.id,
                                       msg.msg_id)))
        # Char(json)
        buf.add(TLV(type_id=TLV_STRING,
                    value=version_json.encode('utf-8') + b'\x00'))

        resp = self._make_router_msg(0, UMMSubType.VERSION_RESPONSE, buf,
                                     channel=msg.channel or int(Channel.APP))
        await self._process_msg(resp, 0)

    async def _svc_status(self, from_attach: int, reg_id: int = 0,
                          channel: int = 1) -> None:
        """
        Respond to a STATUS_REQUEST with the full subscription table as JSON.

        Response: mtype=1, subtype=STATUS_RESPONSE, Char(JSON)

        JSON structure:
        {
          "router_id": 1,
          "agents": [
            {
              "attach_id": 3,
              "name": "Timer",
              "agent_mtype": 2,
              "online": true,
              "subscriptions": [
                {"reg_id": 1, "mtype": 2, "subtype": 1, "match": ""}
              ]
            }
          ]
        }
        """
        import json as _json

        agents = []
        for aid, info in sorted(self._attaches.items()):
            if info.status == EAS_UNUSED:
                continue
            name = info.login.process_name if info.login else f"agent{aid}"
            subs = []
            for reg_id, entry in sorted(info.reg_list.items()):
                reg_mtype   = entry.msg.mtype
                reg_subtype = entry.msg.subtype
                match_str   = ""
                if entry.msg.tdata.value:
                    try:
                        from .core.tlv import decode_all
                        tlvs = decode_all(entry.msg.tdata.value)
                        match_str = " ".join(
                            f"Type{t.type_id}={t.value.hex()}"
                            for t in tlvs if t.value
                        )
                    except Exception:
                        pass
                subs.append({
                    "reg_id":  reg_id,
                    "channel": entry.channel,
                    "mtype":   reg_mtype,
                    "subtype": reg_subtype,
                    "match":   match_str,
                })
            agents.append({
                "attach_id":   aid,
                "name":        name,
                "agent_mtype": info.agent_mtype,
                "online":      info.is_online(),
                "subscriptions": subs,
            })

        data = {"router_id": self.router_id, "agents": agents}
        json_bytes = _json.dumps(data).encode() + b'\x00'

        buf = TLVBuffer()
        buf.add(TLV(type_id=TLV_STRING, value=json_bytes))
        resp = self._make_router_msg(0, UMMSubType.STATUS_RESPONSE, buf, channel=channel)
        await self._process_msg(resp, 0)

    @staticmethod
    def _tier(info) -> str:
        """A connection's tier: its tier fact, set by a link plug-in after a
        proof.  A link plug-in itself, on the link control socket (which only
        this router's own user can reach), is privileged — so a restrictive
        default never stops it reporting identities or its own events."""
        if info.via == VIA_LINK_CONTROL:
            return 'privileged'
        return info.facts.get('tier') or 'open'

    @classmethod
    def _msg_tier(cls, info, msg) -> str:
        """The tier a message is sent with: the connection's, lowered to the
        tier a bridge declared for the original sender (MsgFlag.RELAY_TIER),
        so a bridge cannot pass on others' messages with its own tier."""
        from .core.messages import relay_tier
        from .core.permissions import RANK
        tier = cls._tier(info)
        relayed = relay_tier(msg.flags)
        if relayed and RANK[relayed] < RANK[tier]:
            return relayed
        return tier

    def _is_trusted(self, attach_id: int) -> bool:
        """May this agent give privileged router commands (SystemShutdown)?

        With [permissions] in force, only a privileged identity may — the
        self-set TRUSTED attach flag no longer counts.  Without permissions,
        the TRUSTED flag, as before."""
        info = self._attaches.get(attach_id)
        if info is None:
            return False
        if self.permissions is not None:
            return self._tier(info) == 'privileged'
        return bool(info.attach_flags & AttachFlag.TRUSTED)

    def _protected_refusal(self, info, msg=None) -> Optional[str]:
        """Why this connection may not use the protected channel, or None if
        it may.  Only an identity proven through a link counts.  With *msg*,
        a message a bridge relays for an open sender is refused too."""
        if not self.protected:
            return ("this router lets nobody use it (UMM is in Open mode, or "
                    "[permissions] has no protected line)")
        name = info.facts.get('identity')
        if not name:
            return "this agent has not proved an identity"
        if name not in self.protected:
            return f"{name} is not on the protected line of [permissions]"
        if msg is not None and self._msg_tier(info, msg) == 'open':
            return "it was sent by an agent with no identity"
        return None

    def _protected_text(self, info) -> str:
        """The answer an agent is given when it attaches (PROTECTED_ACCESS)."""
        why = self._protected_refusal(info)
        return 'protected=yes' if why is None else f'protected=no, {why}'

    async def _deny_message(self, info: AttachInfo, attach_id: int, msg: UMMMsg,
                            protected_why: Optional[str] = None) -> None:
        """Refuse a message the sender's tier does not allow, or one on the
        protected channel (protected_why): SysDenied to the sender,
        MESSAGE_DENIED for any monitor.  Logged, rate-limited."""
        need = ('protected' if protected_why is not None
                else self.permissions.required(msg.mtype, msg.subtype))
        tier = self._msg_tier(info, msg)
        info.denied = getattr(info, 'denied', 0) + 1
        if info.denied <= 10 or info.denied % 100 == 0:
            name = info.login.process_name if info.login else f"agent{attach_id}"
            logger.warning("DENIED %s (attach %d, %s): mtype=%d subtype=%d needs %s [%d so far]",
                           name, attach_id, tier, msg.mtype, msg.subtype, need, info.denied)
            self._send_denied(attach_id,
                              f"message ({msg.mtype},{msg.subtype}) needs {need}; you are {tier}"
                              if protected_why is None else
                              f"message ({msg.mtype},{msg.subtype}) refused: channel "
                              f"{_PROTECTED} is protected, and {protected_why}")
        buf = TLVBuffer()
        buf.add(TLV(type_id=TLV_ATTID, value=struct.pack('!II', self.router_id, attach_id)))
        buf.add(TLV(type_id=TLV_INT, value=struct.pack('!i', msg.mtype)))
        buf.add(TLV(type_id=TLV_INT, value=struct.pack('!i', msg.subtype)))
        buf.add(TLV(type_id=TLV_STRING, value=need.encode() + b'\x00'))
        await self._process_msg(self._make_router_msg(0, UMMSubType.MESSAGE_DENIED, buf), 0)

    def _send_denied(self, to_attach: int, message: str) -> None:
        """Send a SYS_DENIED (103) message directly to one client."""
        buf = TLVBuffer()
        buf.add(TLV(type_id=TLV_STRING,
                    value=message.encode('utf-8') + b'\x00'))
        msg = self._make_router_msg(to_attach, UMMSubType.SYS_DENIED, buf)
        # To the refused agent only (as _send_error) — never to whoever
        # subscribes to (UMM, SYS_DENIED); monitors get MESSAGE_DENIED.
        asyncio.ensure_future(self._deliver(to_attach, msg))

    async def _svc_system_shutdown(self, msg: UMMMsg, from_attach: int) -> None:
        """
        Handle a SYSTEM_SHUTDOWN request (UMMSubType.SYSTEM_SHUTDOWN=59).

        Only trusted agents (AttachFlag.TRUSTED) may issue this command.
        Non-trusted requesters receive SYS_DENIED (103) and the request
        is silently dropped.

        Payload: Int(delay_seconds) [Char(message)]
            delay_seconds — 0 = immediate; positive = countdown in seconds.
            message       — optional human-readable reason string.

        Sequence:
          1. Validate trust.
          2. Broadcast SYSTEM_SHUTDOWN to all agents (same mtype=1, subtype=59)
             with the same payload so they can log/display the reason.
          3. Wait delay_seconds.
          4. Send SHUTDOWN (subtype=6) to every attached agent.
          5. Allow a brief grace period for agents to detach cleanly.
          6. Stop the router event loop.
        """
        import struct as _struct

        if not self._is_trusted(from_attach):
            logger.warning("SYSTEM_SHUTDOWN refused — attach_id=%d not trusted", from_attach)
            self._send_denied(from_attach, "System shutdown refused: not a trusted agent")
            return

        # Parse payload: Int(delay) [Char(message)]
        delay_secs = 0
        reason     = "System shutdown initiated"
        try:
            from .core.tlv import decode_all as _decode_all
            tlvs = list(_decode_all(msg.tdata.value))
            if tlvs and tlvs[0].type_id == TLV_INT:
                delay_secs = _struct.unpack('!i', tlvs[0].value)[0]
            if len(tlvs) >= 2 and tlvs[1].type_id == TLV_STRING:
                reason = tlvs[1].value.rstrip(b'\x00').decode('utf-8', errors='replace')
        except Exception:
            pass

        delay_secs = max(0, delay_secs)
        logger.warning("SYSTEM_SHUTDOWN in %ds: %s (requested by attach_id=%d)",
                       delay_secs, reason, from_attach)

        # Broadcast the shutdown notice to all agents (same payload passthrough)
        await self._process_msg(msg, 0)

        async def _do_shutdown():
            if delay_secs > 0:
                await asyncio.sleep(delay_secs)

            # Send SHUTDOWN (6) to every attached agent
            for aid in list(self._attaches.keys()):
                try:
                    buf = TLVBuffer()
                    buf.add(TLV(type_id=TLV_STRING,
                                value=reason.encode('utf-8') + b'\x00'))
                    shutdown_msg = self._make_router_msg(
                        aid, UMMSubType.SHUTDOWN, buf)
                    await self._process_msg(shutdown_msg, 0)
                except Exception as exc:
                    logger.warning("Shutdown send to attach_id=%d failed: %s", aid, exc)

            # Brief grace period for agents to detach cleanly
            await asyncio.sleep(1.0)

            logger.warning("SYSTEM_SHUTDOWN: stopping router event loop")
            loop = asyncio.get_event_loop()
            loop.stop()

        asyncio.ensure_future(_do_shutdown())

    async def _svc_match_query(self, msg: UMMMsg, from_attach: int) -> None:
        """
        Handle a MATCH_QUERY (UMM subtype 57) from a client.

        The client sends a hypothetical message — the mtype, subtype, and TLV
        payload it is *thinking about* publishing.  The router runs the full
        match logic (including any plugin delegations for Char TLVs) and
        replies with MATCH_RESULT (UMM subtype 58): a JSON list of every
        subscription that would have matched, together with the attach_id,
        reg_id, agent name, and agent mtype of the owner.

        Nothing is delivered to any subscriber.  The query message itself is
        still dispatched through the normal subscription system so monitors
        subscribed to (1, 22) can observe it — this is the standard mtype=1
        behaviour.

        Wire format of the request payload
        -----------------------------------
        The TData of the MATCH_QUERY message is a TLV_SUBSPEC whose value is:

            mtype   (4 bytes, NBO signed int)  — target mtype
            subtype (4 bytes, NBO signed int)  — target subtype
            <optional TLV payload bytes>        — content-match data

        This is identical to the layout used for REGISTER (subtype 4), so the
        same encoding path can be reused from the agent side.

        Wire format of the response (UMM, 23)
        --------------------------------------
        A single Char TLV containing a UTF-8 JSON string:

            {
              "query": {
                "mtype":   <int>,
                "subtype": <int>
              },
              "matches": [
                {
                  "attach_id":  <int>,
                  "reg_id":     <int>,
                  "agent_name": <str>,
                  "agent_mtype":<int>
                },
                ...
              ],
              "plugin_pending": <bool>   // true if result may be incomplete
                                         // because a plugin is not connected
            }

        Plugin interaction
        ------------------
        If the query payload contains TLV types owned by a connected plugin
        (e.g. Char strings handled by string_match.py), the router
        sends the plugin an asynchronous match_req exactly as it would for a
        real message.  Because the result is async, the synchronous portion
        (subscriptions with no plugin TLVs) is returned immediately in
        MATCH_RESULT with ``plugin_pending: false``.  The plugin result, when
        it arrives, is sent as a second MATCH_RESULT on the same correlation
        reg_id with ``plugin_pending: false``.

        If the query payload contains plugin TLV types but no plugin is
        currently connected, those subscriptions are evaluated using the
        built-in fallback (registry.match) and ``plugin_pending: false`` is
        set.  This matches the router's normal fallback behaviour.

        Correlation
        -----------
        The response is published through _process_msg so every agent
        subscribed to (UMM, MATCH_RESULT) receives it.  The ``reg_id`` field
        on the request is carried through to the response origin so the
        requesting agent can correlate responses to queries — identical to the
        ListAgents / StatusRequest pattern.
        """
        import json as _json

        # ── Decode the hypothetical message parameters ────────────────────────
        q_mtype   = 0
        q_subtype = 0
        q_payload = b''

        if msg.tdata.value:
            try:
                from .core.tlv import decode_all as _da
                for tlv in _da(msg.tdata.value):
                    if tlv.type_id == TLV_SUBSPEC and len(tlv.value) >= 8:
                        q_mtype, q_subtype = struct.unpack_from('!ii', tlv.value, 0)
                        q_payload = tlv.value[8:]
                        break
            except Exception as exc:
                logger.warning("MATCH_QUERY: could not decode payload: %s", exc)

        # ── Build a synthetic message to run through match logic ──────────────
        fake_msg = UMMMsg(
            version   = msg.version,
            attach_id = msg.attach_id,
            origin    = AttachId(router=self.router_id, id=from_attach),
            tm        = msg.tm,
            flags     = 0,
            reg_id    = 0,
            msg_id    = msg.msg_id,
            mtype     = q_mtype,
            subtype   = q_subtype,
            channel   = msg.channel,   # query on the same channel as the request
            tdata     = TLV(type_id=TLV_MSG, value=q_payload)
                        if q_payload else TLV(type_id=TLV_TERM),
        )

        # ── Split into sync matches and plugin-pending ────────────────────────
        if self._plugins:
            sync_entries, plugin_entries = self._lookup.find_candidates_split(
                fake_msg, set(self._plugins.keys()))
        else:
            sync_entries = self._lookup.find_matches(fake_msg)
            plugin_entries = []

        # ── Build sync result list ────────────────────────────────────────────
        def _entry_to_dict(entry: RegEntry) -> dict:
            info = self._attaches.get(entry.attach_id, None)
            name = (info.login.process_name
                    if info and info.login else f"agent{entry.attach_id}")
            mtype = info.agent_mtype if info else 0
            return {
                "attach_id":   entry.attach_id,
                "reg_id":      entry.reg_id,
                "agent_name":  name,
                "agent_mtype": mtype,
            }

        sync_matches = [_entry_to_dict(e) for e in sync_entries
                        if e.attach_id != from_attach or
                        not (e.flags & RequestFlag.DONT_SEND_SELF)]

        # ── Send the sync result immediately ─────────────────────────────────
        await self._send_match_result(
            from_attach  = from_attach,
            req_msg_id   = msg.msg_id,
            q_mtype      = q_mtype,
            q_subtype    = q_subtype,
            matches      = sync_matches,
            plugin_pending = bool(plugin_entries),
            channel        = msg.channel or 1,
        )

        # ── Dispatch plugin match if needed ───────────────────────────────────
        if plugin_entries:
            req_id = self._plugin_req_counter
            self._plugin_req_counter += 1
            self._plugin_reqs[req_id] = _PendingPluginReq(
                msg            = fake_msg,
                from_attach    = from_attach,
                entries        = plugin_entries,
                sync_delivered = 0,
                needs_confirm  = False,
                dry_run        = True,
                dry_run_req_msg_id = msg.msg_id,
                dry_run_q_mtype    = q_mtype,
                dry_run_q_subtype  = q_subtype,
                dry_run_channel    = msg.channel or 1,
            )
            msg_tlvs_hex = q_payload.hex() if q_payload else ''
            by_plugin: Dict[int, Tuple[_PluginConn, List[int]]] = {}
            for entry in plugin_entries:
                tdata = entry.msg.tdata
                if tdata.value:
                    try:
                        for tlv in decode_all(tdata.value):
                            plugin = self._plugins.get(tlv.type_id)
                            if plugin:
                                pid = id(plugin)
                                if pid not in by_plugin:
                                    by_plugin[pid] = (plugin, [])
                                by_plugin[pid][1].append(self._plugin_key(entry.attach_id, entry.reg_id))
                                break
                    except Exception:
                        pass
            self._plugin_reqs[req_id].waiting = max(1, len(by_plugin))
            if not by_plugin:
                await self._on_plugin_match_resp({'req_id': req_id, 'results': []})
            for plugin, reg_ids in by_plugin.values():
                try:
                    await plugin.send({
                        'msg':      'match_req',
                        'req_id':   req_id,
                        'msg_tlvs': msg_tlvs_hex,
                        'reg_ids':  reg_ids,
                    })
                except Exception as exc:
                    logger.warning("MATCH_QUERY: plugin send error: %s", exc)
                    await self._on_plugin_match_resp({'req_id': req_id, 'results': []})

    async def _send_match_result(self,
                                  from_attach: int,
                                  req_msg_id: int,
                                  q_mtype: int,
                                  q_subtype: int,
                                  matches: list,
                                  plugin_pending: bool,
                                  channel: int = 1) -> None:
        """Send a MATCH_RESULT (UMM, 23) back through _process_msg."""
        import json as _json
        data = {
            "query":          {"mtype": q_mtype, "subtype": q_subtype},
            "matches":        matches,
            "plugin_pending": plugin_pending,
        }
        json_bytes = _json.dumps(data).encode() + b'\x00'
        buf = TLVBuffer()
        buf.add(TLV(type_id=TLV_STRING, value=json_bytes))
        resp = self._make_router_msg(from_attach,
                                     UMMSubType.MATCH_RESULT, buf, channel=channel)
        # Stamp req_msg_id so the agent can correlate using MsgRef matching
        resp.msg_id = req_msg_id
        await self._process_msg(resp, 0)

    async def _svc_list_agents(self, from_attach: int,
                                req_reg_id: int = 0, channel: int = 1) -> None:
        """
        Respond to a LIST_AGENTS request.

        The response is published on (UMM, LIST_AGENTS_RESPONSE) and routed
        through _process_msg so the subscription lookup stamps the correct
        reg_id for each subscriber.  Any agent subscribed to (UMM, 111)
        receives it — not just the requester.
        """
        import json as _json

        # Router appears first as a synthetic entry (attach_id=0)
        agents = [{
            "attach_id": 0,
            "name":      self.name,
            "mtype":     int(MType.UMM),
            "online":    True,
        }]
        for aid, info in sorted(self._attaches.items()):
            if info.status == EAS_UNUSED:
                continue
            if not info.is_online():
                continue
            name = info.login.process_name if info.login else f"agent{aid}"
            agents.append({
                "attach_id": aid,
                "name":      name,
                "mtype":     info.agent_mtype,
                "online":    True,
                "via":       info.via,
                "facts":     dict(info.facts),
            })

        data = {
            "router_id":   self.router_id,
            "router_name": self.name,
            "agents":      agents,
        }
        json_bytes = _json.dumps(data).encode() + b'\x00'

        buf = TLVBuffer()
        buf.add(TLV(type_id=TLV_STRING, value=json_bytes))
        # Route through _process_msg so the subscription lookup assigns the
        # correct reg_id for each subscriber — direct _deliver bypasses this.
        resp = self._make_router_msg(0, UMMSubType.LIST_AGENTS_RESPONSE, buf, channel=channel)
        await self._process_msg(resp, 0)

    async def _svc_attach_facts(self, msg: UMMMsg, from_attach: int) -> None:
        """
        ATTACH_FACTS (UMM, 116): a link plug-in records facts about a device.

        Payload: AttId(device) then Char("key=value") per fact.  Accepted only
        from a connection on the link control socket, and only about a device
        that arrived on the link socket — so neither an ordinary agent nor a
        relayed device can set facts.  Each key replaces any earlier value; an
        empty value removes the key.  Announced as AGENT_FACTS (UMM, 117).
        """
        sender = self._attaches.get(from_attach)
        if sender is None or sender.via != VIA_LINK_CONTROL:
            logger.warning("ATTACH_FACTS from attach %d refused: not a link plug-in "
                           "(only the link control socket may set facts)", from_attach)
            self._send_denied(from_attach,
                              "AttachFacts is accepted only from a link plug-in")
            return
        tlvs = decode_all(msg.tdata.value) if msg.tdata and msg.tdata.value else []
        target = None
        facts: Dict[str, str] = {}
        for t in tlvs:
            if t.type_id == TLV_ATTID and len(t.value) >= 8 and target is None:
                target = struct.unpack('!II', t.value[:8])[1]
            elif t.type_id == TLV_STRING:
                text = t.value.rstrip(b'\x00').decode('utf-8', 'replace')
                key, sep, value = text.partition('=')
                if sep and key.strip():
                    facts[key.strip()] = value.strip()
        info = self._attaches.get(target) if target is not None else None
        if info is None or info.status == EAS_UNUSED or info.via != VIA_LINK:
            logger.warning("ATTACH_FACTS from attach %d refused: attach %s did not "
                           "arrive through a link plug-in", from_attach, target)
            self._send_denied(from_attach,
                              f"attach {target} did not arrive through a link plug-in")
            return
        was = self._protected_text(info)
        for key, value in facts.items():
            if value:
                info.facts[key] = value
            else:
                info.facts.pop(key, None)
        if info.attached and self._protected_text(info) != was:
            # Told at attach, and it has changed since
            note = TLVBuffer()
            note.add(TLV(type_id=TLV_STRING,
                         value=self._protected_text(info).encode() + b'\x00'))
            await self._deliver(target, self._make_router_msg(
                target, UMMSubType.PROTECTED_ACCESS, note))
        logger.info("Facts for attach %d: %s", target,
                    ', '.join(f"{k}={v}" for k, v in sorted(info.facts.items())))
        buf = TLVBuffer()
        buf.add(TLV(type_id=TLV_ATTID, value=struct.pack('!II', self.router_id, target)))
        for k, v in sorted(info.facts.items()):
            buf.add(TLV(type_id=TLV_STRING, value=f"{k}={v}".encode('utf-8') + b'\x00'))
        await self._process_msg(self._make_router_msg(0, UMMSubType.AGENT_FACTS, buf), 0)

    async def _svc_list_types(self, from_attach: int, channel: int = 1) -> None:
        """
        Respond to a LIST_TYPES request (UMM subtype 112).

        Returns all TLV types currently registered in the router's type
        registry, together with their match operators.  The response is
        published on (UMM, LIST_TYPES_RESPONSE) and routed through
        _process_msg so any agent subscribed to (UMM, 113) receives it.

        Response payload: Char(json)  — see DESIGN_NOTES.md §3 for schema.
        """
        import json as _json

        types = self._registry.directory_entries()
        json_bytes = _json.dumps({"types": types}).encode() + b'\x00'
        buf = TLVBuffer()
        buf.add(TLV(type_id=TLV_STRING, value=json_bytes))
        resp = self._make_router_msg(0, UMMSubType.LIST_TYPES_RESPONSE, buf, channel=channel)
        await self._process_msg(resp, 0)

    async def _svc_list_subs(self, from_attach: int,
                             msg: Optional[UMMMsg] = None) -> None:
        """
        Respond to a LIST_SUBS request (UMM subtype 114).

        Returns all current subscriptions across all attached agents, or —
        if the request carries an ``Int(attach_id)`` — only that agent's.  A
        filtered response echoes the filter as a top-level ``"attach_id"`` so
        any listener can tell which question it answers.  (A router that
        predates the filter ignores the payload and returns everything, so
        consumers should filter the reply themselves as well.)
        The response is published on (UMM, LIST_SUBS_RESPONSE) and routed
        through _process_msg so any agent subscribed to (UMM, 115) receives it.

        Response payload: Char(json) with schema::

            {
              "router_id": <int>,
              "subscriptions": [
                {
                  "reg_id":     <int>,
                  "attach_id":  <int>,
                  "agent_name": <str>,
                  "agent_mtype":<int>,
                  "channel":    <int>,
                  "mtype":      <int>,
                  "subtype":    <int>,
                  "match_hex":  <str>   # hex-encoded raw match TLV bytes; "" if none
                },
                ...
              ],
              "attach_id": <int>        # present only when the request was filtered
            }

        The ``match_hex`` field carries the raw match TLV bytes exactly as
        the agent supplied them, so a bridge or other consumer can re-register
        the subscription verbatim using the same parse path as a live REGISTER
        event (``parse_register_msg`` / ``strip_router_id_tlv``).
        """
        import json as _json

        only: Optional[int] = None
        if msg is not None and msg.tdata.value:
            try:
                for tlv in decode_all(msg.tdata.value):
                    if tlv.type_id == TLV_INT and len(tlv.value) >= 4:
                        only = struct.unpack('!i', tlv.value[:4])[0]
                        break
            except Exception:
                pass

        subs = []
        for aid, info in sorted(self._attaches.items()):
            if info.status == EAS_UNUSED:
                continue
            if only is not None and aid != only:
                continue
            name = info.login.process_name if info.login else f"agent{aid}"
            for reg_id, entry in sorted(info.reg_list.items()):
                match_bytes = (entry.msg.tdata.value
                               if entry.msg.tdata.type_id == TLV_MSG
                               else b'')
                subs.append({
                    "reg_id":      reg_id,
                    "attach_id":   aid,
                    "agent_name":  name,
                    "agent_mtype": info.agent_mtype,
                    "channel":     entry.channel,
                    "mtype":       entry.msg.mtype,
                    "subtype":     entry.msg.subtype,
                    "match_hex":   match_bytes.hex(),
                })

        data = {"router_id": self.router_id, "subscriptions": subs}
        if only is not None:
            data["attach_id"] = only
        json_bytes = _json.dumps(data).encode() + b'\x00'
        buf = TLVBuffer()
        buf.add(TLV(type_id=TLV_JSON, value=json_bytes))
        # Reply on the channel the question came on (APP, or BRIDGE)
        channel = msg.channel if msg is not None and msg.channel else 1
        resp = self._make_router_msg(0, UMMSubType.LIST_SUBS_RESPONSE, buf, channel=channel)
        await self._process_msg(resp, 0)

    async def _svc_attach(self, msg: UMMMsg, from_attach: int) -> None:
        info = self._attaches.get(from_attach)
        if info is None:
            await self._send_error(from_attach, "Unknown attach id")
            return
        if info.attached:
            # A connection attaches once.  A repeat would reset its flags and
            # publish a spurious AGENT_ATTACHED; ignore it.
            logger.warning("Client %d sent ATTACH again — ignored", from_attach)
            return

        # The version, A.B.C: A is the message format (the 'C' byte — a
        # different format cannot even be read, so the read loop has already
        # refused it); B and C are major and minor changes, which attach.  A
        # different B is reported to the agent, a different C only logged.
        v = msg.version
        if v.major != VERSION_MAJOR:
            text = (f"this router speaks UMM {VERSION_MAJOR}.{VERSION_MINOR}, you speak "
                    f"{v.major}.{v.minor}: messages new in either may not be understood")
            logger.warning("Client %d: %s", from_attach, text)
            await self._send_info(from_attach, text)
        elif v.minor != VERSION_MINOR:
            logger.info("Client %d speaks UMM %d.%d (this router %d.%d)",
                        from_attach, v.major, v.minor, VERSION_MAJOR, VERSION_MINOR)
        info.attached = True

        info.attach_flags = msg.flags

        # Decode TLVs from TData: LogId(15) and optional Int(2) agent_mtype
        if msg.tdata.value:
            tlvs = decode_all(msg.tdata.value)
            for tlv in tlvs:
                if tlv.type_id == 15:   # TLV_LOGID
                    handler = self._registry.get_by_id(15)
                    if handler:
                        parts = handler.unpack(tlv.value)
                        info.login = LogId(*parts)
                elif tlv.type_id == TLV_INT and len(tlv.value) >= 4:
                    info.agent_mtype = struct.unpack('!i', tlv.value[:4])[0]

        # Check for permanent re-attach.
        # If this is a returning permanent agent (same process name, old slot
        # still offline), migrate the new TCP connection back onto the old slot
        # so queued messages and retained subscriptions are preserved.
        flag = AttachConfFlag.NORMAL
        if info.attach_flags & AttachFlag.PERM_KEEP_CONN:
            process_name = info.login.process_name if info.login else ''
            old_id = None
            if process_name:
                for aid, ainfo in self._attaches.items():
                    if (aid != from_attach
                            and ainfo.is_permanent()
                            and (ainfo.status & EAS_OFFLINE)
                            and ainfo.login
                            and ainfo.login.process_name == process_name
                            # its place is for the same identity only
                            and ainfo.facts.get('identity') == info.facts.get('identity')):
                        old_id = aid
                        break

            if old_id is not None:
                # Re-attach: migrate writer onto the old slot, free temp slot.
                old_info = self._attaches[old_id]
                old_info.writer       = info.writer
                old_info.out_conn     = info.out_conn
                if old_info.out_conn is not None:
                    old_info.out_conn.attach_id = old_id
                info.out_conn         = None
                old_info.attach_flags = info.attach_flags
                old_info.login        = info.login
                old_info.agent_mtype  = info.agent_mtype
                # what is known of this connection, not of the last one
                old_info.via          = info.via
                old_info.facts        = dict(info.facts)
                old_info.status       = EAS_INUSE | EAS_RUNNING | EAS_REATTACH
                old_info.attached     = True
                # Release the temporary slot that _alloc_attach created.
                self._attaches[from_attach].status = EAS_UNUSED
                self._attaches[from_attach].writer = None
                from_attach = old_id
                info        = old_info
                flag        = AttachConfFlag.PERM_REATT
                logger.info("Permanent re-attach: process=%r reinstated as "
                            "attach=%d (%d queued messages)",
                            process_name, old_id, len(old_info.queue))
            else:
                flag        = AttachConfFlag.PERM_NEW
                info.status = EAS_INUSE | EAS_RUNNING

        await self._send_attach_confirm(from_attach, flag)
        logger.info("Attach confirmed: id=%d login=%s flags=0x%x",
                    from_attach,
                    info.login.process_name if info.login else 'anon',
                    info.attach_flags)
        self._rdebug(int(DebugLevel.INFO),
                     f"Attach: id={from_attach} "
                     f"name={info.login.process_name if info.login else 'anon'} "
                     f"mtype={info.agent_mtype}")

        # Flush queued messages immediately after ATTACH_CONFIRM so the agent
        # receives them before any new traffic arrives.  On PERM_NEW there is
        # nothing to flush; on PERM_REATT we flush the offline queue.
        if flag == AttachConfFlag.PERM_REATT:
            await self._flush_queue(from_attach)

        # Publish the appropriate lifecycle event.
        lifecycle = (UMMSubType.AGENT_REATTACHED
                     if flag == AttachConfFlag.PERM_REATT
                     else UMMSubType.AGENT_ATTACHED)
        await self._publish_lifecycle(lifecycle, from_attach)

    async def _svc_detach(self, msg: UMMMsg, from_attach: int) -> None:
        info = self._attaches.get(from_attach)
        if info:
            info.status |= EAS_DETACHED
            self._rdebug(int(DebugLevel.INFO),
                         f"Detach: id={from_attach} "
                         f"name={info.login.process_name if info.login else 'anon'}")
            # Publish lifecycle so supervisor (and any other listener) sees the
            # clean detach — without this, clean shutdowns are invisible.
            await self._publish_lifecycle(UMMSubType.AGENT_DETACHED, from_attach)
        await self._handle_disconnect(from_attach)

    async def _svc_register(self, msg: UMMMsg, from_attach: int) -> None:
        info = self._attaches.get(from_attach)
        if info is None:
            return
        logger.info("_svc_register: attach=%d reg=%d ch=%d",
                    from_attach, msg.reg_id, msg.channel)

        # Skip re-registrations on re-attach (we already have them)
        if info.status & EAS_REATTACH:
            logger.info("_svc_register: skipping re-attach reg attach=%d reg=%d",
                        from_attach, msg.reg_id)
            if msg.flags & RequestFlag.LAST_REQUEST:
                await self._flush_queue(from_attach)
            return

        if msg.reg_id <= 0 or msg.reg_id >= MAX_REGISTRATION:
            logger.info("_svc_register: invalid reg_id=%d attach=%d",
                        msg.reg_id, from_attach)
            await self._send_error(from_attach,
                f"Invalid reg_id {msg.reg_id}")
            return

        # Extract the UMMReg from TData.
        # TData contains a TLV_MSG whose value is:
        #   mtype(4,NBO) + subtype(4,NBO) + match_tlv_bytes
        # The subscription channel comes from the message header (msg.channel).
        sub_mtype   = 0
        sub_subtype = 0
        sub_channel = msg.channel   # ← header field, set by agent _async_register
        match_bytes = b''

        if msg.tdata.value:
            try:
                from .core.tlv import decode_all as _da
                for tlv in _da(msg.tdata.value):
                    if tlv.type_id == TLV_SUBSPEC and len(tlv.value) >= 8:
                        sub_mtype, sub_subtype = struct.unpack_from(
                            '!ii', tlv.value, 0)
                        match_bytes = tlv.value[8:]
                        break
            except Exception as exc:
                logger.warning("Could not parse registration TData: %s", exc)

        # Build a synthetic UMMMsg to store as the subscription record.
        # This carries the subscription mtype/subtype and match criteria.
        sub_msg = UMMMsg(
            version   = msg.version,
            attach_id = msg.attach_id,
            origin    = msg.origin,
            tm        = msg.tm,
            flags     = msg.flags,
            reg_id    = msg.reg_id,
            msg_id    = msg.msg_id,
            mtype     = sub_mtype,
            subtype   = sub_subtype,
            channel   = sub_channel,
            tdata     = TLV(type_id=TLV_MSG, value=match_bytes)
                        if match_bytes else TLV(type_id=TLV_TERM),
        )

        # A REGISTER repeating a registration number this agent already holds
        # is a re-send — a permanent agent re-attaching sends its
        # registrations again — and is ignored if unchanged, or replaces the
        # old one if its criteria differ.  A *new* number is always a
        # subscription of its own, even if another of the agent's has the
        # same criteria: each gets its own copy of every matching message,
        # so two parts of one agent can subscribe alike without one silently
        # losing out.
        existing = info.reg_list.get(msg.reg_id)
        if existing is not None:
            ex_msg = existing.msg
            ex_match = ex_msg.tdata.value if ex_msg.tdata.type_id == TLV_MSG else b''
            if (existing.channel == sub_channel and
                    ex_msg.mtype == sub_mtype and
                    ex_msg.subtype == sub_subtype and
                    ex_match == match_bytes):
                logger.info("_svc_register: re-sent registration ignored attach=%d reg=%d",
                            from_attach, msg.reg_id)
                if msg.flags & RequestFlag.LAST_REQUEST:
                    await self._flush_queue(from_attach)
                return
            self._lookup.remove(from_attach, msg.reg_id)       # same number, new criteria
            del info.reg_list[msg.reg_id]

        entry = RegEntry(
            reg_id    = msg.reg_id,
            attach_id = from_attach,
            msg       = sub_msg,
            flags     = msg.flags,
            channel   = sub_channel,
        )
        self._lookup.add(entry)
        info.reg_list[msg.reg_id] = entry
        logger.info("Subscription stored: attach=%d reg=%d ch=%d mtype=%d subtype=%d",
                    from_attach, msg.reg_id, sub_channel, sub_mtype, sub_subtype)
        self._rdebug(int(DebugLevel.DEBUG),
                     f"Register: attach={from_attach} reg={msg.reg_id} "
                     f"ch={sub_channel} mtype={sub_mtype} subtype={sub_subtype}")

        # Notify plugin if this subscription has plugin-owned match TLVs
        if self._plugins and match_bytes:
            await self._notify_plugin_sub_add(msg.reg_id, entry)

        if msg.flags & RequestFlag.LAST_REQUEST:
            await self._flush_queue(from_attach)

    async def _svc_unregister(self, msg: UMMMsg, from_attach: int) -> None:
        removed = self._lookup.remove(from_attach, msg.reg_id)
        info = self._attaches.get(from_attach)
        if info and msg.reg_id in info.reg_list:
            del info.reg_list[msg.reg_id]
            if self._plugins:
                await self._notify_plugin_sub_remove(
                    [self._plugin_key(from_attach, msg.reg_id)])
        if not removed:
            await self._send_error(from_attach,
                f"No registration {msg.reg_id} to remove")

    # ── delivery ──────────────────────────────────────────────────────────────

    async def _deliver(self, attach_id: int, msg: UMMMsg) -> None:
        """Queue *msg* for the client identified by *attach_id*.

        Never waits on the network: the message is appended to the client's
        outbound queue and written by that client's own writer task.  (Kept
        ``async`` so existing ``await self._deliver(...)`` call sites and any
        subclasses keep working.)
        """
        info = self._attaches.get(attach_id)
        if info is None:
            return

        wire = msg.encode()
        conn = info.out_conn

        if info.is_online() and conn is not None and not conn.closed:
            if self._enqueue(info, conn, wire):
                self._update_accounts(attach_id, msg.mtype, msg.subtype)
        elif info.is_permanent() and (info.status & EAS_OFFLINE):
            info.queue.append(wire)
            self._trim_offline(info)
            logger.debug("Queued msg for offline permanent client %d", attach_id)

    def _trim_offline(self, info: AttachInfo) -> None:
        """Keep a permanent agent's offline queue within max_offline_queue,
        discarding the oldest messages."""
        excess = len(info.queue) - self.max_offline_queue
        if excess <= 0:
            return
        del info.queue[:excess]
        before = info.offline_dropped
        info.offline_dropped += excess
        if before == 0 or before // 1000 != info.offline_dropped // 1000:
            name = info.login.process_name if info.login else 'anon'
            logger.warning(
                "Offline queue for client %d (%s) full — %d oldest message(s) "
                "discarded so far (limit %d)", info.attach_id, name,
                info.offline_dropped, self.max_offline_queue)

    def _enqueue(self, info: AttachInfo, conn: _ClientConn,
                 wire: bytes) -> bool:
        """Append *wire* to *conn*'s outbound queue, applying the overflow
        policy.  Returns True if the message was accepted."""
        if len(conn.queue) >= self.max_queue:
            name = info.login.process_name if info.login else 'anon'
            if info.attach_flags & AttachFlag.MONITOR:
                # Monitors (parser, dashboards) would rather see recent traffic
                # than be cut off: discard the oldest waiting message.
                conn.queue.popleft()
                conn.dropped += 1
                if conn.dropped == 1 or conn.dropped % 1000 == 0:
                    logger.warning(
                        "Client %d (%s) is not keeping up — %d message(s) "
                        "dropped so far (MONITOR, queue limit %d)",
                        conn.attach_id, name, conn.dropped, self.max_queue)
            else:
                self._abort_conn(
                    conn, f"outbound queue full ({self.max_queue} messages)")
                if info.is_permanent():
                    info.queue.append(wire)   # after the backlog moved by abort
                    self._trim_offline(info)
                    return True
                return False
        conn.queue.append(wire)
        conn.wakeup.set()
        return True

    async def _writer_loop(self, conn: _ClientConn) -> None:
        """Drain one connection's outbound queue to its socket.

        This is the only place the router waits for a client to read.  Writes
        are batched (up to ~64 KB per drain) for throughput.  If a drain does
        not complete within ``write_timeout`` the client is treated as hung and
        disconnected.
        """
        writer = conn.writer
        try:
            while True:
                while not conn.queue and not conn.closed:
                    conn.wakeup.clear()
                    await conn.wakeup.wait()
                if conn.closed:
                    return

                batch: List[bytes] = []
                size = 0
                while conn.queue and size < _WRITE_BATCH_BYTES:
                    wire = conn.queue.popleft()
                    batch.append(wire)
                    size += len(wire)
                writer.writelines(batch)

                if self.write_timeout > 0:
                    await asyncio.wait_for(writer.drain(), self.write_timeout)
                else:
                    await writer.drain()
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            self._abort_conn(conn, f"no data read for {self.write_timeout:g}s "
                                   f"(write timeout)")
        except Exception as exc:
            # Peer reset / broken pipe.  The read loop will see the same
            # failure and run the normal disconnect handling.
            logger.info("Write to client %d failed: %s", conn.attach_id, exc)
            self._abort_conn(conn, None)

    def _abort_conn(self, conn: _ClientConn, reason: Optional[str]) -> None:
        """Drop a client connection from the write side.

        Closing the transport makes the client's read loop end, which runs the
        usual disconnect path (_handle_client → _handle_disconnect) — lifecycle
        event, subscription cleanup or offline retention for permanent agents.

        For a permanent agent the unsent backlog moves to its offline queue
        now, so messages delivered before the read loop notices are queued
        rather than lost.  Messages already handed to the transport (at most
        one batch) are lost with the connection.
        """
        if conn.closed:
            return
        info = self._attaches.get(conn.attach_id)
        if reason:
            name = info.login.process_name if info and info.login else 'anon'
            logger.warning("Disconnecting client %d (%s): %s",
                           conn.attach_id, name, reason)
            self._rdebug(int(DebugLevel.WARN),
                         f"Disconnecting client {conn.attach_id} ({name}): {reason}")
        if info is not None and info.out_conn is conn and info.is_permanent():
            info.queue[:0] = list(conn.queue)
            self._trim_offline(info)
            info.status |= EAS_OFFLINE
        conn.queue.clear()
        conn.close()
        try:
            conn.writer.transport.abort()
        except Exception:
            pass

    async def _flush_queue(self, attach_id: int) -> None:
        """Hand a re-attaching permanent client its offline backlog.

        Called straight after ATTACH_CONFIRM is queued, with no await in
        between, so appending keeps the order INIT → ATTACH_CONFIRM → backlog
        → new traffic.  Bypasses max_queue (the backlog is bounded by what was
        queued while offline).
        """
        info = self._attaches.get(attach_id)
        if info is None:
            return
        conn = info.out_conn
        if info.queue and conn is not None and not conn.closed:
            logger.info("Flushing %d queued messages to client %d",
                        len(info.queue), attach_id)
            if info.offline_dropped:
                logger.warning("Client %d re-attached; %d older message(s) were "
                               "discarded while it was offline",
                               attach_id, info.offline_dropped)
            conn.queue.extend(info.queue)
            conn.wakeup.set()
            info.queue = []
            info.offline_dropped = 0
        if conn is not None and not conn.closed:
            info.status &= ~(EAS_OFFLINE | EAS_REATTACH)

    # ── router-originated messages ────────────────────────────────────────────

    async def _send_init(self, attach_id: int) -> None:
        """Send MTUMMInit so the client learns its attach ID."""
        buf = TLVBuffer()
        # Pack attach ID as a raw 8-byte TLV
        buf.add(TLV(type_id=12,   # TLV_ATTID
                    value=struct.pack("!II", self.router_id, attach_id)))
        msg = self._make_router_msg(attach_id, UMMSubType.INIT, buf)
        await self._deliver(attach_id, msg)

    async def _send_attach_confirm(self, attach_id: int,
                                    flag: AttachConfFlag) -> None:
        buf = TLVBuffer()
        buf.add(TLV(type_id=12,
                    value=struct.pack("!II", self.router_id, attach_id)))
        buf.add(TLV(type_id=TLV_INT,
                    value=struct.pack("!i", int(flag))))
        buf.add(TLV(type_id=TLV_STRING,
                    value=self._protected_text(self._attaches[attach_id]).encode() + b'\x00'))
        msg = self._make_router_msg(attach_id, UMMSubType.ATTACH_CONFIRM, buf)
        msg.flags = int(flag)
        await self._deliver(attach_id, msg)

    async def _send_error(self, attach_id: int, text: str) -> None:
        buf = TLVBuffer()
        buf.add(TLV(type_id=TLV_STRING,
                    value=text.encode('utf-8') + b'\x00'))
        msg = self._make_router_msg(attach_id, UMMSubType.SYS_ERROR, buf)
        await self._deliver(attach_id, msg)
        logger.warning("Sent error to %d: %s", attach_id, text)

    async def _send_info(self, attach_id: int, text: str) -> None:
        buf = TLVBuffer()
        buf.add(TLV(type_id=TLV_STRING,
                    value=text.encode('utf-8') + b'\x00'))
        msg = self._make_router_msg(attach_id, UMMSubType.SYS_INFO, buf)
        await self._deliver(attach_id, msg)

    # ── match plugin ──────────────────────────────────────────────────────────

    async def _handle_plugin_client(self,
                                     reader: asyncio.StreamReader,
                                     writer: asyncio.StreamWriter) -> None:
        """Handle an incoming plugin connection on the plugin port."""
        addr = writer.get_extra_info('peername')
        logger.info("Plugin client connected from %s", addr)

        # First message must be a register
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=10.0)
        except asyncio.TimeoutError:
            logger.warning("Plugin did not send register within 10s – closing")
            writer.close()
            return

        try:
            reg_msg = json.loads(line)
        except json.JSONDecodeError:
            logger.warning("Plugin sent invalid JSON on connect – closing")
            writer.close()
            return

        if reg_msg.get('msg') != 'register':
            logger.warning("Plugin first message was not 'register' – closing")
            writer.close()
            return

        type_ids: List[int] = reg_msg.get('type_ids', [])
        name: str           = reg_msg.get('name', 'unknown')
        conn = _PluginConn(name, type_ids, writer)

        # Register type IDs (last writer wins if conflict)
        for tid in type_ids:
            if tid in self._plugins:
                logger.warning("type_id %d already owned by plugin '%s' – overriding",
                               tid, self._plugins[tid].name)
            self._plugins[tid] = conn
        logger.info("Match plugin '%s' registered for type IDs %s", name, type_ids)

        # Replay all existing subscriptions that use this plugin's types
        # (agents may have registered before the plugin connected)
        plugin_set = set(type_ids)
        for attach_info in self._attaches.values():
            for reg_id, entry in attach_info.reg_list.items():
                if self._entry_uses_plugin(entry, plugin_set):
                    await conn.send({
                        'msg':      'sub_add',
                        'reg_id':   self._plugin_key(attach_info.attach_id, reg_id),
                        'sub_tlvs': (entry.msg.tdata.value.hex()
                                     if entry.msg.tdata.value else ''),
                    })

        # Read responses from plugin
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    resp = json.loads(line)
                    await self._on_plugin_message(resp)
                except json.JSONDecodeError as exc:
                    logger.warning("Bad JSON from plugin '%s': %s", name, exc)
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        except Exception as exc:
            logger.exception("Error reading from plugin '%s': %s", name, exc)
        finally:
            for tid in list(self._plugins.keys()):
                if self._plugins[tid] is conn:
                    del self._plugins[tid]
            conn.close()
            logger.info("Match plugin '%s' disconnected – falling back to internal match",
                        name)

    @staticmethod
    def _plugin_key(attach_id: int, reg_id: int) -> int:
        """A subscription's id as the match plugins know it.  Each agent
        numbers its own subscriptions, so the agent's reg id alone would mix
        up two agents' criteria."""
        return attach_id * MAX_REGISTRATION + reg_id

    @staticmethod
    def _entry_uses_plugin(entry: 'RegEntry', plugin_type_ids: Set[int]) -> bool:
        """Return True if *entry*'s match criteria contain any plugin-owned TLV type."""
        tdata = entry.msg.tdata
        if tdata.type_id == TLV_TERM or not tdata.value:
            return False
        try:
            for tlv in decode_all(tdata.value):
                if tlv.type_id in plugin_type_ids:
                    return True
        except Exception:
            pass
        return False

    async def _notify_plugin_sub_add(self, reg_id: int,
                                      entry: 'RegEntry') -> None:
        """Tell the appropriate plugin(s) about a new subscription."""
        tdata = entry.msg.tdata
        if tdata.type_id == TLV_TERM or not tdata.value:
            return
        # Find which plugins care about this entry's TLV types
        seen: set = set()
        try:
            for tlv in decode_all(tdata.value):
                plugin = self._plugins.get(tlv.type_id)
                if plugin and id(plugin) not in seen:
                    seen.add(id(plugin))
                    await plugin.send({
                        'msg':      'sub_add',
                        'reg_id':   self._plugin_key(entry.attach_id, reg_id),
                        'sub_tlvs': tdata.value.hex(),
                    })
        except Exception as exc:
            logger.warning("Error notifying plugin of sub_add: %s", exc)

    async def _notify_plugin_sub_remove(self, reg_ids: List[int]) -> None:
        """Tell all plugins to discard the given subscription reg_ids."""
        # Broadcast to all distinct plugin connections
        seen: set = set()
        for conn in self._plugins.values():
            if id(conn) not in seen:
                seen.add(id(conn))
                try:
                    await conn.send({'msg': 'sub_remove', 'reg_ids': reg_ids})
                except Exception as exc:
                    logger.warning("Error notifying plugin of sub_remove: %s", exc)

    # ── bridge subscription notification ──────────────────────────────────────

    async def _dispatch_plugin_match(self,
                                      msg: UMMMsg,
                                      from_attach: int,
                                      plugin_entries: List['RegEntry'],
                                      sync_delivered: int,
                                      needs_confirm: bool,
                                      delivered_to: Optional[List[int]] = None) -> None:
        """Send a match_req to the plugin(s) and store the pending delivery."""
        req_id = self._plugin_req_counter
        self._plugin_req_counter += 1

        # Store a snapshot (msg is mutated by delivery stamping)
        self._plugin_reqs[req_id] = _PendingPluginReq(
            msg            = copy.copy(msg),
            from_attach    = from_attach,
            entries        = plugin_entries,
            sync_delivered = sync_delivered,
            needs_confirm  = needs_confirm,
            delivered_to   = list(delivered_to or []),
        )

        msg_tlvs_hex = msg.tdata.value.hex() if msg.tdata.value else ''

        # Group entries by their plugin connection (usually just one)
        by_plugin: Dict[int, Tuple[_PluginConn, List[int]]] = {}
        for entry in plugin_entries:
            # Find the plugin that handles the first plugin-owned TLV
            tdata = entry.msg.tdata
            if tdata.value:
                try:
                    for tlv in decode_all(tdata.value):
                        plugin = self._plugins.get(tlv.type_id)
                        if plugin:
                            pid = id(plugin)
                            if pid not in by_plugin:
                                by_plugin[pid] = (plugin, [])
                            by_plugin[pid][1].append(self._plugin_key(entry.attach_id, entry.reg_id))
                            break
                except Exception:
                    pass

        pending = self._plugin_reqs[req_id]
        pending.waiting = max(1, len(by_plugin))
        # A message from an agent waits here until the plugins have answered,
        # so that the agent's next message cannot be delivered before it.  The
        # router's own messages (from_attach 0) do not wait: some are sent
        # from the plugin's own reader, which must stay free to read answers.
        if from_attach != 0:
            pending.done = asyncio.get_running_loop().create_future()
        if not by_plugin:
            await self._on_plugin_match_resp({'req_id': req_id, 'results': []})
        for plugin, reg_ids in by_plugin.values():
            try:
                await plugin.send({
                    'msg':      'match_req',
                    'req_id':   req_id,
                    'msg_tlvs': msg_tlvs_hex,
                    'reg_ids':  reg_ids,
                })
            except Exception as exc:
                logger.warning("Error sending match_req to plugin: %s", exc)
                # That plugin matches nothing this time
                await self._on_plugin_match_resp({'req_id': req_id, 'results': []})
        if pending.done is not None:
            try:
                await asyncio.wait_for(asyncio.shield(pending.done), PLUGIN_MATCH_TIMEOUT)
            except asyncio.TimeoutError:
                if self._plugin_reqs.get(req_id) is pending:
                    logger.warning("Match plugin did not answer within %.0fs: message "
                                   "mtype=%d subtype=%d not delivered to its %d "
                                   "plugin-matched subscriber(s)", PLUGIN_MATCH_TIMEOUT,
                                   msg.mtype, msg.subtype, len(plugin_entries))
                    pending.waiting = 1
                    await self._on_plugin_match_resp({'req_id': req_id, 'results': []})

    async def _on_plugin_message(self, msg: dict) -> None:
        """Dispatch an incoming message from a plugin."""
        kind = msg.get('msg')
        if kind == 'match_resp':
            await self._on_plugin_match_resp(msg)
        else:
            logger.debug("Unknown plugin message type: %s", kind)

    async def _on_plugin_match_resp(self, msg: dict) -> None:
        """Deliver messages whose plugin match returned True."""
        req_id  = msg.get('req_id')
        results = msg.get('results', [])

        pending = self._plugin_reqs.get(req_id)
        if pending is None:
            logger.debug("match_resp for unknown req_id=%s – ignoring", req_id)
            return
        pending.matched |= {r[0] for r in results if r[1]}
        pending.waiting -= 1
        if pending.waiting > 0:            # another plugin has still to answer
            return
        del self._plugin_reqs[req_id]
        try:
            await self._finish_plugin_match(pending)
        finally:
            if pending.done is not None and not pending.done.done():
                pending.done.set_result(None)

    async def _finish_plugin_match(self, pending: '_PendingPluginReq') -> None:
        """Every plugin has answered: deliver to the subscriptions they matched."""
        matched_ids = pending.matched

        if pending.dry_run:
            # MATCH_QUERY: send a second MATCH_RESULT with the plugin results
            def _entry_to_dict(entry: RegEntry) -> dict:
                info = self._attaches.get(entry.attach_id)
                name = (info.login.process_name
                        if info and info.login else f"agent{entry.attach_id}")
                return {
                    "attach_id":   entry.attach_id,
                    "reg_id":      entry.reg_id,
                    "agent_name":  name,
                    "agent_mtype": info.agent_mtype if info else 0,
                }
            plugin_matches = [
                _entry_to_dict(e) for e in pending.entries
                if self._plugin_key(e.attach_id, e.reg_id) in matched_ids and not (
                    e.attach_id == pending.from_attach and
                    e.flags & RequestFlag.DONT_SEND_SELF)
            ]
            await self._send_match_result(
                from_attach    = pending.from_attach,
                req_msg_id     = pending.dry_run_req_msg_id,
                q_mtype        = pending.dry_run_q_mtype,
                q_subtype      = pending.dry_run_q_subtype,
                matches        = plugin_matches,
                plugin_pending = False,
                channel        = pending.dry_run_channel,
            )
            return

        omsg      = pending.msg
        delivered = pending.sync_delivered

        for entry in pending.entries:
            if self._plugin_key(entry.attach_id, entry.reg_id) not in matched_ids:
                continue
            if (entry.attach_id == pending.from_attach and
                    entry.flags & RequestFlag.DONT_SEND_SELF):
                continue
            omsg.reg_id    = entry.reg_id
            omsg.attach_id = AttachId(router=self.router_id, id=entry.attach_id)
            await self._deliver(entry.attach_id, omsg)
            delivered += 1

            pending.delivered_to.append(entry.attach_id)

        if pending.needs_confirm and pending.from_attach != 0:
            await self._send_confirm(omsg, delivered)
        if _counted(omsg) and pending.from_attach != 0:
            await self._send_receiver_count(omsg, pending.from_attach, pending.delivered_to)

    # ── receiver counts: critical, non-critical, observers ────────────────────

    def _receiver_kinds(self, attach_ids) -> Tuple[int, int, int]:
        """(critical, non-critical, observers) among these agents, by their
        attach flags: MONITOR = observer, PERM_KEEP_CONN = critical."""
        crit = non = obs = 0
        for aid in set(attach_ids):
            info = self._attaches.get(aid)
            flags = info.attach_flags if info else 0
            if flags & AttachFlag.MONITOR:
                obs += 1
            elif flags & AttachFlag.PERM_KEEP_CONN:
                crit += 1
            else:
                non += 1
        return crit, non, obs

    async def _send_receiver_count(self, msg: UMMMsg, to_attach: int, attach_ids) -> None:
        """RECEIVER_COUNT to the sender of a message sent with SEND_RCVS."""
        crit, non, obs = self._receiver_kinds(attach_ids)
        buf = TLVBuffer()
        buf.add(TLV(type_id=TLV_MSGREF, value=struct.pack('!III', self.router_id, to_attach,
                                                           msg.msg_id & 0xFFFFFFFF)))
        for n in (crit, non, obs):
            buf.add(TLV(type_id=TLV_INT, value=struct.pack('!i', n)))
        resp = self._make_router_msg(to_attach, UMMSubType.RECEIVER_COUNT, buf)
        # As confirms: stamp the sender's own matching subscription, so an
        # agent registered for (UMM, RECEIVER_COUNT) gets its callback.
        for entry in self._lookup.find_matches(resp):
            if entry.attach_id == to_attach:
                resp.reg_id = entry.reg_id
                break
        await self._deliver(to_attach, resp)

    async def _svc_receiver_query(self, msg: UMMMsg, from_attach: int) -> None:
        """RECEIVER_QUERY: who would receive (mtype, subtype) on a channel,
        given these fields — counted by kind, nothing delivered.  Criteria a
        match plug-in would decide are counted as receiving."""
        tlvs = decode_all(msg.tdata.value) if msg.tdata.value else []
        ints, rest = [], []
        for t in tlvs:
            if len(ints) < 3 and t.type_id == TLV_INT and not rest:
                ints.append(struct.unpack('!i', t.value[:4])[0])
            else:
                rest.append(t)
        if len(ints) < 2:
            await self._send_error(from_attach, "ReceiverQuery needs Int mtype, Int subtype "
                                                "[, Int channel]")
            return
        mtype, subtype = ints[0], ints[1]
        channel = ints[2] if len(ints) > 2 else 1
        payload = TLVBuffer()
        for t in rest:
            payload.add(t)
        enc = payload.encode()
        probe = UMMMsg(mtype=mtype, subtype=subtype, channel=channel,
                       tdata=TLV(type_id=TLV_MSG, value=enc) if enc else TLV(type_id=TLV_TERM))
        if self._plugins:
            sync, pending = self._lookup.find_candidates_split(probe, set(self._plugins.keys()))
            entries = list(sync) + list(pending)
        else:
            entries = self._lookup.find_matches(probe)
        crit, non, obs = self._receiver_kinds(e.attach_id for e in entries)
        buf = TLVBuffer()
        for n in (mtype, subtype, channel, crit, non, obs):
            buf.add(TLV(type_id=TLV_INT, value=struct.pack('!i', n)))
        reply_ch = int(Channel.SERVICE) if msg.channel == int(Channel.SERVICE) else 1
        await self._process_msg(self._make_router_msg(0, UMMSubType.RECEIVER_COUNTS, buf,
                                                      channel=reply_ch), 0)

    async def _send_confirm(self, msg: UMMMsg, receiver_count: int) -> None:
        """
        Send confirmation messages on MType.CONFIRM (-1) based on MsgFlag bits.

        CONFIRM_RTR (0x02) → (-1, ConfirmSubType.ROUTER_CONFIRM)
            Int(source_mtype)  MsgRef(msg_id)  Int(receiver_count)
            Sent to the originating agent after routing is complete.

        CONFIRM_RCV (0x04) → (-1, ConfirmSubType.RECEIVER_ACK)
            Int(source_mtype)  MsgRef(msg_id)
            Sent by each receiving agent to the originator.
            Currently sent by the router on behalf of receivers (simplified).

        CONFIRM_APP (0x08) is declared but not auto-sent — it requires
            explicit application-level acknowledgement (Stage 4+).
        """
        import struct as _struct
        from .core.messages import ConfirmSubType as _CST

        origin_attach = msg.origin.id

        def _confirm_buf(source_mtype: int, include_count: bool,
                         count: int = 0) -> TLVBuffer:
            buf = TLVBuffer()
            buf.add(TLV(type_id=TLV_INT,
                        value=_struct.pack('!i', source_mtype)))
            buf.add(TLV(type_id=TLV_MSGREF,
                        value=_struct.pack('!III',
                                           msg.origin.router,
                                           msg.origin.id,
                                           msg.msg_id)))
            if include_count:
                buf.add(TLV(type_id=TLV_INT,
                            value=_struct.pack('!i', count)))
            return buf

        def _stamp_reg_id(resp: UMMMsg) -> None:
            # Direct-delivered confirms bypass normal routing, but the agent
            # dispatches incoming messages by reg_id — a confirm delivered
            # with reg_id=0 is silently dropped on the client.  Match the
            # confirm against the ORIGIN's own registrations (including any
            # content-match criteria, e.g. send_confirmed's Int==source_mtype)
            # and stamp the matching reg_id, preserving the invariant that
            # reg_id > 0 ⇔ the router matched a subscription.
            resp.reg_id = 0
            for entry in self._lookup.find_matches(resp):
                if entry.attach_id == origin_attach:
                    resp.reg_id = entry.reg_id
                    break

        if msg.flags & MsgFlag.CONFIRM_RTR:
            buf = _confirm_buf(msg.mtype, True, receiver_count)
            resp = self._make_router_msg(0, int(_CST.ROUTER_CONFIRM), buf,
                                         channel=int(Channel.CONFIRM))
            resp.mtype = MType.CONFIRM
            resp.attach_id = AttachId(router=self.router_id, id=origin_attach)
            _stamp_reg_id(resp)
            await self._deliver(origin_attach, resp)

        if msg.flags & MsgFlag.CONFIRM_RCV:
            # Router sends a ReceiverAck on behalf of each receiver.
            # True application-level acks (CONFIRM_APP) require explicit
            # agent support and are not auto-generated here.
            buf = _confirm_buf(msg.mtype, False)
            resp = self._make_router_msg(0, int(_CST.RECEIVER_ACK), buf,
                                         channel=int(Channel.CONFIRM))
            resp.mtype = MType.CONFIRM
            resp.attach_id = AttachId(router=self.router_id, id=origin_attach)
            _stamp_reg_id(resp)
            await self._deliver(origin_attach, resp)



    # ── router debug publishing ───────────────────────────────────────────────

    async def _svc_set_debug(self, msg: UMMMsg) -> None:
        """
        Handle SetDebug (UMM, ReservedSubType.SET_DEBUG=3).
        Parses Bool TLV and enables/disables router debug publishing.
        """
        enable = None
        if msg.tdata.value:
            try:
                for tlv in decode_all(msg.tdata.value):
                    if tlv.type_id == TLV_BOOL:
                        handler = self._registry.get_by_id(TLV_BOOL)
                        if handler:
                            enable = handler.unpack(tlv.value)
                        break
            except Exception:
                pass

        if enable is None:
            return

        self._debug_enabled = enable
        state = "enabled" if enable else "disabled"
        logger.info("Router debug publishing %s", state)
        await self._publish_router_debug(
            int(DebugLevel.INFO),
            f"Router debug {state}",
        )

    async def _svc_set_log_level(self, msg: UMMMsg) -> None:
        """
        Handle SetLogLevel (UMM, ReservedSubType.SET_LOG_LEVEL=5).
        Parses Int(DebugLevel 0-3) and sets the router's logging verbosity
        (file sink) and bus-output threshold, so the level applies to both.
        """
        level = None
        if msg.tdata.value:
            try:
                int_handler = self._registry.get_by_id(TLV_INT)
                for tlv in decode_all(msg.tdata.value):
                    if tlv.type_id == TLV_INT and int_handler:
                        level = int_handler.unpack(tlv.value)
                        break
            except Exception:
                pass
        if level is None:
            return
        level = max(0, min(3, int(level)))
        from .logsetup import set_log_level
        set_log_level(level)
        self._debug_min_level = level
        logger.warning("Router log level set to %d (DebugLevel) via message", level)

    async def _publish_router_debug(self, level: int, text: str) -> None:
        """
        Publish a debug message on channel=DEBUG.

        Envelope matches DebugMixin:
            Int(source_mtype=1)   Int(level)   Char(text)
        """
        if not self._debug_enabled and level > int(DebugLevel.INFO):
            return
        if int(level) < self._debug_min_level:
            return   # below the configured verbosity
        # Always publish the enable/disable announcement; otherwise gate on flag
        try:
            text_bytes = text.encode('utf-8') + b'\x00'
            buf = TLVBuffer()
            buf.add(TLV(type_id=TLV_INT,
                        value=struct.pack('!i', int(MType.UMM))))   # source mtype
            buf.add(TLV(type_id=TLV_INT,
                        value=struct.pack('!i', level)))             # level
            buf.add(TLV(type_id=TLV_STRING, value=text_bytes))      # text

            msg = self._make_router_msg(0, 1, buf,
                                        channel=int(Channel.DEBUG))
            await self._process_msg(msg, 0)
        except Exception as exc:
            logger.debug("Router debug publish failed: %s", exc)

    def _rdebug(self, level: int, text: str) -> None:
        """
        Fire-and-forget router debug helper — schedules _publish_router_debug
        on the running event loop. Safe to call from sync context.
        """
        if not self._debug_enabled:
            return
        try:
            loop = asyncio.get_event_loop()
            loop.create_task(self._publish_router_debug(level, text))
        except Exception:
            pass

    def _make_router_msg(self, attach_id: int, subtype: int,
                          buf: Optional[TLVBuffer] = None,
                          channel: int = 1) -> UMMMsg:
        payload = buf.encode() if buf else b''
        return UMMMsg(
            version   = VersionId(),
            attach_id = AttachId(router=self.router_id, id=attach_id),
            origin    = AttachId(router=self.router_id, id=0),
            tm        = UTime.now(),
            flags     = 0,
            reg_id    = 0,
            msg_id    = self._next_msg_id(),
            mtype     = MType.UMM,
            subtype   = subtype,
            channel   = channel,
            tdata     = TLV(type_id=TLV_MSG, value=payload) if payload
                        else TLV(type_id=TLV_TERM),
        )

    # ── attach table management ───────────────────────────────────────────────

    def _alloc_attach(self, writer: asyncio.StreamWriter) -> int:
        # Reuse a free slot if available
        for i in range(1, self._next_attach):
            info = self._attaches.get(i)
            if info and info.status == EAS_UNUSED:
                # Fresh record: a reused slot must not inherit the previous
                # client's flags, login, accounts or queues.
                self._attaches[i] = AttachInfo(attach_id=i, status=EAS_INUSE,
                                               writer=writer)
                return i
        # Allocate new slot
        attach_id = self._next_attach
        self._next_attach += 1
        self._attaches[attach_id] = AttachInfo(
            attach_id = attach_id,
            status    = EAS_INUSE,
            writer    = writer,
        )
        return attach_id

    async def _publish_lifecycle(self, subtype: int,
                                  attach_id: int) -> None:
        """
        Publish an agent lifecycle notification on mtype=UMM.

        subtype=AGENT_ATTACHED  — agent joined
        subtype=AGENT_DETACHED  — agent left

        TLVs:
          TLVAttId    attach_id
          TLVInt      agent_mtype (0 if unknown)
          TLVLogId    process_name (if known)
        """
        info = self._attaches.get(attach_id)
        if info is None:
            return

        buf = TLVBuffer()
        # Attach ID of the agent
        buf.add(TLV(type_id=12,
                    value=struct.pack("!II", self.router_id, attach_id)))
        # Primary mtype
        buf.add(TLV(type_id=TLV_INT,
                    value=struct.pack("!i", getattr(info, 'agent_mtype', 0))))
        # Process name
        if info.login and info.login.process_name:
            name_bytes = info.login.process_name.encode() + b'\x00'
            buf.add(TLV(type_id=TLV_STRING, value=name_bytes))

        # Send to all subscribers of (mtype=UMM, subtype=lifecycle_subtype)
        # We broadcast by creating a synthetic message and routing it
        notify_msg = self._make_router_msg(0, subtype, buf)
        notify_msg.mtype = MType.UMM

        matches = self._lookup.find_matches(notify_msg)
        for entry in matches:
            if entry.attach_id == attach_id:
                continue   # don't notify the agent about itself
            notify_msg.reg_id    = entry.reg_id
            notify_msg.attach_id = AttachId(router=self.router_id,
                                            id=entry.attach_id)
            await self._deliver(entry.attach_id, notify_msg)

        logger.debug("Lifecycle %s: attach=%d mtype=%d name=%s",
                     subtype.name if hasattr(subtype, 'name') else subtype,
                     attach_id,
                     getattr(info, 'agent_mtype', 0),
                     info.login.process_name if info.login else 'anon')

    async def _handle_disconnect(self, attach_id: int) -> None:
        info = self._attaches.get(attach_id)
        if info is None:
            return

        # Detach the connection's outbound queue.  A permanent agent keeps any
        # unsent messages in its offline queue for re-attach; for anyone else
        # they are discarded with the connection.
        conn = info.out_conn
        if conn is not None:
            if info.is_permanent() and conn.queue:
                info.queue[:0] = list(conn.queue)
                self._trim_offline(info)
            conn.queue.clear()
            conn.close()
            info.out_conn = None

        if info.is_permanent():
            # Keep subscriptions, mark offline
            info.status |= EAS_OFFLINE
            info.status &= ~EAS_RUNNING
            logger.info("Permanent client %d went offline – subscriptions retained",
                        attach_id)
        else:
            # Synthesise (UMM, UNREGISTER) for each subscription so that any
            # agent watching the bus (e.g. the bridge) sees the same events it
            # would see if the agent had unregistered cleanly before detaching.
            if info.reg_list:
                if self._plugins:
                    asyncio.ensure_future(
                        self._notify_plugin_sub_remove(
                            [self._plugin_key(attach_id, r) for r in info.reg_list]))
                for reg_id, entry in list(info.reg_list.items()):
                    unregister_msg = UMMMsg(
                        version   = VersionId(),
                        attach_id = AttachId(router=self.router_id, id=attach_id),
                        origin    = AttachId(router=self.router_id, id=attach_id),
                        tm        = UTime.now(),
                        flags     = 0,
                        reg_id    = reg_id,
                        msg_id    = self._next_msg_id(),
                        mtype     = MType.UMM,
                        subtype   = UMMSubType.UNREGISTER,
                        channel   = entry.channel,
                        tdata     = TLV(type_id=TLV_TERM),
                    )
                    asyncio.ensure_future(self._process_msg(unregister_msg, attach_id))
            self._lookup.remove_all_for(attach_id)
            info.status = EAS_UNUSED
            info.reg_list.clear()
            logger.info("Client %d detached – subscriptions removed", attach_id)

    # ── accounts (microbilling hooks) ─────────────────────────────────────────

    def _update_accounts(self, attach_id: int, mtype: int, subtype: int) -> None:
        info = self._attaches.get(attach_id)
        if info is None:
            return
        for acc in info.accounts:
            if acc.mtype == mtype and acc.subtype == subtype:
                acc.count += 1
                info.status |= EAS_UNCLEARED_STATS
                return
        if len(info.accounts) < MAX_ACCOUNTS:
            info.accounts.append(AccountInfo(mtype=mtype, subtype=subtype, count=1))
            info.status |= EAS_UNCLEARED_STATS

    # ── helpers ───────────────────────────────────────────────────────────────

    def _next_msg_id(self) -> int:
        mid = self._msg_id
        self._msg_id += 1
        return mid

    # ── module registration (for embedded modules) ────────────────────────────

    def register_mtype_handler(self, mtype: int,
                                handler: Callable[[UMMMsg, int], None]) -> None:
        """
        Allow embedded modules (type directory, bridge, FSM …) to register
        a handler for a specific mtype.  When a message with that mtype
        arrives the handler is called INSTEAD OF normal pub/sub routing.
        """
        self._mtype_handlers[mtype] = handler
        logger.debug("mtype handler registered for mtype=%d", mtype)

    # ── status / introspection ────────────────────────────────────────────────

    def client_count(self) -> int:
        return sum(1 for i in self._attaches.values()
                   if i.status & EAS_INUSE)

    def subscription_count(self) -> int:
        count = 0
        for mtype_dict in self._lookup._table.values():
            for lst in mtype_dict.values():
                count += len(lst)
        return count


# ── CLI entry point ───────────────────────────────────────────────────────────

def _load_permissions(path):
    if not path:
        return None
    from .core.permissions import Permissions
    perms = Permissions.load(path)
    logger.info("Permissions: %d rule(s), default %s; protected channel: %s", len(perms.rules),
                perms.default, ', '.join(perms.protected) or 'nobody')
    return perms


def _main() -> None:
    import argparse, sys, faulthandler

    # A hard crash (access violation, C-level stack overflow, fatal asyncio
    # error) can terminate the process without leaving a Python traceback in
    # the log.  faulthandler dumps a native traceback to stderr on such a
    # fault, so "nothing in the log" becomes something actionable.
    try:
        faulthandler.enable()
    except Exception:
        pass

    # On Windows the console / redirected log file defaults to the locale code
    # page (e.g. cp1252), which cannot encode the arrow/dash characters this
    # router writes in its log messages ("… → attach_id=N", "… – subscriptions
    # removed").  Without this, those log lines fail to encode and are dropped,
    # which is why a Windows crash can leave the log looking empty.  This
    # matches the guard already used in parser.py, server.py and umm_ctl.py.
    if sys.platform == 'win32' and hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', errors='replace')
            sys.stderr.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass

    logging.basicConfig(
        level=logging.WARNING,
        format='%(asctime)s %(levelname)-7s %(name)s: %(message)s',
    )

    parser = argparse.ArgumentParser(description='UMM Router')
    parser.add_argument('--version', action='store_true',
                        help='Show version and exit')
    parser.add_argument('--port',        type=int, default=DEFAULT_PORT)
    parser.add_argument('--host',        default='')
    parser.add_argument('--id',          default='1.1', dest='router_id',
                        help='Router ID as site.node (e.g. 1.3). Both numbers '
                             'are arbitrary integers chosen by site preference. '
                             'Read from UMM_ROUTER_ID env var if not given.')
    parser.add_argument('--name',        default='UMMRouter')
    parser.add_argument('--typedir',     action='append', default=[],
                        help='Extra type plugin directories (repeatable)')
    parser.add_argument('--plugin-port', type=int, default=0, dest='plugin_port',
                        help='Plugin port (default: agent port + 1; -1 to disable)')
    parser.add_argument('--permissions', default=None, metavar='FILE',
                        help='Who may send what: the compiled [permissions] rules '
                             '(runumm writes and passes this)')
    parser.add_argument('--link-dir', default=None, dest='link_dir', metavar='DIR',
                        help='Open the link sockets (link.sock, link-control.sock) in DIR '
                             'for link plug-ins such as umm_link (Unix only)')
    parser.add_argument('--max-queue',   type=int, default=DEFAULT_MAX_QUEUE,
                        dest='max_queue',
                        help='Most messages that may wait for one slow client '
                             f'(default {DEFAULT_MAX_QUEUE}). On overflow a '
                             'MONITOR agent drops its oldest message; any other '
                             'agent is disconnected.')
    parser.add_argument('--write-timeout', type=float,
                        default=DEFAULT_WRITE_TIMEOUT, dest='write_timeout',
                        help='Disconnect a client that reads nothing for this '
                             f'many seconds (default {DEFAULT_WRITE_TIMEOUT:g}; '
                             '0 = never)')
    parser.add_argument('--max-msg-size', type=int, default=MAX_MSG_SIZE,
                        dest='max_msg_size',
                        help='Largest message payload accepted, in bytes '
                             f'(default {MAX_MSG_SIZE}). A client that sends '
                             'more is disconnected.')
    parser.add_argument('--max-offline-queue', type=int,
                        default=DEFAULT_MAX_OFFLINE_QUEUE,
                        dest='max_offline_queue',
                        help='Most messages kept for an offline permanent agent '
                             f'(default {DEFAULT_MAX_OFFLINE_QUEUE}); the oldest '
                             'are discarded beyond this.')
    parser.add_argument('--checks', choices=CHECK_MODES, default='enforce',
                        help="Basic message checks: 'enforce' (default) drops "
                             "messages sent before ATTACH and router-only "
                             "messages from clients; 'warn' only logs them")
    parser.add_argument('--debug',       action='store_true')
    args = parser.parse_args()
    if args.version:
        print(UMM_VERSION_STR)
        return

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    import os as _os

    # UMM_ROUTER env var → host and port (if not overridden by CLI)
    # The router itself reads this so it knows which interface to bind on
    # when host is not explicitly given.
    #
    # IMPORTANT: if UMM_ROUTER is set to localhost or 127.0.0.1 (which is
    # the typical setting for agents on the same machine), do NOT use that
    # as the bind address — it would prevent remote agents from connecting.
    # The router binds to '' (all interfaces) unless --host is given explicitly
    # or UMM_ROUTER names a specific non-loopback interface address.
    env_router = _os.environ.get('UMM_ROUTER', '').strip()
    host = args.host   # '' unless --host was passed on CLI
    port = args.port
    if env_router and not host:
        if ':' in env_router:
            env_host, _, env_port_str = env_router.rpartition(':')
            try:
                env_host = env_host.strip()
                port = int(env_port_str.strip())
                # Only adopt the host if it is a real network address,
                # not a loopback alias that would restrict the bind.
                if env_host not in ('localhost', '127.0.0.1', '::1'):
                    host = env_host
            except ValueError:
                pass
        else:
            env_host = env_router.strip()
            if env_host not in ('localhost', '127.0.0.1', '::1'):
                host = env_host

    # UMM_ROUTER_ID env var → router ID (if not overridden by CLI)
    router_id_str = args.router_id
    if router_id_str == '1.1':   # still at default — check env
        env_id = _os.environ.get('UMM_ROUTER_ID', '').strip()
        if env_id:
            router_id_str = env_id

    # Parse site.node or plain integer
    def _parse_router_id(s: str) -> int:
        """Parse 'site.node' → (site << 16 | node), or plain int."""
        s = s.strip()
        if '.' in s:
            parts = s.split('.', 1)
            try:
                site = int(parts[0]) & 0xFFFF
                node = int(parts[1]) & 0xFFFF
                return (site << 16) | node
            except ValueError:
                raise ValueError(
                    f"Router ID {s!r} must be site.node (e.g. 1.3) "
                    f"or a plain integer")
        try:
            return int(s)
        except ValueError:
            raise ValueError(
                f"Router ID {s!r} must be site.node (e.g. 1.3) "
                f"or a plain integer")

    try:
        router_id = _parse_router_id(router_id_str)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return

    router = UMMRouter(
        port        = port,
        host        = host,
        router_id   = router_id,
        name        = args.name,
        type_dirs   = args.typedir,
        plugin_port   = args.plugin_port,
        max_queue     = args.max_queue,
        write_timeout = args.write_timeout,
        max_msg_size  = args.max_msg_size,
        max_offline_queue = args.max_offline_queue,
        checks        = args.checks,
        link_dir      = args.link_dir,
        permissions   = _load_permissions(args.permissions),
    )

    try:
        asyncio.run(router.serve())
    except KeyboardInterrupt:
        print("\nRouter stopped.")


if __name__ == '__main__':
    _main()