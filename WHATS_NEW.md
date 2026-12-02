# What's New in UMM

`./runumm version` shows which release you have. Releases before 1.1.0
were not numbered: if you downloaded UMM before 30 November 2026, you
have 1.0.0.

To upgrade, unzip the new release beside the old one, copy across your
own files (umm.local.conf, identities.conf and keys/, and any agents or
.conf files you wrote), then run `./runumm setup` in the new folder. The
Startup Guide, section 1.6, has the details.


## 1.3.2 - 2 December 2026

### Changed

- `./runumm setup all` no longer asks a question at each step: asking for
  all is the answer. It installs every missing package, the optional ones
  and Whisper included, and builds the C, Rust and COBOL parts that are not
  built yet (with --yes it rebuilds those already built). Plain
  `./runumm setup` still asks first.

### Fixed

- A new copy of UMM finds Whisper by itself: when `~/.umm/whisper` is there
  and the transcriber has no `python =` setting, the transcriber runs with
  it. Before, a new copy without your old umm.local.conf started the
  transcriber with the default Python, which has no Whisper.
## 1.3.1 - 2 December 2026

### New

- **Whole-word text matching.** The Char type has a `word` match (18): the
  subscription's text as a whole word or words, ignoring case, so `men`
  finds "Men's" and "for men." but not "government" or "moment", and
  `prime minister` finds the phrase. Both routers have it, and it can be
  used wherever `contains` can (send lines, relay rules).
- **Browse radio stations.** Find a station on the capture tab takes a
  country as well as a name, and either can be left empty: a country alone
  lists its most listened-to stations, and neither lists the most
  listened-to anywhere. Radio,Search takes an optional `Char[country]`
  (a name, or a two-letter code such as AU).

### Fixed

- The radio's clip words are matched as whole words: a clip waiting for
  "men" was also sent for "government", "documentary" and "moment". To
  catch "Australian" as well as "Australia", add both words.
- The capture tab says that the list in the address box is only the
  stations used on that computer, and points to Find a station.
## 1.3.0 - 1 December 2026

### New

- **umm_notify** (`./runumm start notify`, mtype 22) sends UMM messages
  on to people: email through your own mail account, phone notifications
  with ntfy, and texts and phone calls with Twilio. A Notify message names
  who to tell; without Char[text], its other fields are the text, so a
  relay rule turns any message into a notification (the radio's ClipMatch,
  a checkmate, a timer's reminder). Who can be notified, their addresses
  and the passwords are in notify.local.conf (see notify.conf.example), not
  set by message; each person gets at most per_hour an hour. It has a tab
  on the agents page.
- Built-in Char metas `to`, `subject`, `text` and `via` (9 to 12).

### Fixed

- An `options` line in umm.conf can hold a value with spaces in quotes,
  such as `--files "/Volumes/My Disk/audio"`: runumm used to split it at
  every space.

### Changed

- **Several radio stations by message.** One capture agent now captures any
  number of stations at once: a Listen with a new Int[index] starts another
  beside the others, and Stop ends one (or, with no number, all). One
  player plays them all, with a station chooser on its page (`?station=2`).
  The capture tab has a row per station and Add a station. `--station` is
  gone from the capture agent and the player (the player's `--only N`
  plays one station); keep several with startup_msg, startup_msg_2, ...
- **Find a station by name.** Radio,Search asks the Radio Browser directory
  (radio-browser.info) and answers with the stations the capture agent can
  play (MP3 or AAC, not HLS); the capture tab has Find a station, with a
  Listen button on each result.
- The radio's transcripts use the built-in `Char[text]` (meta 11) instead
  of meta 1106, so a relayed ClipMatch is read by Notify as it is.
- The clip tab lists the latest matches, including those made before the
  page was opened.
- On the agents page, each message is offered once: a message an agent's
  own panel sends is no longer repeated in its generic list below.


## 1.2.2 - 30 November 2026

### Changed

- `./runumm setup all` offers to install Whisper for the radio transcriber
  too, in its own section (it asks separately, as it is large and has a
  Python of its own); `./runumm setup whisper` still does it alone.
- Whisper's environment is made in `~/.umm/whisper`, outside the project,
  so every copy of UMM shares it and a new release finds it: `setup
  whisper` then only points that copy's transcriber at it.
  (`UMM_WHISPER_HOME` puts it elsewhere.) In 1.2.1 it was `.venv-whisper`
  in the project, which an upgrade left behind.


## 1.2.1 - 30 November 2026

### New

- **`./runumm setup whisper`** installs Whisper for the radio transcriber:
  it finds a Python that faster-whisper is made for (3.9 to 3.14, not yet
  3.15), makes .venv-whisper with it, installs faster-whisper there, and
  gives the transcriber that Python in umm.local.conf. `./runumm setup`
  shows whether it is installed.

- **Change station while the radio runs.** The capture agent is set by
  messages instead of command-line options: Radio,Listen with a URL starts
  listening to it (stopping the old one), Radio,Stop stops, and
  CaptureState says what it is doing. Its tab on the agents page has a URL
  box with Listen and Stop. Its start-up station is a startup_msg line in
  umm.conf. `--source`, `--chunk`, `--loop` and `--fast` are gone; local
  files are played only from a folder given with `--files`.
- **A clip can wait for several words.** Each ClipRequest adds a word to
  its clip number, and the clip is sent when any of them is said; each word
  has its own times before and after. ClipCancel with a Char[word] removes
  just that word. The clip agent's tab lists the words under their clip.

### Fixed

- The radio player says plainly when its web page's port is taken (by
  another player, say) and how to choose another, instead of failing with
  a traceback and being restarted.
- The railway group's last start-up message (Layout,LayoutStatus) had
  ended up under [agent.radio-clipper] in umm.conf, so it was sent when the
  clip agent attached (with a warning in the log) and not when the railway
  started.
- Without Whisper, the radio transcriber now says to run
  `./runumm setup whisper` and stops, instead of being restarted again and
  again.


## 1.2.0 - 30 November 2026

### New

- **Internet radio example** (`./runumm start radio`, examples/radio):
  capture a station as 10-second AudioChunk messages, play it back as one
  unbroken stream on a web page, transcribe each chunk with Whisper, and
  ask for the audio around a word ("send me Australia, from 30 seconds
  before to a minute after"), with the router finding the word.
- **The agents page** (http://localhost:8765/agents, linked from the
  console): a tab for each running agent, with a form for each message it
  takes, built from its capability, and its messages as they pass. The
  timer, switch, relay, bridge, radio and feed agents have tabs of their own:
  the timer's sends a message later, as a sequence, every day, or from one
  time until another (a relay rule from 21:00 until 23:00). A new agent
  needs only a capability to get a tab, and one JavaScript file in
  umm_gui/panels for a tab of its own design (Volume 3, section 2.3).
- **Times on the clock**: a UTime can be written `21:00` (the next 21:00),
  `"tomorrow 21:00"` or `"2026-12-01 21:00"`, in the send tool, the console
  and init.conf.
- **Every day at the same time**: the timer's `Int[days] N` repeats a
  message every N days at the same clock time, unmoved by the clocks
  changing.
- **Capabilities for forms**: a field can give its meta word, a default,
  the values it may take and its range; unused, they are left out, so
  older tools see the capability as before.
- **An agent's own Python**: `python = ...` in an agent's umm.conf section
  runs that agent with another interpreter, for packages the rest of UMM
  does not need.

### Changed

- The console shows a Raw field over 256 bytes as its size, not its bytes.

### Fixed

- The send tool's `--project` now loads the project's `[meta]` names, so
  fields such as `Char[word]` are sent with their meta. Before, loading
  project.conf failed on its `[colors]` section and stopped every project
  file after it from loading.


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
