"""
examples/home/aircon.py
=======================
Aircon Agent - a simulated air conditioner for the home example.  It has no
hardware: it keeps its state, says what it would do, and tells everyone when
it changes.  A real one would drive the unit through a relay (the switch
agent), an infrared blaster or the maker's own interface, behind the same
messages.

mtype = 5200  (Aircon)

Receives:
    101  AirconCommand  Bool                - true = on, false = off; other
                                              fields are ignored, so a sensor
                                              reading relayed here, with a Bool
                                              added, works as a command
    103  AirconStatus   -                   - asks for the state
Sends:
    102  AirconState    Bool[on]            - after each change, and for
                                              AirconStatus

    python3 -m examples.home.aircon
    Send: Aircon,101 Bool true

It starts off, and turns off when it stops.  A command that changes nothing
(on when it is on) is not answered, so a rule that repeats itself makes no
noise.
"""

from __future__ import annotations

import dataclasses
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.core.tlv import decode_all
from umm.core.registry import registry
from umm.core.meta import BOOL_META_ON
from umm.types.builtin import BoolType
from umm.capability import make_capability, SubtypeSpec, TLVSpec, register_capability_handler

MT_AIRCON  = 5200
REC_CMD    = 101
SND_STATE  = 102
REC_STATUS = 103

_bool_type = BoolType()


def first_bool(msg):
    """The first Bool in a message, or None."""
    for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
        h = registry.get_by_id(t.type_id)
        if h is not None and h.TYPE_NAME == 'Bool':
            return bool(h.unpack(t.value))
    return None


CAPABILITY = make_capability(
    what='Aircon', mtype=MT_AIRCON,
    description='A simulated air conditioner: on or off.',
    subtypes=[
        SubtypeSpec(subtype=REC_CMD, name='AirconCommand', direction='in',
                    description='Turn the aircon on (true) or off (false). Other fields '
                                'are ignored.',
                    input_tlvs=[TLVSpec(type_id=7, name='Bool', required=True,
                                        description='true = on, false = off.')]),
        SubtypeSpec(subtype=SND_STATE, name='AirconState', direction='out',
                    description='The aircon\'s state: after each change, and in answer '
                                'to AirconStatus.',
                    output_tlvs=[TLVSpec(type_id=7, name='Bool', required=True,
                                         description='true = on.')]),
        SubtypeSpec(subtype=REC_STATUS, name='AirconStatus', direction='in',
                    description='Ask for the aircon\'s state. The answer is AirconState.',
                    input_tlvs=[]),
    ],
    author='Phil Braham',
)


def main() -> None:
    p = standard_parser('UMM Aircon Agent: a simulated air conditioner',
                        default_type=MT_AIRCON, default_name='Aircon')
    args = parse_standard(p)
    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    state = {'on': False}

    async def send_state() -> None:
        await agent.asend(mtype=args.type, subtype=SND_STATE,
                          tlvs=[_bool_type.make_tlv(state['on'], meta=BOOL_META_ON)])

    async def on_command(msg) -> None:
        on = first_bool(msg)
        if on is None:
            print("[AIRCON] Bad command: needs a Bool", flush=True)
            return
        if on == state['on']:
            return
        state['on'] = on
        print(f"[AIRCON] {'ON: cooling' if on else 'OFF'}", flush=True)
        await send_state()

    async def on_status(msg) -> None:
        await send_state()

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, dataclasses.replace(CAPABILITY, mtype=args.type))
    agent.register(mtype=args.type, subtype=REC_CMD, callback=on_command)
    agent.register(mtype=args.type, subtype=REC_STATUS, callback=on_status)
    print(f"[AIRCON] {args.name} (mtype {args.type}, simulated): off", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
