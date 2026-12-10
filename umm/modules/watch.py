"""
umm.modules.watch -- the supervisor's watch on agents it does not start
=======================================================================
The supervisor restarts the agents it starts.  Some agents it cannot start:
one on a microcontroller (the ESP32 switch), or one another machine runs.
It can still watch them, when told to by a message (usually a startup
message in umm.local.conf)::

    [startup.supervisor]
    Supervisor,Watch Char EspSwitch Int 30

Every so many seconds (30 here) the supervisor sends its heartbeat Ping;
an agent that answers Pongs (Python agents with the heartbeat mixin, C
agents that call umm_agent_answer_heartbeat) shows it is alive.  When a
watched agent stops answering for two intervals, disconnects, or has not
connected two intervals after the watch began, the supervisor publishes
AgentLost (12,-104) Char(name) Char(why); when it answers or connects
again, AgentBack (12,-105) Char(name).

The supervisor does nothing more about it: what to do -- a notification, a
line in a database, switching something off -- is for whatever subscribes.

This module is the bookkeeping, without the bus, so it can be tested alone.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

DEFAULT_SECS = 30.0
MIN_SECS = 5.0

# (kind, name, why): kind is 'lost' or 'back'
Event = Tuple[str, str, str]


@dataclass
class Watched:
    name: str
    secs: float
    since: float                 # when the watch began, or it last attached
    attach_id: int = 0
    last_ack: float = 0.0
    lost: bool = False


class Watcher:
    """The agents being watched, by name (any case)."""

    def __init__(self) -> None:
        self._w: Dict[str, Watched] = {}
        self._lock = threading.Lock()
        self._last_ping = 0.0

    # ── told what to watch ───────────────────────────────────────────────────

    def watch(self, name: str, secs: Optional[float], now: float) -> Watched:
        secs = max(MIN_SECS, float(secs or DEFAULT_SECS))
        with self._lock:
            w = self._w.get(name.lower())
            if w:
                w.secs = secs
            else:
                w = self._w[name.lower()] = Watched(name=name, secs=secs, since=now)
            return w

    def unwatch(self, name: str) -> bool:
        with self._lock:
            return self._w.pop(name.lower(), None) is not None

    def names(self) -> List[str]:
        with self._lock:
            return [w.name for w in self._w.values()]

    def state(self) -> List[dict]:
        with self._lock:
            return [{'name': w.name, 'secs': w.secs, 'connected': bool(w.attach_id),
                     'lost': w.lost} for w in self._w.values()]

    # ── what the router and the agents say ───────────────────────────────────

    def attached(self, name: str, attach_id: int, now: float) -> List[Event]:
        with self._lock:
            w = self._w.get((name or '').lower())
            if not w or not attach_id:
                return []
            w.attach_id, w.last_ack, w.since = attach_id, now, now
            return self._back(w)

    def detached(self, attach_id: int, now: float) -> List[Event]:
        with self._lock:
            for w in self._w.values():
                if attach_id and w.attach_id == attach_id:
                    w.attach_id, w.since = 0, now
                    return self._lose(w, 'disconnected')
            return []

    def pong(self, attach_id: int, now: float) -> List[Event]:
        with self._lock:
            for w in self._w.values():
                if attach_id and w.attach_id == attach_id:
                    w.last_ack = now
                    return self._back(w)
            return []

    # ── each second ──────────────────────────────────────────────────────────

    def tick(self, now: float) -> Tuple[bool, List[Event]]:
        """(whether to send a Ping now, the agents lost since the last tick)."""
        events: List[Event] = []
        ping = False
        with self._lock:
            if not self._w:
                return False, []
            every = min(w.secs for w in self._w.values())
            if now - self._last_ping >= every and any(w.attach_id for w in self._w.values()):
                self._last_ping, ping = now, True
            for w in self._w.values():
                limit = 2 * w.secs
                if w.attach_id:
                    if now - w.last_ack > limit:
                        events += self._lose(w, f'no answer to the heartbeat for {now - w.last_ack:.0f} s')
                elif now - w.since > limit:
                    events += self._lose(w, f'not connected for {now - w.since:.0f} s')
        return ping, events

    # ── state changes, said once ─────────────────────────────────────────────

    @staticmethod
    def _lose(w: Watched, why: str) -> List[Event]:
        if w.lost:
            return []
        w.lost = True
        return [('lost', w.name, why)]

    @staticmethod
    def _back(w: Watched) -> List[Event]:
        if not w.lost:
            return []
        w.lost = False
        return [('back', w.name, '')]
