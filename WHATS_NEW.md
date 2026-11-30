# What's New in UMM

`./runumm version` shows which release you have. Releases before 1.1.0
were not numbered: if you downloaded UMM before 30 November 2026, you
have 1.0.0.

To upgrade, unzip the new release beside the old one, copy across your
own files (umm.local.conf, identities.conf and keys/, and any agents or
.conf files you wrote), then run `./runumm setup` in the new folder. The
Startup Guide, section 1.6, has the details.


## 1.1.0 - 30 November 2026

### New

- **Release numbers.** The release is in the VERSION file and shown by
  `./runumm version` and `./runumm status`, beside the protocol version.
  This file lists what each release changes.
- **`./runumm help start`** (also stop, restart and cleanstart) lists the
  ways to start, every group with what it starts (or, for a message-only
  group, the messages it sends), and every agent.

### Changed

- When a package is missing (websockets, python-chess, feedparser, a
  database driver), the error says which `./runumm setup` command
  installs it: `./runumm setup` installs what the core needs, and
  `./runumm setup all` adds the packages the examples use.
- Every group list in runumm's help now includes every group, including
  message-only ones.

### Manuals

- Startup Guide: a table of which packages `setup` and `setup all`
  install, how to install them by hand, playing the computer at chess,
  the Engines panel, the chess check lights, and group start-up and stop
  messages.


## 1.0.0 - up to 29 November 2026

The first public releases, made between 20 and 29 November 2026. They
included:

- The router, the supervisor and runumm, with agents in Python, C, Rust,
  Ruby and COBOL, and the web console.
- Security: identities, per-person passwords, privileged and open
  tiers, bridges that carry the sender's tier, and sealed content (see
  the Security Guide).
- Bridges between routers, with forwards set up by ForwardRequest
  messages.
- The general relay (mtype 21): pattern and template messages.
- Timer sequences, the send tool with Msg{...} inner messages, and
  `./runumm setup`.
- The switch agent for the Raspberry Pi and the ESP32, with SwitchFlash.
- Examples: chess, home automation, the model railway, and more.
- runumm honours `restart = always` and `restart_delay`.

The last of them, on 29 November, added:

- **Message-only groups**: a group in umm.conf can be just messages,
  with no agents. `./runumm start NAME` sends its startup_msg lines and
  `./runumm stop NAME` its stop_msg lines.
- **stop_msg for every group**, and stopping a group cancels the relay
  rules its startup_msg lines set up (`cancel_relays = no` keeps them).
- **Chess check lights**: the chess-lights group lights one lamp when
  white is in check and another when black is, and flashes it for
  checkmate, using relay rules and the switch agent only.
- **The chess Engines panel**: stop or start each engine, or all of
  them, with a warning if an engine is playing your side.
- The switch agents take the switch number from `Int[index]` wherever it
  is in the message.
- A fix for an agent waiting to restart being started a second time.
