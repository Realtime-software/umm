"""
examples/home/temperature.py
============================
Temperature Agent - a simulated room and its thermometer, for the home
example.  Every few seconds it publishes the room's temperature.  The room
warms up on its own (a sunny afternoon) and cools while the aircon is on: it
learns that the way anything in UMM would, by listening for the aircon's
AirconState messages.  It knows nothing else about the aircon.

A real sensor - a Pi with a DS18B20, an ESP32 with a DHT22 - would send the
same message and leave out the room.

mtype = 5210  (Temperature)

Sends:
    102  TempReading    Int[index] room, Float[temperature] degrees C
Receives:
    5200,102 AirconState  Bool[on]  - the aircon is cooling the room, or not

    python3 -m examples.home.temperature
    python3 -m examples.home.temperature --start 25 --every 2 --rise 0.2 --cool 0.4

A rule needs no code: the relay turns a reading into a command.  With

    Relay,RelayRequest Msg{Temperature,102 Float[temperature] >= 26} Msg{Aircon,101 Bool true}
    Relay,RelayRequest Msg{Temperature,102 Float[temperature] <= 23} Msg{Aircon,101 Bool false}

the aircon comes on at 26 degrees and goes off at 23.
"""

from __future__ import annotations

import dataclasses
import signal
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.core.meta import INT_META_INDEX, FLOAT_META_TEMPERATURE
from umm.types.builtin import IntType, FloatType
from umm.capability import make_capability, SubtypeSpec, TLVSpec, register_capability_handler

sys.path.insert(0, str(Path(__file__).parent))
from aircon import MT_AIRCON, SND_STATE as AIRCON_STATE, first_bool   # noqa: E402

MT_TEMP     = 5210
SND_READING = 102

_int_type, _float_type = IntType(), FloatType()


CAPABILITY = make_capability(
    what='Temperature', mtype=MT_TEMP,
    description='A simulated room and its thermometer: publishes the temperature '
                'every few seconds; the room cools while the aircon is on.',
    subtypes=[
        SubtypeSpec(subtype=SND_READING, name='TempReading', direction='out',
                    description='The room\'s temperature.',
                    output_tlvs=[TLVSpec(type_id=2, name='Int', required=True,
                                         description='Room number (meta index).'),
                                 TLVSpec(type_id=4, name='Float', required=True,
                                         description='Degrees C (meta temperature).',
                                         unit='C')]),
    ],
    author='Phil Braham',
)


def main() -> None:
    p = standard_parser('UMM Temperature Agent: a simulated room and thermometer',
                        default_type=MT_TEMP, default_name='Temperature')
    p.add_argument('--room', type=int, default=0, help='room number (default 0)')
    p.add_argument('--start', type=float, default=24.0,
                   help='starting temperature, degrees C (default 24)')
    p.add_argument('--every', type=float, default=2.0,
                   help='seconds between readings (default 2)')
    p.add_argument('--rise', type=float, default=0.2,
                   help='degrees the room warms per reading, aircon off (default 0.2)')
    p.add_argument('--cool', type=float, default=0.4,
                   help='degrees the room cools per reading, aircon on (default 0.4)')
    p.add_argument('--aircon-type', type=int, default=MT_AIRCON, metavar='MTYPE',
                   help=f'the aircon\'s mtype, to hear when it is on (default {MT_AIRCON})')
    args = parse_standard(p)
    if args.every <= 0:
        p.error('--every: give a time above 0')

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    room = {'temp': args.start, 'cooling': False}
    stopping = threading.Event()

    def on_aircon(msg) -> None:
        on = first_bool(msg)
        if on is not None:
            room['cooling'] = on

    def stop(*_):
        stopping.set()

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, dataclasses.replace(CAPABILITY, mtype=args.type))
    agent.register(mtype=args.aircon_type, subtype=AIRCON_STATE, callback=on_aircon)
    print(f"[TEMP] {args.name} (mtype {args.type}, simulated): room {args.room} at "
          f"{args.start:.1f} C, a reading every {args.every:g} s", flush=True)
    try:
        while not stopping.wait(args.every):
            room['temp'] += -args.cool if room['cooling'] else args.rise
            t = round(room['temp'], 1)
            agent.send(mtype=args.type, subtype=SND_READING, tlvs=[
                _int_type.make_tlv(args.room, meta=INT_META_INDEX),
                _float_type.make_tlv(t, meta=FLOAT_META_TEMPERATURE)])
    except KeyboardInterrupt:
        pass
    finally:
        agent.disconnect()


if __name__ == '__main__':
    main()
