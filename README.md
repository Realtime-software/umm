# Universal Message Manager (UMM)

**Small programs, in any language, on any machine, joined only by typed messages.**

![One tick of the tank demo: the tank's level goes to the router, which hands a copy to the screen, the controller and the database](images/one-tick.gif)

*One tick of the tank demo. The tank sends its level to the router; the router hands a
copy to each agent that asked for it. None of the agents knows the others exist.*

UMM is a typed publish/subscribe system. Each part of a system is an **agent**: a separate
program that talks only by sending messages through a **router**. The router delivers each
message to every agent that asked for it, by message type and, if the agent wants, by what
the message contains ("tank 2's level, when it is below 20").

- **Any language.** Agents are written in Python, C, Rust or Ruby today. The wire format is
  documented to the byte, so any language that can open a socket can join.
- **Any machine.** The same agents run on a laptop, a Raspberry Pi or a $10 ESP32 board,
  and routers on different machines can be bridged.
- **Testable alone.** An agent's whole interface is its messages, so a test is a message in
  and a message out, against a real router.
- **Batteries included.** A timer, a supervisor that restarts agents, a database agent,
  state machines in text files, a web console, a desktop manager app, security with
  identities and permissions, and demos: a tank and pump, a parcel sorter, chess, an
  internet radio clipper, relays on a Pi.

### Try it

**The easy way: the UMM Manager.** The Manager is a desktop app that sets UMM up,
starts and stops it and the demos, and shows every agent with its messages and logs.
Get the latest release from [umm.braham.net/download](https://umm.braham.net/download/)
(or clone this repository), then double-click `UMM Manager for Mac.app`,
`UMM Manager for Windows.cmd` or `UMM Manager for Linux and Pi`. The UMM Manager Guide,
one of the manuals on the same page, walks through a first session.

**From a terminal:**

```bash
git clone https://github.com/Realtime-software/umm.git && cd umm
./runumm setup            # checks Python 3.7+, asks before installing anything
./runumm start            # the router, the supervisor and the web console
./runumm start tank       # the tank demo
# open http://localhost:8765/tank_gui.html
```

### An agent in a few lines

This one adds up the numbers it is sent and says the new total each time:

```python
from umm.agent import UMMAgent
from umm.core.tlv import decode_all
from umm.types.builtin import IntType

INT = IntType()
agent = UMMAgent(host='localhost', port=5300, process_name='Counter', agent_mtype=9400)
agent.connect()
total = 0

def on_add(msg):                                  # 9400,101: add the Ints it carries
    global total
    total += sum(INT.unpack(t.value) for t in decode_all(msg.tdata.value) if t.type_id == 2)
    agent.send(9400, 103, [INT.make_tlv(total)])  # 9400,103: say the new total

agent.register(mtype=9400, subtype=101, callback=on_add)
agent.run()
```

Send it a number with `./runumm start send -- 9400,101 Int 5`, and watch the traffic with
`./runumm start parser`.

**More:** [umm.braham.net](https://umm.braham.net/) has the manuals, nine short
[videos](https://umm.braham.net/explained/) and the articles behind the design, starting
with [The big idea is messaging](https://umm.braham.net/the-big-idea-is-messaging/).

## Download

There are two ways to get UMM, and both have the UMM Manager:

- **A release, from the website: https://umm.braham.net/download/.** Each release is
  a tested version, packed as one zip (`UMMProject-<version>.zip`), with the manuals
  beside it as PDFs. This is the best choice for most people.
- **This repository.** The same source, with changes as they are made, so it can be
  ahead of the latest release. Clone it to read the code, follow changes or report
  problems. To run from a clone, follow "Getting started" below from step 2.

`./runumm version` shows which release you have; [WHATS_NEW.md](WHATS_NEW.md) lists
what each release changes.

UMM is free for personal, hobby, teaching, research and open source use; commercial
production use needs a licence (see [Licence](#licence)).

The manuals are a separate download, **Manuals.zip**, on the same page, as PDFs:

- **UMM Manager Guide** (`UMM_Manager_Guide.pdf`) - installing, running and configuring UMM with the UMM Manager: a first session, the demos, multiple machines, bridges, troubleshooting.
- **runumm Reference** (`UMM_runumm_Reference.pdf`) - the `runumm` command the Manager runs: every command and option, a machine with no screen, a service, scripts, the tests.
- **Volume 1 - Introduction & Concepts** (`UMM_Vol1_Introduction.pdf`) - start here to learn what UMM is.
- **Volume 2 - The UMM System (Reference)** (`UMM_Vol2_Reference.pdf`) - architecture, wire format, type system, matching rules, router behaviour, services, configuration and message reference.
- **Volume 3 - Building UMM Agents (Developer Guide)** (`UMM_Vol3_Developer_Guide.pdf`) - writing agents, capabilities, custom types, FSMs, the C library, receiving messages across a bridge.
- **Worked Examples** (`UMM_Worked_Examples.pdf`) - step by step, from starting one agent to several machines.
- **Turn an Old Computer into a Security Camera** (`UMM_Old_Computer_Camera.pdf`) - a Mac, a Raspberry Pi or a Linux PC, from the very beginning, for someone new to UMM.
- **Security Guide** (`UMM_Security_Guide.pdf`) - identities, permissions, sealed fields and the Open and Restricted modes: how to use them, and how they work.
- **UMM in the Classroom - Eight Graded Projects** (`UMM_Teaching_Projects.pdf`) - a project ladder for teaching programming and system design with UMM.

---

## Requirements

- **Python 3.7 or later.** Developed and tested on 3.11/3.12, and verified to run
  on Python 3.7 (e.g. Raspberry Pi OS). The code avoids syntax and standard-library
  features newer than 3.7, so an older deployment target works without changes.
- The core router, agents, and command-line tools use **only the Python standard
  library** - no third-party packages are needed to run the router and send/receive
  messages.

A few optional features need extra packages; see [Optional dependencies](#optional-dependencies)
below. The two you are most likely to want are `websockets` (for the web console and the
demo GUIs) and `feedparser` (only if you use the RSS/Atom feed agent).

---

## Getting started

### 1. Unpack the project

If you received the project as a zip, unpack it first. On macOS/Linux:

```bash
unzip UMMProject.zip
```

On Windows, right-click the zip and choose **Extract All**. Everything lives under a
single `UMMProject/` directory.

**Upgrading?** Don't unzip over an existing `UMMProject`: the release carries an
empty `umm_data.db`, which would replace your database. Stop UMM, rename the old
folder, unzip the new one beside it, and copy across `umm.local.conf`, your own
files and, if you want its records, `umm_data.db`. The UMM Manager Guide, section 1.4, has the
steps.

**The easy way: the UMM Manager.** Double-click `UMM Manager for Mac.app`,
`UMM Manager for Windows.cmd` or `UMM Manager for Linux and Pi` in the folder. It
sets UMM up, starts and stops it, and shows the agents, logs and settings, in a
window or in your browser. The UMM Manager Guide describes it. `UMM Surveillance`, beside it, is
a window for cameras: on or off, live pictures and recordings. The
steps below do the same from a terminal, as the runumm Reference does.

### 2. Open a terminal in the project directory

```bash
cd UMMProject
```

All commands below are run from this directory unless stated otherwise.

### 3. Set it up

The first time, run setup. It checks Python, makes the scripts executable,
installs the package the web console needs (`websockets`) and builds the C,
Rust and COBOL parts wherever their compilers are installed. It asks before it
installs or builds anything.

```bash
./runumm setup          # Windows: runumm setup
```

- `Permission denied`? Some unzip tools drop the execute permission: run
  `bash runumm setup` once and it puts it back.
- `./runumm setup check` only reports what is there and what is missing.
- `./runumm setup all` installs everything without asking: the optional
  packages too (feed, chess and database backends; see *Optional
  dependencies* below) and Whisper for the radio.
- `./runumm setup --yes` answers yes to every question.
- `./runumm setup --defaults` takes the default answer to each question
  without asking (installs what is missing, builds what is not built,
  rebuilds nothing): what the UMM Manager's Set up button runs.
- If Python 3.7 or later isn't installed, `runumm` offers to install it.
- If pip refuses with "externally-managed-environment" (Homebrew, recent
  Debian and Raspberry Pi OS), setup makes a `.venv` in the project and tells
  `runumm` to use it, by writing `python =` into `umm.local.conf`.

Setup never touches `umm_data.db`.

### 4. Start the system

Add the UMMProject directory to your `PATH` (e.g.
`export PATH="/path/to/UMMProject:$PATH"`), or prefix `runumm` with `./` to run
it from the project directory.

```bash
runumm start
```

`runumm` is a thin wrapper around `umm_ctl.py` (the service manager). `runumm start`
brings up the **core stack**: the router (port **5300**) and the supervisor, which in
turn launches the timer, the type directory, the web console server (port **8765**), and
the two built-in match plugins (string and coordinate matching). It also starts
umm_dialog, which shows windows with questions and notices on this computer's screen.

Then open the web console in a browser:

```
http://localhost:8765
```

To stop everything:

```bash
runumm stop
```

> **`runumm: command not found`?** The `runumm` script lives in the project directory,
> which is normally not on your `PATH`. Either call it with a leading `./` (see below),
> or add it to your `PATH` (also below).

---

## Running `runumm`

### macOS / Linux

`runumm` is a bash script. If the project directory is not on your `PATH`, run it with a
leading `./` from inside `UMMProject`:

```bash
./runumm start
./runumm status
./runumm stop
```

### Windows

On Windows UMM works only in Open mode: every agent may send everything, and
the web console is open to your network (`runumm console-password` gives it a
password). The security in the Security Guide needs Unix sockets, which Windows
lacks.

Use the `runumm.cmd` batch file. From a Command Prompt or PowerShell opened in
`UMMProject`:

```
runumm start
runumm status
runumm stop
```

(`cmd`/PowerShell will find `runumm.cmd` in the current directory.) To run it from
anywhere, add the project directory to your **System Properties -> Environment Variables ->
Path**, or copy/symlink `runumm.cmd` into a directory already on your `Path`.

**Stopping a terminal agent with Ctrl-C.** When you stop a foreground agent (e.g. the
parser) that was started via `runumm.cmd`, Windows shows `Terminate batch job (Y/N)?`.
This is normal: the prompt comes from `cmd.exe` (a batch file can't hand the console
straight to Python the way the Unix script does), and by the time you see it the agent
has *already* shut down cleanly - answer either Y or N. To skip the prompt entirely for
agents you interrupt often, install the package once (`pip install -e .` from the project
directory) and run that agent through its console script, which is a real executable
rather than a batch file:

```
umm-parser --heading --channel 1 --channel 128
```

Ctrl-C then returns you straight to the prompt. Keep using `runumm` for starting and stopping the system; the direct console scripts (`umm-parser`, `umm-send`, ...) are just more convenient for a long-running monitor.

---

## Optional dependencies

The core system needs nothing beyond the standard library. Install these only if you use the corresponding feature. `runumm setup` installs `websockets`, and `runumm setup all` installs the rest; the commands below do it by hand. The relevant tools also print the exact install command if a package is missing.

| Package | Needed for | Install |
|---|---|---|
| `websockets` | The web console and all browser GUIs (console, conveyor, tank, feed browser). Without it the router and CLI tools still work, but no web UI. | `python3 -m pip install websockets` |
| `feedparser` | The RSS/Atom **feed agent** (`umm.modules.feed`) only. | `python3 -m pip install feedparser` |
| `psycopg2-binary` | The **database agent** with the PostgreSQL backend. SQLite (the default) needs nothing - it is built into Python. | `python3 -m pip install psycopg2-binary` |
| `mysql-connector-python` | The database agent with the MySQL backend. | `python3 -m pip install mysql-connector-python` |

**macOS / Homebrew note:** on a Homebrew-managed Python you may hit an "externally-managed-environment" error. Two options:

```bash
# Option A: per-user install
python3 -m pip install --user websockets feedparser

# Option B: override the protection (simplest for a dev machine)
python3 -m pip install websockets feedparser --break-system-packages
```

Also note `feedparser` is **not** a Homebrew formula - `brew install feedparser` will not work. Always install it with `pip`.

If you use a **virtual environment**, activate it first, then `pip install` normally:

```bash
python3 -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install websockets feedparser
```

Verify an install with, e.g.:

```bash
python3 -c "import websockets; print(websockets.__version__)"
```

**`websockets` versions - any recent one works.** The browser GUIs serve their
HTML page and the live WebSocket on a single port, and the server adapts at
runtime to whichever `websockets` API is installed: the *legacy* server (used by
`websockets` 8-13, which is what Python 3.7 installs - e.g. on a Raspberry Pi)
and the *new asyncio* server (`websockets` 14+ on Python 3.8+). It detects the
calling convention per request, so no specific version is required - whatever
`pip install websockets` selects for your Python will work. The GUI prints the
version it loaded in its startup banner if you ever need to check.

---

## Common commands

`runumm` (i.e. `umm_ctl.py`) supports:

| Command | What it does |
|---|---|
| `runumm setup [all\|check]` | Check Python, install packages and build the compiled parts (see *Set it up* above). |
| `runumm start` | Start the core stack (router + supervisor + managed agents). If it is already running, asks before restarting it. |
| `runumm start <group>` | Start a named group as well (e.g. `tank`, `sorting`). |
| `runumm stop` | Stop everything this copy of UMM started, including the agents the supervisor runs. Other UMM systems on the machine are left alone. |
| `runumm restart` | Stop then start. |
| `runumm status` | Show running processes, the router address/port, and GUI port. Each agent is running, stopped, restarting, finished or failed, with why it stopped (exit code, signal, gave up after 5 restarts). |
| `./runumm manager` | The UMM Manager: start, stop, set up and watch UMM in a window instead of these commands; or double-click `UMM Manager for Mac.app`, `UMM Manager for Windows.cmd` or `UMM Manager for Linux and Pi`. UMM Manager Guide, chapter 3. |
| `runumm --json status` | The same as JSON, for scripts; also `show`, `validate`, `mode` and `version`. |
| `runumm agents` | Query the live router/supervisor for every attached agent (including plugins). |
| `runumm logs` | Show recent log output. |
| `runumm show` | Show the parsed configuration (agents, groups, bridges). |
| `runumm validate` | Check `umm.conf` for problems without starting anything. |
| `runumm mode` | Show the mode. It is set by the environment variable `UMM_RESTRICTED_MODE` (`OPEN` or `RESTRICTED`; not set = Restricted), then `runumm restart`. Restricted (the default on Linux and macOS) enforces `[permissions]` and identities; Open (for a computer you control, and the only mode on Windows) checks nothing and opens the console to your network. See the Security Guide, section 2.6. |
| `runumm console-password [off]` | Set or remove the password other machines need to use the console in Open mode. |
| `runumm set KEY=VALUE ...` | Change settings in `umm.local.conf` (a `[settings]` key, or `SECTION.KEY`; `KEY=` removes it), saved only if it reads and brings no new errors; the old file is kept as `umm.local.conf.bak`. |
| `runumm keep NAME 'MESSAGE' ...` | Save messages to be sent to an agent each time it starts, in its `[startup.NAME]` section of `umm.local.conf`, in place of the same messages there. The Camera and Observer tabs save their settings this way. |
| `runumm copy SOURCE NAME MTYPE` | Another copy of an agent (a second timer, a second umm_cmd) under its own name and mtype, in `umm.local.conf`; `runumm copy NAME --remove` removes it. |
| `runumm nodes` | The machines (nodes) on this router whose supervisors answer, with their running agents and mtypes; warns when different agents on two machines share an mtype. `runumm --node pi status` (or `start`, `stop`, `restart` an agent or group) does it on that machine, from its own configuration. On the main machine `runumm start` also asks each other machine to start its default agents (`--here`: this machine only). |
| `runumm killall` | Force-kill stray processes of this UMM system (use if something is stuck). `runumm killall all` kills every UMM process on the machine. |
| `runumm cleanstart` | `killall` then `start` - a clean restart. |
| `runumm help [agent\|group]` | Show help; `runumm help parser` shows the parser's own options, and `runumm help bridge` those of every program in the group. |

To pass arguments straight through to an agent, use `--`:

```bash
runumm start parser -- --channel 1        # parser, app-bus channel only
```

### Monitoring traffic

The **parser** prints messages on the bus - invaluable while developing:

```bash
runumm start parser            # see all traffic
runumm start parser -- --channel 1   # application bus only (hide infrastructure)
```

### Sending messages by hand

The **send** tool publishes one-off messages or replays a script:

```bash
runumm start send -- 20,1 Float 25.3             # publish one message, then exit
runumm start send                                 # interactive REPL
```

### An agent from a Python library

`runumm wrap` makes an agent of a Python library, or of a `.py` file or
package folder of your own: each function becomes a message, and its result
comes back as the reply. It asks what to wrap, which functions and the
agent's name, adds it and offers to start it:

```bash
runumm wrap                                       # asks
runumm wrap statistics --functions mean,median    # or say
```

**Libraries that open windows** (`tkinter.messagebox`, `turtle`) work on
Windows, macOS and Linux, and show their windows on the desktop of the
machine the agent runs on, so start it there, not over SSH. On macOS the
calls run on the main thread, as macOS requires. tkinter comes with Python
from python.org (Windows, macOS) and with Raspberry Pi OS. Homebrew's Python
on a Mac leaves it out: `brew install python-tk@3.X` for your Python's
version, or use python.org's. Other Linux: `sudo apt install python3-tk`.

See the runumm Reference, section 4.5, and the Developer Guide, chapter 13.

---

## Running the demos

Two worked examples are included. Both are started as groups and have their own browser GUI served by the console server on port 8765.
The supplied database (`umm_data.db`) already has the tables for the tank and parcel sorting demos.

**Sorting machine** (parcel sorter with conveyor, barcode scanner, diverter, and bins):

```bash
runumm start sorting-database-setup  # only if you want to recreate the database tables 
runumm start                         # core stack first
runumm start sorting                 # the sorting demo group (agents, scanner, FSMs)
# open http://localhost:8765/conveyor.html  -> click CONN, then START
```

**Tank level** (simulated tank with a pump controller driven by an FSM):

```bash
runumm start tank-database-setup     # only if you want to recreate the database tables 
runumm start tank                    # starts the tank group
# open http://localhost:8765/tank_gui.html
```

Agents can be written in any language. To see one that isn't Python, swap
the tank's pump for the same agent written in plain Ruby (needs Ruby 2.6+):

```bash
runumm stop PumpAgent
runumm start pump-ruby               # examples/tankLevel/pump.rb
```

or in Rust (needs Rust; the library is `umm-rust`, standard library only):

```bash
(cd umm-rust && cargo build --release --examples)
runumm stop PumpAgentRuby            # or PumpAgent
runumm start pump-rust               # umm-rust/examples/pump.rs
```

Volume 3, Chapter 11 explains how to write an agent in another language.

The UMM Manager Guide, chapter 5, covers all the demos (including chess and the
COBOL currency service); Volume 3's appendices explain how each one works.

---

## Connecting from another machine

By default the router binds to all network interfaces, so agents on other machines can
connect to it. On the **agent** machine, point it at the router's address with an
environment variable (no code or config change needed):

```bash
export UMM_ROUTER=192.168.1.31:5300        # host:port of the router
```

This is read by all UMM tools and agents. See the UMM Manager Guide, chapter 7.

---

## Slow or stuck agents

Every client has its own outbound queue in the router, written by its own task,
so an agent that stops reading (a blocking callback, a paused debugger, a
terminal that has stopped scrolling) delays only its own messages - never the
publisher or any other subscriber. Two router options bound how far behind a
client may fall:

| Option | Default | Effect |
|---|---|---|
| `--max-queue N` | 10000 | Messages that may wait for one client. On overflow a **MONITOR** agent (attached with `AttachFlag.MONITOR`, as the parser is) drops its oldest message; any other agent is disconnected and its subscriptions are removed. A permanent agent (`PERM_KEEP_CONN`) keeps its backlog for re-attach, as for any disconnect. |
| `--write-timeout S` | 30 | Disconnects a client that reads nothing for S seconds, even when traffic is too light to fill its queue. `0` turns it off. |

Set them on the router's `options =` line in `umm.conf`. A disconnect is logged
as `Disconnecting client N (name): ...`.

## Size limits

| Limit | Default | Effect |
|---|---|---|
| Message payload (`--max-msg-size`, `MAX_MSG_SIZE` / `UMM_MAX_MSG_SIZE`) | 1 MiB | A peer that *declares* a bigger payload is disconnected - the length can't be trusted, so the stream can't be resynchronised. The Python agent refuses to send one (`ValueError`). |
| C agents' buffers (`UMM_MAX_BUFF_SIZE`) | 32 KiB | A C or COBOL agent reads and discards a message between 32 KiB and the 1 MiB limit, and stays connected. Both routers carry anything up to the limit. |
| Offline queue (`--max-offline-queue`) | 10000 | Messages kept for an offline permanent agent; beyond this the oldest are discarded, and the count is logged when it re-attaches. |

If you change the 1 MiB limit, change it in both `umm/core/messages.py` and
`umm-c/include/umm_types.h`.

## Message checks

UMM is built for a closed network and has no authentication: any agent - a GUI,
a parser, a test tool - may attach and leave freely. Both routers (Python and
C) run the same few basic checks, which only a confused tool or a spoofing
client would fail:

- **The router sets the sender.** `attach_id` and `origin` on every incoming
  message are replaced with the connection's own identity, so they can't be
  forged or left stale after a reconnect.
- **Attach first.** A connection may send nothing but ATTACH (or DETACH) until
  it has attached, and a second ATTACH on the same connection is ignored.
- **Router-only messages.** On the app bus (channel 1), clients may not send the
  `(UMM, subtype)` messages only the router sends: lifecycle events
  (AGENT_ATTACHED/DETACHED/REATTACHED - the supervisor and watchdog act on
  these), ATTACH_CONFIRM, INIT, router responses and SYS_ERROR/INFO/WARN/DENIED.
  Other channels reuse these subtype numbers for other protocols and are not
  restricted.
- **Not a UMM peer.** A message whose version bytes aren't `'U','C'` (e.g. a web
  browser pointed at port 5300) closes the connection.

A refused message is dropped, logged as `... dropped: <reason>`, and the sender gets
a `SYS_ERROR` saying why. Run the router with `--checks warn` to log violations
without dropping anything - useful when bringing an older agent onto the bus.
The C router takes the same `--checks enforce|warn` option. The tests in
`tests/test_basic_checks.py` run against both routers.

Subscribing on channel 0 hears every channel but two: 9, which is protected, and
10, which is video (below).

Keep message callbacks quick: a plain callback runs on the agent's event-loop
thread, and the agent reads nothing from the router until it returns. Do slow
work in an `async def` callback or hand it to a thread.

---

## Running the tests

The tests use only the standard library:

```bash
python3 -m unittest discover -s tests -v
```

(`pytest` also runs them if it is installed.) The C-router tests are skipped
unless the C router has been built:

```bash
make -C umm-c
```

---

## Bridging two routers

The bridge (`umm.modules.bridge`) joins two routers by forwarding chosen
messages from one to the other. It is an ordinary agent on each - the routers
know nothing about it - and it forwards only what it is asked to, never caring
who asked:

```bash
python3 -m umm.modules.bridge --router-a localhost:5300 --router-b 192.168.1.2:5300
python3 -m umm.tools.send Bridge,ForwardRequest Int 5001 Int 0   # router B's 5001s, here
```

**Forwards** are made by a **ForwardRequest** - `(bridge mtype, 101) Int(mtype)
Int(subtype) [Int(seconds)] [Bool[outgoing] true]` - which any agent, the send
tool included, may send to the bridge on either router: it brings the far
router's messages to that router (with `outgoing`, sends that router's to the far
one), for that many seconds (0 = until cancelled); `(bridge mtype, 108)` with the
same fields, from anyone, cancels it. The forwards a system always wants are
lines in a `[startup.bridge-pi]` section (one message per line), which the
supervisor sends each time the bridge attaches.

**Copies** arrive on channel 7 (BRIDGE) of the receiving router: the original
fields, then the source router's `RouterId[source-router]`. Watch them with
`./runumm start parser -- --channel 7`, or subscribe on channel 7. With
`Int[channel] 1` on the ForwardRequest they arrive on channel 1 instead, where
the agents there receive them as if sent there, with no relay rule:
`Bridge,ForwardRequest Int 5510 Int 0 Int[channel] 1` brings a far camera to a
viewer here. A copy is never forwarded again, so this cannot loop.

**The SERVICE channel.** Channel 8 has the same meanings as channel 1: a
request asked on 8 is answered on 8. The router's questions (ListAgents,
ListSubs, ...) and the supplied services' requests work there, so tools can keep
their housekeeping off the app bus. Every other channel keeps its own meanings.

**The VIDEO channel.** Channel 10 also has the meanings of channel 1, and is for
video and anything else as large and as constant. A subscription on channel 0
does not bring it, so an agent that listens to everything is not sent it all:
subscribe on 10 as well if you want it. The parser shows it with `--show-video`.

**Loops.** A message that already starts with a RouterId has been bridged once and
is never forwarded again, so parallel bridges and rings of routers can't loop.

**Liveness.** TCP keepalive (`--keepalive SECS`, default 10) notices a vanished
router or network with nothing sent on the bus; the bridge reconnects and its
forwards resume.

---

## Project layout

```
UMMProject/
|-- runumm, runumm.cmd        Service-manager wrapper (Unix / Windows)
|-- umm_ctl.py                The service manager itself (start/stop/status/...)
|-- umm.conf                  Service configuration (port 5300, GUI 8765, agents, groups)
|-- supervisor.conf           What the supervisor launches and how it monitors them
|-- init.conf                 Startup message script (run once by the supervisor)
|-- umm/
|   |-- router.py             The message router (asyncio TCP)
|   |-- agent.py              UMMAgent - the synchronous client API
|   |-- mixins.py             Debug / Version / Heartbeat / Shutdown / Resequence mixins
|   |-- capability.py         Capability descriptors and query handlers
|   |-- core/                 Wire format: messages, tlv, registry, meta
|   |-- types/                Built-in and manufacturing TLV types
|   |-- modules/              Services: timer, fsm, typedir, watchdog, parser,
|   |                         supervisor, database, feed, bridge
|   |-- plugins/              External match plugins: string_match, coord_match
|   |-- wrapper.py            Runs a wrapped library as an agent (umm.tools.wrap writes them)
|   `-- tools/                send (publish/REPL/replay); wrap (a Python library as an agent)
|-- umm_gui/                  Web console + demo GUIs (server.py + *.html)
|-- examples/
|   |-- u/                    U: UMM as a language, a first prototype interpreter
|   |-- sorting/              Parcel-sorting demo
|   `-- tankLevel/            Tank-level demo
`-- umm-c/                    C router + client library (wire-compatible with Python)
```

---

## Licence

UMM is (c) Philip Braham and published under the **Business Source Licence 1.1**
(see `LICENSE`). It is free for development, testing, evaluation, education,
personal and hobby use, and open source projects. Production use that
generates commercial revenue needs a commercial licence - contact
realtime@gmail.com. On 1 July 2030 the licence changes to the Apache Licence 2.0.

---

## Where to read next

- **Setting up or running a system?** The UMM Manager Guide; from a terminal, the runumm Reference.
- **New to UMM?** Read Volume 1, then try the Getting Started walkthrough in it.
- **Writing an agent?** Volume 3.
- **Need the wire format / matching rules / service reference?** Volume 2.
