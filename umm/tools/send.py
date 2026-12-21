"""
umm/tools/send.py
=================
umm-send — inject messages into a UMM system from the command line.

Usage
-----
Single message:
    python3 -m umm.tools.send --router localhost --port 5300 \\
        20,1 Float 85.3  Char "sensor_1"

By name — any part of mtype,subtype may be a name instead of a number:
    python3 -m umm.tools.send Timer,Request ...
    python3 -m umm.tools.send Pump,101 Int 3 Bool true
Names come from the supplied agents, umm_names.conf, project.conf (and
--names / --project files), and — for a name none of those know — from the
running agents themselves, which are asked for their capabilities.

On another channel - a third number after mtype,subtype (default 1):
    python3 -m umm.tools.send 20,1,3 Char "on the debug channel"

With match operator (for testing subscriptions):
    python3 -m umm.tools.send ... Float > 80.0

Timer request — fire mtype=20,subtype=1 every 5 seconds forever:
    python3 -m umm.tools.send --timer 5 --timer-mtype 20 --timer-subtype 1 \\
        Float 85.3

System shutdown (requires --trusted):
    python3 -m umm.tools.send --trusted --shutdown
    python3 -m umm.tools.send --trusted --shutdown --delay 30 "Scheduled maintenance"

From a script file:
    python3 -m umm.tools.send --file scenario.umm

Replay a parser recording:
    python3 -m umm.tools.send --replay session.json
    python3 -m umm.tools.send --replay session.json --speed 2.0
    python3 -m umm.tools.send --replay session.json --timestamps original

Interactive REPL mode:
    python3 -m umm.tools.send --router localhost --port 5300 --interactive
    python3 -m umm.tools.send --router localhost --port 5300 --trusted --interactive

Script file format
------------------
One message per line.  Blank lines and # comments are ignored.

    # scenario.umm
    # Send a temperature reading
    20,1 Float 85.3 Char "sensor_1"

    # Wait 1 second
    wait 1.0

    # Send an alarm
    20,2 Char "High temperature" Int 3

    # Send a timer request (fires mtype=20,subtype=99 every 10s)
    timer 10.0 repeat -1 -> 20,99 Int 1

TLV format in arguments
-----------------------
TypeName [operator] value

TLV type names are case-insensitive: Int, int, INT are all equivalent.

    Int 42
    Float 85.3
    Char "hello world"        (quotes optional if no spaces)
    Bool true
    Int > 80                  (operator for testing match criteria)
    Float >= 0.5
    Temperature 73.5          (manufacturing types)
    UTime 60.0                (relative seconds)

Operators: =  !=  >  <  >=  <=  CI=  CI!=  *=  contains
"""

from __future__ import annotations

import re
import sys
import time
import struct
import argparse
import logging
from pathlib import Path
from typing import List, Optional, Tuple

# On Windows, stdout/stderr default to the console code page (cp1252 / cp437)
# which cannot represent the Unicode characters used in prompts and status
# output (✓, ─, →, ∞, ×, —).  Reconfigure to UTF-8 if possible.
if sys.platform == 'win32':
    import io
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', errors='replace')
            sys.stderr.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    elif hasattr(sys.stdout, 'buffer'):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8',
                                      errors='replace', line_buffering=True)
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8',
                                      errors='replace', line_buffering=True)

# Allow running as script or module
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent, UMMConnectionError
from umm.core.tlv import (TLV, TLVBuffer, TLV_MSG, TLV_SUBSPEC, TLV_TERM, TLV_INT, MWORD_NONE,
                          MWORD_IGNORE_MATCH, MWORD_COPY)
from umm.core.messages import MType, UMM_VERSION_STR, DEFAULT_PORT, AttachFlag, UMMSubType, Channel
from umm.core.registry import registry
from umm.core.meta import meta_registry
from umm.types._base import MatchOp
from umm.types.manufacturing import MANUFACTURING_TYPES

logger = logging.getLogger(__name__)

# Register manufacturing types
for _cls in MANUFACTURING_TYPES:
    registry.register_class(_cls)

# ── operator text → mword index ───────────────────────────────────────────────

OP_MAP = {
    "=":        MatchOp.EQ,
    "!=":       MatchOp.NE,
    ">":        MatchOp.GT,
    "<":        MatchOp.LT,
    ">=":       MatchOp.GE,
    "<=":       MatchOp.LE,
    "CI=":      2,
    "CI!=":     3,
    "*=":       MatchOp.WILDCARD,
    "*!=":      5,
    "contains": MatchOp.CONTAINS,
    "word":     MatchOp.WORD,
    # Bits
    "and":      MatchOp.AND,
    "or":       MatchOp.OR,
    "nand":     MatchOp.NAND,
    "nor":      MatchOp.NOR,
    "AND":      MatchOp.AND,
    "OR":       MatchOp.OR,
    "NAND":     MatchOp.NAND,
    "NOR":      MatchOp.NOR,
}

# ── TLV argument parser ───────────────────────────────────────────────────────

def _parse_meta_token(token: str, type_id: int) -> int:
    """
    Parse a [MetaName] or [17] or [] token.  Returns the meta integer value.
    The brackets must already be stripped from the type_name by the caller.
    token is the content inside the brackets (may be empty string → 0).
    """
    token = token.strip()
    if not token:
        return 0
    # Numeric?
    try:
        return int(token)
    except ValueError:
        pass
    # Name lookup in meta registry
    for m, n in meta_registry.entries_for_type(type_id):
        if n.lower() == token.lower():
            return m
    # Unknown name — warn and return 0
    print(f"  WARNING: Unknown meta name '{token}' for type_id={type_id} — using 0")
    return 0


def _copy_source(token: str) -> Tuple[int, int]:
    """(type_id, meta) of 'Type[meta]', the field a copy is taken from; a
    meta name must be known (a wrong 0 would copy the wrong field)."""
    import re as _re
    m = _re.fullmatch(r'(\w+)(?:\[([^\]]*)\])?', token)
    h = None
    if m:
        h = registry.get_by_name(m.group(1)) or next(
            (x for x in registry if x.TYPE_NAME.lower() == m.group(1).lower()), None)
    if h is None:
        raise ValueError(f"'<- {token}': give the field to copy from as Type[meta], "
                         f"such as Char[1002] or Int[index]")
    tok = (m.group(2) or '').strip()
    if not tok:
        return h.TYPE_ID, 0
    if tok.isdigit():
        return h.TYPE_ID, int(tok)
    for n, name in meta_registry.entries_for_type(h.TYPE_ID):
        if name.lower() == tok.lower():
            return h.TYPE_ID, n
    raise ValueError(f"'<- {token}': unknown meta name '{tok}' for {h.TYPE_NAME}: give its number")


def parse_tlv_args(args: List[str]) -> List[TLV]:
    """
    Parse a list of string arguments into TLV objects.

    Format: TypeName[meta] [operator] value [TypeName[meta] [operator] value ...]

    The optional [meta] bracket directly follows the type name (no space):
        Float[temperature] 85.3       — Float TLV with meta=temperature
        Float[1] 85.3                 — same, by meta number
        Float[] 85.3                  — no meta (explicit empty brackets)
        Float 85.3                    — no meta (brackets omitted)
        Char[filename] "foo.txt"      — Char TLV with meta=filename
        Float[temperature] > 80.0     — subscription: Float temperature > 80

    A message inside the message (a Msg field, as a timer request carries)
    is 'Msg{mtype,subtype [fields]}': the braces enclose it, so fields and
    other Msgs may follow, and Msgs nest.  'mtype,subtype,channel' gives the
    channel it goes on (default 1).  Without braces - 'Msg mtype,subtype
    [fields]' or '-> mtype,subtype [fields]' - it takes the rest of the line.
    Msg[meta] gives it a meta.  ('->' and the braces must be quoted on a
    shell command line; 'Msg' need not be.)  Inside the braces, quote a
    value that ends in '}', such as a JSON object.

    Examples:
        ["Float[temperature]", "85.3"]
        ["Float[temperature]", ">", "80.0", "Char[filename]", "sensor_1"]
        ["Int", "42", "Bool", "true"]
        ["UTime", "5", "Int", "0", "->", "20,1", "Int", "3"]
        ["UTime", "0.5", "Msg{20,1", "Int", "1}", "Msg{20,2", "Int", "2}"]

    Raises ValueError on a field it cannot read.
    """
    import re as _re
    args = list(args)
    tlvs = []
    i = 0
    while i < len(args):
        raw_name = args[i]
        i += 1

        # A message inside the message: in braces, or the rest of the line
        mm = _re.fullmatch(r'(?i)(->|msg)(?:\[([^\]]*)\])?(\{.*)?', raw_name, _re.S)
        if mm:
            meta = _parse_meta_token(mm.group(2), TLV_MSG) if mm.group(2) else 0
            braced = mm.group(3) is not None or (i < len(args) and args[i].startswith('{'))
            if braced:
                first = mm.group(3) if mm.group(3) is not None else args[i]
                if mm.group(3) is None:
                    i += 1
                inner_args, i = _braced(raw_name, [first[1:]] + args[i:], i - 1)
                if not inner_args:
                    raise ValueError(f"'{raw_name}' needs a message in its braces: "
                                     f"Msg{{mtype,subtype [fields]}}")
                if ',' not in inner_args[0]:
                    raise ValueError(f"'{raw_name}' needs mtype,subtype first in its braces, "
                                     f"got '{inner_args[0]}'")
                mtype, subtype, channel = _msg_head(inner_args[0])
                print(f"    Msg{'[' + mm.group(2) + ']' if mm.group(2) else ''} -> "
                      f"{mtype},{subtype}{'' if channel == 1 else f' ch={channel}'} {{")
                inner = parse_tlv_args(inner_args[1:])
                print("    }")
                tlvs.append(TLV(type_id=TLV_MSG, meta=meta,
                                value=inner_message(mtype, subtype, inner, channel)))
                continue
            rest = args[i:]
            if not rest:
                raise ValueError(f"'{raw_name}' needs a message after it: mtype,subtype [fields]")
            if ',' not in rest[0]:
                raise ValueError(f"'{raw_name}' needs mtype,subtype after it, got '{rest[0]}'")
            mtype, subtype, channel = _msg_head(rest[0])
            print(f"    Msg{'[' + mm.group(2) + ']' if mm.group(2) else ''} -> "
                  f"{mtype},{subtype}{'' if channel == 1 else f' ch={channel}'}")
            inner = parse_tlv_args(rest[1:])
            tlvs.append(TLV(type_id=TLV_MSG, meta=meta,
                            value=inner_message(mtype, subtype, inner, channel)))
            break

        # Split TypeName[meta] → type_name, meta_token
        m = _re.match(r'(\w+)(?:\[([^\]]*)\])?', raw_name)
        if not m:
            raise ValueError(f"cannot read the field '{raw_name}'")
        type_name  = m.group(1)
        meta_token = m.group(2)  # None if no brackets, '' if empty brackets

        # A value written straight after the brackets, without a space —
        # Int[channel]7 or Float[t]>80 — is read as if the space were there
        glued = raw_name[m.end():]
        if glued:
            if meta_token is None:
                raise ValueError(f"cannot read the field '{raw_name}': put a space "
                                 f"between the type and its value")
            op = next((o for o in sorted(OP_MAP, key=len, reverse=True)
                       if not o.isalpha() and glued.startswith(o)), None)
            if op and glued != op:
                args[i:i] = [op, glued[len(op):]]
            else:
                args.insert(i, glued)

        handler = registry.get_by_name(type_name)
        if handler is None:
            # Try case-insensitive fallback
            handler = next(
                (h for h in registry if h.TYPE_NAME.lower() == type_name.lower()),
                None
            )
        if handler is None:
            raise ValueError(f"unknown field type '{type_name}'. Known types: "
                             f"{', '.join(h.TYPE_NAME for h in registry)}, and "
                             f"-> or Msg for a message inside the message")

        # Resolve meta
        meta = 0
        if meta_token is not None:
            meta = _parse_meta_token(meta_token, handler.TYPE_ID)

        # 'ignore': in a subscription or a relay's pattern, this position is
        # skipped and always passes (Char ignore Char word "storm": any feed,
        # a title with "storm"); it takes no value
        if i < len(args) and args[i] == 'ignore':
            i += 1
            tlvs.append(TLV(type_id=handler.TYPE_ID, value=b'', match=MWORD_IGNORE_MATCH,
                            meta=meta))
            print(f"    {type_name} ignore")
            continue

        # A relay's RelayReplace: 'Type[meta] copy' takes the caught message's
        # field of the same type and meta; 'Type[meta] <- Type[meta]' another
        if i < len(args) and args[i] in ('copy', '<-'):
            if args[i] == 'copy':
                src_type, src_meta = handler.TYPE_ID, meta
                i += 1
            else:
                if i + 1 >= len(args):
                    raise ValueError(f"'{type_name} <-' needs the field to copy from, "
                                     f"such as Char[1002]")
                src_type, src_meta = _copy_source(args[i + 1])
                i += 2
            if meta_token and not meta and meta_token.strip() and not meta_token.strip().isdigit():
                raise ValueError(f"unknown meta name '{meta_token}' for {type_name}: "
                                 f"give its number")
            tlvs.append(TLV(type_id=handler.TYPE_ID, value=struct.pack('!II', src_type, src_meta),
                            match=MWORD_COPY, meta=meta))
            print(f"    {raw_name} <- copied from T{src_type}[{src_meta}]")
            continue

        # Check for operator
        match = MWORD_NONE
        if i < len(args) and args[i] in OP_MAP:
            match = int(OP_MAP[args[i]])
            i += 1

        # Get value (handle quoted strings)
        value_bytes = b''
        if i < len(args):
            val_str = _plain_quotes(args[i])
            i += 1
            if val_str.startswith('"') and val_str.endswith('"'):
                val_str = val_str[1:-1]
            elif val_str.startswith("'") and val_str.endswith("'"):
                val_str = val_str[1:-1]
            try:
                value_bytes = handler.pack(handler.from_text(val_str))
            except Exception as exc:
                raise ValueError(f"cannot read '{val_str}' as {type_name}: {exc}") from None

        tlvs.append(TLV(type_id=handler.TYPE_ID,
                        value=value_bytes,
                        match=match,
                        meta=meta))

        # Display what we parsed
        # Build reverse map preferring the canonical symbol (shorter, no CI= collision)
        _rev = {}
        for _k, _v in OP_MAP.items():
            if int(_v) not in _rev or len(_k) < len(_rev[int(_v)]):
                _rev[int(_v)] = _k
        op_sym   = _rev.get(match, '' if match == 0 else f'{{{match}}}')
        meta_str = ('[' + (meta_registry.name(handler.TYPE_ID, meta) or str(meta)) + ']') if meta else ''
        if value_bytes and handler:
            try:
                display = handler.to_text(handler.unpack(value_bytes))
            except Exception:
                display = value_bytes.hex()
        else:
            display = '(no value)'
        print(f"    {type_name}{meta_str} {op_sym} {display}")

    return tlvs


def _msg_head(token: str) -> Tuple[int, int, int]:
    """An inner message's 'mtype,subtype' or 'mtype,subtype,channel'."""
    parts = token.split(',')
    if len(parts) not in (2, 3):
        raise ValueError(f"a message inside the message starts mtype,subtype or "
                         f"mtype,subtype,channel, not '{token}'")
    mtype, subtype, _ = _parse_mtype_subtype(f"{parts[0]},{parts[1]}")
    channel = 1
    if len(parts) == 3:
        try:
            channel = int(parts[2])
        except ValueError:
            raise ValueError(f"'{token}': the channel must be a number, not '{parts[2]}'") from None
        if not 0 <= channel <= 255:
            raise ValueError(f"'{token}': channel {channel} is not 0-255")
    return mtype, subtype, channel


def parse_inner(line: str) -> bytes:
    """The value of a Msg field from 'mtype,subtype[,channel] [fields]', as
    the console's Send tab takes it.  ValueError if it is not one."""
    if _NAMES is None:
        _setup_names()
    tokens = _split_line(line)
    if not tokens:
        raise ValueError("empty message")
    mtype, subtype, channel = _msg_head(tokens[0])
    return inner_message(mtype, subtype, parse_tlv_args(tokens[1:]), channel)


_MSG_OPEN = re.compile(r'(?i)(->|msg)(\[[^\]]*\])?\{')


def _braced(opener: str, args: List[str], start: int) -> Tuple[List[str], int]:
    """The words inside a Msg's braces, and where the words after the
    closing brace begin.  args[0] is what followed the opening brace (it may
    be empty); args[k] is word start + k of the caller's list.  A word opens
    another brace when it is Msg{ or ->{ (or a word starting '{' right after
    Msg or ->), and closes one for each '}' it ends with - after the closing
    quote, for a quoted value."""
    depth, inner = 1, []
    prev = ''
    for k, word in enumerate(args):
        if word.startswith(('"', "'")) and len(word) > 1:
            q = word[0]
            end = word.rfind(q)
            body, tail = (word[:end + 1], word[end + 1:]) if end > 0 else (word, '')
        else:
            body = word.rstrip('}')
            tail = word[len(body):]
            if _MSG_OPEN.match(body) or (body.startswith('{') and
                                         re.fullmatch(r'(?i)(->|msg)(\[[^\]]*\])?', prev)):
                depth += 1
        if tail.strip('}'):
            raise ValueError(f"cannot read '{word}' inside {opener}'s braces")
        if len(tail) >= depth:
            if len(tail) > depth:
                raise ValueError(f"'{word}': more '}}' than open braces")
            if body or depth > 1:
                inner.append(body + '}' * (depth - 1))     # the nested ones stay inside
            return inner, start + k + 1
        depth -= len(tail)
        if word:
            inner.append(word)
        prev = body
    raise ValueError(f"'{opener}': no closing '}}' for its braces")


def inner_message(mtype: int, subtype: int, tlvs: List[TLV], channel: int = 1) -> bytes:
    """A message inside a message (the value of a Msg field, as a timer
    request carries): mtype(4) subtype(4) channel(2) flags(2), then its fields."""
    buf = TLVBuffer()
    for t in tlvs:
        buf.add(t)
    return struct.pack('!iiHH', mtype, subtype, channel, 0) + buf.encode()


# ── send one message ──────────────────────────────────────────────────────────

def send_message(agent: UMMAgent, mtype: int, subtype: int,
                 tlv_args: List[str], flags: int = 0,
                 extra_tlvs: list = None, channel: int = 1) -> bool:
    """Parse tlv_args and send a message, on channel (default 1, the app bus).

    Returns False, having said why, when the router refused it (a SysDenied,
    such as a message that needs an identity): a refused message is not sent.
    """
    print(f"  Sending mtype={mtype} subtype={subtype}"
          + (f" on channel {channel}" if channel != 1 else ""))
    tlvs = parse_tlv_args(tlv_args) if tlv_args else []
    if extra_tlvs:
        tlvs = tlvs + list(extra_tlvs)
    seal = getattr(agent, 'send_seal', None)
    if seal and tlvs:
        # --seal NAME: every field goes inside one Sealed field; --token N adds
        # the match token of field N, so subscribers can route on its value
        token_of = getattr(agent, 'send_token', None)
        token = [agent.token(seal, tlvs[token_of - 1])] if token_of else []
        tlvs = [agent.seal(seal, mtype, subtype, tlvs)] + token
        print(f"  (sealed with key '{seal}'" + (f", token for field {token_of}" if token else '')
              + ")")
    denials = getattr(agent, 'denials', None)
    before = len(denials) if denials is not None else 0
    agent.send(mtype=mtype, subtype=subtype,
               tlvs=tlvs if tlvs else None,
               flags=flags, channel=channel)
    # Give the router time to receive, match and deliver the message
    # before we disconnect or send the next one (and to refuse it, if it does)
    time.sleep(0.5)
    if denials is not None and len(denials) > before:
        print(f"  REFUSED by the router: {list(denials)[-1]}")
        return False
    return True


def send_counted(agent: UMMAgent, mtype: int, subtype: int, tlv_args: List[str],
                 channel: int = 1) -> bool:
    """--count: send with SEND_RCVS and print who received it, by kind."""
    import threading
    from umm.core.messages import MsgFlag
    from umm.core.tlv import decode_all
    got, done = [], threading.Event()

    def on_count(msg):
        got.append([struct.unpack('!i', t.value[:4])[0]
                    for t in decode_all(msg.tdata.value) if t.type_id == TLV_INT])
        done.set()
    agent.register(int(MType.UMM), int(UMMSubType.RECEIVER_COUNT), on_count)
    time.sleep(0.2)
    if not send_message(agent, mtype, subtype, tlv_args, flags=int(MsgFlag.SEND_RCVS),
                        channel=channel):
        return False
    if done.wait(3.0) and len(got[0]) >= 3:
        crit, non, obs = got[0][:3]
        print(f"  Received by: {crit} critical, {non} non-critical, {obs} observer(s)")
        if crit + non == 0:
            print("  (nothing but observers — no agent acted on it)" if obs
                  else "  (nobody is subscribed)")
    else:
        print("  No receiver count from the router (an older router?)")
    return True


# ── timer request builder ─────────────────────────────────────────────────────

def send_timer_request(agent: UMMAgent,
                       interval: float,
                       target_mtype: int,
                       target_subtype: int,
                       target_tlv_args: List[str],
                       count: int = -1,
                       start: Optional[float] = None,
                       timer_mtype: Optional[int] = None) -> None:
    """
    Send a timer request to the timer agent.

    interval      : seconds between fires (relative)
    target_mtype  : mtype of message to fire
    target_subtype: subtype of message to fire
    target_tlv_args: TLV args for the message to fire
    count         : how many times to fire (-1 = forever)
    start         : absolute start time (None = now + interval)
    timer_mtype   : mtype of the timer *instance* to send the request to
                    (None = the core timer, MType.TIMER).  Use this to address
                    a demo's own timer agent (e.g. a tank timer on mtype 5050)
                    so its scheduled ticks stop when that demo is stopped.
    """
    from umm.types.builtin import UTimeType, IntType

    utime_t = UTimeType()
    int_t   = IntType()

    print(f"  Timer request: every {interval}s × "
          f"{'∞' if count == -1 else count} "
          f"→ mtype={target_mtype} subtype={target_subtype}")

    # Build the inner message (what the timer will fire)
    inner_tlvs = parse_tlv_args(target_tlv_args) if target_tlv_args else []
    inner_reg  = inner_message(target_mtype, target_subtype, inner_tlvs)

    # Build timer request payload
    outer = TLVBuffer()
    if start is not None:
        outer.add(utime_t.make_tlv(start))    # absolute start
    outer.add(utime_t.make_tlv(interval))      # repeat interval
    outer.add(int_t.make_tlv(0 if count == -1 else count))  # count: 0=continuous
    outer.add(TLV(type_id=TLV_MSG, value=inner_reg))

    from umm.modules.timer import ST_REQUEST as _ST_TIMER_REQUEST
    dest_mtype = timer_mtype if timer_mtype is not None else int(MType.TIMER)
    agent.send(mtype=dest_mtype, subtype=_ST_TIMER_REQUEST, tlvs=list(outer))
    desc = f"every {interval}s → {target_mtype},{target_subtype}"
    if dest_mtype != int(MType.TIMER):
        desc += f"  (via timer mtype {dest_mtype})"
    next_id = (max(_active_timers.keys()) + 1) if _active_timers else 1
    _active_timers[next_id] = desc
    print(f"  Timer request sent ✓  ({desc})")
    print(f"  To cancel: type 'timer cancel {next_id}'  (uses ref from Confirmed message)")


# ── script file parser ────────────────────────────────────────────────────────

# ── names: Timer,Request as well as 2,101 ────────────────────────────────────

_NAMES = None            # umm.names.NameRegistry, set up by _setup_names
_LEARN = None            # asks the running agents for their names (once)


def _setup_names(agent: Optional[UMMAgent] = None, extra_files=(), projects=()) -> None:
    """Names the send tool understands: the supplied agents', the names
    files, and — on demand — the running agents' capabilities."""
    global _NAMES, _LEARN
    from pathlib import Path as _P
    from ..names import NameRegistry
    _NAMES = NameRegistry()
    _NAMES.load_capabilities()
    root = _P(__file__).resolve().parents[2]
    for f in (root / 'umm_names.conf', _P('umm_names.conf'), *map(_P, extra_files)):
        if f.exists():
            _NAMES.load_file(str(f))
    from ..project import load_project
    for pf in [root / 'project.conf', *map(_P, projects)]:
        if not pf.exists():
            if pf.name != 'project.conf':
                print(f"  WARNING: project file not found: {pf}")
            continue
        try:
            # its own colour table (None): the send tool shows no colours,
            # and a bare {} is not one, so [colors] lines would fail
            load_project(str(pf), _NAMES)
        except Exception as exc:
            print(f"  WARNING: names in {pf} not loaded: {exc}")
    # The supplied examples' names (examples/*/*.conf and media/*/*.conf: radio, chess, U, ...),
    # as the console loads them, so U,Run works without --project
    for ex in sorted([*(root / 'examples').glob('*/*.conf'), *(root / 'media').glob('*/*.conf')]):
        try:
            load_project(str(ex), _NAMES)
        except Exception:
            pass                             # not a names file (u.conf): skipped
    # Agent Library entries' names, each only inside its own mtypes
    try:
        from ..library import load_library_names
        load_library_names(root, _NAMES)
        for pf in projects:                  # a --project file still wins
            if _P(pf).exists():
                load_project(str(pf), _NAMES)
    except Exception as exc:
        print(f"  WARNING: library names not loaded: {exc}")
    if agent is not None:
        _LEARN = lambda: _learn_names(agent)            # noqa: E731


def _learn_names(agent: UMMAgent) -> None:
    """Ask every running agent for its capability (names of its mtype and
    subtypes), as the parser does at start-up."""
    global _LEARN
    _LEARN = None                                       # once is enough
    from ..capability import AgentCapability
    from ..core.messages import Channel as _CH
    from ..core.tlv import decode_all

    def on_cap(msg):
        for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
            if t.type_id == 8:
                try:
                    cap = AgentCapability.from_json(t.value.rstrip(b'\x00').decode('utf-8'))
                    if cap and cap.mtype > 0:
                        _NAMES.register_capability(cap)
                except Exception:
                    pass
                return
    try:
        rid = agent.register(1, int(UMMSubType.CAPABILITY_RESPONSE), on_cap,
                             channel=int(_CH.META))
        agent.send(mtype=1, subtype=int(UMMSubType.CAPABILITY_QUERY))
        time.sleep(1.0)
        agent.unregister(rid)
    except Exception as exc:
        logger.debug("send: capability query failed: %s", exc)


def _resolve_mtype(text: str) -> int:
    t = text.strip()
    try:
        return int(t, 0)
    except ValueError:
        pass
    for attempt in (0, 1):
        found = _NAMES.find_mtype(t) if _NAMES else []
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            raise ValueError(f"'{t}' is the name of several mtypes ({', '.join(map(str, found))}) "
                             f"— use the number")
        if attempt == 0 and _LEARN:
            _LEARN()
    raise ValueError(f"no mtype is called '{t}' — use its number, or check the name "
                     f"(the parser shows names)")


def _resolve_subtype(mtype: int, text: str) -> int:
    t = text.strip()
    try:
        return int(t, 0)
    except ValueError:
        pass
    for attempt in (0, 1):
        sub = _NAMES.find_subtype(mtype, t) if _NAMES else None
        if sub is not None:
            return sub
        if attempt == 0 and _LEARN:
            _LEARN()
    known = _NAMES.known_subtypes(mtype) if _NAMES else {}
    named = [f"{n} ({s})" for s, n in sorted(known.items()) if s > 3]
    hint = (f" — {_NAMES.mtype_name(mtype)} has: " + ', '.join(named)) if named else \
        " — no names are known for its subtypes: use the number"
    found = _project_with_name(mtype, t)
    if found:
        hint += f"\n  The name is in {found}: add --project {found}"
    raise ValueError(f"mtype {mtype} has no subtype called '{t}'{hint}")


def _project_with_name(mtype: int, name: str) -> Optional[str]:
    """The example project file (examples/*/*.conf, media/*/*.conf) whose [names] give
    mtype's subtype this name, for the hint when a name is not known."""
    import re
    want = re.compile(rf'^\s*{mtype}\s+\d+\s+{re.escape(name)}\s*(#.*)?$', re.I | re.M)
    here = Path(__file__).resolve().parent.parent.parent
    for conf in sorted([*(here / 'examples').glob('*/*.conf'), *(here / 'media').glob('*/*.conf')]):
        try:
            if want.search(conf.read_text(encoding='utf-8', errors='replace')):
                return conf.relative_to(here).as_posix()   # forward slashes work on Windows too
        except OSError:
            continue
    return None


def _split_channel(token: str) -> Tuple[str, int]:
    """'mtype,subtype,channel' as ('mtype,subtype', channel); a token with
    no third part is on channel 1.  'Debug,Text,3' and '20,1,3' alike."""
    parts = token.split(',')
    if len(parts) != 3:
        return token, 1
    try:
        channel = int(parts[2])
    except ValueError:
        raise ValueError(f"'{token}': the channel must be a number, not '{parts[2]}'") from None
    if not 0 < channel <= 255:
        raise ValueError(f"'{token}': channel {channel} is not 1-255")
    return f"{parts[0]},{parts[1]}", channel


def _parse_mtype_subtype(token: str, next_token: str = None):
    """
    Parse mtype and subtype from either 'mtype,subtype' (preferred) or
    legacy 'mtype subtype' (two separate tokens).  Either may be a name:
    'Timer,Request', 'Pump,101', '5001,Start'.

    Returns (mtype, subtype, consumed_next) where consumed_next is True
    if next_token was used as the subtype.
    """
    if ',' in token:
        a, b = token.split(',', 1)
        mtype = _resolve_mtype(a)
        return mtype, _resolve_subtype(mtype, b), False
    elif next_token is not None:
        mtype = _resolve_mtype(token)
        return mtype, _resolve_subtype(mtype, next_token), True
    else:
        raise ValueError(f"Expected mtype,subtype but got '{token}' with no following token")


def parse_message(line: str) -> Tuple[int, int, List[TLV]]:
    """One message line — 'mtype,subtype [TypeName value ...]', names
    allowed — as (mtype, subtype, fields), without sending it.  ValueError
    if it is not one."""
    if _NAMES is None:
        _setup_names()
    tokens = _split_line(line)
    if not tokens:
        raise ValueError("empty line")
    mtype, subtype, consumed = _parse_mtype_subtype(
        tokens[0], tokens[1] if len(tokens) > 1 else None)
    rest = tokens[2:] if consumed else tokens[1:]
    return mtype, subtype, parse_tlv_args(rest) if rest else []


def run_script(agent: UMMAgent, script_file: str) -> None:
    """
    Execute a .umm script file.

    Line formats:
        mtype,subtype [TypeName [op] value ...]   — send a message
        wait seconds                               — pause
        timer interval [repeat count] -> mtype,subtype [TLVs]
        # comment
    """
    path = Path(script_file)
    if not path.exists():
        print(f"ERROR: Script file not found: {script_file}")
        sys.exit(1)

    print(f"Running script: {script_file}")
    lines = path.read_text(encoding='utf-8').splitlines()

    for lineno, raw in enumerate(lines, 1):
        line = raw.split('#')[0].strip()
        if not line:
            continue

        tokens = _split_line(line)
        if not tokens:
            continue

        print(f"\nLine {lineno}: {line}")

        # wait N
        if tokens[0].lower() == 'wait':
            secs = float(tokens[1]) if len(tokens) > 1 else 1.0
            print(f"  Waiting {secs}s...")
            time.sleep(secs)

        # timer interval [repeat count] -> mtype,subtype [TLVs]
        elif tokens[0].lower() == 'timer':
            _parse_timer_line(agent, tokens[1:])

        # mtype,subtype [TLVs]  (also accepts legacy: mtype subtype [TLVs])
        else:
            try:
                head, channel = _split_channel(tokens[0])
                mtype, subtype, consumed = _parse_mtype_subtype(
                    head, tokens[1] if len(tokens) > 1 else None)
                tlv_args = tokens[2:] if consumed else tokens[1:]
                send_message(agent, mtype, subtype, tlv_args, channel=channel)
            except (ValueError, IndexError) as exc:
                print(f"  ERROR on line {lineno}: {exc}")


def _parse_timer_line(agent: UMMAgent, tokens: List[str]) -> None:
    """Parse: interval [repeat count] [@timer_mtype] -> mtype,subtype [TLVs]

    The optional @<mtype> addresses a specific timer instance (e.g. a demo's
    own timer agent) instead of the core timer (MType.TIMER).  Example:
        timer 10.0 @5050 -> 5000,101
    """
    interval    = float(tokens[0])
    count       = -1
    timer_mtype = None
    i           = 1

    # Optional 'repeat N' and '@<mtype>' before the arrow, in any order.
    while i < len(tokens) and tokens[i] != '->':
        tok = tokens[i]
        if tok.lower() == 'repeat':
            count = int(tokens[i + 1]); i += 2
        elif tok.startswith('@'):
            timer_mtype = int(tok[1:]); i += 1
        else:
            break

    # Find the -> separator
    if '->' not in tokens:
        print("  ERROR: timer line needs '->' separator")
        return

    arrow = tokens.index('->')
    target_mtype, target_subtype, consumed = _parse_mtype_subtype(
        tokens[arrow + 1], tokens[arrow + 2] if len(tokens) > arrow + 2 else None)
    target_tlv_args = tokens[arrow + 3:] if consumed else tokens[arrow + 2:]

    send_timer_request(agent, interval, target_mtype, target_subtype,
                       target_tlv_args, count=count, timer_mtype=timer_mtype)


# Typographic ("smart") quotes, which a Mac or a word processor puts in for
# you, count as plain ones: a value opened with one closes with a typographic
# or a plain quote.  Inside plain quotes they are only text.
_DQ = '"\u201c\u201d\u201e'
_SQ = "'\u2018\u2019"
_WORD = re.compile('"[^"]*"' '|[\u201c\u201d\u201e][^"\u201c\u201d]*["\u201c\u201d]'
                   "|'[^']*'" "|\u2018[^'\u2019]*['\u2019]" '|\\S+')


def _plain_quotes(word: str) -> str:
    """A word quoted with typographic quotes, with plain ones instead."""
    if len(word) > 1 and word[0] in _DQ and word[-1] in _DQ:
        return '"' + word[1:-1] + '"'
    if len(word) > 1 and word[0] in _SQ[:2] and word[-1] in (_SQ[0], _SQ[2]):
        return "'" + word[1:-1] + "'"
    return word


def _split_line(line: str) -> List[str]:
    """Split a line respecting quoted strings.  Typographic quotes count
    as plain ones, so "text" typed on a Mac (or copied from a manual) works."""
    return [_plain_quotes(m.group()) for m in _WORD.finditer(line)]



# ── recording replay ──────────────────────────────────────────────────────────

def replay_recording(agent: UMMAgent,
                     record_file: str,
                     speed: float = 1.0,
                     timestamps: str = 'relative') -> None:
    """
    Replay a JSON-lines recording made by the parser --record option.

    Parameters
    ----------
    agent       : connected UMMAgent to send through
    record_file : path to the .json recording file
    speed       : playback speed multiplier (1.0 = real time, 2.0 = double speed)
    timestamps  : 'relative'  — shift all timestamps to start from now (default)
                  'original'  — send with the exact recorded UTime values
                  'now'       — ignore recorded timestamps, use current time
    """
    import json as _json
    from umm.core.messages import UTime as _UTime
    from pathlib import Path as _Path

    path = _Path(record_file)
    if not path.exists():
        print(f"ERROR: Recording file not found: {record_file}")
        sys.exit(1)

    lines = [l.strip() for l in path.read_text(encoding='utf-8').splitlines()
             if l.strip() and not l.strip().startswith('//')]

    # Parse all records, skipping the header line and any metadata objects
    records = []
    for line in lines:
        try:
            rec = _json.loads(line)
        except Exception:
            continue
        if '_umm_recording' in rec:
            continue   # header line
        if 'mtype' not in rec:
            continue   # not a message record
        records.append(rec)

    if not records:
        print("No messages found in recording.")
        return

    total = len(records)
    print(f"Replaying {total} messages from {record_file}")
    print(f"  speed={speed}x  timestamps={timestamps}")

    # Compute replay base time for 'relative' mode
    first_ts = records[0]['ts_secs'] + records[0]['ts_ms'] / 1000.0
    replay_start = time.time()

    for i, rec in enumerate(records):
        rec_ts   = rec['ts_secs'] + rec['ts_ms'] / 1000.0
        channel  = rec.get('channel', 1)
        mtype    = rec['mtype']
        subtype  = rec['subtype']
        flags    = rec.get('flags', 0)
        tlvs_hex = rec.get('tlvs_hex', '')

        # Decode TLV payload
        from umm.core.tlv import decode_all as _decode_all, TLV_TERM as _TLV_TERM
        tlvs = None
        if tlvs_hex:
            try:
                raw = bytes.fromhex(tlvs_hex)
                tlvs = _decode_all(raw) if raw else None
            except Exception as exc:
                logger.warning("Replay: bad TLV on record %d: %s", i + 1, exc)
                tlvs = None

        # Determine send timestamp
        if timestamps == 'original':
            tm = _UTime(secs=rec['ts_secs'], ms=rec['ts_ms'])
        elif timestamps == 'relative':
            offset_secs = rec_ts - first_ts
            abs_secs = replay_start + offset_secs
            secs_int = int(abs_secs)
            ms_int   = int((abs_secs - secs_int) * 1000)
            tm = _UTime(secs=secs_int, ms=ms_int)
        else:   # 'now'
            tm = None   # agent._make_msg will call UTime.now()

        # Sleep to honour inter-message timing (skip for first message)
        if i > 0 and speed > 0:
            prev_ts = records[i - 1]['ts_secs'] + records[i - 1]['ts_ms'] / 1000.0
            gap = (rec_ts - prev_ts) / speed
            if gap > 0:
                time.sleep(gap)

        try:
            agent.send(mtype=mtype, subtype=subtype, tlvs=tlvs,
                       flags=flags, channel=channel, tm=tm)
            print(f"  [{i+1}/{total}] ch={channel} mtype={mtype} subtype={subtype}")
        except Exception as exc:
            logger.warning("Replay: send failed on record %d: %s", i + 1, exc)

    print(f"Replay complete — {total} messages sent.")


# ── interactive REPL ──────────────────────────────────────────────────────────

REPL_HELP = """
UMM Send — Interactive Mode
───────────────────────────
Commands:
  mtype,subtype [TypeName [op] value ...]   send a message
  mtype,subtype,channel [...]               send it on that channel (default 1)
  timer interval [repeat N] -> mtype,subtype [TLVs]   send timer request
  timer cancel [reg_id]                     cancel a timer (omit = cancel last)
  timer list                                list active timers
  shutdown [delay] [message]                system shutdown (trusted agents only)
  wait seconds                              pause
  types                                     list available TLV types
  help                                      show this help
  quit / exit                               exit

TLV type names are case-insensitive: Int, int, INT are all equivalent.

Examples:
  20,1 Float 85.3
  20,1 Float[temperature] 85.3
  20,1 Float[temperature] 85.3 Char[filename] "sensor_1.log"
  20,2 Char "High temperature alarm" Int 3
  Timer,Request UTime 5 Int 0 -> 20,1 Int 3   (-> or Msg: a message inside the message, last)
  Timer,Request UTime 0.5 Int 0 Msg{20,1 Int 1} Msg{20,2 Int 2}   (in braces: anywhere, several)
  timer 5.0 -> 20,1 Float[temperature] 1.0
  timer 60.0 repeat 10 -> 20,1 Int 42
  timer cancel        (cancel most recent timer)
  timer cancel 3      (cancel timer with reg_id 3)
  shutdown            (immediate, no message — requires --trusted)
  shutdown 30 "Scheduled maintenance"

Operators (for match testing):  =  !=  >  <  >=  <=  contains  *=
Meta (optional, in brackets):   Float[temperature]  Char[filename]  Int[status]  Float[1]
"""

# Track active timers: reg_id → description
_active_timers: dict = {}

def _handle_line(agent: UMMAgent, line: str) -> bool:
    """
    Handle one input line. Returns False if the user wants to quit.
    Raises ValueError/TypeError on bad input — caller prints the error.
    """
    import struct as _struct
    tokens = _split_line(line)
    if not tokens:
        return True

    cmd = tokens[0].lower()

    if cmd in ('quit', 'exit', 'q'):
        return False

    elif cmd == 'help':
        print(REPL_HELP)

    elif cmd == 'types':
        print("\nAvailable TLV types:")
        for h in registry:
            ops = ', '.join(
                {v: k for k, v in OP_MAP.items()}.get(op, str(op))
                for op in h.MATCH_OPS.keys()
            ) if h.MATCH_OPS else 'none'
            unit = f"  [{h.UNIT}]" if h.UNIT else ''
            print(f"  {h.TYPE_ID:3d}  {h.TYPE_NAME:<20} {h.DESCRIPTION}{unit}")
            if ops:
                print(f"       operators: {ops}")
        print()

    elif cmd == 'wait':
        secs = float(tokens[1]) if len(tokens) > 1 else 1.0
        print(f"  Waiting {secs}s...")
        time.sleep(secs)

    elif cmd == 'shutdown':
        # shutdown [delay_secs] [message]
        delay = 0
        message = ''
        if len(tokens) > 1:
            try:
                delay = int(tokens[1])
                if len(tokens) > 2:
                    message = ' '.join(tokens[2:]).strip('"\'')
            except ValueError:
                message = ' '.join(tokens[1:]).strip('"\'')
        import struct as _struct2
        tlvs = [TLV(type_id=TLV_INT, value=_struct2.pack('!i', delay))]
        if message:
            tlvs.append(TLV(type_id=8,   # TLV_STRING
                            value=message.encode('utf-8') + b'\x00'))
        label = f"in {delay}s" if delay > 0 else "immediately"
        print(f"  Sending system shutdown {label}"
              + (f': "{message}"' if message else '') + "...")
        agent.send(mtype=int(MType.UMM),
                   subtype=int(UMMSubType.SYSTEM_SHUTDOWN),
                   tlvs=tlvs, flags=0)
        time.sleep(0.5)
        print("  System shutdown sent ✓")

    elif cmd == 'timer':
        subcmd = tokens[1].lower() if len(tokens) > 1 else ''

        if subcmd == 'cancel':
            if len(tokens) > 2:
                reg_id = int(tokens[2])
            elif _active_timers:
                reg_id = max(_active_timers.keys())
            else:
                print("  No active timers to cancel.")
                return True
            tlv = TLV(type_id=TLV_INT, value=_struct.pack('!i', reg_id))
            from umm.modules.timer import ST_CANCEL as _ST_TIMER_CANCEL
            send_message(agent, int(MType.TIMER), _ST_TIMER_CANCEL, [], extra_tlvs=[tlv])
            desc = _active_timers.pop(reg_id, f'reg_id={reg_id}')
            print(f"  Cancel sent for timer {reg_id} ({desc}) ✓")

        elif subcmd == 'list':
            if _active_timers:
                print("  Active timers:")
                for rid, desc in sorted(_active_timers.items()):
                    print(f"    reg_id={rid}  {desc}")
            else:
                print("  No active timers.")

        elif not subcmd:
            print("  Usage: timer interval [repeat N] -> mtype,subtype [TLVs]")
            print("         timer cancel [reg_id]")
            print("         timer list")

        else:
            # timer interval [repeat N] -> mtype,subtype [TLVs]
            _parse_timer_line(agent, tokens[1:])

    else:
        # Default: mtype,subtype [TLVs]
        if len(tokens) < 1:
            print("  ERROR: Expected: mtype,subtype [TypeName value ...]")
            print("  Type 'help' for usage.")
            return True
        try:
            head, channel = _split_channel(tokens[0])
            mtype, subtype, consumed = _parse_mtype_subtype(
                head, tokens[1] if len(tokens) > 1 else None)
        except ValueError:
            print(f"  ERROR: '{tokens[0]}' is not a recognised command.")
            print("  Commands: timer, wait, types, help, quit")
            print("  Or enter: mtype,subtype [TLVs]")
            return True
        tlv_args = tokens[2:] if consumed else tokens[1:]
        if send_message(agent, mtype, subtype, tlv_args, channel=channel):
            print("  Sent ✓")

    return True


HISTORY_FILE = Path.home() / '.umm_send_history'


def _line_editing() -> None:
    """Arrow keys, Ctrl-A/E and the like while typing, and the up arrow for
    earlier messages — kept in ~/.umm_send_history between runs.  Where
    readline is missing (Windows without pyreadline3) input is plain."""
    try:
        import readline
    except ImportError:
        return
    import atexit
    try:
        readline.read_history_file(str(HISTORY_FILE))
    except OSError:
        pass
    readline.set_history_length(1000)

    def save():
        try:
            readline.write_history_file(str(HISTORY_FILE))
        except OSError:
            pass
    atexit.register(save)


def run_interactive(agent: UMMAgent) -> None:
    """Interactive REPL for sending messages."""
    print(REPL_HELP)
    _line_editing()
    while True:
        try:
            line = input('umm> ').strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting.")
            break

        if not line or line.startswith('#'):
            continue

        try:
            if not _handle_line(agent, line):
                print("Exiting.")
                break
        except Exception as exc:
            print(f"  ERROR: {exc}")
            print("  Type 'help' for usage.")

# ── main ──────────────────────────────────────────────────────────────────────

def _main() -> None:
    logging.basicConfig(
        level=logging.WARNING,
        format='%(levelname)s %(name)s: %(message)s',
    )

    from umm.cli import standard_parser, parse_standard, apply_permanent
    p = standard_parser(
        'UMM Send — inject messages into a UMM system', None, 'UMMSend',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Send a temperature reading (with meta qualifier)
  python3 -m umm.tools.send --port 5300 20,1 Float[temperature] 85.3

  # Send with a filename string (meta qualifier)
  python3 -m umm.tools.send --port 5300 20,1 Float[temperature] 85.3 Char[filename] "sensor_1.log"

  # Send a timer request (every 5 seconds, forever)
  python3 -m umm.tools.send --port 5300 --timer 5.0 --timer-mtype 20 --timer-subtype 1 Float 1.0

  # Interactive mode
  python3 -m umm.tools.send --port 5300 --interactive

  # Run a script
  python3 -m umm.tools.send --port 5300 --file scenario.umm
""")

    p.add_argument('--mtype',   type=int, default=None,
                   help='Message type (can also be first positional arg)')
    p.add_argument('--subtype', type=int, default=None,
                   help='Message sub-type (can also be second positional arg)')
    p.add_argument('--trusted', action='store_true',
                   help='Attach as a trusted agent (AttachFlag.TRUSTED) — '
                        'required to send privileged commands such as system shutdown')

    # Modes
    p.add_argument('--interactive', '-i', action='store_true',
                   help='Interactive REPL mode')
    p.add_argument('--file', '-f', default=None, metavar='SCRIPT',
                   help='Run a .umm script file')
    p.add_argument('--replay', default=None, metavar='FILE',
                   help='Replay a JSON-lines recording made by: '
                        'python3 -m umm.modules.parser --record FILE')
    p.add_argument('--speed', type=float, default=1.0, metavar='N',
                   help='Replay speed multiplier (default 1.0 = real time, '
                        '2.0 = double speed, 0 = no delay between messages)')
    p.add_argument('--timestamps', default='relative',
                   choices=['relative', 'original', 'now'],
                   help='Timestamp mode for replay: '
                        'relative (default) = shift to start from now; '
                        'original = use exact recorded timestamps; '
                        'now = always use current time')

    # Timer shortcut
    p.add_argument('--timer',          type=float, default=None,
                   metavar='SECONDS',
                   help='Send as a timer request with this interval')
    p.add_argument('--timer-mtype',    type=int,   default=None)
    p.add_argument('--timer-subtype',  type=int,   default=None)
    p.add_argument('--timer-count',    type=int,   default=-1,
                   help='Repeat count (-1 = forever)')

    # System shutdown shortcut (requires --trusted)
    p.add_argument('--shutdown', action='store_true',
                   help='Send a system shutdown command (requires --trusted). '
                        'Use --delay for countdown and positional args for message.')
    p.add_argument('--delay', type=int, default=0,
                   help='Shutdown delay in seconds (default: 0 = immediate)')

    p.add_argument('--seal', metavar='NAME',
                   help='Seal the message fields with this key (also give --key NAME): '
                        'only holders of the key can read them')
    p.add_argument('--token', type=int, metavar='N',
                   help='With --seal: add the match token of field N (1 = first), so '
                        'a subscriber with the key can route on its value')
    p.add_argument('--count', action='store_true',
                   help='Ask the router who received the message: prints the critical, '
                        'non-critical and observer counts (MsgFlag.SEND_RCVS)')
    p.add_argument('--wait', type=float, default=0.5, metavar='SECS',
                   help='Seconds to wait after connecting before sending '
                        '(default: 0.5) — increase if subscribers miss messages')
    p.add_argument('--typedir', action='append', default=[],
                   help='Extra type plugin directories')

    # Positional: mtype,subtype TLV TLV ...
    p.add_argument('args', nargs='*',
                   help='mtype,subtype [TypeName [op] value ...] — mtype and subtype '
                        'may be names, e.g. Timer,Request')
    p.add_argument('--names', action='append', default=[], metavar='FILE',
                   help='Extra names file (as umm_names.conf) for mtype and subtype names')
    p.add_argument('--project', action='append', default=[], metavar='FILE',
                   help='Project file whose names to use (as the parser\'s --project)')

    p.add_argument('--attach-mtype', type=int, dest='type', metavar='MTYPE',
                   help='Same as --type (kept for older scripts)')
    args = parse_standard(p)
    # A whole message given as one quoted word - the way to keep a shell away
    # from its braces and '->' - is split as a typed line would be
    if len(args.args) == 1 and any(c.isspace() for c in args.args[0]):
        args.args = _split_line(args.args[0])
    if args.version:
        print(UMM_VERSION_STR)
        return

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    for d in args.typedir:
        registry.add_search_dir(d)

    # Connect
    print(f"Connecting to router at {args.host}:{args.port}...")
    attach_flags = int(AttachFlag.TRUSTED) if args.trusted else 0
    agent = UMMAgent(host=args.host, port=args.port,
                     process_name=args.name,
                     flags=attach_flags,
                     agent_mtype=args.type or 0)
    apply_permanent(agent, args)
    if args.seal:
        if args.seal not in agent.keyring:
            print(f"ERROR: --seal {args.seal} needs the key: add --key {args.seal}")
            sys.exit(2)
        agent.send_seal, agent.send_token = args.seal, args.token
    elif args.token:
        print("ERROR: --token goes with --seal")
        sys.exit(2)
    if not agent.connect():
        print("ERROR: Could not connect to router")
        sys.exit(1)
    print(f"Connected — attach_id={agent.attach_id.id}")
    _setup_names(agent, args.names, args.project)
    # Brief pause so any subscribing agents (parser etc.) have time to
    # register before we send — avoids race condition on fast sends
    time.sleep(args.wait)
    print()

    try:
        # Script file and replay take priority over --interactive so that
        # umm.conf entries (which pass --interactive as a default) still work
        # when --file or --replay are added via runumm flags.
        if args.file:
            run_script(agent, args.file)

        # Replay a parser recording
        elif args.replay:
            replay_recording(agent, args.replay,
                             speed=args.speed,
                             timestamps=args.timestamps)

        # Interactive mode
        elif args.interactive:
            run_interactive(agent)

        # System shutdown shortcut
        elif args.shutdown:
            import struct as _struct2
            delay   = args.delay
            message = ' '.join(args.args).strip('"\'') if args.args else ''
            tlvs = [TLV(type_id=TLV_INT, value=_struct2.pack('!i', delay))]
            if message:
                tlvs.append(TLV(type_id=8,
                                value=message.encode('utf-8') + b'\x00'))
            label = f"in {delay}s" if delay > 0 else "immediately"
            print(f"  Sending system shutdown {label}"
                  + (f': "{message}"' if message else '') + "...")
            agent.send(mtype=int(MType.UMM),
                       subtype=int(UMMSubType.SYSTEM_SHUTDOWN),
                       tlvs=tlvs, flags=0)
            time.sleep(0.5)
            print("  System shutdown sent ✓")

        # Timer shortcut
        elif args.timer is not None:
            tm = args.timer
            tm_mtype   = args.timer_mtype
            tm_subtype = args.timer_subtype
            if tm_mtype is None or tm_subtype is None:
                print("ERROR: --timer requires --timer-mtype and --timer-subtype")
                sys.exit(1)
            # Remaining positional args are the payload TLVs
            tlv_args = args.args
            send_timer_request(agent, tm, tm_mtype, tm_subtype,
                               tlv_args, count=args.timer_count)

        # Single message from positional args
        elif args.args:
            positional = args.args
            # mtype and subtype can come from --mtype/--subtype or positional
            channel = 1
            if args.mtype is not None:
                mtype   = args.mtype
                subtype = args.subtype or 0
                tlv_args = positional
            else:
                if len(positional) < 1:
                    print("ERROR: Need at least mtype,subtype")
                    p.print_help()
                    sys.exit(1)
                try:
                    head, channel = _split_channel(positional[0])
                    mtype, subtype, consumed = _parse_mtype_subtype(
                        head, positional[1] if len(positional) > 1 else None)
                except ValueError as exc:
                    print(f"ERROR: {exc}")
                    sys.exit(2)
                tlv_args = positional[2:] if consumed else positional[1:]
            if args.count:
                ok = send_counted(agent, mtype, subtype, tlv_args, channel=channel)
            else:
                ok = send_message(agent, mtype, subtype, tlv_args, channel=channel)
            if not ok:
                sys.exit(1)
            print("  Sent ✓")

        else:
            # No mode specified — drop into interactive
            print("No message specified — entering interactive mode.")
            print("(Use --help for command line usage)\n")
            run_interactive(agent)

    finally:
        agent.disconnect()


if __name__ == '__main__':
    try:
        _main()
    except UMMConnectionError as e:
        print(f"\nERROR: {e}", file=sys.stderr)
        sys.exit(1)
    except ValueError as e:
        print(f"  ERROR: {e}", file=sys.stderr)
        sys.exit(1)
