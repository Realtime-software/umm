# Universal Message Manager (UMM)

## Startup Guide — Installing, Running and Configuring UMM

Philip Braham · © 2026 Philip Braham. All rights reserved.

> **UMM documentation:** [Startup Guide](UMM_Startup_Guide.md) · [Volume 1 — Introduction](UMM_Vol1_Introduction.md) · [Volume 2 — Reference](UMM_Vol2_Reference.md) · [Volume 3 — Developer Guide](UMM_Vol3_Developer_Guide.md) · [Teaching Projects](UMM_Teaching_Projects.md)

---

This guide is for whoever installs and runs a UMM system: it covers getting UMM onto a machine, starting and stopping it, watching it work, running the demos, the configuration files, connecting more than one machine, and what to do when something goes wrong. It assumes no programming. For what UMM *is*, read [Volume 1](UMM_Vol1_Introduction.md); for the exact rules and every configuration key, [Volume 2](UMM_Vol2_Reference.md); for writing agents, [Volume 3](UMM_Vol3_Developer_Guide.md).

Every command here is run from the project directory, `UMMProject`.

# 1 Installing

## 1.1 What You Need

| **Requirement** | **Notes** |
|---|---|
| Python 3.7 or later | Developed on 3.11/3.12; 3.7 runs on a Raspberry Pi. Check with `python3 --version`. |
| Linux, macOS or Windows | All three are supported. |
| A web browser | For the console and the demo pages. |
| A C compiler (optional) | Only to build the C router and C agents (`make`, `gcc` or `clang`). |
| GnuCOBOL (optional) | Only for the COBOL examples (`cobc`). |

The router, the agents and the command-line tools use only the Python standard library. These optional packages switch on extra features:

| **Package** | **Needed for** | **Install** |
|---|---|---|
| `websockets` | The web console and every browser page. Without it the bus still works, but there is no web UI. | `python3 -m pip install websockets` |
| `feedparser` | The RSS/Atom feed agent. | `python3 -m pip install feedparser` |
| `python-chess` | The chess demo's rules and engine agents. | `python3 -m pip install python-chess` |
| `psycopg2-binary` | The database agent with PostgreSQL (SQLite needs nothing). | `python3 -m pip install psycopg2-binary` |
| `mysql-connector-python` | The database agent with MySQL. | `python3 -m pip install mysql-connector-python` |

Most people want `websockets`. Each tool prints the exact install command if a package it needs is missing.

## 1.2 Getting the Project

Unpack the distribution (or copy the folder) and change into it:

```console
$ unzip UMMProject.zip
$ cd UMMProject
```

Everything lives under this one directory. Nothing is installed elsewhere.

## 1.3 Installing Python Packages

```console
$ python3 -m pip install websockets
```

On macOS with a Homebrew-managed Python, pip may refuse with an "externally-managed-environment" error. Either install for your user only, or override the protection on a development machine:

```console
$ python3 -m pip install --user websockets
$ python3 -m pip install websockets --break-system-packages
```

`feedparser` and `python-chess` are not Homebrew formulas — always install them with pip.

To keep UMM's packages separate, use a virtual environment and tell UMM to launch agents with it, by setting `python` in `umm.conf` (§5.2):

```console
$ python3 -m venv .venv
$ source .venv/bin/activate          # Windows: .venv\Scripts\activate
$ pip install websockets
```

```ini
[settings]
python = .venv/bin/python3
```

A virtual environment belongs to the machine that created it: never copy one between machines.

## 1.4 Making `runumm` Available

`runumm` is the one command you use to run UMM. On macOS and Linux make it executable once:

```console
$ chmod +x runumm
```

Then either call it as `./runumm` from the project directory, or add the directory to your `PATH`:

```console
$ export PATH="/path/to/UMMProject:$PATH"
```

On Windows use `runumm.cmd`; from a Command Prompt or PowerShell in the project directory, `runumm start` finds it automatically. (Stopping a foreground agent with Ctrl-C there shows `Terminate batch job (Y/N)?` — the agent has already stopped; answer either way.)

This guide writes `./runumm`.

## 1.5 Checking the Installation

```console
$ ./runumm validate
$ ./runumm show
```

`validate` checks the configuration without starting anything and reports any problem — for example two agents claiming the same mtype. `show` prints the configuration as `runumm` understands it: the router address, every agent and group, and any bridges.

# 2 Starting and Stopping

## 2.1 Starting the System

```console
$ ./runumm start
```

This starts the **core stack**:

- the **router**, on port 5300 (match plugins connect on 5301);
- the **supervisor**, which in turn starts the timer, the type directory, the web console server (port 8765), the two match plugins (text and coordinate matching), and finally runs the startup script `init.conf`.

`start` first clears away any stale UMM processes left from an earlier run, and rolls the log over to a fresh file.

Open the console in a browser:

```
http://localhost:8765
```

## 2.2 Seeing What Is Running

| **Command** | **Shows** |
|---|---|
| `./runumm status` | The processes `runumm` started, the router address and port, the GUI port, bridges. |
| `./runumm agents` | Every agent attached to the router right now — including ones `runumm` did not start — with name, mtype and restart policy. |
| `./runumm version` | The version reported by each running agent. |
| `./runumm logs` | Follows the current log. `./runumm logs list` lists log files; `./runumm logs reset` starts a fresh one. |

Logs are in `logs/` (set by `log_dir`, §5.2): one combined, timestamped log per run, with each line labelled by the agent that wrote it. Start with `--debug` for verbose output from every agent:

```console
$ ./runumm --debug start tank
```

## 2.3 Stopping

| **Command** | **Does** |
|---|---|
| `./runumm stop` | Stops everything `runumm` started. |
| `./runumm stop tank` | Stops one group (or one named agent). |
| `./runumm restart` | Stop, then start. |
| `./runumm cleanstart` | Kills any stray UMM processes, then starts. |
| `./runumm killall` | Kills every UMM-related process, whether or not `runumm` knows about it. Use when something is stuck. |

## 2.4 Starting Groups and Single Agents

Agents are organised into **groups** in `umm.conf`. `./runumm start <group>` starts a group; `./runumm start <agent>` starts one agent; `./runumm start all` starts everything. The supplied configuration has:

| **Group** | **What it is** |
|---|---|
| `core` | Router and supervisor — what `./runumm start` starts. |
| `tank` | The tank-level demo (§4.1). |
| `sorting` | The parcel-sorting demo (§4.2). |
| `chess`, `chess-engines`, `chess-playback` | The chess demo (§4.3). |
| `currency`, `cobol`, `python` | The COBOL and Python currency services (§4.4). |
| `setup` | One-shot database setup for the demos (§4.5). |
| `dev` | Development tools: `parser`, `parser-verbose`, `send`, `send-trusted`. |
| `feed` | The RSS/Atom feed agent. |
| `bridge` | Every configured bridge (§6.3). |
| `cmd` | `umm_cmd`, the remote-command agent (§6.5). |

## 2.5 Passing Options to an Agent

Arguments after an agent's name go to that agent. Use `--` to make sure everything after it is passed through:

```console
$ ./runumm start parser -- --channel 1
$ ./runumm start send -- 100,1 Float 25.3
$ ./runumm help parser                     # the agent's own options
```

`--debug` and `--config` are `runumm`'s own options; put them before the command (`./runumm --debug start`), or after `--` if you mean the agent's.

Every agent takes the same standard options — `--router`, `--port`, `--name`, `--type` (its mtype), `--permanent`, `--debug`, `--version` — in full; abbreviations such as `--deb` are refused (Volume 2, §8.13). Run outside `runumm`, an agent finds the router from `UMM_ROUTER`.

# 3 Watching and Talking to the Bus

## 3.1 The Console

`http://localhost:8765` shows the agents attached, their capabilities, live traffic, and lets you send messages. It needs the `websockets` package (§1.1).

## 3.2 The Parser

The parser prints bus traffic in readable form, by name. It runs in your terminal; stop it with Ctrl-C.

```console
$ ./runumm start parser                     # all traffic
$ ./runumm start parser -- --channel 1      # the application bus only
$ ./runumm start parser -- --project examples/tankLevel/tank.conf   # demo names and colours
```

The parser attaches as a *monitor*: if your terminal stops scrolling and the parser falls behind, the router drops its oldest messages rather than disconnecting it (Volume 2, §5.4).

## 3.3 Sending Messages by Hand

```console
$ ./runumm start send -- 100,1 Float 25.3   # publish one message and exit
$ ./runumm start send                        # interactive
```

The message format — `mtype,subtype` followed by typed values — is the same one `init.conf` uses (§5.6).

# 4 Running the Demos

## 4.1 Tank Level

```console
$ ./runumm start
$ ./runumm start tank
```

Open `http://localhost:8765/tank_gui.html`. A tank drains, and an FSM controller turns a pump on and off to keep the level in range. [Volume 1](UMM_Vol1_Introduction.md) §3.6 walks through it.

## 4.2 Parcel Sorting

```console
$ ./runumm start
$ ./runumm start sorting
```

Open `http://localhost:8765/conveyor.html`, click **CONN**, then **START**. [Volume 3](UMM_Vol3_Developer_Guide.md), Appendix A explains how it works.

## 4.3 Chess

Needs `python-chess` (§1.1).

```console
$ ./runumm start
$ ./runumm start chess                      # the rules agent
$ ./runumm start chess-engine-black         # optional: a machine player
```

Open `http://localhost:8765/chess`, one tab per player. Volume 3, Appendix C.

## 4.4 Currency (COBOL and Python)

The COBOL service must be built first, which needs GnuCOBOL and a C compiler:

```console
$ (cd umm-cobol && ./build.sh)
$ ./runumm start
$ ./runumm start currency                   # the COBOL service and its announcer
$ python3 examples/currency/currency_client.py 127.0.0.1 5300
```

`./runumm start currency-py` starts the Python twin instead. Run one or the other: both answer on mtype 1900, which is also why `./runumm validate` reports them as a conflict. Volume 3, Appendix D.

## 4.5 Demo Databases

The supplied `umm_data.db` (SQLite) already has the tank and sorting tables, and the demos log to it. To recreate the tables — after deleting the file, or after changing a demo's database configuration:

```console
$ ./runumm start tank-database-setup
$ ./runumm start sorting-database-setup
```

# 5 Configuration

## 5.1 The Configuration Files

All in the project directory unless noted. Volume 2, Appendix E is the full reference.

| **File** | **Read by** | **Holds** |
|---|---|---|
| `umm.conf` | `runumm` | The router's address and ports, and every agent and group `runumm` can start. |
| `supervisor.conf` | the supervisor | The services the supervisor starts and watches. |
| `init.conf` | the send tool, at startup | Messages sent once the system is up. |
| `project.conf`, `parser.conf`, `umm_names.conf` | parser, console | Display names for mtypes, subtypes and meta words, and parser colours (Volume 1, Appendix G). |
| `database.conf`, `examples/*/…_database.conf` | database agent | Which messages to log, and to which tables. |
| `examples/<demo>/…` | that demo | Its FSMs, project names and database mapping. |

## 5.2 `umm.conf` — Settings

```ini
[settings]
router    = localhost
port      = 5300
# router_id = 1.3
gui_port  = 8765
log_dir   = logs
python    = python3
```

| **Key** | **Meaning** |
|---|---|
| `router` | The address agents are told to connect to. With the default, `localhost`, the router listens on **every** network interface, so other machines can already connect (§6.1). Set a specific IP only to restrict the router to one interface. Do not use `0.0.0.0`. |
| `port` | The router's TCP port (default 5300). Match plugins use the next port up. |
| `router_id` | This router's identity, `site.node` (two numbers of your choosing). Worked out from the machine's IP address if not set — set it when bridging routers, so each has a stable, distinct id. |
| `gui_port` | The web console's port (default 8765). |
| `log_dir` | Where logs go. |
| `python` | The interpreter used to start Python agents — point it at a virtual environment if you use one (§1.3). |
| `router_b`, `port_b` | Default far router for bridges (§6.3). |

The environment variables `UMM_ROUTER=host:port` and `UMM_ROUTER_ID=site.node` override `router`/`port` and `router_id`.

## 5.3 `umm.conf` — Agents

Every agent `runumm` can start is an `[agent.<name>]` section:

```ini
[agent.tank-timer]
module    = umm.modules.timer
group     = tank
after     = manual
name      = TankTimer
type      = 5050
restart   = always
options   = --debug
```

| **Key** | **Meaning** |
|---|---|
| `module` | The Python module to run (`umm.modules.timer`), or — with `binary = true` — the path to a program. |
| `group` | The group(s) it belongs to, space-separated (`cobol currency`). |
| `after` | When it starts: `-` immediately, an agent's name to start after that agent is running, or `manual` to start only when named (by itself or by its group). |
| `name` | The agent's process name on the bus. |
| `type` | The agent's mtype, for services that can be moved into a project's range (passed as `--type`). `validate` reports two agents with the same `type`. |
| `restart` | `always`, `on-failure` or `never` (default). |
| `restart_delay` | Seconds to wait before restarting (default 3). |
| `options` | Extra command-line options for the agent. |
| `required` | `true` to abort start-up if this agent fails to start. |
| `singleton` | `true` if only one copy may run. |
| `foreground` | `true` to run it in your terminal (the parser does this). |
| `binary` | `true` if `module` is a program path rather than a Python module. |
| `router` | `true` if this program *is* a router (it is given `--port`/`--id`/`--host`). |

**To add your own agent**, add a section and start it by name:

```ini
[agent.my-sensor]
module  = myproject.sensor
group   = myproject
after   = manual
name    = MySensor
restart = on-failure
```

```console
$ ./runumm start my-sensor          # or: ./runumm start myproject
```

**Router options** — the slow-agent limits, size limits and message checks of Volume 2, §5.4–5.7 — go on the router's `options =` line:

```ini
[agent.router]
module    = umm.router
group     = core
after     = -
required  = true
singleton = true
options   = --max-queue 10000 --write-timeout 30 --checks enforce
```

## 5.4 `umm.conf` — Group Start-up Messages

A `[group.<name>]` section sends messages when that group starts — for example, the tank demo starts its timer this way:

```ini
[group.tank]
startup_delay   = 1.0
startup_msg     = timer 10.0 @5050 -> 5000,101
startup_msg_2   = 20,1 Char "Completed startup"
```

`startup_delay` is how long to wait after the group's agents start. Each `startup_msg…` line is either a message (`mtype,subtype` and typed values, as in §5.6), a timer request (`timer <interval> [repeat N] [@<timer mtype>] -> mtype,subtype [values]` — `@5050` sends it to the tank demo's own timer instead of the standard one on mtype 2) or `wait <seconds>`.

## 5.5 `supervisor.conf`

The supervisor starts and watches the standard services. One `Start` line per service:

```
Start "python3 -m umm.modules.timer --router {router} --port {port} --name timer"  E
Start "python3 umm_gui/server.py --router {router} --port {port} --gui-port 8765"
Start "python3 -m umm.tools.send --file init.conf --router {router} --port {port}"  O
```

| **Flag** | **Meaning** |
|---|---|
| `E` | Essential: restart it if it detaches. |
| `C` | Critical: as `E`, and the router keeps its messages while it is down. |
| `H <secs>` | Heartbeat: ping it every *secs* seconds; two missed replies restart it. Combines with `E` or `C`. |
| `O` | Run once (the start-up script). |
| *(none)* | Start it once and do not watch it. |

`{router}` and `{port}` are filled in when the supervisor starts. Keep the `init.conf` line last.

## 5.6 `init.conf`

Messages sent once everything has started — the place to configure services by message:

```
wait 2.0
14,201 Char "news" Char "https://example.com/feed.xml" Int 300
```

Each line is `mtype,subtype` followed by typed values (`Int 5`, `Float 2.5`, `Char "text"`, `Bool true`, …), a `timer` line as in §5.4, or `wait <seconds>`. `#` starts a comment.

# 6 Running Across Machines

## 6.1 Agents on Other Machines

The router listens on every network interface by default. On another machine, point agents at it with an environment variable — no configuration change needed:

```console
$ export UMM_ROUTER=192.168.1.31:5300
```

Every UMM tool and agent reads it. Allow TCP port 5300 (and 5301 if match plugins run elsewhere) through any firewall. UMM has no authentication: run it on a closed network.

## 6.2 Router Identity

Each router has an id, `site.node`. If `router_id` is not set it is worked out from the machine's IP address — `192.168.0.31` gives `0.31`. When routers are bridged, set `router_id` on each so they are distinct and stable, because agents name a remote router by its id.

## 6.3 Bridging Two Routers

A bridge joins two routers so agents on one can receive messages from the other (Volume 2, §8.10; how an agent asks is in Volume 3, Chapter 10). Run it next to router A — the router this `umm.conf` describes — and point it at router B. The simplest way is an environment variable:

```console
$ export UMM_BRIDGE_STORE=192.168.1.40:5300
$ ./runumm start bridge-store
```

`UMM_BRIDGE_<NAME>` creates a bridge agent called `bridge-<name>` automatically (lower-case, `_` becomes `-`). To make it permanent, add a section instead:

```ini
[agent.bridge-store]
module    = umm.modules.bridge
group     = bridge
after     = manual
restart   = always
options   = --router-b 192.168.1.40:5300 --hb-interval 10 --hb-timeout 30
```

`./runumm start bridge` starts every configured bridge. Each bridge uses mtype 11 on router A and 111 on router B; give a second bridge on the same router different ones (`--mtype-a`, `--mtype-b`, or `,mtype_a=N,mtype_b=N` on the environment variable). The supplied `umm.conf` has an example section, `bridge-pi`, which needs `UMM_BRIDGE_PI` set before it will start.

To check a bridge, ask it for its status from the console or the send tool — `(11, 103)` — or look in the log: it reports when each side connects, each subscription it mirrors, and any heartbeat failure.

## 6.4 The C Router

A C implementation of the router behaves the same on the wire and can replace the Python one — useful on small devices. Build it:

```console
$ make -C umm-c
```

To have `runumm` start it, change the router section:

```ini
[agent.router]
module    = umm-c/build/umm_router_bin
binary    = true
router    = true
group     = core
after     = -
required  = true
singleton = true
```

The C router does not have the Python router's per-client queues or the match plugins (text and coordinate matching), so prefer the Python router where receivers may stall or those operators are needed (Volume 2, §5.4).

## 6.5 Running Commands on Other Machines

`umm_cmd` runs command lines sent to it as messages; piping a command into `umm_ms` returns its output as messages (Volume 2, §8.12). Start `umm_cmd` on each machine that should take commands:

```console
$ ./runumm start umm-cmd
```

The supplied section runs it with `--allow-file cmd.allow`, which permits a few read-only commands. Add the command lines you need to `cmd.allow` (a `*` matches any argument text but not shell syntax), or change the section's `options` to `--allow-any` to allow anything — UMM has no authentication, so only do that on a closed network. umm_cmd will not run as root unless given `--allow-root`.

Send it a command from the console, the send tool or an agent — `(17, 101)` with `Int` request id and `Char` command line:

```console
$ ./runumm start send -- 17,101 Int 1 Char "df -h | umm_ms"
$ ./runumm start parser -- --mtype 16 --mtype 17     # watch the output and the replies
```

Each machine running umm_cmd on mtype 17 runs every command. To address one machine, start its umm_cmd with its own mtype (`--type 9300`) and send to that. On a machine attached to another router, add `--from-router SITE.NODE` (the controlling router's id) so it takes commands through the bridge; collect its replies and output with remote subscriptions (Volume 3, Chapter 10).

`umm_ms` is useful on its own too — `tail -f app.log | bin/umm_ms` puts a log on the bus. The launchers `bin/umm_ms` and `bin/umm_cmd` work from any directory; with the package installed (`pip install -e .`) they are also on your `PATH`.

# 7 Running the Tests

The test suite needs only the standard library:

```console
$ python3 -m unittest discover -s tests -v
```

It starts its own routers on spare ports, so it does not disturb a running system. The C-router tests are skipped unless the C router is built (§6.4). `pytest` runs the same tests if it is installed.

# 8 Troubleshooting

| **Symptom** | **What to do** |
|---|---|
| `runumm: command not found` | Run it as `./runumm` from the project directory, or add the directory to `PATH` (§1.4). |
| `Permission denied` running `./runumm` | `chmod +x runumm`. |
| Console page does not load | Install `websockets` (§1.1) and restart. Check `./runumm status` for the GUI port. |
| `externally-managed-environment` from pip | §1.3. |
| Start-up says a port is in use, or agents from an old run linger | `./runumm cleanstart`; if that is not enough, `./runumm killall`. |
| `validate` reports two agents claiming the same mtype | Only one of them should run at a time — usually two alternative implementations, such as the COBOL and Python currency services. |
| An agent keeps being disconnected; the log says `Disconnecting client … outbound queue full` or `write timeout` | The agent is not reading its messages fast enough — usually a callback that blocks (Volume 3, §1.5). The limits can be raised (§5.3, Volume 2 §5.4). |
| The log says `… dropped: not attached` or `… may only be sent by the router` | A tool is sending without attaching first, or is sending a router-only message (Volume 2, §5.6). `--checks warn` on the router lets it through while you fix it. |
| `message … declares N bytes, limit is 1048576` | Something sent a message over 1 MiB, or is not speaking UMM. Messages are limited to 1 MiB (Volume 2, §5.5). |
| `Bridge … router_b not set` | Set `UMM_BRIDGE_<NAME>`, or `--router-b` in the bridge's `options` (§6.3). |
| A remote subscription receives nothing | Subscribe on channel 7 with the `RouterId` first, naming the router directly across the bridge (or `0.0`) — Volume 3, Chapter 10. Check the bridge's status: both sides connected, and a mirror on the far side. |
| `umm_cmd: choose exactly one of --allow-any or --allow-file` | umm_cmd needs to be told what it may run (§6.5). |
| A command gets `Error: command not allowed by the allow-file` | Add the command line to `cmd.allow` (§6.5). |
| A command runs but no output arrives | Pipe it into `umm_ms` — standard output not piped there is discarded. |
| Agents on another machine cannot connect | Check `UMM_ROUTER` on that machine, the firewall (port 5300), and that `router` in `umm.conf` is not restricted to one interface (§5.2). |

# Appendix A — `runumm` Commands

| **Command** | **Does** |
|---|---|
| `start [target]` | Start the core stack, a group, an agent, or `all`. |
| `stop [target]` | Stop everything, a group or an agent. |
| `restart [target]` | Stop, then start. |
| `cleanstart [target]` | Kill stale processes, then start. |
| `killall` | Kill every UMM-related process. |
| `status [target]` | Show what `runumm` is running. |
| `agents` | Show every agent attached to the router. |
| `version` | Show running agents' versions. |
| `validate` | Check the configuration. |
| `show` | Print the parsed configuration. |
| `logs [list\|reset]` | Follow, list or reset the log. |
| `help [agent]` | This help, or an agent's own options. |
| `--config FILE` | Use another configuration file (default `umm.conf`). |
| `--debug` | Verbose logging from every agent. |
