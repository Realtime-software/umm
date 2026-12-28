"""
umm.modules.fsm
===============
Finite State Machine module — a UMM client that drives state transitions
based on received messages and sends messages on each transition.

Config file format (identical to original C++ FSM)::

    # Comments start with #
    STATE StartState
        NEXT_STATE State_1
            RCV_MSG  100,1 Int 1          # receive mtype=100 subtype=1 Int=1
            RCV_MSG  100,2 Int 1
            SND_MSG  101,1 Char "Going to state_1"
            SND_MSG  100,1 Int 3
        NEXT_STATE State_2
            RCV_MSG  100,1 Int 2
            SND_MSG  101,2 Char "Going to state_2"
    STATE State_1
        NEXT_STATE StartState
            RCV_MSG  100,1 Int 0
            RCV_MSG  110,1                # match mtype/subtype only, any data
            SND_MSG  101,1 Char "Going to StartState"
            SND_MSG  *300,10              # pass-through: re-send with new mtype/subtype

Pass-through SND_MSG (prefixed *): re-sends the received message with the
specified mtype,subtype, preserving the original TLV data.

Settings, before the first STATE, and what to send as it starts, and if it is
stopped in a state::

    SET after 30                      # Seconds to go on for
    SET cause "" movement sound       # What starts it (the values it may have)
    ON_START
        SND_MSG  Observer,ObserverStatus
    STATE Recording
        ON_STOP
            SND_MSG  Recorder,Stop
        NEXT_STATE Idle
            RCV_MSG  Observer,Ended Char[cause] $cause
            SND_MSG  Timer,Request UTime $after Int 1 Msg{20,1}

$after is the setting's value; a field whose setting is empty is left out.
SET with $camera is a setting that is the same as another until it is given a
value of its own.  A line can be for certain values of a setting only, and a text can hold what the message received said::

            SND_MSG  Speaker,Say Char "Movement, {Char[area]}" WHEN $alarm speech both

WHEN NOT is for the other values, and a value may be another setting:
WHEN NOT $with $camera.  A text inside a Msg{...} is filled in too, so a timer
can bring back what was received.  A pass-through line with fields sends those
in place of the ones received: SND_MSG *300,10 Int[index] $camera

A RCV_MSG line that ends with EVERY and a number is acted on no more than once
in that many seconds, counted afresh each time the state is entered::

            RCV_MSG  Observer,Level Int[index] $camera EVERY 20

Set (105), Char[name] and Char[value], changes one while it runs.

One file can be a machine for each camera, say, each in a state of its own::

    SET camera ""                     # Which camera
    EACH camera Int[index]

While camera is empty there is one for every Int[index] in the messages it
receives, with $camera that number; with a value there is only that one.

Run standalone::

    python -m umm.modules.fsm --config plant.fsm --router localhost --port 5000

Or embed::

    from umm.modules.fsm import FSMModule
    fsm = FSMModule(config_file="plant.fsm", host="localhost")
    fsm.run()
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import threading
import sys
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..agent import UMMAgent, UMMConnectionError, reply_channel
from ..core.tlv import TLV, TLVBuffer, decode_all, TLV_INT, TLV_MSG, TLV_STRING, META_NONE
from ..core.messages import MType, UMMSubType, SType, UMMMsg, UMM_VERSION_STR, DEFAULT_PORT, AttachFlag
from ..core.registry import registry
from ..core.meta import (INT_META_INDEX, INT_META_COUNT, CHAR_META_IDENTIFIER, CHAR_META_NAME,
                         CHAR_META_VALUE)
from ..mixins import DebugMixin, VersionMixin, ShutdownMixin
from ..capability import CapabilityMixin, FSM_CAPABILITY

logger = logging.getLogger(__name__)

# ── FSM mtype constants ───────────────────────────────────────────────────────

MT_FSM            = MType.FSM
ST_FSM_FORCE      = 101  # Force a state change
ST_FSM_RESTART    = 102  # Reload config, optional new start state
ST_FSM_STATUS     = 103  # Request current state
ST_FSM_STATE_INFO = 104  # Response: current state info
ST_FSM_SET        = 105  # Change a setting ($name in the file)

PASS_THROUGH_FLAG = 0x01   # M-word flag on SND_MSG meaning "forward original data"


# ── capability descriptor ─────────────────────────────────────────────────────
# FSM_CAPABILITY is in umm/capability.py (imported above), so the console and
# umm.capability --builtin show the same description the FSM answers with.


# ── multi-dimensional state names ────────────────────────────────────────────
#
# State names can be either:
#   Simple:    "Idle"
#   Tuple:     "(Idle, Running, BinsOK)"
#
# In NEXT_STATE definitions:
#   SAME       — keep current dimension value (only valid in tuple states)
#
# In STATE definitions:
#   *          — match any value for this dimension (wildcard)
#
# Priority: more specific states (fewer wildcards) are checked first.

WILDCARD = '*'
SAME     = 'SAME'


def parse_state_name(name: str) -> tuple:
    """
    Parse a state name into a tuple of dimension strings.

    "Idle"                    → ("Idle",)
    "(Idle, Running, BinsOK)" → ("Idle", "Running", "BinsOK")
    "(*, Running, *)"         → ("*", "Running", "*")
    "(SAME, EStopped, SAME)"  → ("SAME", "EStopped", "SAME")
    """
    name = name.strip()
    if name.startswith('(') and name.endswith(')'):
        parts = [p.strip() for p in name[1:-1].split(',')]
        return tuple(parts)
    return (name,)


def state_matches(current: tuple, pattern: tuple) -> bool:
    """
    Does *current* state match *pattern*?
    Pattern may contain '*' wildcards. SAME is not valid in patterns.
    States must have same number of dimensions.
    """
    if len(current) != len(pattern):
        return False
    return all(p == WILDCARD or p == c
               for c, p in zip(current, pattern))


def apply_next_state(current: tuple, next_spec: tuple) -> tuple:
    """
    Apply a NEXT_STATE spec to the current state.
    SAME in next_spec copies the current dimension value.
    """
    if len(current) != len(next_spec):
        # Different dimensions — just use next_spec as-is (no SAME possible)
        return next_spec
    return tuple(c if n == SAME else n
                 for c, n in zip(current, next_spec))


def wildcard_count(pattern: tuple) -> int:
    """Number of wildcard dimensions — used for priority (fewer = more specific)."""
    return sum(1 for p in pattern if p == WILDCARD)


def state_name_str(state: tuple) -> str:
    """Format a state tuple for display."""
    if len(state) == 1:
        return state[0]
    return f"({', '.join(state)})"


# ── data structures ───────────────────────────────────────────────────────────

@dataclass
class FsmMessage:
    """A RCV_MSG or SND_MSG entry parsed from the config file."""
    mtype:        int
    subtype:      int
    tlvs:         List[TLV]  = field(default_factory=list)
    pass_through: bool       = False   # SND_MSG * prefix
    every:        float      = 0.0     # RCV_MSG ... EVERY: seconds until it counts again
    at:           float      = 0.0     # when it last did


@dataclass
class Transition:
    """One NEXT_STATE block: triggers + actions."""
    next_state:  tuple        # tuple of dimension strings (may contain SAME)
    rcv_msgs:    List[FsmMessage] = field(default_factory=list)
    snd_msgs:    List[FsmMessage] = field(default_factory=list)


@dataclass
class State:
    """One STATE block — may contain wildcards in dimensions."""
    name:        tuple        # tuple of dimension strings (may contain *)
    transitions: List[Transition] = field(default_factory=list)
    on_stop:     List[FsmMessage] = field(default_factory=list)   # sent if stopped in it


@dataclass
class Setting:
    """One SET line: a value the file uses as $name."""
    name:    str
    value:   str
    allowed: List[str] = field(default_factory=list)   # empty: anything
    number:  bool      = False                         # only a number, 0 or more
    about:   str       = ''                            # the line's comment
    each:    str       = ''                            # EACH names it: 'number' or 'text'
    like:    str       = ''                            # while empty, it is the same as this one

    def check(self, value: str) -> str:
        """*value*, or ValueError if this setting cannot have it."""
        if self.allowed and value not in self.allowed:
            raise ValueError(f"{self.name} can be " + ', '.join(v or '"" (empty)' for v in self.allowed))
        if self.number and not _NUMBER.match(value) and not (self.like and value == ''):
            raise ValueError(f"{self.name} is a number, 0 or more, not '{value}'")
        if self.each == 'number' and value and not value.isdigit():
            raise ValueError(f"{self.name} is a number, or empty for every one, not '{value}'")
        if any(c in value for c in '"\0\r\n'):
            raise ValueError(f"{self.name} cannot hold a quote or a new line")
        return value


@dataclass
class Machine:
    """One of the machines of a file with EACH: its states, with the setting
    filled in, and the one it is in."""
    states: List[State]
    now:    tuple
    since:  float


# ── config file parser ────────────────────────────────────────────────────────

_NUMBER = re.compile(r'^\d+(\.\d+)?$')
_RECEIVED = re.compile(rb'\{\w+\[[^\]{}]+\]\}')            # {Char[area]}
_MSG_HEAD = 12                                           # a Msg field's bytes before its fields
_UP_TO_COMMENT = re.compile(r'(?:[^#"]|"[^"]*"|")*')     # a # in quotes is no comment


def parse_settings(lines: List[str]) -> Dict[str, Setting]:
    """The SET lines of a file: SET name value [other values allowed...]  # what it is"""
    found: Dict[str, Setting] = {}
    for n, raw in enumerate(lines, start=1):
        line = _UP_TO_COMMENT.match(raw).group()
        m = re.match(r'^\s*SET\s+(\S+)\s+(.*\S)\s*$', line, re.IGNORECASE)
        if not m:
            if re.match(r'^\s*SET\b', line, re.IGNORECASE):
                raise ValueError(f"line {n}: SET needs a name and a value (\"\" for none)")
            continue
        if not re.match(r'^[A-Za-z]\w*$', m.group(1)):
            raise ValueError(f"line {n}: '{m.group(1)}' cannot be a setting's name")
        values = [a if a is not None else b for a, b in
                  ((x.group(1), x.group(2)) for x in re.finditer(r'"([^"]*)"|(\S+)', m.group(2)))]
        found[m.group(1)] = Setting(
            name=m.group(1), value=values[0], allowed=values if len(values) > 1 else [],
            number=len(values) == 1 and bool(_NUMBER.match(values[0])),
            about=raw[len(line):].strip().lstrip('#').strip())
        like = re.match(r'^\$([A-Za-z]\w*)$', values[0]) if len(values) == 1 else None
        if like:
            if like.group(1) not in found or found[like.group(1)].like:
                raise ValueError(f"line {n}: {values[0]}: there is no SET {like.group(1)} with a value before it")
            s = found[m.group(1)]
            s.like, s.value, s.number = like.group(1), '', found[like.group(1)].number
    each = parse_each(lines)
    if each:
        if each[0] not in found:
            raise ValueError(f"EACH {each[0]}: there is no SET {each[0]}")
        found[each[0]].number = False                    # it may be empty too
        found[each[0]].each = 'text' if each[1] == TLV_STRING else 'number'
    return found


def parse_each(lines: List[str]) -> Optional[Tuple[str, int, int]]:
    """The EACH line of a file, EACH setting Type[field]: (setting, type, meta)."""
    for n, raw in enumerate(lines, start=1):
        line = _UP_TO_COMMENT.match(raw).group()
        if not re.match(r'^\s*EACH\b', line, re.IGNORECASE):
            continue
        m = re.match(r'^\s*EACH\s+([A-Za-z]\w*)\s+(\w+)\[([^\]]+)\]\s*$', line, re.IGNORECASE)
        handler = registry.get_by_name(m.group(2)) if m else None
        if handler is None:
            raise ValueError(f"line {n}: EACH takes a setting and a field, such as EACH camera Int[index]")
        return m.group(1), handler.TYPE_ID, _meta_word(handler.TYPE_ID, m.group(2), m.group(3))
    return None


def _fill_in(line: str, values: Dict[str, str]) -> str:
    """*line* with each $name replaced by its value.  A field that is only a
    $name, such as Char[cause] $cause, is left out when the value is empty."""
    def value(name: str) -> str:
        if name not in values:
            raise ValueError(f"${name}: there is no SET {name}")
        return values[name]

    def whole(m) -> str:
        v = value(m.group(2))
        if v == '':
            return ''
        return m.group(1) + (v if _NUMBER.match(v) else f'"{v}"')

    out = []
    for i, part in enumerate(re.split(r'("[^"]*")', line)):
        if i % 2 == 0:                                   # not in quotes
            part = re.sub(r'(\b[A-Za-z]\w*(?:\[[^\]]*\])?\s*[<>=!~*]*\s*)\$([A-Za-z]\w*)', whole, part)
        out.append(re.sub(r'\$([A-Za-z]\w*)', lambda m: value(m.group(1)), part))
    return ''.join(out)



def _when(line: str, settings: Dict[str, str], allowed: Dict[str, List[str]]) -> Tuple[str, bool]:
    """(*line* without its WHEN parts, whether it is wanted).  WHEN $name
    value [value...]: only while the setting has one of the values, or with
    WHEN NOT none of them; a value may be another $setting.  With more than
    one WHEN, all must hold."""
    marks = [m for m in re.finditer(r'"[^"]*"|\S+', line) if m.group() == 'WHEN']
    if not marks:
        return line, True
    ends, yes = [m.start() for m in marks[1:]] + [len(line)], True
    for m, end in zip(marks, ends):
        words = re.findall(r'"[^"]*"|\S+', line[m.end():end])
        negative = words[:1] == ['NOT']
        words = words[1:] if negative else words
        if len(words) < 2 or not re.match(r'^\$[A-Za-z]\w*$', words[0]):
            raise ValueError("WHEN takes a $setting and the values it is for")
        name, values = words[0][1:], [w.strip('"') for w in words[1:]]
        if name not in settings:
            raise ValueError(f"${name}: there is no SET {name}")
        for v in values:
            if v.startswith('$') and v[1:] not in settings:
                raise ValueError(f"{v}: there is no SET {v[1:]}")
        values = [settings[v[1:]] if v.startswith('$') else v for v in values]
        wrong = [v for v in values if allowed.get(name) and v not in allowed[name]]
        if wrong:
            raise ValueError(f"{name} can never be '{wrong[0]}'")
        yes = yes and (settings[name] in values) != negative
    return line[:marks[0].start()].rstrip(), yes


_EVERY = re.compile(r'\sEVERY(?:\s+(\S+))?(?=\s+WHEN\s|\s*$)')


def _every(line: str) -> Tuple[str, float]:
    """(*line* without its EVERY, the seconds it gives)."""
    m = _EVERY.search(re.sub(r'"[^"]*"', lambda q: '"' + '_' * (len(q.group()) - 2) + '"', line))
    if not m:
        return line, 0.0
    if not m.group(1) or not _NUMBER.match(m.group(1)):
        raise ValueError("EVERY takes a number of seconds")
    return line[:m.start()] + line[m.end():], float(m.group(1))


def _with_received(tlvs: List[TLV], msg: UMMMsg) -> List[TLV]:
    """*tlvs* with each {Type[name]} in a text replaced by that field of the
    message received, as the relay does; a time is written for a person to read,
    '14:32 on 27 December'.  A text it cannot fill stays as it is."""
    if not any(t.type_id in (TLV_STRING, TLV_MSG) and _RECEIVED.search(t.value) for t in tlvs):
        return tlvs
    from dataclasses import replace
    from .relay import fill_text
    _names()                          # project.conf's field names
    got, out = decode_all(msg.tdata.value) if msg.tdata.value else [], []
    utime = registry.get_by_name('UTime')

    def clock(m) -> str:
        try:
            meta = _meta_word(utime.TYPE_ID, 'UTime', m.group(1))
            value = next(t.value for t in got if (t.type_id, t.meta) == (utime.TYPE_ID, meta))
            at = time.localtime(utime.unpack(value))
        except (ValueError, StopIteration, OverflowError, OSError):
            return m.group()                             # fill_text says why
        return f"{time.strftime('%H:%M', at)} on {at.tm_mday} {time.strftime('%B', at)}"

    for t in tlvs:
        if t.type_id == TLV_MSG and _RECEIVED.search(t.value):
            inner = TLVBuffer()                          # after its mtype, subtype, channel, flags
            for x in _with_received(decode_all(t.value[_MSG_HEAD:]), msg):
                inner.add(x)
            t = replace(t, value=t.value[:_MSG_HEAD] + inner.encode())
        elif t.type_id == TLV_STRING and _RECEIVED.search(t.value):
            text = re.sub(r'\{UTime\[([^\]{}]+)\]\}', clock, t.value.rstrip(b'\0').decode('utf-8', 'replace'))
            text, why = fill_text(text, got)
            if why:
                logger.warning("FSM: %s", why)
            else:
                t = replace(t, value=text.encode() + b'\0')
        out.append(t)
    return out


def _in_place(received: List[TLV], given: List[TLV]) -> List[TLV]:
    """The fields received, with those *given* in place of the same ones."""
    given = list(given)
    out = []
    for t in received:
        i = next((i for i, g in enumerate(given) if (g.type_id, g.meta) == (t.type_id, t.meta)), None)
        out.append(t if i is None else given.pop(i))
    return out + given


def _names():
    """The send tool, with the names it knows loaded: messages, and fields."""
    from ..tools import send
    if send._NAMES is None:
        send._setup_names()
    return send


def _message_type(mtype: str, subtype: str) -> Tuple[int, int]:
    """'5001','101' or 'Timer','Request' as numbers; ValueError if unknown."""
    if mtype.isdigit() and subtype.isdigit():
        return int(mtype), int(subtype)
    return _names()._parse_mtype_subtype(f'{mtype},{subtype}')[:2]


def _meta_word(type_id: int, type_name: str, word: str) -> int:
    """The number of a field's [name], or the number itself."""
    word = word.strip()
    if word.isdigit():
        return int(word)
    _names()                          # project.conf's, and the examples'
    from ..core.meta import meta_registry
    for number, name in meta_registry.entries_for_type(type_id):
        if name.lower() == word.lower():
            return number
    raise ValueError(f"unknown field name '{word}' in {type_name}[{word}]: give its number")


def _in_braces(text: str) -> Tuple[str, str]:
    """What is inside the braces *text* opens with, and what follows them.
    A brace inside a quoted value does not count."""
    depth, quote = 0, ''
    for i, c in enumerate(text):
        if quote:
            quote = '' if c == quote else quote
        elif c in '"\'':
            quote = c
        elif c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                return text[1:i].strip(), text[i + 1:].strip()
    raise ValueError("Msg{ has no closing }")


def _msg_field(inner: str) -> bytes:
    """A Msg{...} field's value, from 'mtype,subtype[,channel] [fields]'."""
    import contextlib
    import io
    send = _names()
    with contextlib.redirect_stdout(io.StringIO()):       # it shows what it reads
        return send.parse_inner(inner)


def _parse_msg_line(line: str) -> FsmMessage:
    """
    Parse a RCV_MSG or SND_MSG line.

    Format:  mtype,subtype [TypeName value] [TypeName value] ...
    Example: 100,1 Int 42
             100,1 Char "hello world"
             110,1                        (mtype/subtype only, no data match)
             5513,113 Int[index] 1 Int[1218] = 0     (fields by name or number)
             Timer,Request Char[name] "x" UTime 30 Int 1 Msg{20,1 Int 5}
    """
    line = line.strip()
    pass_through = False
    if line.startswith('*'):
        pass_through = True
        line = line[1:].strip()

    # Parse mtype,subtype
    m = re.match(r'^([\w-]+)\s*,\s*([\w-]+)(.*)', line)
    if not m:
        raise ValueError(f"expected mtype,subtype but got '{line}'")
    mtype, subtype = _message_type(m.group(1), m.group(2))
    rest    = m.group(3).strip()

    tlvs: List[TLV] = []
    while rest:
        rest = rest.strip()
        if not rest or rest.startswith('#'):
            break

        # A message inside the message, as a timer request carries
        mm = re.match(r'^[Mm]sg\s*(?=\{)', rest)
        if mm:
            inner, rest = _in_braces(rest[mm.end():])
            tlvs.append(TLV(type_id=TLV_MSG, value=_msg_field(inner)))
            continue

        # Find type name
        tm = re.match(r'^(\w+)\s*(.*)', rest)
        if not tm:
            break
        type_name = tm.group(1)
        rest      = tm.group(2).strip()

        handler = registry.get_by_name(type_name)
        if handler is None:
            known = ', '.join(sorted(registry.all_names()))
            raise ValueError(
                f"Unknown TLV type '{type_name}'. "
                f"Known types: {known}"
            )

        # Optional meta qualifier, e.g.  Int meta=100 >= 0
        # A non-zero meta switches this condition from positional to key-based
        # matching at the router: it is tested against the message field with
        # the same (type, meta).  Several conditions sharing a meta therefore
        # AND together on one field — that is how a range is expressed:
        #   Int meta=100 >= 0   and   Int meta=100 <= 1999
        # Int[index] is the same as Int meta=4.
        meta_word = META_NONE
        mm = re.match(r'^\[([^\]]+)\]\s*(.*)', rest)
        if mm:
            meta_word = _meta_word(handler.TYPE_ID, type_name, mm.group(1))
            rest      = mm.group(2).strip()
        mm = re.match(r'^meta\s*=\s*(\d+)\s*(.*)', rest)
        if mm:
            meta_word = int(mm.group(1))
            rest      = mm.group(2).strip()

        # Parse match operator (optional — default EQ=0)
        mword = 0
        op_map = getattr(handler, 'OP_TEXT', {})
        for op_text in sorted(op_map.keys(), key=len, reverse=True):
            if rest.startswith(op_text):
                mword = op_map[op_text]
                rest  = rest[len(op_text):].strip()
                break

        # Parse value
        if not rest or rest.startswith('#'):
            # No value — type-only match
            tlvs.append(TLV(type_id=handler.TYPE_ID, match=mword, meta=meta_word))
            break

        # Quoted string?
        if rest.startswith('"'):
            end = rest.find('"', 1)
            if end == -1:
                value_str = rest[1:]
                rest      = ''
            else:
                value_str = rest[1:end]
                rest      = rest[end+1:].strip()
            value_bytes = handler.pack(value_str)
        else:
            # Unquoted token
            tok = re.match(r'^(\S+)(.*)', rest)
            if tok:
                value_str = tok.group(1)
                rest      = tok.group(2).strip()
                try:
                    value_bytes = handler.pack(handler.from_text(value_str))
                except Exception:
                    value_bytes = value_str.encode() + b'\x00'
            else:
                break

        tlvs.append(TLV(type_id=handler.TYPE_ID, value=value_bytes, match=mword, meta=meta_word))

    return FsmMessage(mtype=mtype, subtype=subtype, tlvs=tlvs,
                      pass_through=pass_through)


def parse_config(config_file: str | Path, values: Optional[Dict[str, str]] = None,
                 on_start: Optional[List[FsmMessage]] = None):
    """
    Parse an FSM config file.

    Returns (states, initial_state, sub_mode) where initial_state is the tuple
    name of the starting state (defaults to first STATE if not declared) and
    sub_mode is 'all', 'per-state', or None (directive absent).

    Supports both simple and multi-dimensional state names:
        STATE Idle
        STATE (Idle, Running, BinsOK)
        STATE (*, EStopped, *)          # wildcard dimensions

    Optional directives (before any STATE):
        INITIAL_STATE (Idle, Running, BinsOK)
        SUBSCRIPTIONS all               # register every trigger once (default)
        SUBSCRIPTIONS per-state         # subscribe per current state, re-sync

        SET after 30                    # a setting, $after below; *values* gives
                                        # others than the file's

    Before any STATE, ON_START with SND_MSG lines: sent when it starts, or starts
    again; they are added to *on_start* if it is given.  In a STATE, ON_STOP with SND_MSG lines:
    sent if the agent is stopped in it.

    And NEXT_STATE with SAME keyword:
        NEXT_STATE (SAME, EStopped, SAME)
        NEXT_STATE (Idle, Running, SAME)
    """
    states:  List[State]             = []
    current_state: Optional[State]   = None
    current_trans: Optional[Transition] = None
    initial_state_name: Optional[tuple] = None
    sub_mode: Optional[str] = None   # 'all' | 'per-state' | None (unspecified)

    with open(config_file, 'r', encoding='utf-8') as f:
        lines = f.readlines()

    try:
        found = parse_settings(lines)
        settings = {s.name: s.value for s in found.values()}
        allowed = {s.name: s.allowed for s in found.values()}
    except ValueError as exc:
        raise ValueError(f"{config_file}, {exc}") from None
    settings.update(values or {})
    for s in found.values():
        if s.like and settings[s.name] == '':
            settings[s.name] = settings[s.like]
    fill = (lambda text: _fill_in(text, settings)) if settings else (lambda text: text)

    # Join continuation lines (state names may span parens)
    joined = []
    buf    = ""
    for raw in lines:
        # a comment runs from # to the end of the line, unless it is in quotes
        line = _UP_TO_COMMENT.match(raw).group().rstrip()
        buf += line
        # If we have unclosed parens, continue accumulating
        if buf.count('(') > buf.count(')'):
            buf += ' '
            continue
        joined.append(buf)
        buf = ""
    if buf.strip():
        joined.append(buf)

    for lineno, line in enumerate(joined, start=1):
        stripped = line.strip()
        if not stripped:
            continue

        try:
            if re.match(r'^SET\s+', stripped, re.IGNORECASE):
                if current_state is not None:
                    raise ValueError("SET lines go before the first STATE")
                continue

            elif re.match(r'^EACH\s+', stripped, re.IGNORECASE):
                if current_state is not None:
                    raise ValueError("EACH goes before the first STATE")
                continue

            elif re.match(r'^INITIAL_STATE\s+', stripped, re.IGNORECASE):
                rest = stripped[13:].strip()
                initial_state_name = parse_state_name(rest)
                continue

            elif re.match(r'^SUBSCRIPTIONS\s+', stripped, re.IGNORECASE):
                # SUBSCRIPTIONS all        → register every trigger once (default)
                # SUBSCRIPTIONS per-state  → subscribe per current state, re-sync
                val = stripped.split(None, 1)[1].strip().lower()
                if val in ('per-state', 'per_state', 'dynamic'):
                    sub_mode = 'per-state'
                elif val in ('all', 'static', 'once'):
                    sub_mode = 'all'
                else:
                    raise ValueError(f"SUBSCRIPTIONS must be 'all' or 'per-state', got '{val}'")
                continue

            elif re.match(r'^STATE\s+', stripped, re.IGNORECASE):
                # Extract everything after STATE keyword
                rest = stripped[5:].strip()  # skip "STATE"
                name_tuple = parse_state_name(rest)
                current_state = State(name=name_tuple)
                current_trans = None
                states.append(current_state)

            elif re.match(r'^ON_START$', stripped, re.IGNORECASE):
                if current_state is not None:
                    raise ValueError("ON_START goes before the first STATE")
                current_trans = Transition(next_state=(),
                                           snd_msgs=on_start if on_start is not None else [])

            elif re.match(r'^ON_STOP$', stripped, re.IGNORECASE):
                if current_state is None:
                    raise ValueError("ON_STOP before STATE")
                # its SND_MSG lines are read as a transition's
                current_trans = Transition(next_state=(), snd_msgs=current_state.on_stop)

            elif re.match(r'^NEXT_STATE\s+', stripped, re.IGNORECASE):
                if current_state is None:
                    raise ValueError("NEXT_STATE before STATE")
                rest = stripped[10:].strip()  # skip "NEXT_STATE"
                name_tuple = parse_state_name(rest)
                current_trans = Transition(next_state=name_tuple)
                current_state.transitions.append(current_trans)

            elif re.match(r'^RCV_MSG\s+', stripped, re.IGNORECASE):
                if current_trans is None:
                    raise ValueError("RCV_MSG before NEXT_STATE")
                if not current_trans.next_state:
                    raise ValueError("ON_START and ON_STOP take only SND_MSG lines")
                rest, every = _every(stripped.split(None, 1)[1].strip())
                rest, wanted = _when(rest, settings, allowed)
                msg  = _parse_msg_line(fill(rest))
                msg.every = every
                if any(t.type_id == TLV_MSG for t in msg.tlvs):
                    raise ValueError("Msg{...} goes in a SND_MSG line, not a RCV_MSG")
                if wanted:
                    current_trans.rcv_msgs.append(msg)

            elif re.match(r'^SND_MSG\s+', stripped, re.IGNORECASE):
                if current_trans is None:
                    raise ValueError("SND_MSG before NEXT_STATE")
                rest, wanted = _when(stripped.split(None, 1)[1].strip(), settings, allowed)
                msg  = _parse_msg_line(fill(rest))
                if wanted:
                    current_trans.snd_msgs.append(msg)

        except ValueError as exc:
            raise ValueError(
                f"{config_file}, line {lineno}: {exc}\n"
                f"  >>> {stripped}"
            ) from None

    return states, initial_state_name, sub_mode


# ── FSM engine ────────────────────────────────────────────────────────────────

class FSMModule(CapabilityMixin, DebugMixin, VersionMixin, ShutdownMixin):
    """
    UMM Finite State Machine.

    Reads a config file, registers subscriptions for all RCV_MSGs across
    all states, and dispatches callbacks.  Only transitions whose current
    state matches are acted upon.

    Parameters
    ----------
    config_file : str or Path
        Path to the .fsm config file.
    host : str
        Router hostname.
    port : int
        Router port.
    process_name : str
        Name shown in the type directory.
    """

    AGENT_VERSION = "1.0.0"
    GROUP_VERSION = "1.0.0"
    BUILD         = "dev"

    def __init__(self, config_file: str | Path,
                 host: str = 'localhost', port: int = 5000,
                 process_name: str = 'FSM',
                 per_state_subs: bool = False,
                 agent_type: int = None) -> None:
        # Allow overriding the agent mtype for a project-scoped instance
        # (e.g. a tank-project FSM on 5005 instead of the default 5).
        global MT_FSM
        if agent_type is not None:
            MT_FSM = agent_type
        self.config_file  = Path(config_file)
        self.host         = host
        self.port         = port
        self.process_name = process_name
        # Subscription strategy.  Default False = register every trigger once
        # (static) and filter by state in the dispatcher.  True = the older
        # per-state model: subscribe only to the current state's triggers
        # (content-filtered at the router) and re-sync on each transition.
        # A SUBSCRIPTIONS directive in the .fsm file overrides this (set in load()).
        self._per_state_subs = per_state_subs

        self._states:      List[State]                       = []
        self._state_index: Dict[str, int]                   = {}
        self._current:     int                               = 0
        self._reg_map:     Dict[int, Tuple[int, int]]       = {}
        self._prev_reg_ids: set                             = set()
        # Active subscriptions keyed by signature (mtype, subtype, match) →
        # reg_id.  Lets _register_state() diff the desired subscription set
        # against the active one so shared subscriptions are not churned
        # across a state transition.
        self._sub_by_sig:  Dict[tuple, int]                 = {}
        self._initial_name: Optional[tuple]                 = None
        self._current_tuple: tuple                          = ()
        # reg_id → (transition_id, Transition)
        # _prev_reg_ids → reg_ids from the previous state, pending removal

        self._client = UMMAgent(host=host, port=port,
                                 process_name=process_name,
                                 agent_mtype=MT_FSM,
                                 flags=AttachFlag.NORMAL)
        self._last_origin: Optional[Tuple[int, int]] = None
        self._last_msg_id: int = 0
        self._settings: Dict[str, Setting] = {}     # the file's SET lines
        self._values:   Dict[str, str]     = {}     # what Set has changed
        self._on_start: List[FsmMessage]   = []     # the file's ON_START lines
        self._note  = ''                            # the last Set that was refused
        self._since = time.time()                   # when it came to this state
        self._each: Optional[Tuple[str, int, int]] = None   # the file's EACH line
        self._machines: Dict[str, Machine] = {}     # with EACH: those not in the first state
        self._idle: Dict[str, List[State]] = {}     # and what others' states were read as
        self._stopping = False
        self._exit = False                          # a program of its own (_main)

    # ── lifecycle ─────────────────────────────────────────────────────────────

    def load(self) -> None:
        """Parse config file and resolve state references."""
        with open(self.config_file, 'r', encoding='utf-8') as f:
            lines = f.readlines()
        self._settings, self._each = parse_settings(lines), parse_each(lines)
        self._machines, self._idle = {}, {}
        self._values = {k: v for k, v in self._values.items() if k in self._settings}
        on_start: List[FsmMessage] = []
        self._states, self._initial_name, _sub_mode = parse_config(
            self.config_file, self._values, on_start)
        self._on_start = on_start
        # A SUBSCRIPTIONS directive in the file overrides the launch default.
        if _sub_mode == 'per-state':
            self._per_state_subs = True
        elif _sub_mode == 'all':
            self._per_state_subs = False
        if self._each and self._per_state_subs:
            raise ValueError(f"{self.config_file}: EACH and SUBSCRIPTIONS per-state do not go together")
        self._state_index = {s.name: i for i, s in enumerate(self._states)}

        # Validate NEXT_STATE references — allowing SAME and * placeholders
        all_names = {s.name for s in self._states}
        for state in self._states:
            for trans in state.transitions:
                ns = trans.next_state
                # Build the concrete version (SAME → first dim as placeholder)
                concrete = tuple(
                    state.name[i] if d == SAME else d
                    for i, d in enumerate(ns)
                    if i < len(state.name)
                ) if len(ns) == len(state.name) else ns
                # Check that at least one state matches the concrete name
                # (wildcards in the target are not allowed — only in STATE defs)
                if WILDCARD in ns:
                    raise ValueError(
                        f"NEXT_STATE cannot contain wildcards: {state_name_str(ns)}")

        self.log_info("FSM loaded: %d states from %s",
                    len(self._states), self.config_file)

    def _send(self, mtype: int, subtype: int, tlvs=None, channel: int = 1) -> None:
        """Non-blocking send from callback thread — avoids deadlocking the event loop.

        FSM callbacks run inside the agent's event loop thread.  Calling
        self._client.send() directly blocks via fut.result(), which deadlocks
        because the event loop is the same thread.  Use call_soon_threadsafe
        to schedule the coroutine without blocking the callback.
        """
        loop = self._client._loop
        if loop is None:
            self.log_error("FSM._send: no event loop")
            return

        async def _coro():
            try:
                await self._client._async_send(mtype, subtype, tlvs, 0, channel=channel)
            except Exception as exc:
                self.log_error("FSM._send failed mtype=%d sub=%d: %s", mtype, subtype, exc)

        loop.call_soon_threadsafe(lambda: loop.create_task(_coro()))

    def run(self) -> None:
        """Connect, register all subscriptions, and run."""
        self.load()
        if not self._client.connect():
            raise RuntimeError("Could not connect to router")

        # Set initial state: INITIAL_STATE directive or first STATE in file
        if self._initial_name is not None:
            self._current_tuple = self._initial_name
        elif self._states:
            self._current_tuple = self._states[0].name
        self._register_all()
        # Register capability handler. If this instance uses a non-default
        # mtype (agent_type was overridden), patch the capability descriptor
        # so the content-match subscription uses the correct mtype.
        from dataclasses import replace as _replace
        cap = FSM_CAPABILITY
        if int(MT_FSM) != int(MType.FSM):
            cap = _replace(cap, mtype=int(MT_FSM))
        self.CAPABILITY = cap
        self.register_capability_handler(self._client,
                                         instance=self.process_name)
        self.register_debug_handler(self._client, MT_FSM,
                                    debug=getattr(self, '_debug_flag', False))
        self.register_version_handler(self._client, MT_FSM)
        self.register_shutdown_handler(self._client, MT_FSM)

        # The agent framework renews every subscription itself, these too: to
        # register them again would leave one more set at each reconnect.
        # A new router numbers agents and messages from the start, so the last
        # message of the old one must not make a new one look like a repeat.
        def _on_reconnect():
            self._last_origin = self._last_msg_id = None
            self._register_state(self._current_tuple)    # adds only what is missing
            self.log_info("FSM reconnected (state: %s)",
                          state_name_str(self._current_tuple))

        self._client.on_reconnect = _on_reconnect

        self.log_info("FSM running. Initial state: %s",
                      state_name_str(self._current_tuple))
        self._send_all(self._on_start)
        self._client.run()

    def _register_triggers(self) -> None:
        """Register one subscription per distinct (mtype, subtype) that appears
        as an RCV_MSG trigger in ANY state — once, with no content filter.

        Content matching and current-state gating are both done in
        _find_matching_transition (it only scans transitions of the state the
        FSM is currently in, and checks the message TLVs).  So a single static
        set of subscriptions is sufficient: the FSM no longer re-subscribes on
        every state change, which removes the per-transition register/unregister
        churn (and the reg_id pressure that came with it).

        Trade-off: the router no longer content-filters per state, so the FSM
        receives every message on these (mtype, subtype) pairs and discards the
        ones that do not match the current state.  For FSM trigger types this
        traffic is small; if a specific trigger is ever high-rate, register it
        with its match_tlvs to push that filter back to the router.

        Idempotent — only pairs not already active are registered, so it is safe
        to call at startup, on reconnect, and after a config reload.
        """
        desired: Dict[Tuple[int, int], None] = {}
        for state in self._states:
            for trans in state.transitions:
                for rcv in trans.rcv_msgs:
                    desired[(rcv.mtype, rcv.subtype)] = None

        for sig in desired:
            if sig in self._sub_by_sig:
                continue
            reg_id = self._client.register(
                mtype      = sig[0],
                subtype    = sig[1],
                callback   = self._on_message,
                match_tlvs = None,
                channel    = 0,
                dont_send_self = True,
            )
            self._sub_by_sig[sig] = reg_id
            self._reg_map[reg_id] = sig
            self.log_debug("Registered trigger mtype=%d subtype=%d reg=%d",
                           sig[0], sig[1], reg_id)

    # Dispatcher: choose the subscription strategy.  Called at startup, on
    # reconnect, and after a config reload.  Per-state mode re-syncs on every
    # transition (see _on_message); static mode registers once and never churns.
    def _register_state(self, state_tuple: tuple = None) -> None:
        if self._per_state_subs:
            self._register_state_dynamic(state_tuple
                                         if state_tuple is not None
                                         else self._current_tuple)
        else:
            self._register_triggers()

    def _register_state_dynamic(self, state_tuple: tuple) -> None:
        """Per-state subscription model (opt-in via SUBSCRIPTIONS per-state or
        --subscriptions per-state).

        Subscribe only to the triggers of the state(s) matching *state_tuple*,
        content-filtered at the router, and diff against the currently-active
        set so subscriptions shared between the old and new state are not
        churned.  Use this when a trigger is high-rate and you want the router
        (not the FSM) to filter it; the cost is register/unregister on each
        transition.  Dispatch still goes through _find_matching_transition, so
        keeping a subscription across a transition is safe.
        """
        desired: Dict[tuple, Tuple[int, int, Optional[list]]] = {}
        for state in self._states:
            if not state_matches(state_tuple, state.name):
                continue
            for trans in state.transitions:
                for rcv in trans.rcv_msgs:
                    sig = (rcv.mtype, rcv.subtype,
                           tuple((t.type_id, t.meta, t.match, t.value)
                                 for t in rcv.tlvs))
                    if sig not in desired:
                        desired[sig] = (rcv.mtype, rcv.subtype,
                                        rcv.tlvs if rcv.tlvs else None)

        for sig in list(self._sub_by_sig):
            if sig not in desired:
                reg_id = self._sub_by_sig.pop(sig)
                self._client.unregister(reg_id)
                self._reg_map.pop(reg_id, None)

        for sig, (mtype, subtype, match_tlvs) in desired.items():
            if sig in self._sub_by_sig:
                continue
            reg_id = self._client.register(
                mtype      = mtype,
                subtype    = subtype,
                callback   = self._on_message,
                match_tlvs = match_tlvs,
                channel    = 0,
                dont_send_self = True,
            )
            self._sub_by_sig[sig] = reg_id
            self._reg_map[reg_id] = (mtype, subtype)

    def _unregister_state(self) -> None:
        """Unregister all current state subscriptions."""
        for reg_id in list(self._reg_map):
            self._client.unregister(reg_id)
            self.log_debug("Unregistered reg=%d", reg_id)
        self._reg_map.clear()
        self._sub_by_sig.clear()

    def _unregister_state_except_current(self) -> None:
        """No-op retained for compatibility.

        Removal of stale subscriptions is now handled inside _register_state(),
        which diffs the desired subscription set against the active one.  This
        method is kept so existing call sites remain valid.
        """
        self._prev_reg_ids.clear()

    def _register_all(self) -> None:
        """Register subscriptions for every RCV_MSG in every state/transition.

        Used only during restart (when current state is being reset).
        Normal operation uses _register_state / _unregister_state.
        """
        self._register_state(self._current_tuple)

        # Register command messages
        self._client.register(
            mtype    = MT_FSM,
            subtype  = ST_FSM_FORCE,
            callback = self._on_force_state,
            channel  = 0,   # ALL
        )
        self._client.register(
            mtype    = MT_FSM,
            subtype  = ST_FSM_RESTART,
            callback = self._on_restart,
            channel  = 0,   # ALL
        )
        self._client.register(
            mtype    = MT_FSM,
            subtype  = ST_FSM_STATUS,
            callback = self._on_status_request,
            channel  = 0,   # ALL
        )
        self._client.register(
            mtype    = MT_FSM,
            subtype  = ST_FSM_SET,
            callback = self._on_set,
            channel  = 0,   # ALL
        )

    # ── settings, and stopping ────────────────────────────────────────────────

    def _for_each(self, values: Optional[Dict[str, str]] = None) -> bool:
        """Whether there is a machine for each value now: EACH's setting is empty."""
        if not self._each:
            return False
        name = self._each[0]
        return (self._values if values is None else values).get(name, self._settings[name].value) == ''

    def _first(self) -> tuple:
        return self._initial_name or self._states[0].name

    def _states_for(self, key: str) -> List[State]:
        """The file's states with EACH's setting being *key*."""
        if key not in self._idle:
            if len(self._idle) >= 100:
                self._idle.clear()
            self._idle[key] = parse_config(self.config_file, {**self._values, self._each[0]: key}, [])[0]
        return self._idle[key]

    def _which(self, msg: UMMMsg) -> Optional[str]:
        """The value of EACH's field in *msg*, or None if it has none."""
        _, type_id, meta = self._each
        for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
            if (t.type_id, t.meta) == (type_id, meta):
                key = str(registry.get_by_id(type_id).unpack(t.value))
                try:
                    return self._settings[self._each[0]].check(key) or None
                except ValueError:
                    return None
        return None

    def _on_stop_messages(self, states=None, now=None) -> List[FsmMessage]:
        """The ON_STOP lines of the state it is in (of the most specific one)."""
        states, now = self._states if states is None else states, now or self._current_tuple
        here = [s for s in states if s.on_stop and state_matches(now, s.name)]
        return min(here, key=lambda s: wildcard_count(s.name)).on_stop if here else []

    def _all_on_stop(self) -> List[FsmMessage]:
        """The same, of each machine there is."""
        if not self._for_each():
            return self._on_stop_messages()
        return [x for m in list(self._machines.values()) for x in self._on_stop_messages(m.states, m.now)]

    def _waiting_for(self, states=None, now=None) -> List[FsmMessage]:
        states, now = self._states if states is None else states, now or self._current_tuple
        return [m for s in states if state_matches(now, s.name)
                for t in s.transitions for m in t.rcv_msgs]

    def _on_set(self, msg: UMMMsg) -> None:
        """Set: Char[name] and Char[value], once or more.  All of them, or none."""
        words = [(t.meta, t.value.rstrip(b'\0').decode('utf-8', 'replace'))
                 for t in (decode_all(msg.tdata.value) if msg.tdata.value else [])
                 if t.type_id == TLV_STRING]
        changes = dict(zip((v for m, v in words if m == CHAR_META_NAME),
                           (v for m, v in words if m == CHAR_META_VALUE)))
        try:
            if not changes:
                raise ValueError('Set takes Char[name] and Char[value]')
            for name, value in changes.items():
                if name not in self._settings:
                    raise ValueError(f"there is no setting '{name}' in {self.config_file.name}")
                self._settings[name].check(value)
            values = {**self._values, **changes}
            on_start: List[FsmMessage] = []
            states, _, _ = parse_config(self.config_file, values, on_start)
        except Exception as exc:
            self._note = str(exc)
            self.log_error("FSM setting refused: %s", exc)
            self._send_state_info(reply_channel(msg, 1))
            return
        self._note = ''
        undo, waiting = self._on_stop_messages(), self._waiting_for()
        was_each, end = self._for_each(), self._all_on_stop()
        self._values, self._states, self._on_start = values, states, on_start
        self._state_index = {s.name: i for i, s in enumerate(states)}
        self._idle = {}
        if self._each and (was_each or self._for_each()):
            self._set_each(was_each, end)
            self.log_info("FSM settings: %s", ', '.join(f'{k}={v}' for k, v in changes.items()))
            self._send_state_info(reply_channel(msg, 1))
            return
        # What it waits for here, or would have to undo, has changed (another
        # camera, say): undo it as it was begun, and start again.
        again = (undo, waiting) != (self._on_stop_messages(), self._waiting_for())
        if again:
            self._send_all(undo)
            self._current_tuple = self._initial_name or states[0].name
            self._since = time.time()
        self._register_state(self._current_tuple)
        if again:
            self._send_all(self._on_start)
        self.log_info("FSM settings: %s", ', '.join(f'{k}={v}' for k, v in changes.items()))
        self._send_state_info(reply_channel(msg, 1))

    def _set_each(self, was_each: bool, end: List[FsmMessage]) -> None:
        """After Set, in a file with EACH: from each to one, or one to each, they
        all end; otherwise only those whose state waits for something else now."""
        if was_each != self._for_each():
            self._send_all(end)
            self._machines = {}
            self._current_tuple, self._since = self._first(), time.time()
            self._send_all(self._on_start)
        for key, m in list(self._machines.items()):
            states = self._states_for(key)
            undo = self._on_stop_messages(m.states, m.now)
            if (undo, self._waiting_for(m.states, m.now)) != (
                    self._on_stop_messages(states, m.now), self._waiting_for(states, m.now)):
                self._send_all(undo)
                del self._machines[key]
            else:
                m.states = states
        self._register_state(self._current_tuple)

    def _send_all(self, msgs: List[FsmMessage]) -> None:
        for m in msgs:
            self._send(mtype=m.mtype, subtype=m.subtype, tlvs=m.tlvs or None)

    def _on_shutdown_request(self) -> None:
        self.stop()

    def stop(self, *_) -> None:
        """Send the state's ON_STOP messages, and end.  On a thread of its own:
        it is called from the event loop, or a signal, and sending needs both."""
        if self._stopping:
            return
        self._stopping = True

        def end():
            try:
                for m in self._all_on_stop():
                    self._client.send(m.mtype, m.subtype, m.tlvs or None)
            except Exception as exc:
                self.log_error("FSM: ON_STOP not sent: %s", exc)
            self._client.disconnect()
            if self._exit:
                os._exit(0)
        threading.Thread(target=end, daemon=True).start()

    # ── message callbacks ─────────────────────────────────────────────────────

    def _find_matching_transition(self, rcv_mtype: int,
                                    rcv_subtype: int,
                                    msg: Optional['UMMMsg'] = None,
                                    states=None, now=None,
                                    since: Optional[float] = None) -> Optional[Transition]:
        """
        Find the best matching transition for the current state and
        incoming mtype/subtype.

        Multi-dimensional matching:
          - Current state is a tuple e.g. (Idle, Running, BinsOK)
          - STATE patterns may contain * wildcards
          - More specific patterns (fewer wildcards) take priority
          - NEXT_STATE may contain SAME placeholders (resolved at transition time)
        """
        from umm.core.registry import registry as _registry
        from umm.core.tlv import decode_all as _decode_all

        # Pre-decode message TLVs for content matching
        msg_tlvs: list = []
        if msg is not None and msg.tdata and msg.tdata.value:
            try:
                msg_tlvs = list(_decode_all(msg.tdata.value))
            except Exception:
                pass

        best_trans:    Optional[Transition] = None
        best_wildcards: int                 = 999
        best_rcv:      Optional[FsmMessage] = None
        clock = time.time()
        since = self._since if since is None else since

        now = now or self._current_tuple
        for state in self._states if states is None else states:
            # Check if this state pattern matches the current state
            if not state_matches(now, state.name):
                continue

            # Among matching states, prefer fewer wildcards
            wc = wildcard_count(state.name)
            if wc > best_wildcards:
                continue

            # Find a transition in this state that matches the message
            for trans in state.transitions:
                for rcv in trans.rcv_msgs:
                    if rcv.mtype != rcv_mtype or rcv.subtype != rcv_subtype:
                        continue
                    # Check content match TLVs if present
                    if rcv.tlvs and msg_tlvs:
                        content_ok = True
                        for sub_tlv in rcv.tlvs:
                            matched = any(
                                _registry.match(m_tlv, sub_tlv)
                                for m_tlv in msg_tlvs
                                if m_tlv.type_id == sub_tlv.type_id
                            )
                            if not matched:
                                content_ok = False
                                break
                        if not content_ok:
                            continue
                    if rcv.every and rcv.at >= since and 0 <= clock - rcv.at < rcv.every:
                        continue
                    if wc < best_wildcards:
                        best_wildcards = wc
                        best_trans     = trans
                        best_rcv       = rcv
                    break

        if best_rcv is not None:
            best_rcv.at = clock
        return best_trans

    def _on_message(self, msg: UMMMsg) -> None:
        """Called for every matched subscription message."""
        # Deduplicate (same origin + msgId = duplicate from multiple subs)
        origin_key = (msg.origin.router, msg.origin.id)
        if origin_key == self._last_origin and msg.msg_id == self._last_msg_id:
            return
        self._last_origin = origin_key
        self._last_msg_id = msg.msg_id

        if self._stopping:
            return

        key = m = None
        if self._for_each():
            key = self._which(msg)
            if key is None:
                return
            m = self._machines.get(key) or Machine(self._states_for(key), self._first(), 0.0)
            trans = self._find_matching_transition(msg.mtype, msg.subtype, msg, m.states, m.now, m.since)
        else:
            trans = self._find_matching_transition(msg.mtype, msg.subtype, msg)
        if trans is None:
            return

        # Send all SND_MSGs for this transition
        for snd in trans.snd_msgs:
            if snd.pass_through:
                self._send(
                    mtype   = snd.mtype,
                    subtype = snd.subtype,
                    tlvs    = _in_place(decode_all(msg.tdata.value) if msg.tdata.value else [],
                                        _with_received(snd.tlvs, msg)) or None,
                )
            else:
                self._send(
                    mtype   = snd.mtype,
                    subtype = snd.subtype,
                    tlvs    = _with_received(snd.tlvs, msg) if snd.tlvs else None,
                )

        if m is not None:
            old, m.now = m.now, apply_next_state(m.now, trans.next_state)
            if m.now != old:
                self._since = m.since = time.time()
                self.log_info("FSM state change, %s %s: %s → %s", self._each[0], key,
                              state_name_str(old), state_name_str(m.now))
            if m.now == self._first():
                self._machines.pop(key, None)            # as good as new
            else:
                self._machines[key] = m
            return

        # Apply state transition (resolve SAME placeholders)
        old_str = state_name_str(self._current_tuple)
        old_tuple = self._current_tuple
        self._current_tuple = apply_next_state(self._current_tuple,
                                               trans.next_state)
        new_str = state_name_str(self._current_tuple)
        self.log_debug("FSM: %s → %s", old_str, new_str)

        # Subscriptions are static by default (all triggers registered once),
        # so a state change needs no re-subscription — _find_matching_transition
        # gates on the current state.  In opt-in per-state mode, re-sync the
        # current state's subscriptions.
        if self._current_tuple != old_tuple:
            self._since = time.time()
            self.log_info("FSM state change: %s → %s", old_str, new_str)
            if self._per_state_subs:
                self._register_state_dynamic(self._current_tuple)

    def _on_status_request(self, msg: UMMMsg) -> None:
        """Respond to a GetState request (ST_FSM_STATUS) with the current state.

        Replies on (MT_FSM, ST_FSM_STATE_INFO) with:
            Int(state_index)  Char(state_name)  Int(state_count)  JSON
        The JSON is for its tab: states, settings, since (when it came to this
        state) and note.  With EACH the state is that of the machine that changed
        last and is not in the first one, and each is all of those: value, state
        and since.  Any agent — the GUI, the parser, another FSM — can query this to see
        where the machine currently is (e.g. to spot a state it is stuck in).
        """
        self._send_state_info(reply_channel(msg, 1))

    def _send_state_info(self, channel: int = 1) -> None:
        idx, now, since, each = -1, self._current_tuple, self._since, None
        if self._for_each():
            each = [{'value': k, 'state': state_name_str(m.now), 'since': round(m.since, 1)}
                    for k, m in sorted(self._machines.items(), key=lambda x: (len(x[0]), x[0]))]
            last = max(self._machines.values(), key=lambda m: m.since, default=None)
            now = last.now if last else self._first()
            since = last.since if last else since
        for i, s in enumerate(self._states):
            if s.name == now or state_matches(now, s.name):
                idx = i
                break
        name = state_name_str(now)
        self.log_info("FSM state query → %s (index %d)", name, idx)
        name_bytes = name.encode('utf-8') + b'\x00'
        tlvs = [
            TLV(type_id=TLV_INT,    meta=INT_META_INDEX,       value=struct.pack('!i', idx)),
            TLV(type_id=TLV_STRING, meta=CHAR_META_IDENTIFIER, value=name_bytes),
            TLV(type_id=TLV_INT,    meta=INT_META_COUNT,       value=struct.pack('!i', len(self._states))),
            registry.get_by_name('JSON').make_tlv(json.dumps({
                'states': [state_name_str(s.name) for s in self._states],
                'file': self.config_file.name, 'since': round(since, 1), 'note': self._note,
                'settings': [{'name': s.name, 'value': self._values.get(s.name, s.value),
                              'allowed': s.allowed, 'number': s.number, 'about': s.about,
                              **({'each': True} if s.each else {}),
                              **({'like': s.like} if s.like else {})}
                             for s in self._settings.values()],
                **({} if each is None else {'each': each})})),
        ]
        self._send(MT_FSM, ST_FSM_STATE_INFO, tlvs, channel=channel)

    def _on_force_state(self, msg: UMMMsg) -> None:
        """Force a state change via UMM message."""
        if self._for_each():
            self.log_error("FSM: a state cannot be forced while there is a machine for each %s", self._each[0])
            return
        tlvs = decode_all(msg.tdata.value) if msg.tdata.value else []
        for tlv in tlvs:
            if tlv.type_id == TLV_INT:
                state_num = struct.unpack('!i', tlv.value)[0]
                if 0 <= state_num < len(self._states):
                    self._current = state_num
                    self._current_tuple = self._states[state_num].name
                    self._since = time.time()
                    if self._per_state_subs:
                        self._register_state_dynamic(self._current_tuple)
                    self.log_info("FSM forced to state %d: %s",
                                state_num, self._states[state_num].name)
                break

    def _on_restart(self, msg: UMMMsg) -> None:
        """Reload config file, optionally starting at a new state."""
        new_start = 0
        tlvs = decode_all(msg.tdata.value) if msg.tdata.value else []
        for tlv in tlvs:
            if tlv.type_id == TLV_INT:
                new_start = struct.unpack('!i', tlv.value)[0]
        self.log_info("FSM restarting from config %s at state %d",
                    self.config_file, new_start)
        # On restart: unregister old first (no new state yet to protect),
        # then reload and register the initial state.
        self._unregister_state()
        self._states.clear()
        self._state_index.clear()
        self.load()
        self._current = max(0, min(new_start, len(self._states) - 1))
        if self._initial_name:
            self._current_tuple = self._initial_name
        else:
            self._current_tuple = self._states[self._current].name
        self._since = time.time()
        self._register_state(self._current_tuple)
        self._send_all(self._on_start)

    @property
    def current_state(self) -> str:
        """Name of the current FSM state as a display string."""
        return state_name_str(self._current_tuple)

    @property
    def current_state_tuple(self) -> tuple:
        """Current state as a tuple of dimension values."""
        return self._current_tuple


# ── CLI entry point ───────────────────────────────────────────────────────────

def _main() -> None:
    import argparse
    logging.basicConfig(
        level=logging.WARNING,
        format='%(asctime)s %(levelname)-7s %(name)s: %(message)s',
    )
    from umm.cli import standard_parser, parse_standard, apply_permanent
    parser = standard_parser('UMM Finite State Machine', default_type=None, default_name='FSM')
    parser.add_argument('--config',  required=True, help='FSM config file (.fsm)')
    parser.add_argument('--subscriptions', choices=['all', 'per-state'], default='all',
                        help="Subscription strategy: 'all' (default) registers every "
                             "trigger once and filters by state in the FSM; 'per-state' "
                             "subscribes only to the current state's triggers (router-side "
                             "content filtering) and re-syncs on each transition. A "
                             "SUBSCRIPTIONS directive in the .fsm file overrides this.")
    args = parse_standard(parser)
    if args.version:
        print(UMM_VERSION_STR)
        return

    fsm = FSMModule(config_file=args.config, host=args.host,
                    port=args.port, process_name=args.name,
                    per_state_subs=(args.subscriptions == 'per-state'),
                    agent_type=args.type)
    fsm._debug_flag = args.debug
    apply_permanent(fsm._client, args)
    fsm._exit = True
    if hasattr(signal, 'SIGTERM'):
        signal.signal(signal.SIGTERM, fsm.stop)        # how runumm stops an agent
    signal.signal(signal.SIGINT, fsm.stop)
    try:
        fsm.run()
    except KeyboardInterrupt:
        print("\nFSM stopped.")


if __name__ == '__main__':
    try:
        _main()
    except UMMConnectionError as e:
        print(f"\nERROR: {e}", file=sys.stderr)
        sys.exit(1)