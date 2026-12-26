"""
umm.modules.timer
=================
Timer service — a UMM client that sends scheduled messages.

Clients send a timer request message (mtype=MT_TIMER, subtype=ST_REQUEST)
containing:
  - TLVUTime  start_time     (absolute Unix timestamp, or relative seconds
                               if < RELATIVE_TIME threshold)
  - TLVUTime  interval       (optional repeat interval, relative seconds)
  - TLVInt    count          (optional repeat count; 0 = continuous/forever)
  - TLVMsg    message_to_send (the nested UMMMsg to send when the timer fires)

A relative UTime[start] (meta "start") is a start delay, so a timer can start
in 2 s and then repeat every 0.5 s.  Without it, a relative UTime is the
interval, and the first message goes one interval from now.

A sequence: several Msg fields are sent in turn, each followed by the gap
before the next - the UTime written after it, or the interval if it has none
- and the sequence starts over after the last one.  Int(count) is then the
number of rounds (0 = until cancelled), and the sequence starts at once
unless a UTime[start] is given.  A flashing light, from send:

    Timer,Request Int 0 Msg{Switch,101 Int 0 Bool true} UTime 0.5
                        Msg{Switch,101 Int 0 Bool false} UTime 1.5

Each message is due a fixed time after the previous one was *due*, so the
delays in sending never add up, and one Int(ref) cancels the lot.

Every day at the same time: Int[days] N (meta "days") repeats a message every
N days at the time on this machine's clock that UTime[start] gives, so the
clocks going forward or back an hour do not move it.  Int(count) is still the
number of times (0 or none = until cancelled):

    Timer,Request UTime[start] 21:00 Int[days] 1 Msg{Relay,RelayRequest ...}

With several Msgs, the sequence runs once on each of those days, starting at
that time, each message followed by the UTime after it: an alarm clock that
plays a sound, speaks, and speaks again five minutes later:

    Timer,Request UTime[start] 07:00 Int[days] 1
        Msg{Speaker,Play Char[filename] "alarm.wav"} UTime 1
        Msg{Speaker,Say Char[text] "Wake up!"} UTime 300
        Msg{Speaker,Say Char[text] "Five minutes gone: time to get up"}

The timer service responds with the timer reference number (Int) on
mtype=MT_TIMER, subtype=ST_CONFIRMED (103), or an error on subtype=ST_ERROR (104).

Cancel a timer by sending mtype=MT_TIMER, subtype=ST_CANCEL (102) with TLVInt
containing the reference number.

A named timer: Char[name] in the request gives it a name, and there is one
timer to a name.  A request with the name of one still running replaces it,
so sending it again starts its time again; and Cancel takes the name, from
any agent, with no reference to keep.  Cancelling a name that is not running
is not an error: it may just have gone off.

    Timer,Request Char[name] "camera-1/finish" UTime 30 Int 1 Msg{Recorder,Stop}
    Timer,Cancel  Char[name] "camera-1/finish"

Names are shared by everyone who uses this timer: begin them with whose they
are.

Run standalone::

    python -m umm.modules.timer --router localhost --port 5000

Or embed::

    from umm.modules.timer import TimerModule
    timer = TimerModule(host='localhost')
    timer.run()

Usage from a client::

    from umm import UMMAgent
    from umm.types.builtin import UTimeType, IntType
    from umm.core.tlv import TLV, TLVBuffer, TLV_MSG
    import time

    # Send a message every 60 seconds starting now
    client = UMMAgent(host='localhost')
    client.connect()

    utime  = UTimeType()
    int_t  = IntType()

    buf = TLVBuffer()
    buf.add(utime.make_tlv(60.0))          # interval: 60 seconds relative
    buf.add(int_t.make_tlv(0))              # count: 0 = continuous

    # The message to send when the timer fires
    # Inner format: mtype(4) subtype(4) channel(2) flags(2) [TLV payload]
    inner_header = struct.pack('!iiHH', 1001, 101, 1, 0)  # mtype, subtype, ch=APP, flags=0
    inner_payload = int_t.make_tlv(1).encode()
    buf.add(TLV(type_id=TLV_MSG, value=inner_header + inner_payload))

    client.send(mtype=2, subtype=101, tlvs=list(buf))
"""

from __future__ import annotations

import asyncio
import logging
import sys
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from ..agent import UMMAgent, UMMConnectionError, reply_channel
from ..capability import CapabilityMixin, TIMER_CAPABILITY
from ..core.tlv import TLV, TLVBuffer, decode_all, TLV_TERM, TLV_INT, TLV_MSG, TLV_STRING, TLV_MSGREF
from ..core.messages import MType, SType, UMMMsg, UTime, UMM_VERSION_STR, DEFAULT_PORT, AttachFlag
from ..core.registry import registry
from ..core.meta import (UTIME_META_START, UTIME_META_NEXT_PERIOD, INT_META_DAYS,
                         INT_META_NEXT_PERIOD, INT_META_COUNT, INT_META_WEEKS,
                         INT_META_MONTHS, INT_META_YEARS, CHAR_META_NAME)

# Int[unit] N: every N of these by this machine's clock and calendar
CALENDAR_UNITS = {INT_META_DAYS: 'days', INT_META_NEXT_PERIOD: 'days',
                  INT_META_WEEKS: 'weeks', INT_META_MONTHS: 'months', INT_META_YEARS: 'years'}
NOMINAL_DAYS = {'days': 1, 'weeks': 7, 'months': 30, 'years': 365}
from ..mixins import DebugMixin, VersionMixin, ShutdownMixin

logger = logging.getLogger(__name__)

# ── constants ─────────────────────────────────────────────────────────────────

MT_TIMER      = MType.TIMER
ST_REQUEST    = 101  # Client → Timer: request a timer
ST_CANCEL     = 102  # Client → Timer: cancel a timer
ST_CONFIRMED  = 103  # Timer → Client: timer created successfully  Int(ref) MsgRef(corr)
ST_ERROR      = 104  # Timer → Client: request failed             Char(msg) MsgRef(corr)
ST_FIRED      = -101 # Timer → Client: timer fired                Int(ref) Int(fire_count)

# Times below this threshold are treated as relative (seconds from now).
# Matches original C++ RELATIVE_TIME constant.
RELATIVE_TIME = 1_000_000_000   # ~ year 2001; anything before this = relative

MAX_TIMERS    = 256
MAX_STEPS     = 64     # messages in one sequence
MAX_NAME      = 200    # characters in a timer's name
LATE_GRACE    = 2.0    # a start this late still goes now, not a period on


def _on_calendar(anchor: float, unit: str, n: int, k: int) -> float:
    """*anchor* moved k times N units on, by this machine's clock: the same
    time of day, and for months and years the same day of the month (or the
    month's last day, when it is shorter).  Counted from the anchor each
    time, so the 31st comes back after a short month."""
    import calendar
    import datetime
    at = datetime.datetime.fromtimestamp(anchor)
    if unit in ('days', 'weeks'):
        at += datetime.timedelta(days=n * k * (7 if unit == 'weeks' else 1))
    else:
        months = at.month - 1 + n * k * (12 if unit == 'years' else 1)
        y, m = at.year + months // 12, months % 12 + 1
        at = at.replace(year=y, month=m, day=min(at.day, calendar.monthrange(y, m)[1]))
    return at.timestamp()


def _next_on_calendar(anchor: float, unit: str, n: int, k: int,
                      now: float) -> Tuple[float, int]:
    """The first of anchor + (k+1, k+2 ...) * N units that is after now, and its k."""
    while True:
        k += 1
        t = _on_calendar(anchor, unit, n, k)
        if t > now:
            return t, k


def _advance(entry: 'TimerEntry', now: float) -> bool:
    """The step due has been sent: make the next one due.  False when the
    timer has done all its rounds."""
    step = entry.steps[entry.index]
    entry.index = (entry.index + 1) % len(entry.steps)
    if entry.index == 0:                    # a round is done
        if entry.count == 1:
            return False
        if entry.count > 1:
            entry.count -= 1
        if entry.days:                      # by the clock: N days, weeks, months on
            entry.next_fire, entry.k = _next_on_calendar(entry.anchor, entry.unit,
                                                         entry.days, entry.k, now)
            return True
    entry.next_fire += step.gap
    if now - entry.next_fire > step.gap:    # far behind: start afresh
        entry.next_fire = now + step.gap
    return True


# ── timer entry ───────────────────────────────────────────────────────────────

@dataclass
class TimerStep:
    """One message of a timer, and the gap before the next."""
    msg_mtype:    int
    msg_subtype:  int
    msg_tlvs:     bytes          # pre-encoded TLV payload bytes
    msg_channel:  int = 1        # channel to fire it on
    msg_flags:    int = 0        # flags to set on the fired message
    gap:          float = 0.0    # seconds until the next step (or the next round)


@dataclass
class TimerEntry:
    ref:          int
    next_fire:    float          # Unix timestamp the current step is due
    count:        int            # remaining rounds; 0 = continuous forever
    steps:        List[TimerStep] = field(default_factory=list)
    index:        int = 0        # the step due next
    req_msg_id:   int = 0        # original request msg_id for cancel-by-msgref
    req_origin_router: int = 0   # router id of the agent that requested the timer
    req_origin_id:     int = 0   # agent id of the agent that requested the timer
    days:         int = 0        # Int[days] etc.: every N units at the same clock time
    unit:         str = 'days'   # days, weeks, months, years
    anchor:       float = 0.0    # with days: the first round's start; each is counted from it
    k:            int = 0        # with days: rounds since the anchor
    same:         Optional[tuple] = None  # with an absolute start: what makes a request the same
    name:         str = ''       # Char[name]: one timer to a name

    @property
    def interval(self) -> float:
        """Seconds for one round of the steps."""
        return sum(s.gap for s in self.steps)


# ── timer module ──────────────────────────────────────────────────────────────

class TimerModule(CapabilityMixin, DebugMixin, VersionMixin, ShutdownMixin):

    CAPABILITY     = TIMER_CAPABILITY
    AGENT_VERSION  = "1.0.1"
    GROUP_VERSION  = "1.0.0"
    BUILD          = "dev"
    """
    UMM Timer service.

    Listens for timer requests on mtype=MT_TIMER, subtype=ST_REQUEST and
    fires the requested message at the scheduled time(s).
    """

    CAPABILITY = TIMER_CAPABILITY

    def __init__(self, host: str = 'localhost', port: int = DEFAULT_PORT,
                 process_name: str = 'Timer',
                 agent_type: int = None) -> None:
        self.host         = host
        self.port         = port
        self.process_name = process_name
        # Allow overriding the mtype (for dedicated named timer instances)
        global MT_TIMER
        if agent_type is not None:
            MT_TIMER = agent_type

        self._client  = UMMAgent(host=host, port=port,
                                  process_name=process_name,
                                  agent_mtype=MT_TIMER,
                                  flags=AttachFlag.NORMAL)
        self._timers: Dict[int, TimerEntry] = {}
        self._timers_lock = threading.Lock()   # guards _timers across threads
        # a fixed-start request's key -> when its last round started: the same
        # request sent again (by a relay rule, as the round ends) goes on to
        # the next round, and never sends one twice
        self._sent_rounds: Dict[tuple, float] = {}
        self._next_ref = 1
        self._running  = False
        self._wake     = threading.Event()   # a timer was added or cancelled

    def run(self) -> None:
        """Connect and run the timer loop."""
        if not self._client.connect():
            print(f"\n  ERROR: Timer could not connect to router at {self.host}:{self.port}")
            print("  Is the router running?  Start it with: ./umm.sh start router")
            print("")
            return

        self._client.register(
            mtype    = MT_TIMER,
            subtype  = ST_REQUEST,
            callback = self._on_request,
            channel  = 0,   # ALL — accept requests from any channel
        )
        self._client.register(
            mtype    = MT_TIMER,
            subtype  = ST_CANCEL,
            callback = self._on_cancel,
            channel  = 0,   # ALL — accept cancels from any channel
        )
        # Register capability handler. If this instance uses a non-default
        # mtype (agent_type was overridden), patch the capability descriptor
        # so the content-match subscription uses the correct mtype.
        from dataclasses import replace as _replace
        cap = TIMER_CAPABILITY
        if MT_TIMER != MType.TIMER:
            cap = _replace(cap, mtype=MT_TIMER)
        self.CAPABILITY = cap
        self.register_capability_handler(self._client)
        self.register_debug_handler(self._client, MT_TIMER,
                                    debug=getattr(self, '_debug_flag', False))
        self.register_version_handler(self._client, MT_TIMER)
        self.register_shutdown_handler(self._client, MT_TIMER)
        self.log_info("Timer service running on %s:%d", self.host, self.port)
        self._running = True
        try:
            self._tick_loop()
        except KeyboardInterrupt:
            pass
        finally:
            self._running = False

    # ── request handling ──────────────────────────────────────────────────────

    def _on_request(self, msg: UMMMsg) -> None:
        """Parse a timer request and schedule the entry."""
        utime_handler = registry.get_by_name('UTime')
        int_handler   = registry.get_by_id(TLV_INT)

        now          = time.time()
        start_time   = 0.0
        interval     = 0.0
        count        = 1
        steps: List[TimerStep] = []
        gaps:  List[Optional[float]] = []   # the UTime written after each Msg
        got_start    = False
        got_interval = False
        got_count    = False
        days         = 0
        unit         = 'days'
        period       = 0.0                  # UTime[next-period]: start to start
        fixed        = False                # the start is a moment, not "from now"
        name         = ''                   # Char[name]

        if not msg.tdata.value:
            self._send_error("Empty timer request", msg)
            return

        tlvs = decode_all(msg.tdata.value)
        for tlv in tlvs:
            if utime_handler and tlv.type_id == utime_handler.TYPE_ID:
                ts = utime_handler.unpack(tlv.value)
                if tlv.meta == UTIME_META_START:
                    start_time = ts if ts >= RELATIVE_TIME else now + ts
                    fixed      = ts >= RELATIVE_TIME
                    got_start  = True
                elif tlv.meta == UTIME_META_NEXT_PERIOD:
                    if ts >= RELATIVE_TIME or ts <= 0:
                        self._send_error("UTime[next-period] is how long between repeats, "
                                         "in seconds (more than 0), not a time", msg)
                        return
                    period = ts
                elif ts >= RELATIVE_TIME:
                    start_time = ts
                    fixed      = True
                    got_start  = True
                elif steps:
                    # The gap after the Msg before it
                    if gaps[-1] is not None:
                        self._send_error("Two times after one Msg - give one gap "
                                         "between messages", msg)
                        return
                    gaps[-1] = ts
                else:
                    interval     = ts
                    got_interval = True

            elif int_handler and tlv.type_id == TLV_INT and tlv.meta in CALENDAR_UNITS:
                if days:
                    self._send_error("Give one of Int[days], Int[weeks], Int[months] and "
                                     "Int[years]", msg)
                    return
                days = struct.unpack('!i', tlv.value)[0]
                unit = CALENDAR_UNITS[tlv.meta]

            elif int_handler and tlv.type_id == TLV_INT and tlv.meta in (0, INT_META_COUNT):
                count     = struct.unpack('!i', tlv.value)[0]
                got_count = True

            elif tlv.type_id == TLV_STRING and tlv.meta == CHAR_META_NAME:
                name = self._name_of(tlv)
                if not name or len(name) > MAX_NAME:
                    self._send_error(f"A timer's Char[name] is 1 to {MAX_NAME} characters", msg)
                    return

            elif tlv.type_id == TLV_MSG:
                # Nested message spec: mtype(4) subtype(4) channel(2) flags(2) [TData]
                # Fixed 12-byte header; TLV payload follows.
                if len(tlv.value) < 12:
                    self._send_error("A Msg field is too short to be a message", msg)
                    return
                m_type, m_sub, m_chan, m_flags = struct.unpack('!iiHH', tlv.value[:12])
                steps.append(TimerStep(m_type, m_sub, tlv.value[12:], m_chan, m_flags))
                gaps.append(None)

        if not steps:
            self._send_error("Timer request has no message", msg)
            return
        if len(steps) > MAX_STEPS:
            self._send_error(f"Too many messages: a sequence has at most {MAX_STEPS}", msg)
            return
        if got_count and count < 0:
            self._send_error(f"Invalid count {count} - use 0 for continuous, positive integer for fixed repeat", msg)
            return

        if days and period:
            self._send_error("Give one period: Int[days] (weeks, months, years: by the "
                             "clock) or UTime[next-period] (an exact time), not both", msg)
            return
        if period and len(steps) == 1:
            interval, got_interval = period, True    # one message: the same thing
            if not got_count:
                count, got_count = 0, True           # repeats until cancelled
        if days:
            if days < 0:
                self._send_error(f"Invalid Int[{unit}] {days}: every how many {unit}, 1 or more", msg)
                return
            if not got_start:
                self._send_error(f"Int[{unit}] needs UTime[start], the time (and day) "
                                 f"to start (such as 21:00, or \"2026-12-31 23:59\")", msg)
                return
            # A sequence runs once on each of its days: each Msg, then the
            # UTime written after it (or the interval) before the next
            for n, (step, gap) in enumerate(zip(steps[:-1], gaps)):
                if gap is None and not got_interval:
                    self._send_error(f"No time after message {n + 1} of {len(steps)}: "
                                     f"write a UTime after it, or an interval before "
                                     f"the first", msg)
                    return
                step.gap = gap if gap is not None else interval
            # the last one's gap is nominal: the clock decides (_next_on_calendar)
            steps[-1].gap = max(0.0, days * NOMINAL_DAYS[unit] * 86400.0
                                - sum(st.gap for st in steps[:-1]))
            if not got_count:
                count = 0
        elif len(steps) == 1:
            # One message - as it has always been: a UTime written after it is
            # the interval too, and without a start the first goes one interval on
            if gaps[0] is not None:
                interval, got_interval = gaps[0], True
            if not got_start and not got_interval:
                self._send_error("Timer request has no time", msg)
                return
            steps[0].gap = interval
            if not got_start:
                start_time = now + interval
            if got_interval and not got_count:
                count = 0    # repeat forever when interval but no count given
            if got_interval and got_start and not got_count:
                count = 1    # one-shot absolute
        else:
            # A sequence: each Msg's own gap, or the interval; it starts at once
            for n, (step, gap) in enumerate(zip(steps, gaps)):
                if gap is None and not got_interval and n < len(steps) - 1:
                    self._send_error(f"No time after message {n + 1} of {len(steps)}: "
                                     f"write a UTime after it, or an interval before "
                                     f"the first", msg)
                    return
                step.gap = gap if gap is not None else interval
            if period:
                # from one round's start to the next: the last gap is what is left
                if gaps[-1] is not None:
                    self._send_error("A UTime after the last message and a "
                                     "UTime[next-period]: give one", msg)
                    return
                steps[-1].gap = period - sum(st.gap for st in steps[:-1])
                if steps[-1].gap <= 0:
                    self._send_error(f"UTime[next-period] {period:g} is not longer than "
                                     f"the sequence's own gaps "
                                     f"({sum(st.gap for st in steps[:-1]):g} s)", msg)
                    return
            if not got_count:
                count = 0
            if not got_start:
                start_time = now
        round_time = sum(s.gap for s in steps)
        if count != 1 and round_time <= 0:
            self._send_error("A repeating timer needs a time greater than 0 "
                             "between its messages", msg)
            return
        if count != 1 and len(steps) > 1 and steps[-1].gap <= 0:
            self._send_error(f"No time after the last message: write a UTime after it "
                             f"(the gap before the sequence starts again)", msg)
            return
        # An anchor and a period: a start already past goes at the first
        # time after now that is a whole number of periods on (by the clock,
        # for days), so a rule can keep sending "07:00, every day" - the time
        # it was written - and mean the next one.  With no period, a past
        # start goes now.
        anchor, k = start_time, 0
        # The same request again - the same moment, period, count and
        # messages - while the first is still running is one timer, not
        # two: two rules sending it, or one rule catching two copies of its
        # own message, would otherwise double it every round.  Only for a
        # fixed start: "in 5 s" sent twice is two different times.
        same = None
        if fixed:
            same = (name, round(anchor, 3), count, days, unit, tuple(
                (st.msg_mtype, st.msg_subtype, st.msg_channel, st.msg_flags, st.msg_tlvs,
                 round(st.gap, 3)) for st in steps))
        # A round this same request has already sent is not sent again, even
        # within LATE_GRACE: a rule that sends the request as its last message
        # arrives means the next round, not this one once more.
        with self._timers_lock:
            sent = self._sent_rounds.get(same) if same is not None else None
        again = sent is not None and start_time <= sent + 0.001
        if got_start and (start_time < now - LATE_GRACE or again):
            after = max(now, sent or 0.0)
            if days:
                start_time, k = _next_on_calendar(anchor, unit, days, 0, after)
            elif (period or got_interval or count != 1) and round_time > 0:
                import math
                start_time += math.ceil((after - start_time) / round_time) * round_time
                if start_time <= after:
                    start_time += round_time
            elif again:
                self._send_error("This request has been sent already, at its time: "
                                 "a time that has passed, and no period to go on to", msg)
                return
        with self._timers_lock:
            dup = next((e.ref for e in self._timers.values()
                        if same is not None and e.same == same), None)
            if dup is None:
                ref = self._next_ref
                self._next_ref += 1
        if dup is not None:
            self.log_info("Timer request the same as timer %d, which is still running: "
                          "not added again", dup)
            self._confirm(dup, msg, name)
            return
        replaced = None
        with self._timers_lock:
            if name:
                # in the one step, so there are never two, nor a moment with none
                old = next((r for r, e in self._timers.items() if e.name == name), None)
                replaced = self._timers.pop(old) if old is not None else None
            self._timers[ref] = TimerEntry(
                ref         = ref,
                next_fire   = start_time,
                count       = count,
                steps       = steps,
                req_msg_id  = msg.msg_id,
                req_origin_router = msg.origin.router,
                req_origin_id     = msg.origin.id,
                days        = days,
                unit        = unit,
                anchor      = anchor,
                k           = k,
                same        = same,
                name        = name,
            )
        self._wake.set()
        now = time.time()
        delay_s = max(0.0, start_time - now)
        count_str = '∞' if count <= 0 else str(count)
        if replaced is not None:
            who = (replaced.req_origin_router, replaced.req_origin_id)
            if who != (msg.origin.router, msg.origin.id):
                # two projects using one name, perhaps: say so
                self.log_warn("Timer '%s' (%d), requested by agent %d.%d, replaced by "
                              "agent %d.%d's request", name, replaced.ref, *who,
                              msg.origin.router, msg.origin.id)
            else:
                self.log_info("Timer '%s' (%d) replaced", name, replaced.ref)
        if len(steps) == 1:
            self.log_info("Timer %d scheduled: fires in %.1fs, interval=%.1fs, count=%s, ch=%d flags=0x%x",
                          ref, delay_s, round_time, count_str, steps[0].msg_channel,
                          steps[0].msg_flags)
        else:
            self.log_info("Timer %d scheduled: %d messages every %.2fs (gaps %s), starts in "
                          "%.1fs, rounds=%s", ref, len(steps), round_time,
                          ', '.join(f'{s.gap:g}' for s in steps), delay_s, count_str)

        self._confirm(ref, msg, name)

    @staticmethod
    def _name_of(tlv: TLV) -> str:
        return tlv.value.rstrip(b'\x00').decode('utf-8', 'replace').strip()

    def _confirm(self, ref: int, msg: UMMMsg, name: str = '') -> None:
        """TimerConfirmed: the reference, which request it answers, and its name."""
        # Send confirmation: subtype=ST_CONFIRMED, Int(ref), MsgRef(origin+msg_id)
        # MsgRef is globally unique — identifies the exact request message
        # across all agents/routers, not just within this agent's session.
        # Confirmation travels on ch1 (Confirm channel).
        int_t = registry.get_by_id(TLV_INT)
        if int_t:
            from ..types.builtin import MsgRefType as _MsgRef
            self._send(ST_CONFIRMED, tlvs=[
                int_t.make_tlv(ref),
                _MsgRef.make_tlv(
                    msg.origin.router,
                    msg.origin.id,
                    msg.msg_id,
                ),
                *([TLV(type_id=TLV_STRING, meta=CHAR_META_NAME,
                       value=name.encode('utf-8') + b'\x00')] if name else []),
            ], channel=reply_channel(msg, 2))

    def _on_cancel(self, msg: UMMMsg) -> None:
        """Cancel a scheduled timer.

        Accepts TLV_INT(ref), Char[name] or TLV_MSGREF(req_msg_id) to identify
        the timer.  TLV_MSGREF allows cancelling before the confirmation
        has been received (i.e. by the original request msg_id).
        """
        if not msg.tdata.value:
            self.log_warn("Cancel: no TLV data")
            return
        tlvs = decode_all(msg.tdata.value)
        ref = None
        req_msg_id = None
        name = ''
        for tlv in tlvs:
            if tlv.type_id == TLV_INT and ref is None:
                ref = struct.unpack('!i', tlv.value)[0]
            elif tlv.type_id == TLV_MSGREF and len(tlv.value) >= 12:
                req_msg_id = struct.unpack('!I', tlv.value[8:12])[0]
            elif tlv.type_id == TLV_STRING and tlv.meta == CHAR_META_NAME:
                name = self._name_of(tlv)
        with self._timers_lock:
            cancelled_ref   = None
            cancelled_entry = None
            if ref is not None and ref in self._timers:
                cancelled_entry = self._timers.pop(ref)
                cancelled_ref   = ref
            elif name and ref is None:
                for r, entry in list(self._timers.items()):
                    if entry.name == name:
                        cancelled_entry = self._timers.pop(r)
                        cancelled_ref   = r
                        break
            elif req_msg_id is not None:
                # Cancel by original request msg_id — useful before confirmation
                for r, entry in list(self._timers.items()):
                    if entry.req_msg_id == req_msg_id:
                        cancelled_entry = self._timers.pop(r)
                        cancelled_ref   = r
                        break
        if cancelled_ref is not None:
            # Cancellation across agents is allowed (e.g. an operator console
            # cancelling a runaway timer it did not create), but we flag it so
            # it is visible in the log and on the Confirm bus — useful when
            # tracking down "who cancelled my timer?" surprises with several
            # consoles or agents running at once.
            canceller = (msg.origin.router, msg.origin.id)
            requester = (cancelled_entry.req_origin_router,
                         cancelled_entry.req_origin_id)
            cross_agent = requester != (0, 0) and canceller != requester
            extra = None
            if cross_agent:
                self.log_warn(
                    "Timer %d cancelled by agent %d.%d but was requested by "
                    "agent %d.%d (cross-agent cancellation)",
                    cancelled_ref, canceller[0], canceller[1],
                    requester[0], requester[1])
                note = (f"Timer {cancelled_ref} cancelled by agent "
                        f"{canceller[0]}.{canceller[1]} "
                        f"(originally requested by agent "
                        f"{requester[0]}.{requester[1]})")
                # Machine-readable: a Bool(true) flag marks the cross-agent case,
                # and a MsgRef identifies the original requester.
                bool_t = registry.get_by_id(7)   # Bool
                from ..types.builtin import MsgRefType as _MsgRef
                extra = []
                if bool_t:
                    extra.append(bool_t.make_tlv(True))
                extra.append(_MsgRef.make_tlv(requester[0], requester[1], 0))
            else:
                self.log_info("Timer %d cancelled", cancelled_ref)
                note = f"Timer {cancelled_ref} cancelled"
            self._send_confirmed_msg(note, msg, extra_tlvs=extra)
        elif name and ref is None:
            # it may have gone off a moment ago: what was asked for is so
            self.log_debug("Cancel: no timer named '%s' is running", name)
            self._send_confirmed_msg(f"No timer named '{name}' is running", msg)
        else:
            self.log_warn("Cancel: ref=%s req_msg_id=%s not found", ref, req_msg_id)
            self._send_error(f"No timer with ref={ref} or req_msg_id={req_msg_id}", msg)
        return

    # ── tick loop ─────────────────────────────────────────────────────────────

    def _tick_loop(self) -> None:
        """
        Main timer loop.  Sleeps until the next timer is due, or until a timer
        is added or cancelled.  Blocking — call from the main thread after
        register().

        Each step is due a fixed time after the previous one was *due* (not
        after it fired), so lateness never adds up over the repeats.  If a
        timer falls more than a whole gap behind (the machine was suspended,
        say), it carries on from now rather than firing a burst to catch up.

        _timers is shared with the event-loop thread (_on_request/_on_cancel),
        so every access is guarded by _timers_lock.  We take a snapshot of
        due steps under the lock, then fire them outside it so we don't
        hold the lock across a network send.
        """
        while self._running:
            now = time.time()
            due = []
            with self._timers_lock:
                for ref, entry in list(self._timers.items()):
                    if now < entry.next_fire:
                        continue
                    due.append((entry.ref, entry.steps[entry.index]))
                    if entry.index == 0 and entry.same is not None:
                        self._sent_rounds.pop(entry.same, None)
                        self._sent_rounds[entry.same] = entry.next_fire
                        if len(self._sent_rounds) > 1000:
                            del self._sent_rounds[next(iter(self._sent_rounds))]
                    if not _advance(entry, now):
                        del self._timers[ref]
                        self.log_debug("Timer %d expired", ref)
                wait = min((e.next_fire for e in self._timers.values()), default=now + 0.5) - now
            for ref, step in due:
                self._fire(ref, step)
            if due:
                continue                                    # another may be due already
            self._wake.wait(min(max(wait, 0.0), 0.5))
            self._wake.clear()

    def _fire(self, ref: int, entry: TimerStep) -> None:
        """Schedule the timed message on the event loop — non-blocking.

        Using call_soon_threadsafe + create_task instead of the blocking
        self._client.send() avoids stalling the tick loop for up to 5 s
        on every pulse (send() calls fut.result(timeout=5) internally).
        At 120 ms pulse intervals with two belts this was enough to miss
        subsequent ticks and cause pulses to stall.
        """
        tlvs: Optional[List[TLV]] = None
        if entry.msg_tlvs:
            try:
                tlvs = decode_all(entry.msg_tlvs)
            except Exception:
                tlvs = None

        loop = self._client._loop
        if loop is None:
            self.log_error("_fire: no event loop — timer %d dropped", ref)
            return

        mtype, subtype = entry.msg_mtype, entry.msg_subtype
        self.log_debug("Timer %d firing: mtype=%d subtype=%d ch=%d",
                      ref, mtype, subtype, entry.msg_channel)

        async def _coro():
            try:
                await self._client._async_send(mtype, subtype, tlvs or [],
                                               entry.msg_flags,
                                               channel=entry.msg_channel)
            except Exception as exc:
                self.log_error("Timer %d fire failed: %s", ref, exc)

        loop.call_soon_threadsafe(lambda: loop.create_task(_coro()))

    # ── helpers ───────────────────────────────────────────────────────────────

    def _send(self, subtype: int, tlvs=None, channel: int = 1) -> None:
        """
        Schedule a send on the agent's event loop without blocking.

        Callbacks run inside the agent's event loop thread. Calling
        self._client.send() directly (or from a new thread) deadlocks
        because send() calls fut.result() which waits for the same loop.

        The fix: use call_soon_threadsafe to schedule the coroutine
        directly on the loop, bypassing the blocking fut.result() path.
        """
        loop = self._client._loop
        if loop is None:
            self.log_error("_send: no event loop available")
            return

        async def _coro():
            try:
                await self._client._async_send(MT_TIMER, subtype, tlvs, 0,
                                               channel=channel)
                self.log_debug("_send: subtype=%d sent OK", subtype)
            except Exception as exc:
                self.log_error("_send: subtype=%d FAILED: %s", subtype, exc)

        loop.call_soon_threadsafe(
            lambda: loop.create_task(_coro())
        )

    def _send_error(self, message: str, msg: 'UMMMsg' = None) -> None:
        """
        Send an error response on subtype=ST_ERROR (104), channel=2 (Confirm).
        """
        tlvs = [self._str_tlv(message)]
        if msg is not None:
            from ..types.builtin import MsgRefType as _MsgRef
            tlvs.append(_MsgRef.make_tlv(
                msg.origin.router,
                msg.origin.id,
                msg.msg_id,
            ))
        self._send(ST_ERROR, tlvs=tlvs,
                   channel=reply_channel(msg, 2) if msg is not None else 2)

    def _send_confirmed_msg(self, message: str, msg: 'UMMMsg' = None,
                            extra_tlvs: list = None) -> None:
        """
        Send a text confirmation on subtype=ST_CONFIRMED (103), channel=2 (Confirm).
        Used for cancel acknowledgement and other non-error confirmations.
        If msg is provided, includes a MsgRef correlation ID.
        Any TLVs in *extra_tlvs* are appended (e.g. a cross-agent-cancel flag).
        """
        tlvs = [self._str_tlv(message)]
        if msg is not None:
            from ..types.builtin import MsgRefType as _MsgRef
            tlvs.append(_MsgRef.make_tlv(
                msg.origin.router,
                msg.origin.id,
                msg.msg_id,
            ))
        if extra_tlvs:
            tlvs.extend(extra_tlvs)
        self._send(ST_CONFIRMED, tlvs=tlvs,
                   channel=reply_channel(msg, 2) if msg is not None else 2)

    @staticmethod
    def _str_tlv(text: str) -> TLV:
        return TLV(type_id=TLV_STRING,
                   value=text.encode('utf-8') + b'\x00')


# ── CLI entry point ───────────────────────────────────────────────────────────

def _main() -> None:
    import argparse
    logging.basicConfig(
        level=logging.WARNING,
        format='%(asctime)s %(levelname)-7s %(name)s: %(message)s',
    )
    from umm.cli import standard_parser, parse_standard, apply_permanent
    parser = standard_parser('UMM Timer service', default_type=None, default_name='Timer')
    args = parse_standard(parser)
    if args.version:
        print(UMM_VERSION_STR)
        return

    svc = TimerModule(host=args.host, port=args.port, process_name=args.name,
                      agent_type=args.type)
    svc._debug_flag = args.debug
    apply_permanent(svc._client, args)   # picked up by register_debug_handler
    try:
        svc.run()
    except KeyboardInterrupt:
        print("\nTimer stopped.")


if __name__ == '__main__':
    try:
        _main()
    except UMMConnectionError as e:
        print(f"\nERROR: {e}", file=sys.stderr)
        sys.exit(1)