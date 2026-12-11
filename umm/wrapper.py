"""
umm/wrapper.py
==============
A library as a UMM agent: the runtime behind the agents that
``python -m umm.tools.wrap`` writes.

A wrapped agent is a list of Function entries (which library function each
message calls, and its parameters) handed to serve().  For each function:

    request   subtype N        the arguments, as fields
    reply     subtype N + 1    the result (subtype N + 1, "<Name>Result")
    Failed    subtype 100      the message's name (Char[call]) and why (Char[text])

Arguments are found by their field names first (Float[x]), then in order
among the fields with no name (Float 3 Float 4).  The receiver decides the
types: each field is converted to what the parameter takes where it can be
(an Int for a Float, a whole Float for an Int, text that reads as a number),
and refused with Failed where it cannot.  A parameter of no known type
takes a field as it comes; a JSON field, or text that starts with [ or {,
is read as JSON ("[1, 2]" is a list), and other text stays text.

The result goes back as one field: Bool, Int, Long (a whole number past
Int's 32 bits), Float, Char, Raw, or JSON for anything else (a list, a
tuple, a dict, a whole number past 64 bits).  None gives a reply with no fields, so a caller waiting for
the reply still has its answer.

Each call runs in a thread of its own, so a slow function does not stop the
agent answering others; with one_thread, every call runs in the same thread,
one after another, for a library that is not thread-safe or that keeps
things made in one thread (tkinter's windows).  On macOS that thread is the
main one, which macOS requires for windows: the agent's connection runs in its
background thread as always, and the calls wait for the main thread.
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import json
import signal
import sys
from dataclasses import dataclass, field
from typing import Any, List, Optional, Tuple

ST_FAILED = 100

TYPE_IDS = {'Raw': 1, 'Int': 2, 'Float': 6, 'Bool': 7, 'Char': 8, 'JSON': 18, 'Long': 22}
INT_MIN, INT_MAX = -2 ** 31, 2 ** 31 - 1
LONG_MIN, LONG_MAX = -2 ** 63, 2 ** 63 - 1
CHAR_META_TEXT = 11          # the built-in Char[text]


class Refused(ValueError):
    """A message the function cannot be called with; str() says why."""


@dataclass
class Param:
    name:        str
    type:        str = 'Any'        # Int Float Char Bool Raw JSON Any
    meta:        int = 0            # its field name's number (names.conf [meta])
    description: str = ''
    required:    bool = True
    default:     Optional[str] = None   # shown in forms, as text
    kind:        str = 'normal'     # normal | keyword (keyword-only) | many (*args)


@dataclass
class Function:
    call:        str                # the library's attribute: 'hypot', 'Path.home'
    subtype:     int                # the request; the reply is subtype + 1
    name:        str                # the request's message name: 'Hypot'
    description: str = ''
    params:      List[Param] = field(default_factory=list)
    result:      str = 'Any'        # the result's type, as Param.type

    @property
    def reply_name(self) -> str:
        return self.name + 'Result'


# ── fields in, arguments out ─────────────────────────────────────────────────

def decode_fields(msg) -> List[Tuple[str, int, Any]]:
    """The message's fields as (type name, meta, value)."""
    from umm.core.tlv import decode_all
    from umm.core.registry import registry
    out = []
    for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
        h = registry.get_by_id(t.type_id)
        if h is None:
            continue
        try:
            out.append((h.TYPE_NAME, t.meta, h.unpack(t.value)))
        except Exception:
            continue
    return out


def _as_number(text: str):
    t = text.strip()
    try:
        return int(t)
    except ValueError:
        return float(t)


def convert(value: Any, tname: str, want: str, pname: str) -> Any:
    """*value* (a field of type *tname*) as parameter type *want*."""
    try:
        if want == 'Any':
            if tname == 'JSON' or (tname == 'Char' and value.lstrip()[:1] in ('[', '{')):
                try:
                    return json.loads(value)
                except ValueError:
                    return value
            return value
        if want in ('Int', 'Long'):
            if isinstance(value, bool):
                return int(value)
            if isinstance(value, float):
                if value != int(value):
                    raise Refused(f'{pname} takes a whole number, not {value}')
                return int(value)
            if isinstance(value, (bytes, bytearray)):
                raise Refused(f'{pname} takes a whole number')
            v = _as_number(str(value)) if isinstance(value, str) else value
            if isinstance(v, float) and v != int(v):
                raise Refused(f'{pname} takes a whole number, not {value}')
            return int(v)
        if want == 'Float':
            if isinstance(value, (bytes, bytearray)):
                raise Refused(f'{pname} takes a number')
            return float(_as_number(value) if isinstance(value, str) else value)
        if want == 'Bool':
            if isinstance(value, str):
                s = value.strip().lower()
                if s in ('true', 'yes', 'on', '1'):
                    return True
                if s in ('false', 'no', 'off', '0'):
                    return False
                raise Refused(f'{pname} takes true or false, not {value!r}')
            return bool(value)
        if want == 'Char':
            if isinstance(value, (bytes, bytearray)):
                return bytes(value).decode('utf-8', errors='replace')
            return value if isinstance(value, str) else str(value)
        if want == 'Raw':
            if isinstance(value, str):
                return value.encode('utf-8')
            if isinstance(value, (bytes, bytearray)):
                return bytes(value)
            raise Refused(f'{pname} takes bytes (a Raw field) or text')
        if want == 'JSON':
            return json.loads(value) if isinstance(value, str) else value
    except Refused:
        raise
    except (ValueError, TypeError, OverflowError):
        raise Refused(f'{pname} takes {_a(want)}, not {tname} {value!r}') from None
    return value


def _a(t: str) -> str:
    return {'Int': 'a whole number', 'Float': 'a number', 'Bool': 'true or false',
            'Char': 'text', 'Raw': 'bytes', 'JSON': 'JSON',
            'Long': 'a whole number'}.get(t, 'a value')


def arguments(fn: Function, fields: List[Tuple[str, int, Any]]) -> Tuple[list, dict]:
    """(args, kwargs) for *fn* from a message's fields; Refused if they will
    not do.  Named fields (meta = the parameter's) first, then the unnamed
    ones in order."""
    by_meta = {p.meta: p for p in fn.params if p.meta}
    named, loose = {}, []
    for tname, meta, value in fields:
        p = by_meta.get(meta) if meta else None
        if p is not None and p.kind != 'many' and p.name not in named:
            named[p.name] = convert(value, tname, p.type, p.name)
        elif p is not None and p.kind == 'many':
            named.setdefault(p.name, []).append(convert(value, tname, p.type, p.name))
        else:
            loose.append((tname, value))
    args, kwargs = [], {}
    skipped = False          # an optional one was left out: name the rest
    for p in fn.params:
        if p.kind == 'many':
            vals = list(named.get(p.name, []))
            vals += [convert(v, t, p.type, p.name) for t, v in loose]
            loose = []
            args.extend(vals)
            continue
        if p.name in named:
            val = named[p.name]
        elif loose:
            t, v = loose.pop(0)
            val = convert(v, t, p.type, p.name)
        elif p.required:
            raise Refused(f'{fn.name} needs {p.name} ({_a(p.type)})')
        else:
            skipped = True
            continue
        if p.kind == 'keyword' or skipped:
            kwargs[p.name] = val
        else:
            args.append(val)
    if loose:
        n = len(fn.params)
        raise Refused(f'{fn.name} takes {n} field{"s" if n != 1 else ""}, but '
                      f'{n + len(loose)} were sent')
    return args, kwargs


# ── a result back as fields ──────────────────────────────────────────────────

def to_tlvs(value: Any, meta: int = 0) -> list:
    """*value* as the reply's fields (one, or none for None)."""
    from umm.types.builtin import (BoolType, FloatType, IntType, JsonType,
                                   LongType, RawType, StringType)
    if value is None:
        return []
    if isinstance(value, bool):
        return [BoolType().make_tlv(value, meta=meta)]
    if isinstance(value, int) and INT_MIN <= value <= INT_MAX:
        return [IntType().make_tlv(value, meta=meta)]
    if isinstance(value, int) and LONG_MIN <= value <= LONG_MAX:
        return [LongType().make_tlv(value, meta=meta)]
    if isinstance(value, float):
        return [FloatType().make_tlv(value, meta=meta)]
    if isinstance(value, str):
        return [StringType().make_tlv(value, meta=meta)]
    if isinstance(value, (bytes, bytearray)):
        return [RawType().make_tlv(bytes(value), meta=meta)]
    return [JsonType().make_tlv(json.dumps(_plain(value), default=str), meta=meta)]


def _plain(v: Any) -> Any:
    if isinstance(v, (set, frozenset)):
        return sorted(v, key=repr)
    if dataclasses.is_dataclass(v) and not isinstance(v, type):
        return dataclasses.asdict(v)
    return v


# ── the capability ───────────────────────────────────────────────────────────

def capability(what: str, mtype: int, description: str, functions: List[Function],
               result_meta: int, call_meta: int, author: str = ''):
    from umm.capability import make_capability, SubtypeSpec, TLVSpec
    subs = []
    for fn in functions:
        ins = [TLVSpec(type_id=TYPE_IDS.get(p.type, 8), name=p.name,
                       description=(p.description or p.name)
                       + ('' if p.type != 'Any' else ' (any value: a number, text or JSON)')
                       + (' (one or more)' if p.kind == 'many' else ''),
                       required=p.required and p.kind != 'many',
                       repeated=p.kind == 'many', meta=p.meta, default=p.default)
               for p in fn.params]
        subs.append(SubtypeSpec(subtype=fn.subtype, name=fn.name, direction='in',
                                description=fn.description or fn.call,
                                input_tlvs=ins, response_subtype=fn.subtype + 1))
        subs.append(SubtypeSpec(subtype=fn.subtype + 1, name=fn.reply_name, direction='out',
                                description=f'What {fn.call} returned.',
                                responds_to=fn.subtype,
                                output_tlvs=[TLVSpec(type_id=TYPE_IDS.get(fn.result, 8),
                                                     name='result', meta=result_meta,
                                                     description='The result.')]))
    subs.append(SubtypeSpec(subtype=ST_FAILED, name='Failed', direction='out',
                            description='A call that could not be made, or that raised '
                                        'an error: the message\'s name and why.',
                            output_tlvs=[TLVSpec(type_id=8, name='call', meta=call_meta,
                                                 description='The message that failed.'),
                                         TLVSpec(type_id=8, name='text', meta=CHAR_META_TEXT,
                                                 description='Why.')]))
    return make_capability(what=what, mtype=mtype, description=description,
                           subtypes=subs, author=author)


# ── the agent ────────────────────────────────────────────────────────────────

def resolve(library, call: str):
    obj = library
    for part in call.split('.'):
        obj = getattr(obj, part)
    return obj


class MainThreadExecutor:
    """An executor whose calls run on the thread that calls work(): the main
    thread, which macOS requires for anything that makes windows (tkinter)."""
    def __init__(self) -> None:
        import queue
        self._q = queue.Queue()

    def submit(self, fn, *a, **kw):
        from concurrent.futures import Future
        f = Future()
        self._q.put((f, fn, a, kw))
        return f

    def work(self, stop_event) -> None:
        """Run the calls as they come, until stop_event is set."""
        import queue
        while not stop_event.is_set():
            try:
                f, fn, a, kw = self._q.get(timeout=0.25)
            except queue.Empty:
                continue
            if not f.set_running_or_notify_cancel():
                continue
            try:
                f.set_result(fn(*a, **kw))
            except BaseException as e:                 # noqa: B902 (passed back)
                f.set_exception(e)

    def shutdown(self, wait: bool = True) -> None:
        pass


def serve(what: str, library_name: str, mtype: int, functions: List[Function],
          description: str = '', result_meta: int = 0, call_meta: int = 0,
          author: str = '', args=None, one_thread: bool = False) -> None:
    """Run the agent: import the library, answer each function's message.
    *args* are the standard options, parsed (standard_parser); None reads
    them from the command line."""
    from umm.agent import UMMAgent, reply_channel
    from umm.cli import standard_parser, parse_standard, apply_permanent
    from umm.capability import register_capability_handler
    from umm.types.builtin import StringType

    if args is None:
        args = parse_standard(standard_parser(
            f'{what}: the {library_name} library as a UMM agent',
            default_type=mtype, default_name=what))
    library = importlib.import_module(library_name)
    calls = {}
    for fn in functions:
        try:
            calls[fn.subtype] = (fn, resolve(library, fn.call))
        except AttributeError:
            print(f"[{what.upper()}] {library_name} has no {fn.call}: {fn.name} left out",
                  flush=True)
    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    Char = StringType()
    tag = f'[{what.upper()}]'
    pool = None
    main = one_thread and sys.platform == 'darwin'
    if main:
        pool = MainThreadExecutor()
    elif one_thread:
        from concurrent.futures import ThreadPoolExecutor
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=what)

    async def failed(msg, fn: Function, why: str):
        print(f'{tag} {fn.name}: {why}', flush=True)
        await agent.asend(mtype=args.type, subtype=ST_FAILED,
                          tlvs=[Char.make_tlv(fn.name, meta=call_meta),
                                Char.make_tlv(why, meta=CHAR_META_TEXT)],
                          channel=reply_channel(msg))

    def handler(subtype: int):
        fn, func = calls[subtype]

        async def on_message(msg):
            try:
                a, kw = arguments(fn, decode_fields(msg))
            except Refused as e:
                await failed(msg, fn, str(e))
                return
            loop = asyncio.get_running_loop()
            try:
                result = await loop.run_in_executor(pool, lambda: func(*a, **kw))
            except Exception as e:                       # the library's own error
                await failed(msg, fn, f'{type(e).__name__}: {e}')
                return
            await agent.asend(mtype=args.type, subtype=fn.subtype + 1,
                              tlvs=to_tlvs(result, meta=result_meta) or None,
                              channel=reply_channel(msg))
        return on_message

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    cap = capability(what, args.type, description or f'The {library_name} library.',
                     [fn for fn, _ in calls.values()], result_meta, call_meta, author)
    register_capability_handler(agent, cap)
    for subtype in calls:
        agent.register(mtype=args.type, subtype=subtype, callback=handler(subtype))
    print(f'{tag} {args.name} (mtype {args.type}): {len(calls)} function(s) of '
          f'{library_name}, ready', flush=True)
    try:
        if main and agent._stop_event is not None:
            pool.work(agent._stop_event)         # calls on the main thread (macOS)
        else:
            agent.run()
    except KeyboardInterrupt:
        agent.disconnect()
