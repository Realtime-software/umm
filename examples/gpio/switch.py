"""
examples/gpio/switch.py
=======================
Switch Agent - turns relays (or anything else on a GPIO pin) on and off for
UMM.  It runs on a Raspberry Pi with the pins wired to a relay board, and
anywhere else with --simulate, which only prints what it would do.

Each switch is a number, 0 for the first pin given, 1 for the next and so on.
Every message carries Int(switch) as its first field, as the tank demo's pump
messages carry Int(tank), so a pump command relayed here drives switch 0:

    Relay,RelayRequest Int[mtype] 5001 Int[subtype] 101 Int[to-mtype] 5100

mtype = 5100  (Switch)

Receives:
    101  SwitchCommand  Int(switch), Bool       - true = on, false = off
    103  SwitchStatus   [Int(switch)]           - asks for the state; answered
                                                  with a SwitchState for that
                                                  switch, or for every switch
Sends:
    102  SwitchState    Int(switch), Bool[on]   - the switch's state, after each
                                                  change and for SwitchStatus

Pins are BCM GPIO numbers (GPIO26 is physical pin 37).  Most relay boards
switch on when their input is low: give --active-low for those.

    python3 -m examples.gpio.switch --pins 26,20,21 --active-low
    python3 -m examples.gpio.switch --pins 26,20,21 --simulate     # no hardware

Every switch starts off, and is turned off again when the agent stops.
"""

from __future__ import annotations

import signal
import sys
import threading
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.core.tlv import decode_all
from umm.core.registry import registry
from umm.core.meta import INT_META_INDEX
from umm.types.builtin import IntType, BoolType
from umm.capability import make_capability, SubtypeSpec, TLVSpec, register_capability_handler

MT_SWITCH  = 5100
REC_CMD    = 101
SND_STATE  = 102
REC_STATUS = 103
BOOL_META_ON = 100        # application meta "on" (examples/gpio/switch.conf)

_int_type, _bool_type = IntType(), BoolType()


# -- the outputs ---------------------------------------------------------------

class SimulatedOutput:
    """Stands in for a pin with --simulate: says what it would do."""

    def __init__(self, pin: int) -> None:
        self.pin, self.value = pin, False

    def on(self) -> None:
        self.value = True

    def off(self) -> None:
        self.value = False

    def close(self) -> None:
        pass


def make_outputs(pins: List[int], active_low: bool, simulate: bool) -> list:
    if simulate:
        return [SimulatedOutput(p) for p in pins]
    try:
        from gpiozero import OutputDevice
    except ImportError:
        sys.exit("switch: the gpiozero package is needed to drive pins "
                 "(on Raspberry Pi OS: sudo apt install python3-gpiozero); "
                 "or give --simulate to run without hardware")
    try:
        return [OutputDevice(p, active_high=not active_low, initial_value=False)
                for p in pins]
    except Exception as exc:          # no GPIO here, pin in use, bad pin number
        sys.exit(f"switch: cannot use GPIO pins {pins}: {exc}\n"
                 f"  (not a Raspberry Pi? give --simulate to run without hardware)")


class Switches:
    """The switches, by number, and their states."""

    def __init__(self, outputs: list, pins: List[int], simulate: bool) -> None:
        self.outputs, self.pins, self.simulate = outputs, pins, simulate
        self.lock = threading.Lock()

    def __len__(self) -> int:
        return len(self.outputs)

    def state(self, n: int) -> bool:
        return bool(self.outputs[n].value)

    def set(self, n: int, on: bool) -> bool:
        """Switch n on or off; True if that changed it."""
        with self.lock:
            if self.state(n) == on:
                return False
            self.outputs[n].on() if on else self.outputs[n].off()
        sim = ' (simulated)' if self.simulate else ''
        print(f"[SWITCH {n}] GPIO{self.pins[n]} {'ON' if on else 'OFF'}{sim}", flush=True)
        return True

    def all_off(self) -> None:
        with self.lock:
            for out in self.outputs:
                try:
                    out.off()
                    out.close()
                except Exception:
                    pass


# -- messages ------------------------------------------------------------------

def _fields(msg):
    """(first Int, first Bool) of a message; None where missing."""
    n = on = None
    for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
        h = registry.get_by_id(t.type_id)
        if h is None:
            continue
        if h.TYPE_NAME == 'Int' and n is None:
            n = int(h.unpack(t.value))
        elif h.TYPE_NAME == 'Bool' and on is None:
            on = bool(h.unpack(t.value))
    return n, on


CAPABILITY = make_capability(
    what='Switch', mtype=MT_SWITCH,
    description='Turns GPIO outputs (relays) on and off. Every message carries '
                'Int(switch) first: 0 for the first pin, 1 for the next.',
    subtypes=[
        SubtypeSpec(subtype=REC_CMD, name='SwitchCommand', direction='in',
                    description='Turn a switch on (true) or off (false).',
                    input_tlvs=[TLVSpec(type_id=2, name='Int', required=True,
                                        description='Switch number.'),
                                TLVSpec(type_id=7, name='Bool', required=True,
                                        description='true = on, false = off.')]),
        SubtypeSpec(subtype=SND_STATE, name='SwitchState', direction='out',
                    description='A switch\'s state: after each change, and in answer '
                                'to SwitchStatus.',
                    output_tlvs=[TLVSpec(type_id=2, name='Int', required=True,
                                         description='Switch number.'),
                                 TLVSpec(type_id=7, name='Bool', required=True,
                                         description='true = on.')]),
        SubtypeSpec(subtype=REC_STATUS, name='SwitchStatus', direction='in',
                    description='Ask for the state of a switch, or of every switch '
                                'when none is given. The answer is SwitchState.',
                    input_tlvs=[TLVSpec(type_id=2, name='Int', required=False,
                                        description='Switch number (optional).')]),
    ],
    author='Phil Braham',
)


def main() -> None:
    p = standard_parser('UMM Switch Agent: relays on GPIO pins', default_type=MT_SWITCH,
                        default_name='SwitchAgent')
    p.add_argument('--pins', required=True, metavar='N,N,...',
                   help='BCM GPIO numbers, one per switch: switch 0 is the first')
    p.add_argument('--active-low', action='store_true',
                   help='the board switches on when its input is low (most relay boards)')
    p.add_argument('--simulate', action='store_true',
                   help='no hardware: print what would be switched')
    args = parse_standard(p)
    try:
        pins = [int(x) for x in args.pins.replace(' ', '').split(',') if x]
    except ValueError:
        p.error(f"--pins: give GPIO numbers separated by commas, not {args.pins!r}")
    if not pins or len(set(pins)) != len(pins):
        p.error("--pins: give each GPIO number once")

    switches = Switches(make_outputs(pins, args.active_low, args.simulate), pins, args.simulate)
    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)

    async def send_state(n: int) -> None:
        await agent.asend(mtype=MT_SWITCH, subtype=SND_STATE, tlvs=[
            _int_type.make_tlv(n, meta=INT_META_INDEX),
            _bool_type.make_tlv(switches.state(n), meta=BOOL_META_ON)])

    async def on_command(msg) -> None:
        n, on = _fields(msg)
        if n is None or on is None:
            print("[SWITCH] Bad command: needs Int(switch) and Bool", flush=True)
            return
        if not 0 <= n < len(switches):
            print(f"[SWITCH] No switch {n}: there are {len(switches)} (0-{len(switches) - 1})",
                  flush=True)
            return
        if switches.set(n, on):
            await send_state(n)

    async def on_status(msg) -> None:
        n, _ = _fields(msg)
        if n is not None and not 0 <= n < len(switches):
            return
        for i in ([n] if n is not None else range(len(switches))):
            await send_state(i)

    def stop(*_):
        switches.all_off()
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, CAPABILITY)
    agent.register(mtype=MT_SWITCH, subtype=REC_CMD, callback=on_command)
    agent.register(mtype=MT_SWITCH, subtype=REC_STATUS, callback=on_status)
    sim = ', simulated' if args.simulate else (', active low' if args.active_low else '')
    print(f"[SWITCH] {args.name}: {len(pins)} switch(es) on GPIO {', '.join(map(str, pins))}"
          f"{sim}; all off", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass
    finally:
        switches.all_off()


if __name__ == '__main__':
    main()
