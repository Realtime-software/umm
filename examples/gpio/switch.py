"""
examples/gpio/switch.py
=======================
Switch Agent - turns relays (or anything else on a GPIO pin) on and off for
UMM.  It runs on a Raspberry Pi with the pins wired to a relay board, and
anywhere else with --simulate, which only prints what it would do.

Each switch is a number, 0 for the first pin given, 1 for the next and so on.
Every message carries Int(switch) as its first field, as the tank demo's pump
messages carry Int(tank), so a pump command relayed here drives switch 0:

    Relay,RelayRequest Msg{5001,101} Msg{5100,101}

mtype = 5100  (Switch)

Receives:
    101  SwitchCommand  Int(switch), Bool       - true = on, false = off
    103  SwitchStatus   [Int(switch)]           - asks for the state; answered
                                                  with a SwitchState for that
                                                  switch, or for every switch
    104  SwitchFlash    Int(switch), Int(on-ms), Int(off-ms), [Int(count)]
                                                - flashes the switch: on for
                                                  on-ms, off for off-ms, count
                                                  times (0 or none = until
                                                  stopped), then off
Sends:
    102  SwitchState    Int(switch), Bool[on]   - the switch's state, after each
                                                  change and for SwitchStatus

Pins are BCM GPIO numbers (GPIO17 is physical pin 11).  Most relay boards
switch on when their input is low: give --active-low for those.  umm.conf's
[agent.switch] has the pins for a 4-channel relay module and other boards.

    python3 -m examples.gpio.switch --pins 17,27,22,23 --active-low
    python3 -m examples.gpio.switch --pins 17,27,22,23 --simulate  # no hardware

The agent times a flash itself, on the Pi's own clock, so the network's
delays never stretch it: each edge is due a fixed time after the last one was
*due*, not after it happened, and lateness never adds up.  A SwitchCommand for
that switch stops the flash; a new SwitchFlash replaces it.  Each time must be
at least 50 ms - relays are mechanical, and wear out sooner the faster they
click.

    Send: 5100,104 Int 0 Int 500 Int 500          # 1 Hz until stopped
    Send: 5100,104 Int 1 Int 200 Int 800 Int 5    # five short blinks

Every switch starts off, and is turned off again when the agent stops.
"""

from __future__ import annotations

import asyncio
import dataclasses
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
from umm.core.meta import INT_META_INDEX, BOOL_META_ON
from umm.types.builtin import IntType, BoolType
from umm.capability import make_capability, SubtypeSpec, TLVSpec, register_capability_handler

MT_SWITCH  = 5100
REC_CMD    = 101
SND_STATE  = 102
REC_STATUS = 103
REC_FLASH  = 104
MIN_FLASH_MS = 50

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

def _int_fields(msg):
    """(the Int[index] or None, the other Ints in order, the first Bool or None).

    The switch number is the Int tagged with the meta word index when there
    is one: a relay that turns another message into a switch command keeps
    that message's own fields in front (a chess move's Int[colour], say), so
    position alone would pick the wrong Int.  A hand-typed command such as
    'Switch,101 Int 2 Bool true' has no Int[index], and its first Int is the
    switch, as before.  Other Ints with a meta word of their own belong to
    the message the relay caught, and are skipped."""
    index, ints, on = None, [], None
    for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
        h = registry.get_by_id(t.type_id)
        if h is None:
            continue
        if h.TYPE_NAME == 'Int':
            v = int(h.unpack(t.value))
            if t.meta == INT_META_INDEX and index is None:
                index = v
            elif not t.meta:
                ints.append(v)
        elif h.TYPE_NAME == 'Bool' and on is None:
            on = bool(h.unpack(t.value))
    return index, ints, on


def _ints(msg) -> List[int]:
    """The switch number, then the plain Ints (a flash's times and count)."""
    index, ints, _ = _int_fields(msg)
    return ints if index is None else [index] + ints


def _fields(msg):
    """(switch number, first Bool) of a message; None where missing."""
    index, ints, on = _int_fields(msg)
    if index is None and ints:
        index = ints[0]
    return index, on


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
        SubtypeSpec(subtype=REC_FLASH, name='SwitchFlash', direction='in',
                    description='Flash a switch: on for on-ms, off for off-ms, count '
                                'times (0 or none = until stopped), then off. A '
                                'SwitchCommand stops it. Times are at least 50 ms.',
                    input_tlvs=[TLVSpec(type_id=2, name='Int', required=True,
                                        description='Switch number.'),
                                TLVSpec(type_id=2, name='Int', required=True,
                                        description='Milliseconds on.'),
                                TLVSpec(type_id=2, name='Int', required=True,
                                        description='Milliseconds off.'),
                                TLVSpec(type_id=2, name='Int', required=False,
                                        description='Number of flashes (0 = until stopped).')]),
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
        await agent.asend(mtype=args.type, subtype=SND_STATE, tlvs=[
            _int_type.make_tlv(n, meta=INT_META_INDEX),
            _bool_type.make_tlv(switches.state(n), meta=BOOL_META_ON)])

    flashing: Dict[int, asyncio.Task] = {}

    def stop_flash(n: int) -> None:
        task = flashing.pop(n, None)
        if task is not None:
            task.cancel()

    def known(n: int) -> bool:
        if 0 <= n < len(switches):
            return True
        print(f"[SWITCH] No switch {n}: there are {len(switches)} (0-{len(switches) - 1})",
              flush=True)
        return False

    async def on_command(msg) -> None:
        n, on = _fields(msg)
        if n is None or on is None:
            print("[SWITCH] Bad command: needs Int(switch) and Bool", flush=True)
            return
        if not known(n):
            return
        stop_flash(n)
        if switches.set(n, on):
            await send_state(n)

    async def flash(n: int, on_s: float, off_s: float, count: int) -> None:
        loop = asyncio.get_running_loop()
        due = loop.time()
        done = 0
        try:
            while not count or done < count:
                for on, length in ((True, on_s), (False, off_s)):
                    if switches.set(n, on):
                        await send_state(n)
                    due += length
                    now = loop.time()
                    if due < now - length:          # far behind (the Pi was busy): start afresh
                        due = now
                    await asyncio.sleep(max(0.0, due - now))
                done += 1
        finally:
            if flashing.get(n) is asyncio.current_task():
                del flashing[n]

    async def on_flash(msg) -> None:
        ints = _ints(msg)
        if len(ints) < 3:
            print("[SWITCH] Bad flash: needs Int(switch) Int(on-ms) Int(off-ms) [Int(count)]",
                  flush=True)
            return
        n, on_ms, off_ms = ints[:3]
        count = ints[3] if len(ints) > 3 else 0
        if not known(n):
            return
        if on_ms < MIN_FLASH_MS or off_ms < MIN_FLASH_MS or count < 0:
            print(f"[SWITCH] Bad flash: times are at least {MIN_FLASH_MS} ms, "
                  f"and the count is 0 or more", flush=True)
            return
        stop_flash(n)
        times = f"{count} time(s)" if count else "until stopped"
        print(f"[SWITCH {n}] Flashing {on_ms} ms on, {off_ms} ms off, {times}", flush=True)
        flashing[n] = asyncio.get_running_loop().create_task(
            flash(n, on_ms / 1000, off_ms / 1000, count))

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
    register_capability_handler(agent, dataclasses.replace(CAPABILITY, mtype=args.type))
    agent.register(mtype=args.type, subtype=REC_CMD, callback=on_command)
    agent.register(mtype=args.type, subtype=REC_STATUS, callback=on_status)
    agent.register(mtype=args.type, subtype=REC_FLASH, callback=on_flash)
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
