# Universal Message Manager (UMM)

## Volume 1 — Introduction & Concepts

Philip Braham · © 2026 Philip Braham. All rights reserved.

> **UMM documentation:** [Startup Guide](UMM_Startup_Guide.md) · [Volume 1 — Introduction](UMM_Vol1_Introduction.md) · [Volume 2 — Reference](UMM_Vol2_Reference.md) · [Volume 3 — Developer Guide](UMM_Vol3_Developer_Guide.md) · [Teaching Projects](UMM_Teaching_Projects.md)

---

# 1 Introduction

## 1.1 What UMM Is

Universal Message Manager (UMM) is a typed publish/subscribe message bus for connecting heterogeneous devices and software. Independent programs — called agents — attach to a central router and exchange self-describing, strongly-typed messages. No agent needs to know which other agents exist, where they run, or what language they are written in. Each one simply publishes the events it knows about and subscribes to the events it cares about; the router does the matching and delivery.

*UMM allows any computer or device to receive intelligent information rather than just data.*

The word intelligent matters. A traditional bus moves opaque bytes and trusts every endpoint to agree, out of band, on what those bytes mean. UMM moves typed values with meaning attached: a temperature is known to be a temperature, a tank number is known to be an integer, a postcode is known to be text. Because the data is typed and structured, the router can do more than forward it — it can filter on its content, delivering only the messages a subscriber actually wants.

## 1.2 The Problem UMM Was Built to Solve

UMM was conceived by Phil Braham in the mid 1990s, to address a recurring problem in industrial automation: getting heterogeneous devices and the software that controls them to talk to one another without wiring every component directly to every other component. The integrations of that era shared a set of deep problems:

- **No type safety.** Data arrived as raw bytes. Whether a value was a temperature in Celsius, a belt speed in metres per second, or an event code was a matter of convention, documented (if at all) in a separate specification that drifted out of date.
- **Tight coupling.** Each connection was point-to-point. Adding a device meant touching every program that needed its data, and a change to one endpoint rippled through all the others.
- **Addressing by location.** Messages were sent to a destination — a port, an address, a process — rather than described by what they contained. A new consumer of existing data required the producer to be modified to also send to it.
- **Brittleness.** With no common structure, the message-handling code in every client or server was bespoke, and a small protocol change in one device could silently corrupt the interpretation downstream.

UMM replaces this with a single bus on which messages are described by what they are, not where they go, and are carried in a uniform typed structure that any agent can decode without prior arrangement. Although UMM was developed for industrial control systems it is adaptable to any situation where processes, programs or computers have to communicate with each other.

## 1.3 About This Manual

The documentation is organised as three volumes, each for a different reading mode:

- **Volume 1 — Introduction and Concepts** (this volume). What UMM is, the ideas behind it, and a hands-on getting-started tour driven entirely from the command line and a browser. Read this first.
- **Volume 2 — The UMM System (Reference).** The authoritative, language-neutral description of how the system behaves: the wire format, the type catalogue, channels, the matching rules, the router, and the standard services. Consult it when you need to know exactly what the system guarantees.
- **Volume 3 — Building UMM Agents.** The developer guide: writing agents in Python and C, capabilities, custom types, writing FSMs, and cooperating with supervision. Read it when you are ready to build.

A simple rule divides Volumes 2 and 3: Volume 2 describes behaviour the system guarantees; Volume 3 describes code you write. Three running examples appear throughout — a tank-level demo (used here in Volume 1 because it is the simplest complete system), a parcel-sorting demo, and a chess demo (both worked examples in Volume 3; sorting shows UMM in a control loop, chess shows it outside one). Both ship with the UMM distribution.

Typographic conventions: monospace text denotes commands, message names, and code; bold marks the first use of a key term. Commands are shown exactly as you would type them in a terminal.

# 2 Before You Start

This chapter gets UMM installed and verified. Read it once and then move straight to Chapter 3, where you will put messages on the bus.

## 2.1 What You Need

UMM runs on Linux, macOS, and Windows. You need:

- **Python 3.7 or later** (developed on 3.11 and 3.12; 3.7 suits a Raspberry Pi). Check with:

```console
$ python3 --version
```

If the command is not found, install Python 3 through your system package manager (e.g. apt on Debian/Ubuntu, brew on macOS with Homebrew):

```console
$ sudo apt install python3   # Debian/Ubuntu
$ brew install python         # macOS with Homebrew
```

- **A terminal emulator.** Any shell (bash, zsh, PowerShell) will do.
- **A modern browser.** Chrome, Firefox, or Edge — for the web console.

No programming experience is required to follow this volume. You will type commands and read what the system prints; writing code is Volume 3.

## 2.2 Getting UMM

Download the UMM distribution as a zip archive from the project website and unzip it. A single folder named UMMProject is created:

```console
$ unzip UMMProject.zip
$ cd UMMProject
```

All work in this manual happens from inside this folder. Every command in the examples assumes you are in the UMMProject directory.

## 2.3 Installing the Python Dependencies

The router, the agents and the command-line tools use only the Python standard library. A few optional features need extra packages:

| **Package** | **Needed for** |
|---|---|
| `websockets` | The web console and every browser GUI (console, conveyor, tank, chess, feed browser). |
| `feedparser` | The RSS/Atom feed agent. |
| `python-chess` | The chess demo's rules and engine agents. |
| `psycopg2-binary` / `mysql-connector-python` | The database agent with PostgreSQL / MySQL (SQLite needs nothing). |

Install the ones you need, for example:

```console
$ python3 -m pip install websockets
```

On macOS with a Homebrew-managed Python, if pip refuses with an ‘externally managed’ error, use `python3 -m pip install --user websockets` or add `--break-system-packages`. The [Startup Guide](UMM_Startup_Guide.md) covers installation in more detail.

If you intend to use the database logging features of the demos, the database file umm_data.db is included in the distribution with all tables already created and ready to use.

## 2.4 Verifying the Installation

UMM is managed through a single command, `runumm`, a script at the project root. On Linux and macOS you may need to make it executable first:

```console
$ chmod +x runumm
```

Then check that it works:

```console
$ ./runumm validate
```

You should see output like:

```
Configuration OK
  router      localhost:5300
  gui_port    8765
  agents      12 configured, 0 running
```

If validate reports no errors the installation is ready. On Windows, the distribution includes `runumm.cmd` alongside `runumm`, so the same `./runumm` commands used throughout this manual work unchanged in PowerShell or Command Prompt.

## 2.5 A Note on Python

You do not need to know Python to follow Volume 1. The demos are already written; you start them with runumm and interact with them through the command line and a browser. When you are ready to write your own agents, Volume 3 covers the Python API. The short version is: a UMM agent is just a Python script that connects to the router, registers some callbacks, and calls agent.run(). You can write a working agent in under twenty lines.

# 3 Getting Started — Using UMM

This chapter is a hands-on tour. Rather than write any code, you will start a bare UMM system, learn its three everyday tools — the parser, the send tool, and the browser console — by putting messages on the bus by hand and watching them arrive, and only then add the tank-level demo and drive it. Building up in that order keeps each idea separate: first the bus and its tools, then a real application on top.

## 3.1 What runumm Is

Everything in UMM is managed through one command: `runumm`. It is a short shell script at the project root that wraps the UMM service manager. Always run it from the UMMProject directory. Its common sub-commands:

| **Command** | **Does** |
|---|---|
| runumm start | Start the base system (router + infrastructure). |
| runumm start &lt;name> | Start a single agent or a named group (e.g. parser, send, tank). |
| runumm status | Show which agents are running. |
| runumm agents | List the agents currently attached to the router. |
| runumm stop | Stop cleanly. |
| runumm restart | Stop, then start. |
| runumm logs | Show agent logs (‘logs reset’ clears them). |
| runumm validate | Check the configuration without starting anything. |

## 3.2 Starting the Base System

Open a terminal, navigate to the UMMProject folder, and start the system:

```console
$ ./runumm start
```

Then check what is running:

```console
$ ./runumm status

  router      running
  supervisor  running
```

That is a complete but idle bus: a router with its infrastructure, and nothing yet producing application traffic. The supervisor quietly launches the timer, type directory, GUI server, and match plugins in the background; list those attached agents with:

```console
$ ./runumm agents
```

If anything refuses to start, `runumm validate` reports configuration problems and `runumm logs` shows what each agent printed as it came up.

## 3.3 The parser: Watching the Bus

The **parser** is a diagnostic agent that decodes and prints every message it sees. Open a second terminal in the same folder and start it:

```console
$ ./runumm start parser
```

The parser sits quiet — the bus is idle. Leave it running in this window; it will show everything that happens next.

## 3.4 The send Tool: Putting Messages on the Bus

The **send tool** publishes messages you compose. Open a third terminal and start it:

```console
$ ./runumm start send
```

You will see a prompt. The send tool is waiting for you to type a message. A message is written as `mtype,subtype` followed by any payload fields, each a type name and a value. For example, to send a made-up sensor reading on message type 100, sub-type 1, with an integer and a float:

```
send> 100,1 Int 42 Float 25.3
```

Press Enter. Switch to the parser window and you will see the message appear immediately, decoded to its type, subtype, and fields. That is the whole bus in miniature: one agent publishes, another receives. Nothing was configured to connect the two — the parser simply subscribes to everything, and the router delivers.

Try a few more messages. The type names are case-insensitive:

```
send> 100,2 Bool true
send> 100,1 Float 98.6 Char "sensor-A"
send> 200,1 Int 0
```

Every one of them appears in the parser window. Type `quit` or press Ctrl-C to leave the send tool when you are done.

## 3.5 The Console

The browser console is a third tool — a general-purpose window onto any UMM system. It is served by the GUI server that is part of the base system. Open it in a browser:

```
http://localhost:8765/
```

The console has three main areas:

- **Subscriptions panel (left).** Enter an mtype, subtype, and channel here, then click Subscribe. The router will start delivering matching messages to the console. Set all three to 0 for a catch-all subscription that receives everything, exactly like the parser.
- **Message log (centre).** Every delivered message appears here, decoded, with its type, subtype, channel, and field values.
- **Tabs (top right).** Send, Timer, Agents, Capability, Types, and Debug tabs give access to different actions on the bus.

To watch everything: in the subscriptions panel, set mtype to 0, subtype to 0, channel to 0, and click Subscribe. Now go back to the send tool and send a message. It appears in the parser window and in the console’s log simultaneously. The console both watches and drives the bus, exactly like the command-line tools.

To send a message from the console: click the **Send** tab. Set the mtype and subtype fields. In the Payload TLVs section, click “Add TLV”, choose a type from the dropdown, and enter a value. Click Send. The message appears in the parser window.

## 3.6 Adding the Tank Demo

With the tools in hand, add a real application. The tank-level demo models a process tank that drains continuously and is refilled by a pump when the level drops too low. Start its agents as a group in any terminal:

```console
$ ./runumm start tank
```

This brings up these agents (plus the demo’s own timer and an optional database logger), all communicating only through the bus:

- **Tank agent** (mtype 5000) — simulates the level and publishes it every tick.
- **Pump agent** (mtype 5001) — turns the pump on and off on command and echoes its state.
- **Controller** — an FSM that watches the level and commands the pump, written as a plain-text state table rather than code.

Immediately the parser and the console come alive: a steady stream of LevelUpdate messages on mtype 5000 and — whenever the controller acts — a PumpCommand followed by a PumpEcho. The tools you learned on an idle bus now show a working system, with no change in how they are used.

Note: You can watch the tank messages in dedicated colours by starting the parser with the tank’s project file:

```console
$ ./runumm start parser --project examples/tankLevel/tank.conf
```

## 3.7 Driving the Pump

You can take the controller’s place. From the **Send** tab in the console, set mtype to 5001 and subtype to 101. Add two payload TLVs: an `Int` with value 0 (the tank number) and a `Bool` with value `true` to start the pump, or `false` to stop it. Press Send and watch the parser: your PumpCommand goes out and the pump’s PumpEcho comes back.

Or from the send tool prompt, type:

```
send> 5001,101 Int 0 Bool true    # start pump on tank 0
send> 5001,101 Int 0 Bool false   # stop pump on tank 0
```

For a clearer view of the effect, open the tank’s own visualisation — a demo-specific page served by the same GUI server:

```
http://localhost:8765/tank_gui.html
```

It subscribes to LevelUpdate and PumpEcho and draws them: send your pump command with Bool true and the level climbs; send false and it falls. You can also nudge the simulation directly — the tank agent accepts ForceFill (subtype 201) and ForceEmpty (202), each with Int(tank) and Float(%):

```
send> 5000,201 Int 0 Float 5.0    # force level to 5% (will trigger pump start)
send> 5000,202 Int 0 Float 95.0   # force level to 95% (will trigger pump stop)
```

## 3.8 The Controller Is Just Another Agent

Stop and consider what just happened. When the controller decides the tank is low, it starts the pump by publishing a PumpCommand. When you sent that same message — from the console or the send tool — the pump obeyed identically, because the pump agent has no idea who sent the command: it knows only the bus.

*In UMM there is nothing special about a controller. It is an agent that subscribes to some messages and publishes others. Anything that can put the right message on the bus can play its part.*

This is the heart of the model, and it is why UMM systems are easy to build, test, and extend. You can test the pump without the controller by sending commands by hand. You can replace the controller without touching the pump. You can add a second controller, a logger, or a dashboard, and none of the existing agents needs to change. Every agent depends on the bus and on message definitions — never on another agent.

# 4 The Messaging Model

You have now put messages on the bus and watched them arrive. This chapter explains the structure you were using — agents and the router, the two-coordinate addressing scheme, the typed payload, channels, and how a subscription leads to delivery. Volume 2 gives the formal reference; here the aim is a working mental model.

## 4.1 Agents and the Router

At the centre is a single process, the router. Every other participant is an agent that opens a connection to the router and attaches. Once attached, an agent can do two things: publish messages onto the bus, and subscribe to messages it wants to receive. The router keeps a table of all current subscriptions and, for every published message, delivers a copy to each agent whose subscription matches.

Agents are ordinary programs. In a typical plant there might be one agent per device class — a conveyor controller, a barcode reader, a tank simulator — plus service agents such as a database logger or a GUI. Each runs independently and can be started, stopped, or restarted without disturbing the others, because none of them holds a direct reference to any other. Their only shared dependency is the bus.

## 4.2 Messages: mtype and subtype

Every message has two coordinates. The mtype (message type) names a domain or device class — think of it as the address of a kind of thing. The subtype identifies the specific event or command within that domain.

In the tank-level demo, for example, the tank agent owns mtype 5000 and the pump agent owns mtype 5001. Within the tank domain the subtypes distinguish the events:

```
mtype 5000  (TankLevel)

    102  LevelUpdate    Int(tank), Float(%)   -- published every tick
    103  LevelLow       Int(tank), Float(%)   -- level below the low threshold
    104  LevelHigh      Int(tank), Float(%)   -- level above the high threshold

mtype 5001  (Pump)

    101  PumpCommand    Int(tank), Bool       -- start (true) / stop (false)
    102  PumpEcho       Int(tank), Bool       -- current pump state
```

A subscriber that asks for “mtype 5000, subtype 102” receives every tank level update; one that asks for “mtype 5001, subtype 101” receives every pump command. mtype numbers 1–99 are reserved for standard UMM services; 100 and above are free for applications. The sorting demo uses 1001–1006; the tank demo uses 5000–5001. Appendix C describes the conventions, and Appendix D sets out how this range convention, the human-readable names you have already seen (such as “TankLevel”), and the underlying numbers relate to one another.

## 4.3 The TLV: Typed Data

A message payload is a sequence of TLVs. Each TLV is one typed field and carries four header words followed by its value:

| **Field** | **Purpose** |
|---|---|
| type | What kind of value this is — Int, Float, Bool, Char, and so on. |
| match | In a subscription, the comparison operator the router applies (equal, greater-than, …). In a published message it is free for the sender to use. |
| meta | A semantic qualifier scoped to the type — e.g. a Float with meta meaning “temperature”. Introduced here; used fully in Volume 2. |
| length | The length of the value in bytes. |
| value | The encoded data itself. |

Because every field is typed, any agent can decode any message without prior arrangement. A tank level update, for instance, is simply an Int (the tank number) followed by a Float (the level as a percentage). The reader knows the first field is an integer and the second a floating-point value because the TLVs say so.

## 4.4 The Built-in Types

UMM defines a standard set of types that all agents share. The ones you will encounter most often in the demos:

| **Type** | **Holds** |
|---|---|
| Int | 32-bit signed integer |
| Float | 64-bit floating point |
| Bool | Boolean true / false |
| Char | Text (UTF-8) |
| UTime | Timestamp |
| Msg | A complete message embedded as a value |
| CoOrd | 2D / 3D coordinate |
| JSON | UTF-8 JSON text |

*Table 4.1 — The most-used built-in TLV types. The full catalogue is in Volume 2, §3.1.*

## 4.5 The match and meta Words

Two of the TLV header words deserve an early mention because they are what make UMM’s matching expressive.

**match** carries a comparison operator when a TLV appears in a subscription. “Send me temperature readings above 80°” is expressed by a Float TLV whose match word is “greater-than” and whose value is 80. The available operators are equal, not-equal, less-than, greater-than, less-or-equal, and greater-or-equal, together with a wildcard that matches any value. In a published message the match word is unused by the router.

**meta** is a semantic qualifier carried with the value: it records what a field means — a temperature, a filename, a sort code — so a subscriber can ask for, say, “only Float values that are temperatures” without inventing a separate type. A meta of zero means “unqualified” and always matches. Volume 2 describes how the router uses meta when matching.

## 4.6 Channels

The bus is divided into logical channels so that ordinary application traffic is not mixed with infrastructure. Most agents only ever use the application channel; the others carry confirmations, debug output, metadata responses, and supervision traffic. Channels are also a practical way to manage load: high-frequency traffic — timing or pulse messages, for instance — can be carried on its own channel so that agents watching the application bus are not flooded.

| **Channel** | **Carries** |
|---|---|
| ALL (0) | Wildcard used in subscriptions — matches any channel |
| APP (1) | The application bus — all ordinary traffic |
| CONFIRM (2) | Delivery confirmations and error responses |
| DEBUG (3) | Runtime debug output from agents |
| META (4) | Capability and version responses |
| HEARTBEAT (5) | Supervisor liveness ping / pong |
| SUPERVISOR (6) | Supervisor control messages |
| BRIDGE (7) | Bridged traffic from another router |
| SIM (128) | Simulation-only traffic (SIM+N for named sub-channels) |

*Table 4.2 — Logical channels. Appendix B is the full reference.*

## 4.7 Subscriptions and Delivery

Putting the pieces together, the life of a message is:

- **Subscribe.** An agent registers interest — an mtype, a subtype, optionally content criteria, on a channel. The router records it. A subscription is a standing request: it is made once and stays in force until the agent unsubscribes or detaches from the router.
- **Publish.** Some agent sends a message: an mtype, a subtype, a channel, and a payload of TLVs.
- **Match.** The router compares the message against every subscription: channel, then mtype and subtype, then any content criteria against the payload.
- **Deliver.** Each matching subscriber receives a copy and its callback runs. The publisher is never told who received the message — and does not need to know.

This is the whole model. A sensor publishes; a controller subscribes and reacts by publishing commands; an actuator subscribes to those commands. None of them refers to any other by name.

## 4.8 Key Concepts at a Glance

| **Term** | **Meaning** |
|---|---|
| Router | The central process all agents attach to. It holds subscriptions and dispatches each message to the agents that want it. |
| Agent | Any program that attaches to the router to publish and/or subscribe to messages. |
| Message | A typed event or command, identified by an mtype and subtype, carrying a payload of TLVs. |
| mtype / subtype | The two coordinates that name a message: domain/device class, then specific event/command. |
| TLV | Type-Length-Value: one typed field of a payload (an Int, a Float, a string, …). |
| Channel | A logical lane on the bus separating ordinary traffic from confirmations, debug, metadata, and so on. |
| Subscription | A standing request: “deliver me messages matching these criteria.” |
| Capability | A machine-readable description an agent publishes of the messages it sends and receives. |
| FSM | Finite State Machine — a controller agent whose behaviour is written as a plain-text state table rather than code. |

# 5 Content Matching: A First Look

Subscriptions so far have selected messages by mtype and subtype. UMM can also filter on the contents of a message. This chapter introduces the idea with the simplest useful case; Volume 2 gives the complete rules and Volume 3 shows how to write them.

## 5.1 Matching by Type and Subtype

The common case is to subscribe to a whole class of messages: “every tank level update” (mtype 5000, subtype 102), or “every pump command”. The router checks channel, mtype, and subtype, and delivers everything that matches. No payload inspection is involved.

## 5.2 Matching on Content

Often that is too much. Suppose the demo is running several tanks at once. Every tank publishes LevelUpdate on mtype 5000 — but a controller responsible for tank 1 only wants tank 1’s updates. The distinguishing information is inside the message: every tank message leads with an Int giving the tank number.

A content match expresses exactly that. The subscription carries a TLV with a comparison: “the first field, an Int, equals 1”. The router evaluates it against each message’s payload and delivers only the matches. In the notation used by the FSM controller, the criterion reads:

```
RCV_MSG  5000,102 Int = 1 Float <= 20
```

which means “deliver a LevelUpdate only when the tank number equals 1 and the level is at or below 20 percent”. The Int = 1 is a positional check on the first field; the Float &lt;= 20 is a comparison on the second. Both must hold.

## 5.3 Why It Matters: One Agent, Many Tanks

Because the tank number lives in the message and the router can filter on it, a single tank agent and a single pump agent can serve any number of tanks at once. Each tank’s controller subscribes with its own Int = N filter and is woken only by its own tank’s events; the others are invisible to it. Adding a tank does not change any existing agent — it is simply another number on the bus. This positional, value-based filtering is the foundation that the more advanced matching in Volume 2 builds upon.

## 5.4 Looking Ahead

Content matching has more to offer than positional equality and numeric comparison: string and wildcard matching, and — central to the sorting demo — meta-keyed matching, where a field is selected by its semantic qualifier rather than its position, so that several conditions can describe a range of values in one subscription. Volume 2 sets out the matching rules in full and authoritatively; Volume 3 shows how to write them when building an agent or an FSM.

# 6 Agents and Capabilities

This short chapter rounds out the conceptual picture: what an agent actually does, and how agents can describe themselves to the rest of the system. The mechanics of writing one belong to Volume 3; here we stay at the level of ideas.

## 6.1 What an Agent Does

Stripped to essentials, every agent follows the same shape:

- **Attach** to the router.
- **Subscribe** to the messages it cares about, each subscription naming a callback.
- **React:** when a matching message arrives, the router invokes the callback, which may in turn publish further messages.
- **Publish** events or commands of its own, whenever it has something to say.

A sensor agent mostly publishes; a logger mostly subscribes; a controller does both. The tank controller, for instance, subscribes to LevelUpdate and publishes PumpCommand — the entire agent is that one reaction, expressed (in its case) as an FSM state table.

## 6.2 Self-Describing Agents

An agent can publish a capability: a structured, machine-readable description of the messages it sends and receives — their mtypes, subtypes, and the TLVs each carries. Other agents (and tools) can query these descriptions at runtime to discover what is on the bus without consulting external documentation.

This is more than convenience. A capability is the contract an agent offers the rest of the system, and because it is published on the bus like everything else, the system can be inspected live: a viewer can ask every attached agent what it does and assemble an accurate picture of the running plant. Volume 3 shows how to declare a capability when writing an agent; Volume 2 documents the query service that retrieves them.

## 6.3 Standard Behaviours

Most agents need the same housekeeping — structured debug output, a reported version, a response to the supervisor’s liveness checks. UMM provides these as ready-made behaviours an agent can adopt rather than reimplement, so that a production agent gets consistent logging, version reporting, and supervision support with very little code. They are catalogued in Volume 3.

## 6.4 Where to Go Next

You now have the whole conceptual model: a router, agents that attach to it, typed messages addressed by mtype and subtype, payloads of TLVs, channels, subscriptions with optional content matching, and self-describing capabilities. From here:

- **Volume 2** for the precise behaviour of the wire format, types, channels, matching rules, and services.
- **Volume 3** to start building — Python and C agents, custom types, FSMs, and the sorting and chess demos as a worked, advanced example.

Appendix E summarises the tank demo used throughout this volume, and the remaining appendices are quick references for the command line, channels, the mtype namespace, and how UMM’s addressing is layered.

# Appendix A — runumm Command Reference

`runumm` is the single entry point for managing a UMM system. Usage: `runumm <command> [target]`, where an optional target is an agent name, a group, or “all”.

| **Command** | **Description** |
|---|---|
| start | Start the router and configured agents (or a named target). |
| cleanstart | Start from a clean state. |
| stop | Stop agents cleanly (clean DETACH from the router). |
| restart | Stop, then start. |
| killall | Force-stop everything. |
| status | Show the run state of each managed agent. |
| agents | List agents currently attached to the router. |
| logs | Show agent logs; “logs reset” clears them. |
| show | Show the resolved configuration. |
| validate | Validate configuration without starting anything. |
| version | Report version information. |

# Appendix B — Channel Reference

Channels separate ordinary application traffic from infrastructure. A subscription on channel 0 (ALL) matches any channel; any other subscription sees only its own channel.

| **Channel (No.)** | **Purpose** |
|---|---|
| ALL (0) | Subscription wildcard — matches any channel (never used to send). |
| APP (1) | Application bus — all ordinary application traffic. |
| CONFIRM (2) | Delivery confirmations and error responses. |
| DEBUG (3) | Runtime debug output from agents. |
| META (4) | Capability and version responses. |
| HEARTBEAT (5) | Supervisor liveness ping / pong. |
| SUPERVISOR (6) | Supervisor control messages. |
| BRIDGE (7) | Bridged traffic: messages forwarded from another router by a bridge, tagged with their source router. |
| SIM (128) | Simulation-only traffic; SIM+N gives named sub-channels. |

# Appendix C — mtype Namespace Conventions

mtype numbers identify domains. The low range is reserved for the system; applications use the rest.

| **Range** | **Use** |
|---|---|
| 1 – 99 | Reserved for standard UMM services (attach, capability and version queries, heartbeat, bridge, and so on). |
| 100 + | Available for applications. |
| 1001 – 1006 | Sorting demo (Control, Conveyor, Photocell, Barcode, Diverter, Bin). |
| 2000 – 2003 | Chess demo |
| 5000 – 5001 | Tank demo (TankLevel, Pump). |

Demos choose ranges well clear of the system range and of each other, so unrelated systems can share one router without collision — the sorting and tank demos can run on the same router simultaneously.

# Appendix D — The Layering of UMM Addressing

Messages in this manual have appeared two ways: as raw numbers (“mtype 5000, subtype 102”) and as names (“TankLevel, LevelUpdate”). These are not two competing systems — they are two layers, and only one of them is load-bearing. This appendix sets out the stack so that the relationship is explicit rather than something to infer.

### Layer 1 — the wire format

At the bottom, and the only layer the router actually understands, is the wire format described in Chapter 4: an mtype, a subtype, and — inside each TLV — a meta word, all plain integers. The router matches subscriptions against published messages using these numbers and nothing else. Two agents that agree on a set of numbers can interoperate completely, with no shared configuration beyond that agreement. This layer is complete and self-sufficient on its own; everything above it is optional.

### Layer 2 — the naming layer

Typing raw numbers gets tedious and error-prone, so UMM lets numbers carry human-readable names. This happens in two places, with two different sources:

- **Built-in names.** UMM itself ships with names for its own reserved mtypes and the standard TLV types — Int, Float, Bool, and so on — covered in Chapter 4. These names are part of the distribution and need no configuration.
- **Project names.** An application author attaches names to their own numbers in a project configuration file, using its `[names]` and `[meta]` sections (Appendix G). The tank demo’s mtype 5000 is called “TankLevel” only because `tank.conf` says so.

This whole layer is read only by the parser and the console, purely to make output readable to a human. Remove the project file and the demo runs identically — the parser simply prints “5000,102” instead of “TankLevel, LevelUpdate.” No agent reads or depends on these names; they exist for people, not for the bus.

Note that if you use the flag --raw when running the parser it will print the actual mtype and subtype numbers.

### Layer 3 — range conventions

Above naming sits a layer that is not configuration at all — it is a social agreement among UMM users, described in Appendix C: mtypes 1–99 are reserved for the system, 100 and above is open for applications, and within that open range, independent projects agree to pick disjoint blocks (1001–1006 for sorting, 5000–5001 for tank) so that unrelated systems can share one router without their numbers colliding.

Nothing enforces this. The router has no notion of a reserved range and will happily deliver an application message sent on mtype 12 if you write one. The convention exists purely so that independently developed projects do not have to negotiate numbers with each other before they can safely run on the same bus.

### Why the distinction matters

Keeping these three layers separate in your head avoids two common confusions. First, a missing or misconfigured project file is a cosmetic problem, never a connectivity problem — if messages are not arriving, the cause is never “the names are wrong.” Second, a range convention violation will not be caught by the system: if two projects accidentally choose the same mtype, the router will mix their traffic together and the first sign of trouble will be agents reacting to messages that are not meant for them. Choosing well-separated ranges (Appendix C) is a discipline the project author maintains, not a guarantee UMM provides.

**In short:** the wire format is what UMM is; naming and range conventions are what UMM is used well with. The first is enforced. The second two are good practice.

# Appendix E — Tank Demo Quick Reference

### Agents and message types

| **mtype** | **Subtype** | **Direction** | **Payload / meaning** |
|---|---|---|---|
| 5000 | 102  LevelUpdate | Tank → * | Int(tank), Float(%) — published every tick |
| 5000 | 103  LevelLow | Tank → * | Int(tank), Float(%) — below low threshold |
| 5000 | 104  LevelHigh | Tank → * | Int(tank), Float(%) — above high threshold |
| 5000 | 105  PumpStarted | Tank → * | Int(tank), Bool true |
| 5000 | 106  PumpStopped | Tank → * | Int(tank), Bool false |
| 5000 | 101  LevelRequest | → Tank | Int(tank) or none — tick from TankTimer (mtype 5050) |
| 5000 | 201  ForceFill | → Tank | Int(tank), Float(%) — jump level high |
| 5000 | 202  ForceEmpty | → Tank | Int(tank), Float(%) — jump level low |
| 5001 | 101  PumpCommand | → Pump | Int(tank), Bool — start (true) / stop (false) |
| 5001 | 102  PumpEcho | Pump → * | Int(tank), Bool — current pump state |

### Running it

```console
$ ./runumm start          # base system: router + infrastructure + GUI bridge
$ ./runumm start parser --project examples/tankLevel/tank.conf  # watch the bus
$ ./runumm start send     # put messages on the bus
$ ./runumm start tank     # add the tank demo (tank, pump, controller)
$ ./runumm status         # confirm everything is attached

# open in a browser (the GUI server is already running):
#   http://localhost:8765/               (the console)
#   http://localhost:8765/tank_gui.html  (the visualisation)
```

Every tank message leads with Int(tank), so one tank agent and one pump agent serve any number of tanks; each controller filters to its own tank with an Int = N content match (§5.2). Multiple near-identical per-tank FSMs are generated from one template — see Volume 3.

The simulation tick is armed by the tank group’s startup message, timer 10.0 @5050 -> 5000,101: the @5050 directs the timer request to the demo’s own TankTimer instead of the core timer, which is why the tick stops when the group is stopped.

### Querying the database

The UMM distribution includes `umm_data.db` — a pre-built SQLite database with all demo tables already created and no records, so the demos run without any setup step. Open it with any SQLite client — the command-line `sqlite3` tool or a graphical browser such as DB Browser for SQLite.

A comprehensive description of SQL is beyond the scope of these manuals. The examples below are enough to inspect what the demos have recorded.

Open the database from the project root:

```console
$ sqlite3 umm_data.db
```

List all tables:

```
.tables
```

Most recent tank level readings:

```
SELECT received_at, tank_number, level_percent
FROM   tank_level_readings
ORDER  BY id DESC LIMIT 20;
```

Count pump start events per tank:

```
SELECT tank_number, COUNT(*) AS pump_starts
FROM   pump_start_events
GROUP  BY tank_number;
```

Most recent scan results (sorting demo):

```
SELECT received_at, sort_code, bin_number
FROM   parcel_scans
ORDER  BY id DESC LIMIT 20;
```

Every row gets automatic columns: `id` (auto-increment primary key), `received_at` (UTC arrival time), `origin_site` and `origin_node` (the originating router), and `msg_id`. The full set of tables is defined in the demo’s database config file (Volume 2, Appendix E.4).

The database persists between sessions. To start fresh, delete `umm_data.db` and replace it with a fresh copy from the distribution, or run: `runumm start tank-database-setup`.

# Appendix F — Glossary

| **Term** | **Definition** |
|---|---|
| Agent | A program that attaches to the router to publish and/or subscribe to messages. |
| Attach | The act of an agent connecting to the router and joining the bus. |
| Capability | A machine-readable description, published by an agent, of the messages it sends and receives. |
| Channel | A logical lane on the bus (application, confirm, debug, meta, heartbeat, bridge, simulation). |
| Content match | A subscription criterion that filters on the values inside a message, not just its mtype/subtype. |
| FSM | Finite State Machine: a controller agent defined by a plain-text state table. |
| match word | The TLV header word that carries a comparison operator in a subscription. |
| meta word | The TLV header word that carries a type-scoped semantic qualifier. |
| mtype | Message type — the domain or device-class coordinate of a message. |
| Router | The central process that holds subscriptions and dispatches messages to subscribers. |
| Subscription | A standing request to receive messages matching given criteria. |
| subtype | The specific event or command coordinate of a message, within its mtype. |
| TLV | Type-Length-Value: one typed field of a message payload. |

# Appendix G — Project Configuration File

The parser and console show messages by name, and the parser colours them. The names of mtypes, subtypes, and meta words — and the parser’s colours — are defined in a project configuration file, so everything to do with a project’s message types lives in one place.

A project file is a plain .conf with up to three sections. [names] gives mtypes and subtypes readable names. [meta] gives meta words readable labels. [colors] sets the parser’s colours. Each section is optional, and everything layers on top of the built-in UMM names, so a project file lists only its own additions.

A short excerpt from the sorting demo’s project file:

```
[names]
1004      Barcode
1004 102  ScanSuccess

[meta]
Int 100   sort-code

[colors]
mtype 1004 102  bright_green
```

Load a project file by passing `--project` to the parser:

```console
$ ./runumm start parser --project examples/sorting/sorting.conf
```

The distribution ships worked examples for both demos — examples/sorting/sorting.conf and examples/tankLevel/tank.conf — and a documented template, project.conf.example, at the project root. Full documentation for the project file format, including cross-type semantic meta words and the complete colour selector syntax, is in Volume 2, Appendix E.6.
