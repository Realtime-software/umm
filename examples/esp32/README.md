# The Switch agent on an ESP32

An ESP32 is a small Wi-Fi board (about $10) that runs one program. This
example makes it a UMM agent: it joins your Wi-Fi, connects to the router like
any other agent, and turns relays on and off. The relays can then be anywhere
in Wi-Fi range, with no Raspberry Pi beside them.

It speaks the same messages as the Pi's switch agent (`examples/gpio/switch.py`),
on its own mtype, **5101** (`EspSwitch`), so the two can run together:

| Message | Fields | |
|---|---|---|
| `5101,101` SwitchCommand | `Int` switch, `Bool` on | turns a switch on or off |
| `5101,102` SwitchState | `Int[index]` switch, `Bool[on]` | sent after each change, and in answer to SwitchStatus |
| `5101,103` SwitchStatus | `Int` switch (optional) | asks for one switch's state, or every switch's |
| `5101,104` SwitchFlash | `Int` switch, `Int` on-ms, `Int` off-ms, `Int` count (optional) | flashes a switch, count times (0 or none = until stopped), then leaves it off |

Switch 0 is the first pin, 1 the next. A SwitchCommand stops a flash; flash
times are at least 50 ms. The board times a flash itself, so the network's
delays never stretch it.

## What is here

    common/switch_core.c   the agent's logic, shared by both builds
    switch/                the ESP32 program (an ESP-IDF project)
    host/                  the same logic built for a Mac or Linux machine,
                           with simulated pins, to try it without the board

Both builds use UMM's C agent library (`umm-c`).

## Wiring (ESP32-S3-Zero and a 4-channel relay module)

| Relay module | ESP32-S3-Zero |
|---|---|
| VCC | 5V |
| GND | GND |
| IN1, IN2, IN3, IN4 | GPIO 4, 5, 6, 7 |

Female-to-female jumper wires push onto both boards' pins. The board takes its
power, and the relay module's, from the USB cable. On an ESP32-S3 leave GPIO 0,
3, 45 and 46 alone (the chip reads them at power-up); GPIO 21 is the
ESP32-S3-Zero's RGB LED. Other boards have other pins: check yours.

## Try it without the board

    make -C examples/esp32/host
    examples/esp32/host/esp_switch --router 127.0.0.1 --port 5300 --pins 4,5,6,7

Then, from another terminal:

    ./runumm start send -- EspSwitch,101 Int 0 Bool true
    ./runumm start send -- EspSwitch,104 Int 1 Int 500 Int 500 Int 4

Options: `--router HOST`, `--port N`, `--name NAME`, `--type MTYPE` (default
5101), `--pins N,N,...`, `--active-low`, `--keep-when-lost`, `--retry SECONDS`.
`tests/test_esp32_switch.py` tests this build against a router.

## Putting it on the board

The board is programmed from your computer over its USB cable, with
Espressif's free ESP-IDF toolkit (version 5). Install it once, as Espressif's
"Get Started" guide describes for your computer, and open a terminal where
`idf.py` works (on a Mac or Linux: `. ~/esp/esp-idf/export.sh`). Then:

    cd examples/esp32/switch
    idf.py set-target esp32s3        # once; the chip on an ESP32-S3-Zero
    idf.py menuconfig                # "UMM Switch": Wi-Fi, router, pins
    idf.py build flash monitor       # Ctrl-] leaves the monitor

In **menuconfig**, under *UMM Switch*, give your Wi-Fi network and password,
the address of the computer running the router (for example the Pi's), and the
pins. These are kept in `sdkconfig` in that folder: it stays on your computer,
and is neither in git nor in a UMM release, as it holds the Wi-Fi password.

The monitor shows what the board is doing:

    [UMM] Switch agent for ESP32
    [WIFI] Connected to "your network" as 192.168.0.57
    [SWITCH] EspSwitch: 4 switch(es) on GPIO 4, 5, 6, 7, active low; all off
    [SWITCH] Connected to the router at 192.168.0.120:5300 as EspSwitch (mtype 5101)
    [SWITCH 0] GPIO4 ON

From then on it runs that program whenever it has power: no computer is needed.

## How it behaves

- **At power-on** every relay is off before Wi-Fi starts.
- **Wi-Fi** is joined, and joined again whenever it drops.
- **The router**: if it cannot be reached the board tries again every 5
  seconds. If it is lost - stopped, or the Wi-Fi drops - every relay goes off
  (unless *Turn every switch off while the router is unreachable* is unset),
  and the board reconnects when it can. TCP keepalive notices a link that died
  without a word, within about 25 seconds.

## Using it

Anything that sends the messages can drive it. The tank demo's pump, relayed
to switch 2:

    ./runumm start send -- 'Relay,RelayRequest Msg{5001,101 Int[index] 0} Msg{5101,101 Int[index] 2}'

A light that flashes every two seconds, from the timer:

    ./runumm start send -- 'Timer,Request Int 0 Msg{5101,101 Int 0 Bool true} UTime 0.5 Msg{5101,101 Int 0 Bool false} UTime 1.5'

(SwitchFlash does the same on the board's own clock, more precisely.)

## Not yet

- It does not answer capability queries, so tools know it by the names in
  `umm_names.conf` and `examples/gpio/switch.conf` (`--project` for the parser)
  rather than by asking it.
- It attaches on the open port (5300), without an identity.
