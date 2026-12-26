# U: UMM as a language, a first prototype

U is a small interpreter for a language in which every value is a TLV and every
call is a message, including the operators. It follows the design note
"UMM as a language", and it is built for flexibility, not speed: once it
does what it should, it can be made faster without changing the programs.

## Running it

With UMM running, from the project folder:

    ./runumm u hello
    ./runumm u sums --trace
    ./runumm u hello sums

`runumm u` sends the programs to U's interpreter and waits until they have
finished, showing what they show. If U's agents are not running, it offers
to start them (`--yes` starts them without asking). Display runs in the
same terminal while the programs run, so what they show appears there,
unless a Display is already running in a terminal of its own. On Windows,
type `runumm u hello`.

`--trace` shows every message a program sends, the channel it goes on, and
every reply. The parser shows U's messages too, on its channels:

    runumm start parser -- --project examples/u/names.conf --channel 60 --channel 61 --channel 62

## The interpreter is an agent

The interpreter, U (mtype 6030), is one of the `u` group's agents. It runs
the programs sent to it with a Run message, one after another: a Run that
arrives while a program is running waits its turn, so one Run can list
several programs. Anything can send it Run, not only `runumm u`: the send
tool or the console, a timer, a relay rule, another agent.

    Send: U,Run Char[file] "sums" Char[file] "hello"
    Send: U,Status

| Message | Subtype | Fields |
|---|---|---|
| Run | 111 | `Char[file]` for each program, and `Bool[trace] true` for Trace lines |
| Queued (reply) | 112 | `Char[file]` for each program queued, `Int[waiting]` |
| Halt | 113 | `Char[file]` for each program to end, running or watching |
| Halted (reply) | 114 | `Char[file]` for each program ended |
| Status | 115 | none |
| StatusIs (reply) | 116 | `Char[file]` running (empty if none), `Int[waiting]`, `Char[watching]` for each watching program, `Char[restarting]` each about to run again, `Char[at-start]` each run whenever U starts |
| AtStart | 117 | `Char[file]` for each program to run whenever U starts, the whole list; `Bool[run] false` runs nothing now |
| AtStartIs (reply) | 118 | `Char[file]` for each |
| Failed (reply) | 100 | `Char[call]`, `Char[text]` why; nothing is queued |
| Started, Finished | 101, 102 | `Char[file]`, on channel 60 |
| Stopped | 103 | `Char[file]`, `Char[text]` the line and why, on channel 60 |
| Trace | 104 | `Char[file]`, `Char[text]` a message or reply, on channel 60 |
| Restarting | 106 | `Char[file]`, `Char[text]` why, `Int[delay]` seconds: it has ended, and will run again, on channel 60 |
| Watching | 105 | `Char[file]`: its main body is done and its `on` blocks go on, on channel 60 |

A program is named by a path, or by its name alone (`sums` or `sums.u`),
looked for in each folder `u.conf` lists. Each program starts with no
variables.

## u.conf: the interpreter's settings

| Section | What it holds |
|---|---|
| `[operators]` | Each operator's symbol, message and precedence. |
| `[conversion]` | The message that converts a value to another type. |
| `[channels]` | Where U's messages travel (below). |
| `[agents]` | U's own agents: calls to these are Internal. |
| `[directories]` | The folders programs may be run from: `examples/u` and `programs`, relative to the UMM folder, or full paths. A Run naming a file anywhere else is refused. |
| `[settings]` | `timeout`: seconds to wait for each reply (3). |

Restart U after changing it: `runumm restart u-interpreter`. To keep your
own programs, make a `programs` folder in the UMM folder and put them
there.

## The examples

| File | What it shows |
|---|---|
| `hello.u` | A variable and a message. |
| `sums.u` | Operators, precedence, `while` and `if`. |
| `ask.u` | `ask`: waiting for another agent's reply. It needs NumberWords from the Agent Library (`runumm start numberwords`). |
| `refused.u` | A receiver refusing: 7 / 2 cannot be put in an Int, so the program stops and says why. |
| `monitor.u` | Watching: `on` blocks for the supervisor's AgentLost and AgentBack, and a `start` block that reports every ten minutes. It runs until halted. |
| `chess_lights.u` | Lamps for the chess demo: on at check, flashing at checkmate, and off when it is halted (`on halt`). |
| `chess.u` | Runs other programs: everything for a game of chess, and `on halt` to end them. |
| `chess_speech.u` | Says check, checkmate and new game aloud, for the chess demo. |

## The language so far

    # a comment
    Char[greeting] = "Hello world"     a variable: a type and a name
    send Display,Show greeting         a message, with nothing back
    Float[n] = ask NumberWords,ToNumber Char "fifteen"
                                       a message, and its reply
    Int[c] = a + b * 4                 operators are messages
    c = c + 1                          a variable keeps its type
    if c > 10  ...  elif c > 5  ...  else  ...  end
                                       comparisons: ==  !=  <  <=  >  >=
    while n < 6  ...  end
    on Supervisor,AgentLost  ...  end  when such a message arrives, run this
    on halt  ...  end                  run this when the program ends
    start  ...  end                    run this in a thread of its own
    wait 5                             seconds
    reply Bool true                    in an on block: answer its message
    stop                               end the program, threads and all
    restart on-failure 5               run it again, 5 seconds after an error

A message's fields are separated by commas. Each may start with a type and
a field name, as in the send tool: `send Display,Show Char[text] greeting, Int 3`.
Text is in double quotes, and `true` and `false` are Bools.

## Watching for messages: on, start, wait, stop

U is also a scripting tool for running a UMM system: a program can watch
for messages and act on them. `monitor.u` is an example:

    Int[lost] = 0

    on Supervisor,AgentLost
      lost = lost + 1
      send Display,Show "Lost " & identifier & ": " & lost & " lost so far"
      if lost >= 3
        send Display,Show "Three or more agents lost: is the network down?"
      end
    end

    start
      while true
        wait 600
        send Display,Show "Still watching: " & lost & " lost so far"
      end
    end

- **`on MESSAGE ... end`** runs its lines each time such a message arrives.
  `on Supervisor,AgentLost channel 8` listens on one channel only; without
  `channel`, on any. Each `on` has a thread of its own, which takes its
  messages one at a time, in the order they came.
- **The message's fields** are variables in the `on` block: `field1`,
  `field2`, ... and each by its field name, if it has one (`identifier`
  above, the agent's name). `reply` answers the message: one subtype up,
  on its channel.
- **A field name with a hyphen** is written with an underscore:
  `game-status` is `game_status`.
- **`on halt ... end`** runs its lines once when the program ends, however it
  does (halted, `stop`, an error), after its other threads have stopped: a
  lamp off, a timer cancelled. It may take 10 seconds.
- **`start ... end`** runs its lines in a thread of its own, beside the
  rest of the program.
- **Variables:** one given a value in the main body is shared by every
  thread (`lost` above). One first given a value inside an `on` or `start`
  block belongs to that run of the block.
- **`wait N`** pauses for N seconds. **`stop`** ends the whole program,
  every thread with it.
- **A program with `on` blocks goes on after its last line,** watching,
  until it is stopped. The interpreter says Watching (105) and goes on to
  the next program in its queue, so other programs run meanwhile. A program
  whose `start` blocks are still running goes on until they finish.
- **An error in any thread** ends the whole program, with the line and why.
- **A program's own messages** do not reach its own `on` blocks.
- **`restart on-failure 5`** has U run the program again 5 seconds after an
  error; `restart always 5`, also when it finishes by itself. `stop` and Halt
  end it for good, and after 5 restarts for errors in a minute U gives it up.
  In `on halt`, `restarting` says whether it will run again.
- **Run whenever U starts**, on U's panel, runs a program each time U does.

`runumm u monitor` shows what a watching program shows until you press
Ctrl-C, which ends it. `runumm u monitor --leave` leaves it running and
returns. Then:

    ./runumm u --status          what is running, waiting, and watching
    ./runumm u --halt monitor    end a program

## What is decided

- **Every value is a TLV, even inside the interpreter.** Variables,
  literals and results half-way through a sum are all held as TLVs, so any
  of them can be sent as it is.
- **Operators are messages.** `u.conf` maps each symbol to a
  message and a precedence: `+` is `Arith,Add`, `&` is `Text,Join`. The
  agent that answers decides what the operator means for the types it is
  given, and refuses what it does not handle. Change the file to point an
  operator at another agent, or to add one; the interpreter has none of its
  own.
- **The call says what type it wants back.** An assignment's expression
  carries `Char[want]` with the variable's type (`Int[c] = a + b` asks
  Arith,Add for an Int). The parts inside it are asked for nothing in
  particular.
- **Conversion is a message too.** When a variable is given a value of
  another type (`Float[x] = 2`, or an `ask` whose reply is a Float put in
  an Int), the interpreter asks the conversion message named in
  `u.conf` (`Arith,Convert`). The interpreter never adds, compares
  or converts anything itself.

## Channels: watching U

U keeps its messages on channels of their own, so each kind can be watched
apart from the rest of the bus. They are set in the `[channels]` section
of `u.conf`:

| Channel | What travels on it |
|---|---|
| 60 | The interpreter's own: Started, Finished and Stopped (with the reason) for each program, from mtype 6030. |
| 61 | Operators and conversions, to Arith and Text. |
| 62 | Internal calls: `send` and `ask` to U's own agents. |
| 1 | External calls: `send` and `ask` to any other agent. |

An agent call is **Internal** when the agent is listed in the `[agents]`
section of `u.conf` (Display is), and **External** otherwise.
External calls go on the app bus, channel 1, because that is where
ordinary agents, such as NumberWords or a wrapped library, listen and
answer. U's own agents listen on every channel and answer on the channel
they were asked on.

Channels are one byte in UMM's message header, so they run from 1 to 255;
11 to 127 are for users.

## The agents

| Agent | mtype | Messages |
|---|---|---|
| Arith | 6000 | Add, Subtract, Multiply, Divide, Equal, NotEqual, Less, LessOrEqual, Greater, GreaterOrEqual, Convert |
| Text | 6010 | Join |
| Display | 6020 | Show (no reply) |
| U (the interpreter) | 6030 | Run, Halt, Status; sends Started, Finished, Stopped, Trace, Watching |

Each reply's subtype is its request's + 1. A refusal is `Failed` (100),
with `Char[call]` (what was asked) and `Char[text]` (why). Arith's rules:
Int and Int give an Int (a Long past 32 bits), anything with a Float gives
a Float, and Divide gives an Int only when it comes out whole. `Char[want]`
asks for a type; 3.5 asked for as an Int is refused. `names.conf` names
all of this for the parser and the send tool.

## What it costs

Each operator is a round trip through the router: about 0.6 ms on a Mac,
so a loop of a thousand steps (two thousand messages) takes about 1.2
seconds, thousands of times slower than Python. That is accepted for now.
Ways to make it faster later, without changing programs: in-process
agents; the interpreter doing simple sums itself while behaving as if it
had sent them, with a switch to turn that off; and sending a whole
expression as one message.

## Not done yet

- `ask ... then`, to carry on while waiting.
- Structures (`Msg`).
- Matching a reply to its request exactly. Within the interpreter, asks of
  one agent go one at a time, so its programs and threads never take each
  other's replies; but another client asking the same agent the same thing
  at the same moment could still take one.
- A pre-processor that checks types against the agents' capabilities.
