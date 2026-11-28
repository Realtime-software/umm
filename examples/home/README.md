# A simulated home

Three lights, an aircon and a room thermometer, with no hardware, to show UMM
running a home. Each device is an agent, known only by its messages:

| Agent | mtype | Messages |
|---|---|---|
| Lights (`examples/gpio/switch.py --simulate`) | 5102 | `101` SwitchCommand `Int` light `Bool` on · `102` SwitchState · `103` SwitchStatus · `104` SwitchFlash |
| Aircon (`aircon.py`) | 5200 | `101` AirconCommand `Bool` on · `102` AirconState `Bool[on]` · `103` AirconStatus |
| Temperature (`temperature.py`) | 5210 | `102` TempReading `Int[index]` room `Float[temperature]` |

The lights are the Raspberry Pi's switch agent in simulate mode, on their own
mtype so they never touch a Pi's real relays. Give it `--pins` and
`--active-low` instead of `--simulate`, and the same messages click real
relays.

The temperature agent simulates the room as well as the thermometer: the room
warms on its own and cools while the aircon is on, which it learns, as any
agent would, from the aircon's AirconState messages.

## Run it

    ./runumm start
    ./runumm start home
    ./runumm start parser -- --project examples/home/home.conf

The `home` group starts the three agents and the relay, and sends two relay
requests: a thermostat, with no code.

    Relay,RelayRequest Msg{5210,102 Float[temperature] >= 26} Msg{5200,101 Bool true}
    Relay,RelayRequest Msg{5210,102 Float[temperature] <= 23} Msg{5200,101 Bool false}

The first catches any reading of 26 degrees or more (the router does the
matching) and sends it on to the aircon as an AirconCommand with `Bool true`
added; the aircon ignores the other fields. Watch the parser: the temperature
climbs, the aircon comes on at 26, the room cools, and it goes off at 23.

Four more relay requests make a scene. A Goodnight message (`Scene,Goodnight`,
mtype 5300, with no fields and no agent of its own) is caught by all four, and
each sends one command: every light off, and the aircon off.

    Relay,RelayRequest Msg{5300,101} Msg{5102,101 Int[index] 0 Bool false}
    ... the same for lights 1 and 2 ...
    Relay,RelayRequest Msg{5300,101} Msg{5200,101 Bool false}

Anything that can send a message can say goodnight: a button, a phone, a
timer at midnight, or another house over a bridge.

To change the thermostat, cancel a rule and send another:

    ./runumm start send -- 'Relay,RelayCancel Msg{5210,102 Float[temperature] >= 26} Msg{5200,101 Bool true}'
    ./runumm start send -- 'Relay,RelayRequest Msg{5210,102 Float[temperature] >= 25} Msg{5200,101 Bool true}'

Then, from another terminal:

    ./runumm start send -- Lights,101 Int 0 Bool true          # light 0 on
    ./runumm start send -- Lights,104 Int 1 Int 500 Int 500 Int 4   # light 1 flashes
    ./runumm start send -- 'Timer,Request UTime 10 Int 1 Msg{Lights,101 Int 2 Bool true}'
                                                               # light 2 on in 10 s, once
    ./runumm start send -- Aircon,101 Bool true                # aircon on by hand
    ./runumm start send -- Scene,Goodnight                     # everything off

`temperature.py` takes `--start`, `--every`, `--rise` and `--cool` to change
the simulated room. `tests/test_home.py` tests the example.
