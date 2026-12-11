"""
examples/u/opbase.py
====================
What the language prototype's agents (Arith, Text, Display) share: values
as TLVs, and an agent that answers each request with its reply (request
subtype + 1, on the channel it was asked on) or with Failed (100), Char[call] and Char[text] saying why.
"""

from __future__ import annotations

import signal
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))   # the project folder

from umm.core.registry import registry          # noqa: E402
from umm.core.tlv import TLV, decode_all        # noqa: E402

ST_FAILED = 100
META_WANT = 600001        # Char[want]: the type the caller wants back
META_CALL = 600002        # Char[call]: the request that was refused
META_TEXT = 11            # Char[text], built in

INT_MIN, INT_MAX = -2 ** 31, 2 ** 31 - 1
LONG_MIN, LONG_MAX = -2 ** 63, 2 ** 63 - 1
NUMBERS = ('Int', 'Long', 'Float')


class Refused(ValueError):
    """A request the agent will not do; str() says why, for Failed."""


def make(tname: str, value, meta: int = 0) -> TLV:
    """A TLV of the type called *tname*."""
    h = registry.get_by_name(tname)
    if h is None:
        raise Refused(f'there is no type called {tname}')
    return h.make_tlv(value, meta=meta)


def value_of(t: TLV) -> Tuple[str, object]:
    """(type name, value) of a TLV."""
    h = registry.get_by_id(t.type_id)
    if h is None:
        return f'type {t.type_id}', t.value
    return h.TYPE_NAME, h.unpack(t.value)


def whole(n: int) -> TLV:
    """A whole number as an Int, or a Long when it is past 32 bits."""
    if INT_MIN <= n <= INT_MAX:
        return make('Int', n)
    if LONG_MIN <= n <= LONG_MAX:
        return make('Long', n)
    raise Refused(f'{n} is too big even for a Long')


def text_of(t: TLV) -> str:
    """How a value reads as text."""
    tname, v = value_of(t)
    if tname == 'Bool':
        return 'true' if v else 'false'
    if tname == 'Float' and float(v).is_integer() and abs(v) < 1e15:
        return f'{v:.1f}'
    if isinstance(v, bytes):
        return v.hex()
    return str(v)


def split_want(fields: List[TLV]) -> Tuple[List[TLV], Optional[str]]:
    """The fields without Char[want], and the type it asks for (or None)."""
    want, rest = None, []
    for t in fields:
        if t.meta == META_WANT and value_of(t)[0] == 'Char':
            want = value_of(t)[1]
        else:
            rest.append(t)
    return rest, want


def serve(what: str, mtype: int, handlers: Dict[int, Tuple[str, Callable]],
          description: str) -> None:
    """Run the agent.  *handlers* maps a request subtype to (its name, a
    function of the fields that returns the reply's fields, or None for no
    reply).  A Refused becomes Failed."""
    from umm.agent import UMMAgent
    from umm.cli import standard_parser, parse_standard, apply_permanent

    args = parse_standard(standard_parser(description, default_type=mtype,
                                          default_name=what))
    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    tag = f'[{what.upper()}]'

    def handler(subtype: int, name: str, fn: Callable):
        async def on_message(msg):
            fields = decode_all(msg.tdata.value) if msg.tdata.value else []
            try:
                out = fn(fields)
            except Refused as e:
                print(f'{tag} {name} refused: {e}', flush=True)
                await agent.asend(mtype=args.type, subtype=ST_FAILED,
                                  tlvs=[make('Char', name, META_CALL),
                                        make('Char', str(e), META_TEXT)],
                                  channel=msg.channel or 1)
                return
            if out is not None:
                await agent.asend(mtype=args.type, subtype=subtype + 1,
                                  tlvs=out or None, channel=msg.channel or 1)
        return on_message

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    for subtype, (name, fn) in handlers.items():
        agent.register(mtype=args.type, subtype=subtype, callback=handler(subtype, name, fn),
                       channel=0)                # any channel: U uses 61 and 62
    print(f'{tag} {args.name} (mtype {args.type}): ready', flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        agent.disconnect()
