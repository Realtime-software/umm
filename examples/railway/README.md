# A simulated model railway

A loop of track in six sections, with a detector in each, two stations
(Hillside, section 0, and Riverside, section 3), a level crossing in section 1,
and two trains. Nothing needs hardware. Each part is an agent, known only by its
messages:

| Agent | mtype | Messages |
|---|---|---|
| Layout (`layout.py`) | 5400 | `101` SectionOccupied `Int[index]` section `Int` train · `102` SectionClear · `103` LayoutStatus · `105` TrainPosition |
| Trains (`train.py --train N`) | 5410 | `101` TrainCommand `Int[index]` train `Int` speed (0-100) · `102` TrainState · `103` TrainStatus |
| Signals (`examples/gpio/switch.py --simulate`) | 5401 | the switch agent's messages: switch N on = signal N red |
| Crossing (`examples/gpio/switch.py --simulate`) | 5402 | switch 0 the lights, switch 1 the barrier |

The layout simulates the track, the detectors and the drivers, who stop at
stations and at red signals. Real detectors (reed switches, infra-red sensors
on a Pi or an ESP32) would send the same messages, and real signal lamps and
crossing lights would be relays or LEDs on the switch agent.

Each train's controller subscribes only to its own train's commands: its
subscription matches `Int[index]` against its number, so the router does the
sorting and both trains share one mtype.

## Run it

    ./runumm start
    ./runumm start railway
    ./runumm start parser -- --project examples/railway/railway.conf

    ./runumm start send -- Train,101 Int[index] 1 Int 60        # train 1 away
    ./runumm start send -- Train,101 Int[index] 2 Int 40        # train 2 away
    ./runumm start send -- Railway,EmergencyStop                # every train stops

## The rules

The `railway` group starts the agents and the relay, and sends the railway's
whole logic as relay requests - no code:

    Relay,RelayRequest Msg{5400,101} Msg{5401,101 Bool true}
    Relay,RelayRequest Msg{5400,102} Msg{5401,101 Bool false}

That is block signalling: a detector's message carries its section number,
and the relay sends it on as a command for the signal with that number, adding
`Bool true` (red) when the section is occupied and `Bool false` (green) when it
clears. A driver will not pass a red signal, so trains queue behind each other.

Four more make the level crossing: while a train is in section 1 the lights
flash (a SwitchFlash) and the barrier is down. Two make the emergency stop: one
`Railway,EmergencyStop` message, from anything anywhere, becomes a stop for
each train.

## Failover

The train controllers have `restart = always` in umm.conf. Stop one the hard
way and runumm starts it again two seconds later; the train carries on
meanwhile, because the layout keeps the speed it last heard:

    kill -9 $(cat .pids/train-2.pid)

`tests/test_railway.py` tests the example.
