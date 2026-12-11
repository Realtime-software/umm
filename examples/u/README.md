# U: UMM as a language, a first prototype

U is a small interpreter for a language in which every value is a TLV and every
call is a message, including the operators. It follows the design note
"UMM as a language", and it is built for flexibility, not speed: once it
does what it should, it can be made faster without changing the programs.

## Running it

With UMM running, from the project folder:

    ./runumm u hello
    ./runumm u sums --trace

`runumm u` takes a program file, or the name of one of the examples here.
If Arith and Text are not running, it offers to start them (they are the
`u` group in umm.conf; `--yes` starts them without asking). Display runs in
the same terminal for as long as the program runs, so what the program
shows appears there, unless a Display is already running in a terminal of
its own. On Windows, type `runumm u hello`.

`--trace` shows every message the program sends, the channel it goes on,
and every reply. The parser shows them too, on U's channels:

    runumm start parser -- --project examples/u/names.conf --channel 60 --channel 61 --channel 62

The interpreter can also be run directly, with the router's address if it
is not the usual one:

    python3 examples/u/u.py examples/u/sums.u --trace

## The examples

| File | What it shows |
|---|---|
| `hello.u` | A variable and a message. |
| `sums.u` | Operators, precedence, `while` and `if`. |
| `ask.u` | `ask`: waiting for another agent's reply. It needs NumberWords from the Agent Library (`runumm start numberwords`). |
| `refused.u` | A receiver refusing: 7 / 2 cannot be put in an Int, so the program stops and says why. |

## The language so far

    # a comment
    Char[greeting] = "Hello world"     a variable: a type and a name
    send Display,Show greeting         a message, with nothing back
    Float[n] = ask NumberWords,ToNumber Char "fifteen"
                                       a message, and its reply
    Int[c] = a + b * 4                 operators are messages
    c = c + 1                          a variable keeps its type
    if c > 10  ...  else  ...  end      comparisons: ==  !=  <  <=  >  >=
    while n < 6  ...  end

A message's fields are separated by commas. Each may start with a type and
a field name, as in the send tool: `send Display,Show Char[text] greeting, Int 3`.
Text is in double quotes, and `true` and `false` are Bools.

## What is decided

- **Every value is a TLV, even inside the interpreter.** Variables,
  literals and results half-way through a sum are all held as TLVs, so any
  of them can be sent as it is.
- **Operators are messages.** `operators.conf` maps each symbol to a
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
  `operators.conf` (`Arith,Convert`). The interpreter never adds, compares
  or converts anything itself.

## Channels: watching U

U keeps its messages on channels of their own, so each kind can be watched
apart from the rest of the bus. They are set in the `[channels]` section
of `operators.conf`:

| Channel | What travels on it |
|---|---|
| 60 | The interpreter's own: Started, Finished and Stopped (with the reason) for each program, from mtype 6030. |
| 61 | Operators and conversions, to Arith and Text. |
| 62 | Internal calls: `send` and `ask` to U's own agents. |
| 1 | External calls: `send` and `ask` to any other agent. |

An agent call is **Internal** when the agent is listed in the `[agents]`
section of `operators.conf` (Display is), and **External** otherwise.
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
| U (the interpreter) | 6030 | sends Started, Finished, Stopped |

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

- `on` handlers and `reply`, so a program can be an agent that others ask.
- `ask ... then`, to carry on while waiting, and a simple way to start a
  thread.
- Structures (`Msg`), and finding a field by its name.
- Matching a reply to its request: the interpreter takes the next message
  from the agent it asked, so two programs asking the same agent at once
  could take each other's replies.
- A pre-processor that checks types against the agents' capabilities.
