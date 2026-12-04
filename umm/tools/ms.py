"""
umm.tools.ms — umm_ms
=====================
Publish standard input as UMM messages, one per line (or per fixed-size
chunk).  Made to sit at the end of a pipe::

    df -h | umm_ms
    tail -f /var/log/syslog | umm_ms --type 9301
    some_tool | umm_ms --chunk 512

Messages (mtype 16 by default; ``--type`` moves it):

    101 Line   Int request_id · Int seq · Char text · [Char from]
    102 End    Int request_id · Int count · [Char from]      — when input closes

``seq`` counts from 1, so a receiver can spot a gap.  ``request_id`` comes
from ``--request-id N``, else from ``UMM_REQUEST_ID`` — which umm_cmd sets
for the commands it runs, so their output can be matched to the command —
else 0.  ``from`` is ``UMM_CMD_FROM``, set by umm_cmd to NAME@NODE, so the
output of several machines' umm_cmd agents can be told apart; outside
umm_cmd it is left out.  A line is
published without its newline; text is UTF-8 (undecodable bytes are
replaced).  A line longer than the UMM message limit is split.

The router comes from ``--router``/``--port`` or, as inside umm_cmd,
the ``UMM_ROUTER`` environment variable.
"""

from __future__ import annotations

import io
import os
import sys
from typing import Iterator

from ..agent import UMMAgent, UMMConnectionError
from ..capability import (make_capability, register_capability_handler,
                          SubtypeSpec, TLVSpec)
from ..cli import standard_parser, parse_standard, apply_permanent
from ..core.messages import MType, MAX_MSG_SIZE
from ..core.tlv import TLV, TLV_INT, TLV_STRING

ST_LINE = 101
ST_END  = 102

# Leave room for the other TLVs and headers inside one message.
_MAX_TEXT_BYTES = MAX_MSG_SIZE - 1024


def capability(mtype: int, name: str):
    return make_capability(
        what='StdinMessages', instance=name, mtype=mtype,
        description='Publishes its standard input as messages, one per line '
                    '(or fixed-size chunk), then End when the input closes.',
        subtypes=[
            SubtypeSpec(ST_LINE, 'Line', 'One line (or chunk) of input.', 'out',
                        output_tlvs=[
                            TLVSpec(TLV_INT, 'request_id', 'From --request-id, else '
                                    'UMM_REQUEST_ID (set by umm_cmd), else 0.'),
                            TLVSpec(TLV_INT, 'seq', 'Line number, from 1.'),
                            TLVSpec(TLV_STRING, 'text', 'The line, without its newline.'),
                            TLVSpec(TLV_STRING, 'from', 'NAME@NODE of the umm_cmd that ran it '
                                    '(UMM_CMD_FROM).', required=False)]),
            SubtypeSpec(ST_END, 'End', 'Input has closed.', 'out',
                        output_tlvs=[
                            TLVSpec(TLV_INT, 'request_id', 'As for Line.'),
                            TLVSpec(TLV_INT, 'count', 'Lines (or chunks) sent.'),
                            TLVSpec(TLV_STRING, 'from', 'As for Line.', required=False)]),
        ],
        author='Philip Braham',
    )


def _int(v: int) -> TLV:
    import struct
    return TLV(type_id=TLV_INT, value=struct.pack('!i', v))


def _text(s: str) -> TLV:
    return TLV(type_id=TLV_STRING, value=s.encode('utf-8') + b'\x00')


def _pieces(stream: io.TextIOBase, chunk: int) -> Iterator[str]:
    """Lines (without newline) or fixed-size chunks; long ones are split."""
    if chunk > 0:
        while True:
            data = stream.read(chunk)
            if not data:
                return
            yield data
    for line in stream:
        line = line[:-1] if line.endswith('\n') else line
        if line.endswith('\r'):
            line = line[:-1]
        while len(line.encode('utf-8')) > _MAX_TEXT_BYTES:
            cut = _MAX_TEXT_BYTES // 4          # safe for any UTF-8 character
            yield line[:cut]
            line = line[cut:]
        yield line


def main(argv=None) -> int:
    p = standard_parser('Publish standard input as UMM messages (umm_ms).',
                        default_type=int(MType.MS), default_name='umm_ms')
    p.add_argument('--chunk', type=int, default=0, metavar='N',
                   help='Send N characters per message instead of one line')
    p.add_argument('--channel', type=int, default=None,
                   help='Channel to publish on (default: UMM_REPLY_CHANNEL, set by '
                        'umm_cmd to 8 when the Run came on the SERVICE channel; else 1)')
    p.add_argument('--request-id', type=int, default=None, metavar='N',
                   help='Request id carried by every message '
                        '(default: UMM_REQUEST_ID, else 0)')
    args = parse_standard(p, argv)

    # umm_ms's Line and End (101, 102) are umm_cmd's Run and Started: on
    # umm_cmd's own mtype, output would be read as commands (and refused by
    # [permissions] that protect Run).  umm_cmd says which mtype it is on.
    cmd_type = os.environ.get('UMM_CMD_TYPE', '')
    if cmd_type.lstrip('-').isdigit() and int(cmd_type) == args.type:
        print(f"umm_ms: --type {args.type} is the mtype of the umm_cmd running this command; "
              f"give umm_ms an mtype of its own (e.g. --type {args.type + 1})", file=sys.stderr)
        return 2

    if args.channel is None:
        try:
            args.channel = int(os.environ.get('UMM_REPLY_CHANNEL', '1') or 1)
        except ValueError:
            args.channel = 1

    if args.request_id is not None:
        request_id = args.request_id
    else:
        try:
            request_id = int(os.environ.get('UMM_REQUEST_ID', '0') or 0)
        except ValueError:
            request_id = 0

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    try:
        agent.connect()
    except UMMConnectionError as exc:
        print(f"umm_ms: {exc}", file=sys.stderr)
        return 1
    register_capability_handler(agent, capability(args.type, args.name))

    stream = io.TextIOWrapper(sys.stdin.buffer, encoding='utf-8',
                              errors='replace', newline='')
    source = os.environ.get('UMM_CMD_FROM', '')
    tail = [_text(source)] if source else []
    count = 0
    try:
        for piece in _pieces(stream, args.chunk):
            count += 1
            agent.send(args.type, ST_LINE,
                       [_int(request_id), _int(count), _text(piece)] + tail,
                       channel=args.channel)
        agent.send(args.type, ST_END, [_int(request_id), _int(count)] + tail,
                   channel=args.channel)
    except KeyboardInterrupt:
        pass
    finally:
        agent.disconnect()
    return 0


def _main() -> None:
    sys.exit(main())


if __name__ == '__main__':
    _main()
