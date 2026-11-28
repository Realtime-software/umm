"""
examples/railway/layout.py
==========================
Layout Agent - a simulated model railway: a loop of track in sections, each
with a detector, and the trains on it, with drivers who stop at stations and
at red signals.  It is the part a real layout replaces with hardware: the
detectors would be reed switches or infra-red sensors on a Pi or an ESP32,
sending the same messages, and the trains would be real.

The loop has --sections sections (default 6) of 100 units, numbered from 0;
signal N stands at the start of section N.  A train's speed is whatever its
controller last said (TrainState, mtype 5410), and a signal's aspect is
whatever the signals said (SwitchState, mtype 5401: on = red).  Nothing else
is known: the layout learns both from messages, as any agent could.

mtype = 5400  (Layout)

Sends:
    101  SectionOccupied  Int[index] section, Int train   - a train entered it
    102  SectionClear     Int[index] section, Int train   - the train left it
    105  TrainPosition    Int[index] train, Float position, Int speed
                                                  - for a picture of the layout,
                                                    every --report seconds
Receives:
    103  LayoutStatus     -    - sends SectionOccupied for every train again
    5410,102 TrainState        - a train's speed
    5401,102 SwitchState       - a signal's aspect

    python3 -m examples.railway.layout
    python3 -m examples.railway.layout --sections 6 --stations 0,3 --trains 1,2

Two relay rules make the block signalling - a signal is red while the
section after it is occupied - because each detector message carries its
section number, and the relay only adds the Bool:

    Relay,RelayRequest Msg{5400,101} Msg{5401,101 Bool true}
    Relay,RelayRequest Msg{5400,102} Msg{5401,101 Bool false}

A driver keeps a train out of a section whose signal is red, so trains queue
behind each other on their own.
"""

from __future__ import annotations

import dataclasses
import math
import signal
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.core.meta import INT_META_INDEX
from umm.core.registry import registry
from umm.core.tlv import decode_all
from umm.types.builtin import IntType, FloatType
from umm.capability import make_capability, SubtypeSpec, TLVSpec, register_capability_handler

MT_LAYOUT     = 5400
SND_OCCUPIED  = 101
SND_CLEAR     = 102
REC_STATUS    = 103
SND_POSITION  = 105
MT_TRAIN      = 5410
TRAIN_STATE   = 102
MT_SIGNALS    = 5401
SIGNAL_STATE  = 102

SECTION = 100.0          # units of track in a section
UNITS_PER_SPEED = 0.3    # speed 100 = 30 units a second
ACCEL = 10.0             # units/s/s, speeding up and braking
GAP = 6.0                # how far short of a red signal a train stops

_int, _float = IntType(), FloatType()


def ints(msg):
    """(Int[index], [other Ints], first Bool) of a message."""
    index, rest, flag = None, [], None
    for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
        h = registry.get_by_id(t.type_id)
        if h is None:
            continue
        if h.TYPE_NAME == 'Int':
            if t.meta == INT_META_INDEX and index is None:
                index = int(h.unpack(t.value))
            else:
                rest.append(int(h.unpack(t.value)))
        elif h.TYPE_NAME == 'Bool' and flag is None:
            flag = bool(h.unpack(t.value))
    return index, rest, flag


class Train:
    def __init__(self, number: int, pos: float) -> None:
        self.number, self.pos = number, pos
        self.speed = 0.0          # units a second, now
        self.setting = 0          # 0-100, from its controller
        self.dwell_until = 0.0    # standing at a platform until then
        self.served = True        # has stopped at this section's platform


class Layout:
    def __init__(self, sections: int, stations, trains, dwell: float) -> None:
        self.n = sections
        self.length = sections * SECTION
        self.stations = set(stations)
        self.dwell = dwell
        self.red = [False] * sections
        self.trains = trains
        self.lock = threading.Lock()

    def section(self, pos: float) -> int:
        return int(pos // SECTION) % self.n

    def step(self, t: Train, dt: float, now: float):
        """Move one train; returns (old section, new section) if it entered another."""
        sec = self.section(t.pos)
        start = sec * SECTION
        limit = None                                   # how far it may go, in this section
        if self.red[(sec + 1) % self.n]:
            limit = start + SECTION - GAP
        platform = start + SECTION / 2
        if sec in self.stations and not t.served and t.pos <= platform:
            limit = platform if limit is None else min(limit, platform)
        want = 0.0 if now < t.dwell_until else t.setting * UNITS_PER_SPEED
        if limit is not None:
            want = min(want, math.sqrt(max(0.0, 2 * ACCEL * (limit - t.pos))))
        t.speed = min(want, t.speed + ACCEL * dt) if want > t.speed else max(want, t.speed - ACCEL * dt)
        new = t.pos + t.speed * dt
        if limit is not None:
            new = min(new, limit)
        if sec in self.stations and not t.served and new >= platform - 0.5 and t.setting > 0:
            t.served = True                            # the driver stops at the platform
            t.dwell_until = now + self.dwell
            t.speed = 0.0
        t.pos = new
        if new >= start + SECTION:                     # into the next section
            t.pos = new % self.length
            t.served = False
            return sec, self.section(t.pos)
        return None


CAPABILITY = make_capability(
    what='Layout', mtype=MT_LAYOUT,
    description='A simulated model railway: a loop of track sections with detectors, '
                'and trains whose drivers stop at stations and red signals.',
    subtypes=[
        SubtypeSpec(subtype=SND_OCCUPIED, name='SectionOccupied', direction='out',
                    description='A train has entered a section.',
                    output_tlvs=[TLVSpec(type_id=2, name='Int', required=True, description='Section (meta index).'),
                                 TLVSpec(type_id=2, name='Int', required=True, description='Train.')]),
        SubtypeSpec(subtype=SND_CLEAR, name='SectionClear', direction='out',
                    description='The train has left the section.',
                    output_tlvs=[TLVSpec(type_id=2, name='Int', required=True, description='Section (meta index).'),
                                 TLVSpec(type_id=2, name='Int', required=True, description='Train.')]),
        SubtypeSpec(subtype=REC_STATUS, name='LayoutStatus', direction='in',
                    description='Send SectionOccupied for every train again.', input_tlvs=[]),
        SubtypeSpec(subtype=SND_POSITION, name='TrainPosition', direction='out',
                    description='Where a train is, for a picture of the layout.',
                    output_tlvs=[TLVSpec(type_id=2, name='Int', required=True, description='Train (meta index).'),
                                 TLVSpec(type_id=4, name='Float', required=True, description='Position, units from the start of section 0.'),
                                 TLVSpec(type_id=2, name='Int', required=True, description='Speed, units a second.')]),
    ],
    author='Phil Braham',
)


def main() -> None:
    p = standard_parser('UMM Layout Agent: a simulated model railway',
                        default_type=MT_LAYOUT, default_name='Layout')
    p.add_argument('--sections', type=int, default=6, help='sections in the loop (default 6)')
    p.add_argument('--stations', default='0,3', metavar='N,N', help='sections with a platform (default 0,3)')
    p.add_argument('--trains', default='1,2', metavar='N,N',
                   help='train numbers, spaced evenly round the loop at platforms (default 1,2)')
    p.add_argument('--dwell', type=float, default=4.0, help='seconds at a platform (default 4)')
    p.add_argument('--report', type=float, default=0.5,
                   help='seconds between TrainPosition reports; 0 for none (default 0.5)')
    args = parse_standard(p)
    try:
        stations = [int(x) for x in args.stations.split(',') if x.strip()]
        numbers = [int(x) for x in args.trains.split(',') if x.strip()]
    except ValueError:
        p.error('--stations and --trains: numbers separated by commas')
    if args.sections < 2 or not numbers or len(numbers) >= args.sections:
        p.error('give at least two sections, and fewer trains than sections')

    gap = args.sections // len(numbers)
    trains = [Train(n, (i * gap) * SECTION + SECTION / 2) for i, n in enumerate(numbers)]
    layout = Layout(args.sections, stations, trains, args.dwell)
    by_number = {t.number: t for t in trains}

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    stopping = threading.Event()

    def detector(subtype: int, section: int, train: int) -> None:
        agent.send(mtype=args.type, subtype=subtype, tlvs=[
            _int.make_tlv(section, meta=INT_META_INDEX), _int.make_tlv(train)])

    def announce() -> None:
        for t in trains:
            detector(SND_OCCUPIED, layout.section(t.pos), t.number)

    def on_train(msg) -> None:
        number, rest, _ = ints(msg)
        if number in by_number and rest:
            with layout.lock:
                by_number[number].setting = max(0, min(100, rest[0]))

    def on_signal(msg) -> None:
        n, _, red = ints(msg)
        if n is not None and 0 <= n < layout.n and red is not None:
            with layout.lock:
                layout.red[n] = red

    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    agent.connect()
    register_capability_handler(agent, dataclasses.replace(CAPABILITY, mtype=args.type))
    agent.register(mtype=MT_TRAIN, subtype=TRAIN_STATE, callback=on_train)
    agent.register(mtype=MT_SIGNALS, subtype=SIGNAL_STATE, callback=on_signal)
    agent.register(mtype=args.type, subtype=REC_STATUS, callback=lambda m: announce())
    print(f"[LAYOUT] {args.name}: {args.sections} sections, stations at "
          f"{', '.join(map(str, stations))}, trains {', '.join(map(str, numbers))}", flush=True)
    announce()

    tick, last = 0.05, time.monotonic()
    next_report = last
    try:
        while not stopping.wait(tick):
            now = time.monotonic()
            dt, last = now - last, now
            moves = []
            with layout.lock:
                for t in trains:
                    m = layout.step(t, dt, now)
                    if m:
                        moves.append((t.number, *m))
            for number, old, new in moves:
                detector(SND_OCCUPIED, new, number)            # the front enters the next ...
                detector(SND_CLEAR, old, number)               # ... and the last one is clear
                print(f"[LAYOUT] Train {number}: section {old} -> {new}", flush=True)
            if args.report > 0 and now >= next_report:
                next_report = now + args.report
                for t in trains:
                    agent.send(mtype=args.type, subtype=SND_POSITION, tlvs=[
                        _int.make_tlv(t.number, meta=INT_META_INDEX),
                        _float.make_tlv(round(t.pos, 1)), _int.make_tlv(int(round(t.speed)))])
    except KeyboardInterrupt:
        pass
    finally:
        agent.disconnect()


if __name__ == '__main__':
    main()
