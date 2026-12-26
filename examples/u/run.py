#!/usr/bin/env python3
"""
examples/u/run.py
=================
Ask U's interpreter to run programs, and wait for them: what runumm u
uses.  Sends U,Run with the programs, prints each Trace line when asked
for, and returns when every program has finished or stopped: 0 if all
finished, 1 if any stopped or was refused.  A program that goes on
watching for messages is waited for until Ctrl-C, which halts it; with
--leave, it is left running and this returns.

    python3 examples/u/run.py sums hello --trace
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from opbase import META_TEXT, decode_all, make, value_of   # noqa: E402

MTYPE = 6030
META_FILE, META_TRACE = 1131, 600004      # file: the standard one (project.conf)


def control(agent, args) -> int:
    """--status and --halt: one message to U, and its answer."""
    import time
    got, ev = {}, threading.Event()
    want = 116 if args.status else 114

    def on_message(msg):
        if msg.subtype in (want, 100) and 'r' not in got:
            got['r'] = (msg.subtype, decode_all(msg.tdata.value) if msg.tdata.value else [])
            ev.set()
    agent.register(mtype=MTYPE, subtype=0, callback=on_message, channel=0)
    time.sleep(0.3)
    try:
        if args.status:
            agent.send(mtype=MTYPE, subtype=115)
        else:
            if not args.programs:
                print('u: name the programs to halt', file=sys.stderr)
                return 2
            agent.send(mtype=MTYPE, subtype=113,
                       tlvs=[make('Char', n, META_FILE) for n in args.programs])
        if not ev.wait(args.wait):
            print("u: U's interpreter did not answer: is it running? (runumm start u)",
                  file=sys.stderr)
            return 2
        sub, fs = got['r']
        if sub == 100:
            print('u: ' + next((value_of(t)[1] for t in fs if t.meta == META_TEXT), 'refused'),
                  file=sys.stderr)
            return 1
        if args.halt:
            for t in fs:
                print(f'u: halted {value_of(t)[1]}')
            return 0
        running = next((value_of(t)[1] for t in fs if t.meta == META_FILE), '')
        waiting = next((value_of(t)[1] for t in fs if value_of(t)[0] == 'Int'), 0)
        watching = [value_of(t)[1] for t in fs if t.meta == 600006]
        print(f"Running:  {running or 'nothing'}")
        print(f"Waiting:  {waiting}")
        print(f"Watching: {', '.join(watching) if watching else 'nothing'}")
        for meta, title in ((600008, 'To run again'), (600007, 'At start')):
            names = [value_of(t)[1] for t in fs if t.meta == meta]
            if names:
                print(f"{title}: {', '.join(names)}")
        return 0
    finally:
        agent.disconnect()


def main(argv=None) -> int:
    from umm.agent import UMMAgent
    from umm.cli import standard_parser, parse_standard, apply_permanent

    p = standard_parser("Run programs on U's interpreter and wait for them",
                        default_type=None, default_name='URun', type_option=False)
    p.add_argument('programs', nargs='*', help='program files or example names')
    p.add_argument('--status', action='store_true',
                   help="show what U is running, waiting to run, and watching")
    p.add_argument('--halt', action='store_true', help='end the programs named, instead of running them')
    p.add_argument('--trace', action='store_true', help='show every message and reply')
    p.add_argument('--leave', action='store_true',
                   help='leave a program that watches for messages running, and return')
    p.add_argument('--wait', type=float, default=5.0,
                   help='seconds to wait for the interpreter to take the Run (default 5)')
    args = parse_standard(p, argv)
    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name)
    apply_permanent(agent, args)
    if not agent.connect():
        print(f'u: cannot reach the router on port {args.port}', file=sys.stderr)
        return 2

    if args.status or args.halt:
        return control(agent, args)
    if not args.programs:
        print('u: name the programs to run', file=sys.stderr)
        return 2

    lock = threading.Lock()
    queued, waiting_for, failed = threading.Event(), set(), []
    done = threading.Event()
    state = {'code': 0, 'mine': None}

    def fields(msg):
        return decode_all(msg.tdata.value) if msg.tdata.value else []

    def text(fs, meta):
        return next((value_of(t)[1] for t in fs if t.meta == meta and value_of(t)[0] == 'Char'), '')

    def on_message(msg):
        fs = fields(msg)
        with lock:
            if msg.subtype == 112 and state['mine'] is None:        # Queued
                state['mine'] = [value_of(t)[1] for t in fs if t.meta == META_FILE]
                waiting_for.update(state['mine'])
                queued.set()
            elif msg.subtype == 100 and not queued.is_set():         # Failed
                failed.append(text(fs, META_TEXT))
                queued.set()
            elif state['mine'] and text(fs, META_FILE) in waiting_for:
                name = text(fs, META_FILE)
                if msg.subtype == 104 and args.trace:
                    print(text(fs, META_TEXT), flush=True)
                elif msg.subtype == 102:
                    waiting_for.discard(name)
                elif msg.subtype == 105:
                    if args.leave:
                        print(f'u: {name} is watching for messages; it goes on until it '
                              f'stops, or runumm u --halt {Path(name).stem}', flush=True)
                        waiting_for.discard(name)
                    else:
                        print(f'u: {name} is watching for messages: Ctrl-C ends it',
                              file=sys.stderr, flush=True)
                elif msg.subtype == 106:                     # Restarting: it has not ended
                    secs = next((value_of(t)[1] for t in fs if value_of(t)[0] == 'Int'), 0)
                    print(f'u: {name} {text(fs, META_TEXT)}; it runs again in {secs} s: '
                          + (f'runumm u --halt {Path(name).stem} ends it' if args.leave
                             else 'Ctrl-C ends it'), file=sys.stderr, flush=True)
                    if args.leave:
                        waiting_for.discard(name)
                elif msg.subtype == 103:
                    print(f'u: {name} {text(fs, META_TEXT)}', file=sys.stderr, flush=True)
                    state['code'] = 1
                    waiting_for.discard(name)
                if not waiting_for:
                    done.set()

    import time
    agent.register(mtype=MTYPE, subtype=0, callback=on_message, channel=0)
    time.sleep(0.3)                              # the subscription reaches the router
    run = [make('Char', name, META_FILE) for name in args.programs]
    if args.trace:
        run.append(make('Bool', True, META_TRACE))
    agent.send(mtype=MTYPE, subtype=111, tlvs=run)
    try:
        if not queued.wait(args.wait):
            print("u: U's interpreter did not answer: is it running? (runumm start u)",
                  file=sys.stderr)
            return 2
        if failed:
            print(f'u: refused: {failed[0]}', file=sys.stderr)
            return 1
        while not done.wait(0.5):
            pass
        return state['code']
    except KeyboardInterrupt:
        with lock:
            left = sorted(waiting_for)
        if left:
            agent.send(mtype=MTYPE, subtype=113, tlvs=[make('Char', n, META_FILE) for n in left])
            done.wait(3)                         # their Finished
        return 130
    finally:
        agent.disconnect()


if __name__ == '__main__':
    sys.exit(main())
