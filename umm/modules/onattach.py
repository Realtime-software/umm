"""
umm.modules.onattach — messages for an agent each time it attaches
==================================================================
An agent that is told what to do by messages — the bridge (ForwardRequest),
the relay (RelayRequest), the feed agent (AddFeed) — keeps what it was told
only while it runs.  So the supervisor sends an agent's startup messages
every time that agent attaches: when it starts, after each restart, and for
agents already attached when the supervisor itself starts.

They come from the agent's [startup.NAME] section of umm.conf (or
umm.local.conf), one message per line in the send tool's syntax, and from
any startup_msg keys in its [agent.NAME] section::

    [startup.bridge-pi]
    Bridge,ForwardRequest Int 5001 Int 0
    Bridge,ForwardRequest Int 9300 Int 101 Bool[outgoing] true

runumm compiles them into one file for the supervisor (``--startup-messages``):
one line per message, ``NAME<TAB>message``.  NAME is the agent's process
name; an attaching agent whose name is NAME, a bridge's NAME-A or NAME-B, or
NAME followed by ``@`` (an identity), gets NAME's messages.

An agent of which several run on one router with one mtype (cameras) has
``several = yes`` in its [agent.NAME] section.  Every one of them receives a
message to that mtype, so runumm marks its lines (``@to``), and they are sent
with ``Char[to] "NAME@MACHINE"``: the others leave them alone.

Before sending, the supervisor waits (up to 10 s) until the agent has
subscribed to the message's mtype and subtype, asking the router (ListSubs),
so nothing is sent before the agent is listening.
"""

from __future__ import annotations

import json
import logging
import struct
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from ..core.messages import Channel, MType, UMMSubType
from ..core.meta import CHAR_META_TO
from ..core.tlv import TLV, TLV_INT, decode_all
from ..types.builtin import StringType

logger = logging.getLogger(__name__)

READY_TIMEOUT = 10.0
SVC = int(Channel.SERVICE)
TO = '@to '                       # a line that is to say whom it is for


def load(path) -> Dict[str, List[str]]:
    """The compiled file: agent name → its message lines."""
    out: Dict[str, List[str]] = {}
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = line.rstrip('\n')
            if not line.strip() or line.lstrip().startswith('#') or '\t' not in line:
                continue
            name, msg = line.split('\t', 1)
            out.setdefault(name.strip(), []).append(msg.strip())
    return out


def compiled(by_agent: Dict[str, List[str]]) -> str:
    lines = ["# UMM agent startup messages — compiled by runumm from startup_msg; do not edit"]
    for name, msgs in sorted(by_agent.items()):
        lines += [f"{name}\t{m}" for m in msgs]
    return '\n'.join(lines) + '\n'


def _lifecycle(msg) -> Tuple[int, str]:
    """(attach id, process name) from AgentAttached / AgentReattached."""
    aid, name = 0, ''
    for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
        if t.type_id == 12 and len(t.value) >= 8:
            aid = struct.unpack_from('!I', t.value, 4)[0]
        elif t.type_id in (8, 15):                      # Char, LogId
            name = t.value.split(b'\x00')[0].decode('utf-8', 'replace')
    return aid, name


class OnAttach:
    """Sends each agent's startup messages whenever it attaches."""

    def __init__(self, client, messages: Dict[str, List[str]], node: str = '') -> None:
        self.client = client
        self.node = node          # this machine, for lines that say whom they are for
        self.parsed = self._parse(messages)
        self._started = False
        self._subs: Dict[int, list] = {}
        self._agents: Optional[list] = None
        self._cv = threading.Condition()
        # Whether an agent that attached under this name is ours to send to
        # (nodes: the same name may run on another machine); None = always
        self.accept: Optional[Callable[[str, str], bool]] = None

    def _parse(self, messages: Dict[str, List[str]]) -> Dict[str, List[Tuple[str, int, int, List[TLV]]]]:
        from ..tools.send import _setup_names, parse_message
        if messages:
            # The names as they are now: an agent added since this process
            # started has names it has not read, and its lines would be refused
            _setup_names()
        parsed: Dict[str, List[Tuple[str, int, int, List[TLV]]]] = {}
        for name, lines in messages.items():
            for line in lines:
                try:
                    mt, st, tlvs = parse_message(line[len(TO):] if line.startswith(TO) else line)
                    if line.startswith(TO):
                        to = f'{name}@{self.node}' if self.node else name
                        tlvs = list(tlvs) + [StringType().make_tlv(to, meta=CHAR_META_TO)]
                except Exception as exc:
                    logger.error("startup_msg for %s not understood (%r): %s", name, line, exc)
                    continue
                parsed.setdefault(name, []).append((line, mt, st, tlvs))
        return parsed

    def replace(self, messages: Dict[str, List[str]]) -> Dict[str, List[str]]:
        """New lines for every agent (settings read again).  Returns the
        lines that were not there before, by agent; send_now() sends them to
        the agents already attached, which would otherwise get them only when
        they next attach."""
        old = {n: {p[0] for p in v} for n, v in self.parsed.items()}
        self.parsed = self._parse(messages)
        added = {n: [p[0] for p in v if p[0] not in old.get(n, set())]
                 for n, v in self.parsed.items()}
        return {n: v for n, v in added.items() if v}

    def set_agent(self, name: str, lines: List[str]) -> None:
        """One agent's lines, for when it next attaches: nothing is sent now
        (it has these settings already), and replace() will not send them."""
        parsed = dict(self.parsed)
        parsed.pop(name, None)
        parsed.update(self._parse({name: lines} if lines else {}))
        self.parsed = parsed

    def send_now(self, lines: Dict[str, List[str]]) -> List[str]:
        """Send these lines to those agents that are attached now; returns
        the process names they went to."""
        if not lines:
            return []
        with self._cv:
            self._agents = None
        self.client.send(int(MType.UMM), int(UMMSubType.LIST_AGENTS), channel=SVC)
        with self._cv:
            if not self._cv.wait_for(lambda: self._agents is not None, timeout=5):
                return []
            agents = list(self._agents)
        sent = []
        for a in agents:
            name = self._owner(a.get('name', ''))
            if name in lines and a.get('online', True) and a.get('attach_id'):
                sent.append(a['name'])
                threading.Thread(target=self._deliver, daemon=True,
                                 args=(name, a['attach_id'], a['name'], set(lines[name]))).start()
        return sent

    def start(self, listen: bool = True) -> None:
        """Begin.  listen=False when the owner already subscribes to
        AgentAttached and AgentReattached on this connection and passes them
        to attached(), rather than receiving every attach twice."""
        if not self.parsed or self._started:
            return
        self._started = True
        c = self.client
        if listen:
            for st in (UMMSubType.AGENT_ATTACHED, UMMSubType.AGENT_REATTACHED):
                c.register(int(MType.UMM), int(st), self.attached)
        c.register(int(MType.UMM), int(UMMSubType.LIST_SUBS_RESPONSE), self._on_subs,
                   channel=SVC)
        c.register(int(MType.UMM), int(UMMSubType.LIST_AGENTS_RESPONSE), self._on_agents,
                   channel=SVC)
        threading.Thread(target=self._already_attached, daemon=True,
                         name='onattach-initial').start()
        logger.info("Startup messages for %d agent(s): %s", len(self.parsed),
                    ', '.join(sorted(self.parsed)))

    def _owner(self, proc_name: str) -> Optional[str]:
        """Whose lines an attaching agent gets.  Camera-2 is an agent of its
        own, not Camera's: only a bridge's two ends are NAME-A and NAME-B."""
        base = proc_name.split('@')[0]
        for name in (proc_name, base, base[:-2] if base.endswith(('-A', '-B')) else base):
            if name in self.parsed:
                return name
        return None

    # ── router replies ───────────────────────────────────────────────────────

    def _on_subs(self, msg) -> None:
        if msg.origin.id != 0:
            return
        try:
            doc = json.loads(decode_all(msg.tdata.value)[0].value.rstrip(b'\x00'))
        except Exception:
            return
        if 'attach_id' in doc:
            with self._cv:
                self._subs[doc['attach_id']] = doc.get('subscriptions', [])
                self._cv.notify_all()

    def _on_agents(self, msg) -> None:
        if msg.origin.id != 0:
            return
        try:
            doc = json.loads(decode_all(msg.tdata.value)[0].value.rstrip(b'\x00'))
        except Exception:
            return
        with self._cv:
            self._agents = doc.get('agents', [])
            self._cv.notify_all()

    # ── attaching ────────────────────────────────────────────────────────────

    def attached(self, msg) -> None:
        """An AgentAttached or AgentReattached: send that agent its messages."""
        if not self.parsed:
            return
        aid, proc = _lifecycle(msg)
        name = self._owner(proc)
        if name and aid:
            threading.Thread(target=self._deliver, args=(name, aid, proc), daemon=True,
                             name=f'onattach-{proc}').start()

    def _already_attached(self) -> None:
        """Agents attached before the supervisor started get theirs too."""
        time.sleep(0.5)
        with self._cv:
            self._agents = None
        # never send while holding the lock the reply handler needs
        self.client.send(int(MType.UMM), int(UMMSubType.LIST_AGENTS), channel=SVC)
        with self._cv:
            if not self._cv.wait_for(lambda: self._agents is not None, timeout=5):
                return
            agents = list(self._agents)
        for a in agents:
            name = self._owner(a.get('name', ''))
            if name and a.get('online', True) and a.get('attach_id'):
                threading.Thread(target=self._deliver, args=(name, a['attach_id'], a['name']),
                                 daemon=True).start()

    def _listening(self, aid: int, mt: int, st: int) -> bool:
        with self._cv:
            self._subs.pop(aid, None)
        self.client.send(int(MType.UMM), int(UMMSubType.LIST_SUBS),
                         [TLV(type_id=TLV_INT, value=struct.pack('!i', aid))], channel=SVC)
        with self._cv:
            if not self._cv.wait_for(lambda: aid in self._subs, timeout=2):
                return False
            subs = self._subs[aid]
        return any(s.get('mtype') == mt and s.get('subtype') in (st, 0) for s in subs)

    def _deliver(self, name: str, aid: int, proc: str, only=None) -> None:
        if self.accept is not None:
            try:
                ok = self.accept(name, proc)
            except Exception as exc:
                logger.warning("Startup messages for %s: %s", proc, exc)
                ok = True
            if not ok:
                logger.info("Startup messages for %s not sent: it runs on another node", proc)
                return
        for line, mt, st, tlvs in self.parsed.get(name, []):
            if only is not None and line not in only:
                continue
            deadline = time.monotonic() + READY_TIMEOUT
            while not self._listening(aid, mt, st):
                if time.monotonic() > deadline:
                    logger.warning("%s is not subscribed to %d,%d — sending anyway", proc, mt, st)
                    break
                time.sleep(0.3)
            try:
                self.client.send(mt, st, tlvs or None)
                logger.info("Startup message for %s: %s", proc, line)
            except Exception as exc:
                logger.warning("Startup message for %s failed (%s): %s", proc, line, exc)
