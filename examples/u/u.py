#!/usr/bin/env python3
"""
examples/u/u.py
===============
U, a first prototype of UMM as a language: an interpreter that is itself a
UMM agent.  Built for flexibility, not speed: every value is a TLV, even
inside the interpreter, and every operator is a message to an agent.

mtype = 6030, the u group's interpreter (runumm start u).  Receives, on
any channel, answering on the same one:

    111  Run     Char[file] ... [, Bool[trace]]  -> 112 Queued: Char[file] for
                                                  each, Int[waiting]
    113  Halt    Char[file] ...                  -> 114 Halted: Char[file] each
                                                  program ended
    115  Status                                  -> 116 StatusIs: Char[file]
                                                  running, Int[waiting],
                                                  Char[watching] each,
                                                  Char[restarting] each,
                                                  Char[at-start] each
    117  AtStart Char[file] ... [, Bool[run]] -> 118 AtStartIs: Char[file] each
    a refusal is Failed (100): Char[call], Char[text] why

A Run's programs are queued and run one after another; a Run while one is
running waits its turn.  Programs may only come from the folders listed in
u.conf's [directories]; a bare name (sums) is looked for in each.  Sends,
on the interpreter's channel (60): 101 Started, 102 Finished, 103 Stopped
(Char[text] why), 105 Watching (its main body is done, and its on
handlers or start blocks go on, beside the queue, until stop or Halt),
106 Restarting (Char[text] why, Int[delay] seconds: it has ended, and its
restart line has it run again), each with Char[file], and with Bool[trace] 104 Trace, Char[text] each
message and reply.

AtStart is the programs to run whenever U starts: the whole list, in place
of the one before.  It is for a startup message (runumm keep U), and U runs
them when it is told the first time; with Bool[run] false it only notes them.

    runumm u sums --trace
    Send: U,Run Char[file] "sums" Char[file] "hello"

What a program can say:

    # a comment
    Char[greeting] = "Hello world"         a variable: a TLV with a type and a name
    send Display,Show greeting             a message, with nothing back
    Float[n] = ask NumberWords,ToNumber Char "fifteen"
                                           a message, waiting for its reply
    Int[c] = a + b * 4                     operators are messages (u.conf)
    c = c + 1                              a variable keeps its type
    if c > 10  ...  elif c > 5  ...  else  ...  end
    while n < 6  ...  end
    on Supervisor,AgentLost channel 8      when such a message arrives, run
      send Display,Show "lost " & name     this, with its fields as variables
    end                                    (field1, ..., and by field name: a
                                           - in a name is written _)
    on halt  ...  end                      run this when the program ends, however
                                           it does: put things back as they were
    start  ...  end                        run this in a thread of its own
    wait 5                                 seconds
    reply Bool true                        (in an on block) answer its message
    stop                                   end the program, threads and all
    restart on-failure 5                   run it again, 5 s after an error
    restart always 5                       ... or whenever it ends by itself

A message's fields are separated by commas, and each may start with a type
and a field name to give it, as in the send tool: Char[text] greeting.

Operators come from u.conf: each is a message, and the agent that
answers decides what it means for the types it is given.  The whole of an
assignment's expression is asked for the variable's type (Char[want]); a
value of another type is passed to the conversion message.  The
interpreter itself never adds, compares or converts anything.
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from opbase import (META_TEXT, META_WANT, ST_FAILED, TLV, decode_all,  # noqa: E402
                    make, registry, text_of, value_of)

KEYWORDS = {'send', 'ask', 'if', 'elif', 'else', 'end', 'while', 'true', 'false',
            'on', 'start', 'wait', 'stop', 'reply', 'newid', 'uses', 'restart', 'restarting'}
OPENERS = ('if', 'while', 'on', 'start')      # words that open a block ended by end


class LangError(Exception):
    """A program that cannot go on; str() says why."""

    def __init__(self, text: str, line: int = 0):
        super().__init__(text)
        self.line = line


class Halt(Exception):
    """The program is ending (stop, a Halt message, or an error in another
    of its threads): every thread unwinds quietly."""


# --- the operators file ---------------------------------------------------

CHANNELS = {'interpreter': 60, 'operators': 61, 'internal': 62, 'external': 1}
DIRECTORIES: List[str] = []   # [directories]: where programs may be run from
SETTINGS = {'timeout': 3.0, 'uses': 'always'}   # [settings]
WAITS: Dict[str, Optional[float]] = {}   # [waits]: a message's own wait (None: no limit)
INTERNAL = set()          # U's own agents, by name or mtype: calls to them are Internal
STARTS: Dict[str, str] = {}   # [start]: an agent's name -> its runumm name, for uses auto
USES_MODES = ('auto', 'notify', 'ignore')   # what uses does about an agent not running
RESTART_MODES = ('no', 'on-failure', 'always')
RESTART_DELAY = 5.0       # seconds, when the restart line gives none
RESTART_LIMIT = (5, 60.0)   # after 5 restarts for errors in a minute, it gives up
CLOSING = 10.0            # seconds an on halt block may take
STOPPING = 3.0            # and all of them together, when U itself is stopped
SERVICE_CHANNEL = 8       # where U asks the router which agents are attached


def load_operators(path: Path) -> Tuple[Dict[str, Tuple[str, int]], Optional[str]]:
    """{symbol: (message, precedence)} and the conversion message; the
    [channels] updates CHANNELS, [agents] fills INTERNAL, [directories]
    DIRECTORIES and [settings] SETTINGS."""
    ops, convert, section = {}, None, ''
    for n, raw in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        line = raw.split('#', 1)[0].strip() if not raw.lstrip().startswith('#') else ''
        if not line:
            continue
        if line.startswith('[') and line.endswith(']'):
            section = line[1:-1].strip().lower()
        elif section == 'operators':
            parts = line.split()
            if len(parts) != 3 or not parts[2].lstrip('-').isdigit():
                raise LangError(f'{path.name} line {n}: give SYMBOL MESSAGE PRECEDENCE')
            ops[parts[0]] = (parts[1], int(parts[2]))
        elif section == 'conversion' and '=' in line:
            key, value = (x.strip() for x in line.split('=', 1))
            if key == 'message':
                convert = value
        elif section == 'channels' and '=' in line:
            key, value = (x.strip() for x in line.split('=', 1))
            if key in CHANNELS and value.isdigit() and 1 <= int(value) <= 255:
                CHANNELS[key] = int(value)
            else:
                raise LangError(f'{path.name} line {n}: channels are interpreter, operators, '
                                f'internal or external = 1 to 255')
        elif section == 'agents':
            INTERNAL.add(line.split()[0].lower())
        elif section == 'start':
            parts = line.split()
            if len(parts) != 2:
                raise LangError(f'{path.name} line {n}: give NAME RUNUMM-NAME')
            STARTS[parts[0].lower()] = parts[1]
        elif section == 'directories':
            if line not in DIRECTORIES:
                DIRECTORIES.append(line)
        elif section == 'waits':
            parts = line.split()
            if len(parts) != 2:
                raise LangError(f'{path.name} line {n}: give MESSAGE SECONDS (or none)')
            if parts[1].lower() == 'none':
                WAITS[parts[0].lower()] = None
            else:
                try:
                    WAITS[parts[0].lower()] = float(parts[1])
                except ValueError:
                    raise LangError(f'{path.name} line {n}: a wait is seconds, or none')
        elif section == 'settings' and '=' in line:
            key, value = (x.strip() for x in line.split('=', 1))
            if key == 'timeout':
                try:
                    SETTINGS['timeout'] = float(value)
                except ValueError:
                    raise LangError(f'{path.name} line {n}: timeout is a number of seconds')
            elif key == 'uses':
                if value.lower() not in ('always', 'optional'):
                    raise LangError(f'{path.name} line {n}: uses is always or optional')
                SETTINGS['uses'] = value.lower()
            else:
                raise LangError(f'{path.name} line {n}: no setting called {key}')
    return ops, convert


# --- reading lines --------------------------------------------------------

def strip_comment(line: str) -> str:
    """*line* without a # comment, leaving any # inside quotes."""
    quoted = False
    for i, c in enumerate(line):
        if c == '"' and (i == 0 or line[i - 1] != '\\'):
            quoted = not quoted
        elif c == '#' and not quoted:
            return line[:i]
    return line


def is_type(word: str) -> bool:
    return word[:1].isupper() and registry.get_by_name(word) is not None


class Lexer:
    def __init__(self, ops):
        syms = sorted(ops, key=len, reverse=True)
        alt = '|'.join(re.escape(s) for s in syms + ['(', ')', ','])
        self.re = re.compile(r'\s*(?:(?P<str>"(?:[^"\\]|\\.)*")|(?P<num>\d+\.\d+|\d+)'
                             r'|(?P<typed>[A-Z]\w*\[[^\]]*\])|(?P<word>\w+)'
                             r'|(?P<op>' + alt + r'))')

    def tokens(self, text: str) -> List[Tuple[str, str]]:
        out, pos, text = [], 0, text.rstrip()
        while pos < len(text):
            m = self.re.match(text, pos)
            if not m or m.end() == pos:
                raise LangError(f'cannot read "{text[pos:].strip()}"')
            kind = m.lastgroup
            tok = m.group(kind)
            if kind == 'word' and is_type(tok):
                kind = 'typed'
            out.append((kind, tok))
            pos = m.end()
        return out


# --- expressions: parsed to a tree, then worked out by messages ----------

class Parser:
    """Precedence climbing over the operators file's precedences."""

    def __init__(self, toks, ops):
        self.toks, self.ops, self.i = toks, ops, 0

    def peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else (None, None)

    def take(self):
        t = self.peek()
        self.i += 1
        return t

    def whole(self):
        if not self.toks:
            raise LangError('a value is missing')
        node = self.binary(-10 ** 9)
        if self.i != len(self.toks):
            raise LangError(f'"{self.peek()[1]}" was not expected here')
        return node

    def binary(self, minprec):
        left = self.unary()
        while True:
            kind, tok = self.peek()
            if kind != 'op' or tok not in self.ops or self.ops[tok][1] < minprec:
                return left
            self.take()
            right = self.binary(self.ops[tok][1] + 1)
            left = ('op', tok, left, right)

    def unary(self):
        kind, tok = self.peek()
        if kind == 'op' and tok == '-':
            self.take()
            k2, t2 = self.peek()
            if k2 == 'num':                       # a negative number is a value
                self.take()
                return ('lit', number_tlv('-' + t2))
            return ('op', '-', ('lit', make('Int', 0)), self.unary())
        return self.primary()

    def primary(self):
        kind, tok = self.take()
        if kind is None:
            raise LangError('a value is missing at the end')
        if kind == 'op' and tok == '(':
            node = self.binary(-10 ** 9)
            if self.take() != ('op', ')'):
                raise LangError('a ")" is missing')
            return node
        if kind == 'str':
            return ('lit', make('Char', bytes(tok[1:-1], 'utf-8').decode('unicode_escape')))
        if kind == 'num':
            return ('lit', number_tlv(tok))
        if kind == 'word':
            if tok in ('true', 'false'):
                return ('lit', make('Bool', tok == 'true'))
            if tok == 'newid':                    # a new number each time it is read
                return ('newid',)
            if tok == 'restarting':               # in on halt: will it run again?
                return ('restarting',)
            if tok in KEYWORDS:
                raise LangError(f'"{tok}" cannot be used as a value')
            return ('var', tok)
        raise LangError(f'"{tok}" was not expected here')


def number_tlv(text: str) -> TLV:
    if '.' in text:
        return make('Float', float(text))
    n = int(text)
    if -2 ** 31 <= n < 2 ** 31:
        return make('Int', n)
    return make('Long', n)


def plain(t: TLV) -> TLV:
    """*t* as a field with no name, as operators take their values."""
    return TLV(type_id=t.type_id, value=t.value)


def show(fields) -> str:
    return ', '.join(f'{value_of(t)[0]} {text_of(t)!r}' if value_of(t)[0] == 'Char'
                     else f'{value_of(t)[0]} {text_of(t)}' for t in fields) or '(nothing)'


# --- the interpreter ------------------------------------------------------

class Hub:
    """One agent's subscriptions, shared by every program and thread: each
    (mtype, subtype, channel) is registered with the router once, and its
    messages go to whoever is listening.  Asks of one mtype go one at a
    time, so each reply reaches the call that asked for it."""
    _hubs: Dict[int, 'Hub'] = {}

    @classmethod
    def of(cls, agent) -> 'Hub':
        h = cls._hubs.get(id(agent))
        if h is None:
            h = cls._hubs[id(agent)] = cls(agent)
        return h

    def __init__(self, agent):
        self.agent = agent
        self.lock = threading.Lock()
        self.subs: Dict[tuple, list] = {}
        self.ask_locks: Dict[int, threading.Lock] = {}

    def listen(self, mt: int, st: int, ch: int, fn):
        key = (mt, st, ch)
        with self.lock:
            fns = self.subs.get(key)
            new = fns is None
            if new:
                fns = self.subs[key] = []

                def deliver(msg, fns=fns):
                    for f in list(fns):
                        try:
                            f(msg)
                        except Exception:           # one listener's fault is its own
                            pass
                # U's own messages count too: a program may ask U to run another
                own = mt == getattr(self.agent, 'agent_mtype', None)
                self.agent.register(mtype=mt, subtype=st, callback=deliver, channel=ch,
                                    dont_send_self=not own)
            fns.append(fn)
        if new:
            time.sleep(0.3)                          # the subscription reaches the router
        return key, fn

    def unlisten(self, token) -> None:
        key, fn = token
        with self.lock:
            fns = self.subs.get(key, [])
            if fn in fns:
                fns.remove(fn)                       # the registration stays: cheap to keep

    def ask_lock(self, mt: int) -> threading.Lock:
        with self.lock:
            return self.ask_locks.setdefault(mt, threading.Lock())


# --- uses: the agents a program calls outside U ------------------------------

def program_uses(source: str) -> List[Tuple[str, str, int]]:
    """(agent, mode, line) for each agent named on a uses line:

        uses UmmCmd, Dialog            notify (the default): it does not run
                                       until they are running
        uses auto UmmCmd               start the agent if it is not running
        uses ignore Speaker            run anyway; no check

    Calls to these agents go on the external channel."""
    out, seen = [], {}
    for n, raw in enumerate(source.splitlines(), 1):
        text = strip_comment(raw).strip()
        if not (text == 'uses' or text.startswith('uses ') or text.startswith('uses\t')):
            continue
        m = re.match(r'uses\s+(?:(auto|notify|ignore)\s+)?(.+)$', text)
        if not m:
            raise LangError('uses names the agents: uses UmmCmd, Dialog '
                            '(or uses auto ..., uses ignore ...)', n)
        mode = m.group(1) or 'notify'
        for name in (x.strip() for x in m.group(2).split(',')):
            if not re.fullmatch(r'[A-Za-z_]\w*|\d+', name):
                raise LangError(f'uses: "{name}" is not an agent\'s name '
                                f'(names are separated by commas)', n)
            if name.lower() in seen:
                raise LangError(f'uses: {name} is already on line {seen[name.lower()]}', n)
            seen[name.lower()] = n
            out.append((name, mode, n))
    return out


def program_restart(source: str) -> Tuple[str, float]:
    """(mode, seconds) from the program's restart line:

        restart on-failure             run it again after an error
        restart on-failure 30          ... 30 seconds after
        restart always                 also when it ends by itself

    stop and Halt end it for good.  With no line, ('no', 0)."""
    found = None
    for n, raw in enumerate(source.splitlines(), 1):
        text = strip_comment(raw).strip()
        if not re.match(r'restart(\s|$)', text):
            continue
        m = re.fullmatch(r'restart\s+(\S+)(?:\s+(\d+(?:\.\d+)?))?', text)
        if not m or m.group(1) not in RESTART_MODES:
            raise LangError('restart is on-failure, always or no, and may give the '
                            'seconds to wait: restart on-failure 5', n)
        if found:
            raise LangError('a program has one restart line', n)
        secs = float(m.group(2)) if m.group(2) else RESTART_DELAY
        if secs < 1:
            raise LangError('restart waits at least 1 second', n)
        found = (m.group(1), secs)
    return found or ('no', 0.0)


def resolve_uses(uses: List[Tuple[str, str, int]]) -> List[Tuple[str, str, int, int]]:
    """(agent, mode, line, mtype) each: the mtype from the names files."""
    from umm.tools import send as sendtool
    out = []
    for name, mode, n in uses:
        try:
            mt = int(name) if name.isdigit() else sendtool._resolve_mtype(name)
        except ValueError:
            raise LangError(f'uses: there is no agent called {name}', n)
        out.append((name, mode, n, mt))
    return out


def running_mtypes(agent, timeout: float = 3.0) -> Optional[set]:
    """The mtypes of the agents attached to the router now (ListAgents),
    or None if it does not answer."""
    import json
    got: dict = {}
    ev = threading.Event()

    def on_list(msg):
        for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
            kind, v = value_of(t)
            if kind == 'Char':
                try:
                    got.update(json.loads(str(v).rstrip('\x00')))
                    ev.set()
                    return
                except ValueError:
                    pass

    hub = Hub.of(agent)
    token = hub.listen(1, 111, SERVICE_CHANNEL, on_list)
    try:
        agent.send(mtype=1, subtype=110, channel=SERVICE_CHANNEL)
        if not ev.wait(timeout):
            return None
    finally:
        hub.unlisten(token)
    return {a.get('mtype') for a in got.get('agents', []) if a.get('online', True)}


def start_agent(root: Path, name: str) -> Tuple[bool, str]:
    """runumm start for *name*'s agent: its [start] line in u.conf, else
    its name in lower case."""
    import subprocess
    rname = STARTS.get(name.lower(), name.lower())
    try:
        r = subprocess.run([sys.executable, str(root / 'umm_ctl.py'), 'start', rname],
                           cwd=str(root), capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f'runumm start {rname}: {e}'
    return r.returncode == 0, f'runumm start {rname}'


def check_uses(uses, running, starter, out=print, wait: float = 20.0) -> Optional[str]:
    """Before a program runs: the agents in its uses lines that are not
    running.  auto ones are started (starter(name) -> (ok, what)), and
    waited for.  Returns why it cannot run, or None.  running() is the
    set of mtypes attached now, or None if the router did not say."""
    need = [u for u in uses if u[1] != 'ignore']
    if not need:
        return None
    up = running()
    if up is None:
        out('could not ask the router which agents are running: not checked')
        return None
    missing = [u for u in need if u[3] not in up]
    tried = {}
    for name, mode, n, mt in missing:
        if mode == 'auto':
            ok, what = starter(name)
            tried[name] = (ok, what)
            out(f'{name} is not running: {what}' + ('' if ok else ' failed'))
    if tried:
        until = time.time() + wait
        while time.time() < until:
            up = running() or up
            if all(u[3] in up for u in missing if u[1] == 'auto'):
                break
            time.sleep(0.5)
    still = [u for u in missing if u[3] not in up]
    if not still:
        return None
    parts = []
    for name, mode, n, mt in still:
        if mode == 'auto':
            ok, what = tried.get(name, (False, ''))
            parts.append(f'{name} (mtype {mt}): {what} ' + ('started nothing it could see'
                                                           if ok else 'failed'))
        else:
            parts.append(f'{name} (mtype {mt})')
    first = min(u[2] for u in still)
    them = 'it' if len(still) == 1 else 'them'
    return (f'line {first}: needs {", ".join(parts)}, not running. '
            f'Start {them}, or write uses auto to have U start {them}')


class Interpreter:
    """Runs one program.  Its main body runs in the caller's thread; each
    on handler has a thread of its own, taking its messages in order, and
    each start block runs in a new thread.  Variables given a value in the
    main body are shared by every thread; one first given a value inside an
    on or start block belongs to that run of the block."""

    def __init__(self, agent, ops, convert, timeout=3.0, trace=False, out=print):
        self.agent, self.ops, self.convert = agent, ops, convert
        self.timeout, self.trace, self.out = timeout, trace, out
        self.lexer = Lexer(ops)
        self.env: Dict[str, TLV] = {}
        self.types: Dict[str, str] = {}
        self.glock = threading.RLock()               # the shared variables
        self.ids: set = set()                        # the numbers newid has given
        self.tl = threading.local()                  # this thread's own: locals, message
        self.messages: Dict[str, Tuple[int, int]] = {}
        self.internal = None      # INTERNAL's mtypes, found on first use
        self.uses: Dict[str, int] = {}               # uses: agent name (lower) -> mtype
        self.halted = threading.Event()
        self.error: Optional[LangError] = None
        self.handlers: list = []                     # (token, queue, thread)
        self.threads: List[threading.Thread] = []
        self.closing: Optional[Tuple[int, int]] = None   # the on halt block's lines
        self.cut = threading.Event()                 # its time is up
        self.final = False        # stop, Halt or U stopping: not to be run again
        self.restart: Tuple[str, float] = ('no', 0.0)   # its restart line
        self.restarting = False   # it is ending, and will be run again
        self._hub = None

    @property
    def hub(self) -> Hub:
        if self._hub is None:
            self._hub = Hub.of(self.agent)
        return self._hub

    def listen(self, mt: int, st: int, ch: int, fn):
        return self.hub.listen(mt, st, ch, fn)

    def unlisten(self, token) -> None:
        self.hub.unlisten(token)

    def ending(self) -> threading.Event:
        """What tells this thread to stop: the program's end or, in the on
        halt block, which runs after that, its own time limit."""
        return self.cut if getattr(self.tl, 'closing', False) else self.halted

    # messages
    def resolve(self, name: str) -> Tuple[int, int]:
        if name not in self.messages:
            from umm.tools import send as sendtool
            try:
                mt, st, _ = sendtool._parse_mtype_subtype(name)
            except ValueError as e:
                raise LangError(str(e))
            self.messages[name] = (mt, st)
        return self.messages[name]

    def call_channel(self, name: str, mt: int) -> Tuple[int, str]:
        """An agent call's channel: Internal for U's own agents, else External."""
        if self.internal is None:
            from umm.tools import send as sendtool
            self.internal = set()
            for a in INTERNAL:
                try:
                    self.internal.add(sendtool._resolve_mtype(a))
                except ValueError:
                    pass
        word = name.split(',')[0].strip()
        if word.lower() in self.uses or mt in self.uses.values():
            return CHANNELS['external'], 'external'
        if mt in self.internal or word.lower() in INTERNAL:
            return CHANNELS['internal'], 'internal'
        if self.uses or SETTINGS['uses'] == 'always':   # every outside agent is listed
            raise LangError(f'{word} is not in uses: add it (uses {word}) to call it')
        return CHANNELS['external'], 'external'

    def send(self, name: str, fields: List[TLV], channel: Optional[int] = None) -> None:
        mt, st = self.resolve(name)
        ch, kind = (channel, 'operator') if channel else self.call_channel(name, mt)
        if self.trace:
            self.out(f'  -> {name}  {show(fields)}  (ch {ch}, {kind})')
        self.agent.send(mtype=mt, subtype=st, tlvs=fields or None, channel=ch)

    def wait_for(self, name: str, mt: int, st: int) -> Optional[float]:
        """How long to wait for *name*'s answer: its line in u.conf's
        [waits], by name or by mtype,subtype, else the timeout."""
        for key in (name.lower(), f'{mt},{st}'):
            if key in WAITS:
                return WAITS[key]
        return self.timeout

    def ask(self, name: str, fields: List[TLV], channel: Optional[int] = None) -> List[TLV]:
        mt, st = self.resolve(name)
        ch, kind = (channel, 'operator') if channel else self.call_channel(name, mt)
        box: dict = {}
        ev = threading.Event()

        def on_reply(msg):
            # the answer: one subtype up, or Failed; on our channel or the app bus
            if 'r' not in box and msg.subtype in (st + 1, 100) and msg.channel in (ch, 1):
                box['r'] = (msg.subtype, decode_all(msg.tdata.value) if msg.tdata.value else [])
                ev.set()
        with self.hub.ask_lock(mt):
            token = self.listen(mt, 0, 0, on_reply)
            try:
                if self.trace:
                    self.out(f'  -> {name}  {show(fields)}  (ch {ch}, {kind})')
                self.agent.send(mtype=mt, subtype=st, tlvs=fields or None, channel=ch)
                limit = self.wait_for(name, mt, st)
                if limit is None:           # no limit: until it answers, or a halt
                    while not ev.wait(0.5) and not self.ending().is_set():
                        pass
                    ok = ev.is_set()
                else:
                    ok = ev.wait(limit)
            finally:
                self.unlisten(token)
        if not ok:
            if self.ending().is_set():
                raise Halt()
            raise LangError(f'nobody answered {name} within {limit:g} s: '
                            f'is its agent running?')
        sub, reply = box['r']
        if self.trace:
            self.out(f'  <- {show(reply)}' + ('' if sub == st + 1 else f'  (subtype {sub})'))
        if sub != st + 1:
            why = [text_of(t) for t in reply if t.meta == META_TEXT and value_of(t)[0] == 'Char']
            raise LangError(f'{name} refused: ' + (why[0] if why else show(reply)))
        return reply

    # variables: this thread's own first, then the shared ones
    def _own(self):
        return getattr(self.tl, 'locals', None)

    def lookup(self, name: str) -> Optional[TLV]:
        own = self._own()
        if own is not None and name in own[0]:
            return own[0][name]
        with self.glock:
            return self.env.get(name)

    def type_of(self, name: str) -> Optional[str]:
        own = self._own()
        if own is not None and name in own[1]:
            return own[1][name]
        with self.glock:
            return self.types.get(name)

    def store(self, name: str, tname: str, t: TLV) -> None:
        own = self._own()
        with self.glock:
            shared = name in self.types
        if own is not None and (name in own[1] or not shared):
            own[0][name], own[1][name] = t, tname
        else:
            with self.glock:
                self.env[name], self.types[name] = t, tname

    def new_id(self) -> int:
        """newid: a random whole number from 1 to 2147483647, never the same
        twice in a program, for a request id that no other sender is using
        (the command console picks its ids the same way)."""
        import secrets
        with self.glock:
            while True:
                n = secrets.randbelow(2 ** 31 - 1) + 1
                if n not in self.ids:
                    self.ids.add(n)
                    return n

    # values
    def value(self, node, want: Optional[str] = None) -> TLV:
        kind = node[0]
        if kind == 'lit':
            return node[1]
        if kind == 'restarting':
            return make('Bool', self.restarting)
        if kind == 'newid':
            return make('Int', self.new_id())
        if kind == 'var':
            t = self.lookup(node[1])
            if t is None:
                raise LangError(f'"{node[1]}" has no value yet: give it one with '
                                f'Type[{node[1]}] = ...')
            return t
        _, sym, left, right = node
        message = self.ops[sym][0]
        fields = [plain(self.value(left)), plain(self.value(right))]
        if want:
            fields.append(make('Char', want, META_WANT))
        reply = self.ask(message, fields, CHANNELS['operators'])
        if not reply:
            raise LangError(f'{message} sent back nothing')
        return reply[0]

    def as_type(self, t: TLV, tname: str) -> TLV:
        """*t* as a *tname*: the conversion message decides."""
        if value_of(t)[0] == tname:
            return t
        if not self.convert:
            raise LangError(f'a {value_of(t)[0]} is not a {tname}, and u.conf '
                            f'names no conversion message')
        reply = self.ask(self.convert, [plain(t), make('Char', tname, META_WANT)],
                         CHANNELS['operators'])
        if not reply or value_of(reply[0])[0] != tname:
            raise LangError(f'{self.convert} did not give a {tname}')
        return reply[0]

    def expression(self, text: str, want: Optional[str] = None) -> TLV:
        node = Parser(self.lexer.tokens(text), self.ops).whole()
        t = self.value(node, want)
        return self.as_type(t, want) if want else t

    def fields(self, text: str) -> List[TLV]:
        """A message's fields: values separated by commas, each perhaps
        starting Type or Type[name]."""
        toks = self.lexer.tokens(text)
        groups, cur, depth = [], [], 0
        for k, t in toks:
            if k == 'op' and t in '()':
                depth += 1 if t == '(' else -1
            if k == 'op' and t == ',' and depth == 0:
                groups.append(cur)
                cur = []
            else:
                cur.append((k, t))
        if cur or groups:
            groups.append(cur)
        out = []
        for g in groups:
            if not g:
                raise LangError('a field is missing between commas')
            tname, meta = None, 0
            if g[0][0] == 'typed':
                m = re.fullmatch(r'(\w+)(?:\[([^\]]*)\])?', g[0][1])
                tname = m.group(1)
                h = registry.get_by_name(tname)
                if h is None:
                    raise LangError(f'there is no type called {tname}')
                if m.group(2):
                    from umm.tools.send import _parse_meta_token
                    meta = _parse_meta_token(m.group(2), h.TYPE_ID)
                g = g[1:]
                if not g:
                    raise LangError(f'{tname}: its value is missing')
            node = Parser(g, self.ops).whole()
            t = self.value(node, tname)
            if tname:
                t = self.as_type(t, tname)
            out.append(TLV(type_id=t.type_id, value=t.value, meta=meta))
        return out

    # statements
    def assign(self, tname, name, rest) -> None:
        known = self.type_of(name)
        if tname is None:
            if known is None:
                raise LangError(f'"{name}" is new: give its type, as in Int[{name}] = ...')
            tname = known
        elif known is not None and known != tname:
            old = known
            raise LangError(f'"{name}" is already {"an" if old[0] in "AEIOU" else "a"} {old}')
        if name in KEYWORDS:
            raise LangError(f'"{name}" is a word of the language, not a name')
        m = re.match(r'ask\s+(\S+)\s*(.*)$', rest)
        if m:
            reply = self.ask(m.group(1), self.fields(m.group(2)))
            if not reply:
                raise LangError(f'{m.group(1)} sent back nothing to put in {name}')
            t = self.as_type(self.pick(reply, name), tname)
        else:
            t = self.expression(rest, tname)
        self.store(name, tname, plain(t))

    @staticmethod
    def pick(reply: List[TLV], name: str) -> TLV:
        """The reply's field named like the variable (Char[box] = ask ...
        takes the reply's box), else its first field."""
        from umm.tools import send as sendtool
        for t in reply:
            if t.meta and any(meta == t.meta and as_name(mname) == name for meta, mname
                              in sendtool.meta_registry.entries_for_type(t.type_id)):
                return t
        return reply[0]

    def condition(self, text: str, word: str) -> bool:
        t = self.expression(text)
        tname, v = value_of(t)
        if tname != 'Bool':
            raise LangError(f'{word} needs true or false, not {tname} {text_of(t)}')
        return bool(v)

    def statement(self, text: str) -> None:
        if text == 'uses' or text.startswith(('uses ', 'uses\t')):
            return                                   # read before the program ran
        if re.match(r'restart(\s|$)', text):
            return                                   # the same
        if text == 'stop':
            if not getattr(self.tl, 'closing', False):
                self.final = True
            self.halted.set()
            raise Halt()
        m = re.match(r'wait\s+(.+)$', text)
        if m:
            secs = value_of(self.expression(m.group(1), 'Float'))[1]
            if self.ending().wait(max(0.0, secs)):
                raise Halt()
            return
        m = re.match(r'reply(?:\s+(.*))?$', text)
        if m:
            msg = getattr(self.tl, 'msg', None)
            if msg is None:
                raise LangError('reply is only for an on block, to answer its message')
            fields = self.fields(m.group(1)) if m.group(1) else []
            if self.trace:
                self.out(f'  -> reply  {show(fields)}  (ch {msg.channel or 1})')
            self.agent.send(mtype=msg.mtype, subtype=msg.subtype + 1,
                            tlvs=fields or None, channel=msg.channel or 1)
            return
        m = re.match(r'(send|ask)\s+(\S+)\s*(.*)$', text)
        if m:
            fields = self.fields(m.group(3))
            if m.group(1) == 'send':
                self.send(m.group(2), fields)
            else:
                self.ask(m.group(2), fields)
            return
        m = re.match(r'(?:(?P<type>[A-Z]\w*)\[(?P<name>\w+)\]|(?P<var>\w+))\s*=(?!=)\s*(?P<rest>.+)$', text)
        if m:
            tname = m.group('type')
            if tname and registry.get_by_name(tname) is None:
                raise LangError(f'there is no type called {tname}')
            self.assign(tname, m.group('name') or m.group('var'), m.group('rest').strip())
            return
        raise LangError(f'cannot read "{text}"')

    # blocks
    def run(self, source: str) -> None:
        """Run the main body.  on handlers and start blocks it sets going
        go on after it; resident() says whether any are left."""
        self.env, self.types = {}, {}             # each program starts afresh
        self.uses = {name.lower(): mt for name, _, _, mt in resolve_uses(program_uses(source))}
        self.lines = [(n, strip_comment(l).strip())
                      for n, l in enumerate(source.splitlines(), 1)]
        self.lines = [(n, l) for n, l in self.lines if l]
        try:
            self.block(0, len(self.lines))
        except Halt:
            pass
        except LangError:
            self.halt()
            raise
        if self.error:
            raise self.error

    def resident(self) -> bool:
        """Whether the program goes on after its main body: an on handler, or
        a start block still running, and it has not been stopped."""
        if self.halted.is_set():
            return False
        return bool(self.handlers) or any(t.is_alive() for t in self.threads)

    def wait_done(self) -> None:
        """Wait until the program has ended: stopped, halted, an error, or
        no handlers and every start block finished."""
        while not self.halted.wait(0.2):
            if not self.handlers and not any(t.is_alive() for t in self.threads):
                break
        self.halt()

    def halt(self) -> None:
        """End the program: its handlers stop listening, its threads unwind."""
        self.halted.set()
        for token, q, t in self.handlers:
            try:
                self.unlisten(token)
            except Exception:
                pass
            q.put(None)
            self.threads.append(t)               # for finish() to wait for
        self.handlers = []

    def finish(self) -> None:
        """The program has ended, however it did: run its on halt block, once
        its other threads have stopped, so that nothing they were half way
        through comes after it.  For whoever runs the program to call."""
        self.halt()
        block, self.closing = self.closing, None
        if block is None:
            return
        until = time.monotonic() + self.timeout + 1
        for t in self.threads:
            if t is not threading.current_thread():
                t.join(max(0.0, until - time.monotonic()))

        def body():
            self.tl.closing = True
            self._thread_body(*block, ({}, {}))
        t = threading.Thread(target=body, daemon=True, name='U on halt')
        t.start()
        t.join(CLOSING)
        if t.is_alive():
            self.cut.set()
            self.fail(LangError(f'on halt took more than {CLOSING:g} s', self.lines[block[0] - 1][0]))

    def fail(self, e: LangError) -> None:
        """An error in a handler or start block ends the whole program."""
        if self.error is None:
            self.error = e
        self.halt()

    def _thread_body(self, start: int, stop: int, own, msg=None) -> None:
        self.tl.locals, self.tl.msg = own, msg
        try:
            self.block(start, stop)
        except Halt:
            pass
        except LangError as e:
            self.fail(e)
        except Exception as e:                          # never a silent death
            self.fail(LangError(f'{type(e).__name__}: {e}'))

    def bind(self, msg) -> tuple:
        """A message's fields as variables for its on block: field1,
        field2, ... and each by its field name, if it has one."""
        from umm.tools import send as sendtool
        values, types = {}, {}
        fields = decode_all(msg.tdata.value) if msg.tdata.value else []
        for k, t in enumerate(fields, 1):
            tname = value_of(t)[0]
            values[f'field{k}'], types[f'field{k}'] = plain(t), tname
            if t.meta:
                for meta, mname in sendtool.meta_registry.entries_for_type(t.type_id):
                    mname = as_name(mname)
                    if meta == t.meta and re.fullmatch(r'[A-Za-z_]\w*', mname) \
                            and mname not in KEYWORDS and mname not in values:
                        values[mname], types[mname] = plain(t), tname
                        break
        return values, types

    def add_handler(self, text: str, start: int, stop: int) -> None:
        if getattr(self.tl, 'closing', False):
            raise LangError('on is not for an on halt block: the program is ending')
        if re.fullmatch(r'on\s+halt', text):
            if self.closing is not None:
                raise LangError('a program has one on halt block')
            self.closing = (start, stop)
            return
        m = re.match(r'on\s+(\S+?)(?:\s+channel\s+(\d+))?\s*$', text)
        if not m:
            raise LangError('on needs a message, as in: on Relay,Changed  (or ... channel 8)')
        name, ch = m.group(1), int(m.group(2) or 0)
        mt, st = self.resolve(name)
        if not 0 <= ch <= 255:
            raise LangError('a channel is 1 to 255 (0: any)')
        import queue
        q: 'queue.Queue' = queue.Queue()

        def worker():
            while True:
                msg = q.get()
                if msg is None or self.halted.is_set():
                    return
                if self.trace:
                    self.out(f'  <= {name}  {show(decode_all(msg.tdata.value) if msg.tdata.value else [])}'
                             f'  (ch {msg.channel})')
                self._thread_body(start, stop, self.bind(msg), msg)
                if self.halted.is_set():
                    return
        t = threading.Thread(target=worker, daemon=True, name=f'U on {name}')
        t.start()
        token = self.listen(mt, st, ch, q.put)
        self.handlers.append((token, q, t))

    def start_block(self, start: int, stop: int) -> None:
        if getattr(self.tl, 'closing', False):
            raise LangError('start is not for an on halt block: the program is ending')
        own = self._own()
        copy = ({}, {}) if own is None else (dict(own[0]), dict(own[1]))
        t = threading.Thread(target=self._thread_body, daemon=True, name='U start',
                             args=(start, stop, copy, getattr(self.tl, 'msg', None)))
        self.threads.append(t)
        t.start()

    def matching(self, i: int) -> Tuple[List[int], int]:
        """For the block opened at line *i*: its elif and else lines, and its end."""
        depth, middles = 0, []
        for j in range(i + 1, len(self.lines)):
            word = self.lines[j][1].split()[0]
            if word in OPENERS:
                depth += 1
            elif word == 'end':
                if depth == 0:
                    return middles, j
                depth -= 1
            elif word in ('else', 'elif') and depth == 0:
                middles.append(j)
        raise LangError(f'"{self.lines[i][1].split()[0]}" has no end', self.lines[i][0])

    def block(self, start: int, stop: int) -> None:
        i = start
        while i < stop:
            if self.ending().is_set():
                raise Halt()
            n, text = self.lines[i]
            word = text.split()[0]
            try:
                if word in OPENERS:
                    middles, end = self.matching(i)
                    rest = text[len(word):].strip()
                    if word != 'if' and middles:
                        raise LangError(f'{word} has no {self.lines[middles[0]][1].split()[0]}',
                                        self.lines[middles[0]][0])
                    if word == 'if':
                        heads = [i] + middles
                        for k, h in enumerate(heads):          # its shape, before it runs
                            hn, htext = self.lines[h]
                            if htext.split()[0] == 'else':
                                if k != len(heads) - 1:
                                    raise LangError('else must come last, after any elif', hn)
                                if htext != 'else':
                                    raise LangError('else takes nothing after it: use elif', hn)
                        for k, h in enumerate(heads):
                            hn, htext = self.lines[h]
                            hword = htext.split()[0]
                            nxt = heads[k + 1] if k + 1 < len(heads) else end
                            try:
                                go = hword == 'else' or \
                                    self.condition(htext[len(hword):].strip(), hword)
                            except LangError as e:
                                e.line = e.line or hn
                                raise
                            if go:
                                self.block(h + 1, nxt)
                                break
                    elif word == 'while':
                        while self.condition(rest, 'while'):
                            self.block(i + 1, end)
                            if self.ending().is_set():
                                raise Halt()
                    elif word == 'on':
                        self.add_handler(text, i + 1, end)
                    else:
                        if rest:
                            raise LangError('start takes nothing after it')
                        self.start_block(i + 1, end)
                    i = end + 1
                    continue
                if word in ('else', 'elif', 'end'):
                    raise LangError(f'"{word}" with no if, while, on or start before it')
                self.statement(text)
            except LangError as e:
                if not e.line:
                    e.line = n
                raise
            i += 1


def as_name(field: str) -> str:
    """A field name as a U name: game-status is game_status."""
    return field.replace('-', '_')


def find_program(name: str, root: Path) -> Path:
    """The program *name* names, which must be in one of DIRECTORIES:
    a path, or a bare name (sums, sums.u) looked for in each in turn."""
    dirs = [(Path(d) if Path(d).is_absolute() else root / d).resolve() for d in DIRECTORIES]
    if not dirs:
        raise LangError('u.conf lists no [directories] to run programs from')
    where = ', '.join(DIRECTORIES)
    given = Path(name).expanduser()
    tries = []
    if given.is_absolute() or len(given.parts) > 1:
        tries = [given if given.is_absolute() else root / given]
    else:
        tries = [d / n for d in dirs for n in (name, name + '.u')]
    for t in tries:
        for cand in (t, t.with_name(t.name + '.u')):
            cand = cand.resolve()
            if cand.is_file():
                if not any(cand == d or d in cand.parents for d in dirs):
                    raise LangError(f'{name} is not in a folder U may run programs from ({where})')
                return cand
    raise LangError(f'no program called {name} in {where}')


def shown_name(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root.resolve()))
    except ValueError:
        return str(path)


ST_STARTED, ST_FINISHED, ST_STOPPED, ST_TRACE, ST_WATCHING = 101, 102, 103, 104, 105
ST_RESTARTING = 106
ST_RUN, ST_HALT, ST_STATUS, ST_AT_START = 111, 113, 115, 117
META_AT_START, META_RESTARTING, META_DELAY, META_RUN = 600007, 600008, 600009, 600010
META_FILE, META_TRACE, META_WAITING, META_WATCHING = 1131, 600004, 600005, 600006  # file: the standard one (project.conf)


def capability(mtype: int, name: str):
    """What the interpreter answers and sends, for the console's agents page:
    its forms for Run, Halt and Status, and its list of messages."""
    from umm.capability import SubtypeSpec, TLVSpec, make_capability
    char, boolean, integer = (registry.get_by_name(t).TYPE_ID for t in ('Char', 'Bool', 'Int'))
    file_ = TLVSpec(char, 'file', 'A program: its name (hello, or hello.u), looked for in the '
                    'folders u.conf lists, or a path inside one of them.', meta=META_FILE,
                    default='hello')
    more = TLVSpec(char, 'file', 'Another program, run after the one before.', required=False,
                   repeated=True, meta=META_FILE)
    files = TLVSpec(char, 'file', 'A program.', repeated=True, meta=META_FILE)
    why = TLVSpec(char, 'text', 'The line and why.', meta=META_TEXT)
    return make_capability(
        what='U', instance=name, mtype=mtype,
        description="U's interpreter: runs programs written in U, the language prototype "
                    "(examples/u), sent to it with Run, one after another. A program that "
                    "watches for messages goes on until Halt.",
        subtypes=[
            SubtypeSpec(ST_RUN, 'Run', 'Run programs, queued one after another.', 'in',
                        input_tlvs=[file_, more,
                                    TLVSpec(boolean, 'trace', 'Send a Trace line for every '
                                            'message and reply.', required=False,
                                            meta=META_TRACE, default='false')],
                        response_subtype=ST_RUN + 1),
            SubtypeSpec(ST_RUN + 1, 'Queued', 'The programs are queued.', 'out',
                        output_tlvs=[files, TLVSpec(integer, 'waiting', 'Programs waiting to run.',
                                                    meta=META_WAITING)],
                        responds_to=ST_RUN),
            SubtypeSpec(ST_HALT, 'Halt', 'End a program that is running or watching.', 'in',
                        input_tlvs=[TLVSpec(char, 'file', 'The program to end.', repeated=True,
                                            meta=META_FILE, default='monitor')],
                        response_subtype=ST_HALT + 1),
            SubtypeSpec(ST_HALT + 1, 'Halted', 'The programs ended.', 'out',
                        output_tlvs=[files], responds_to=ST_HALT),
            SubtypeSpec(ST_STATUS, 'Status', 'What is running, waiting and watching.', 'in',
                        response_subtype=ST_STATUS + 1),
            SubtypeSpec(ST_STATUS + 1, 'StatusIs', 'What is running, waiting and watching.', 'out',
                        output_tlvs=[TLVSpec(char, 'file', 'Running now (empty: nothing).',
                                             meta=META_FILE),
                                     TLVSpec(integer, 'waiting', 'Waiting to run.', meta=META_WAITING),
                                     TLVSpec(char, 'watching', 'Each watching program.',
                                             required=False, repeated=True, meta=META_WATCHING),
                                     TLVSpec(char, 'restarting', 'Each ended program that is '
                                             'about to be run again.', required=False,
                                             repeated=True, meta=META_RESTARTING),
                                     TLVSpec(char, 'at-start', 'Each program run whenever U '
                                             'starts.', required=False, repeated=True,
                                             meta=META_AT_START)],
                        responds_to=ST_STATUS),
            SubtypeSpec(ST_AT_START, 'AtStart', 'The programs to run whenever U starts: the '
                        'whole list. For a startup message; sent by hand, it is forgotten when '
                        'U stops.', 'in',
                        input_tlvs=[TLVSpec(char, 'file', 'A program.', required=False,
                                            repeated=True, meta=META_FILE),
                                    TLVSpec(boolean, 'run', 'false: note them, and run nothing '
                                            'now.', required=False, meta=META_RUN)],
                        response_subtype=ST_AT_START + 1),
            SubtypeSpec(ST_AT_START + 1, 'AtStartIs', 'The programs run whenever U starts.',
                        'out', output_tlvs=[files], responds_to=ST_AT_START),
            SubtypeSpec(100, 'Failed', 'A Run or Halt refused; nothing was done.', 'out',
                        output_tlvs=[TLVSpec(char, 'call', 'Run or Halt.', meta=600002),
                                     TLVSpec(char, 'text', 'Why.', meta=META_TEXT)]),
            SubtypeSpec(ST_STARTED, 'Started', 'A program has started (channel 60).', 'out',
                        output_tlvs=[files]),
            SubtypeSpec(ST_FINISHED, 'Finished', 'A program has finished (channel 60).', 'out',
                        output_tlvs=[files]),
            SubtypeSpec(ST_STOPPED, 'Stopped', 'A program stopped on an error (channel 60).',
                        'out', output_tlvs=[files, why]),
            SubtypeSpec(ST_RESTARTING, 'Restarting', 'A program has ended, and will be run '
                        'again: it has a restart line (channel 60).', 'out',
                        output_tlvs=[files, why, TLVSpec(integer, 'delay', 'In how many '
                                                         'seconds.', meta=META_DELAY)]),
            SubtypeSpec(ST_TRACE, 'Trace', 'A message or reply, when Run asked for trace '
                        '(channel 60).', 'out',
                        output_tlvs=[files, TLVSpec(char, 'text', 'The message or reply.',
                                                    meta=META_TEXT)]),
            SubtypeSpec(ST_WATCHING, 'Watching', 'A program has finished its main body and '
                        'goes on watching for messages (channel 60).', 'out',
                        output_tlvs=[files]),
        ],
        author='Philip Braham',
    )


def main(argv=None) -> int:
    """Run as an agent: each Run (111) queues one or more programs, which
    run one after another; Started, Finished and Stopped go on the
    interpreter's channel."""
    import queue
    import signal
    from umm.agent import UMMAgent
    from umm.cli import standard_parser, parse_standard, apply_permanent
    from umm.tools import send as sendtool

    p = standard_parser('U: runs programs written in the UMM language prototype, '
                        'sent to it with Run', default_type=6030, default_name='U')
    p.add_argument('--project', action='append', default=[],
                   help='another names file, for the messages programs send')
    args = parse_standard(p, argv)
    root = HERE.parents[1]
    try:
        ops, convert = load_operators(HERE / 'u.conf')
    except (OSError, LangError) as e:
        print(f'[U] {e}', file=sys.stderr, flush=True)
        return 2
    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    if not agent.connect():
        print(f'[U] cannot reach the router on port {args.port}', file=sys.stderr, flush=True)
        return 2
    sendtool._setup_names(agent, projects=[str(HERE / 'names.conf'), *args.project])
    ch = CHANNELS['interpreter']
    work: 'queue.Queue' = queue.Queue()
    state = {'running': '', 'interp': None, 'closing': False, 'at_start': [], 'booted': False}

    def announce(st, *fields):
        agent.send(mtype=args.type, subtype=st, channel=ch, tlvs=list(fields) or None)

    watching: Dict[str, Interpreter] = {}           # programs still running after their main body

    pending: Dict[str, threading.Timer] = {}        # ended, and to be run again soon
    failures: Dict[str, List[float]] = {}           # when each was last restarted for an error

    def restart_in(name, restart, failed) -> Tuple[Optional[float], str]:
        """The seconds until an ended program is run again, or None; and what
        to add to why, when it is given up."""
        mode, secs = restart
        if state['closing'] or mode == 'no' or (mode == 'on-failure' and not failed):
            return None, ''
        if failed:
            most, within = RESTART_LIMIT
            now = time.monotonic()
            recent = [t for t in failures.get(name, []) if now - t < within]
            if len(recent) >= most:
                failures.pop(name, None)
                return None, f'; given up after {most} restarts in a minute'
            failures[name] = recent + [now]
        return secs, ''

    def run_again(path, trace, name, fname, why, secs):
        def due():
            if pending.get(name) is timer and not state['closing']:
                work.put((path, trace))
                pending.pop(name, None)
        timer = threading.Timer(secs, due)
        timer.daemon = True
        print(f'[U] {name} {why}; it runs again in {secs:g} s', flush=True)
        announce(ST_RESTARTING, fname, make('Char', why, META_TEXT),
                 make('Int', round(secs), META_DELAY))
        pending[name] = timer
        timer.start()

    def ended(interp, name, fname, path):
        e = interp.error
        secs, more = (None, '') if interp.final else restart_in(name, interp.restart, e is not None)
        interp.restarting = secs is not None
        interp.finish()                             # its on halt block
        if secs is not None and not interp.final:   # (not halted meanwhile)
            run_again(path, interp.trace, name, fname,
                      f'stopped, line {e.line}: {e}' if e else 'finished', secs)
            watching.pop(name, None)
            return
        watching.pop(name, None)
        if interp.error:
            e = interp.error
            why = f'line {e.line}: {e}{more}'
            print(f'[U] {name} stopped, {why}', flush=True)
            announce(ST_STOPPED, fname, make('Char', why, META_TEXT))
        else:
            announce(ST_FINISHED, fname)
            print(f'[U] {name} finished', flush=True)

    def watch(interp, name, fname, path):
        interp.wait_done()
        ended(interp, name, fname, path)

    def worker():
        while True:
            path, trace = work.get()
            name = shown_name(path, root)
            fname = make('Char', name, META_FILE)
            interp = Interpreter(agent, ops, convert, SETTINGS['timeout'], trace)
            interp.out = lambda text, fname=fname: (
                print(f'[U] {text}', flush=True),
                announce(ST_TRACE, fname, make('Char', text, META_TEXT)))
            state['running'], state['interp'] = name, interp
            restart = ('no', 0.0)
            try:
                source = path.read_text(encoding='utf-8')
                restart = interp.restart = program_restart(source)
                why = check_uses(resolve_uses(program_uses(source)),
                                 lambda: running_mtypes(agent), lambda n: start_agent(root, n),
                                 out=lambda t: print(f'[U] {name}: {t}', flush=True))
            except (LangError, OSError) as e:
                why = f'line {getattr(e, "line", 0)}: {e}'
            if name in watching:                    # queued twice at once
                why, restart = 'it is already running', ('no', 0.0)
            if why:
                secs, more = (None, '') if interp.final else restart_in(name, restart, True)
                if secs is not None:
                    run_again(path, trace, name, fname, f'not run, {why}', secs)
                    state['running'], state['interp'] = '', None
                    continue
                why += more
                print(f'[U] {name} not run, {why}', flush=True)
                announce(ST_STOPPED, fname, make('Char', why, META_TEXT))
                state['running'], state['interp'] = '', None
                work.task_done()
                continue
            print(f'[U] running {name}', flush=True)
            announce(ST_STARTED, fname)
            try:
                interp.run(source)
                if interp.resident():
                    watching[name] = interp
                    print(f'[U] {name} is watching for messages', flush=True)
                    announce(ST_WATCHING, fname)
                    threading.Thread(target=watch, args=(interp, name, fname, path),
                                     daemon=True, name=f'U {name}').start()
                else:
                    interp.halt()
                    ended(interp, name, fname, path)
            except LangError as e:
                interp.fail(e)
                ended(interp, name, fname, path)
            except OSError as e:
                interp.fail(LangError(str(e)))
                ended(interp, name, fname, path)
            except Exception as e:                      # never let the worker die
                interp.fail(LangError(f'{type(e).__name__}: {e}'))
                ended(interp, name, fname, path)
            state['running'], state['interp'] = '', None
            work.task_done()

    async def failed(msg, call, why):
        await agent.asend(mtype=args.type, subtype=100, channel=msg.channel or 1,
                          tlvs=[make('Char', call, 600002), make('Char', why, META_TEXT)])

    async def on_run(msg):
        fields = decode_all(msg.tdata.value) if msg.tdata.value else []
        names = [value_of(t)[1] for t in fields if value_of(t)[0] == 'Char']
        trace = any(value_of(t) == ('Bool', True) for t in fields if t.meta == META_TRACE)
        if not names:
            await failed(msg, 'Run', 'give the programs to run, as Char[file] fields')
            return
        try:
            paths = [find_program(n, root) for n in names]
        except LangError as e:
            await failed(msg, 'Run', str(e))           # nothing is queued
            return
        twice = [n for n in (shown_name(x, root) for x in paths)
                 if n in watching or n == state['running']]
        if twice:                                   # two of one could not both be halted
            await failed(msg, 'Run', f'{", ".join(twice)} is already running: halt it first')
            return
        for n in (shown_name(x, root) for x in paths):   # run by hand: a fresh start
            failures.pop(n, None)
            timer = pending.pop(n, None)
            if timer:
                timer.cancel()
        # Queued first, so the sender knows its programs before they start
        await agent.asend(mtype=args.type, subtype=ST_RUN + 1, channel=msg.channel or 1,
                          tlvs=[make('Char', shown_name(x, root), META_FILE) for x in paths]
                          + [make('Int', work.qsize() + len(paths), META_WAITING)])
        for path in paths:
            work.put((path, trace))

    async def on_status(msg):
        await agent.asend(mtype=args.type, subtype=ST_STATUS + 1, channel=msg.channel or 1,
                          tlvs=[make('Char', state['running'], META_FILE),
                                make('Int', work.qsize(), META_WAITING)]
                          + [make('Char', n, META_WATCHING) for n in sorted(watching)]
                          + [make('Char', n, META_RESTARTING) for n in sorted(pending)]
                          + [make('Char', n, META_AT_START) for n in state['at_start']])

    def boot(paths):
        """Run the AtStart programs, once the agents behind the operators are
        there: at UMM's start, U may well be running before them."""
        need = {}
        for message in [*(m for m, _ in ops.values()), convert]:
            who = (message or '').split(',')[0]
            try:
                need[sendtool._resolve_mtype(who)] = who
            except ValueError:
                pass
        need.pop('', None)
        began, asked = time.monotonic(), False
        while time.monotonic() - began < 30 and not state['closing']:
            up = running_mtypes(agent)
            missing = [who for mt, who in need.items() if up is not None and mt not in up]
            if up is not None and not missing:
                break
            if missing and not asked and time.monotonic() - began > 5:
                asked = True
                for who in missing:
                    print(f'[U] {who} is not running: {start_agent(root, who)[1]}', flush=True)
            time.sleep(0.5)
        for path in paths:
            name = shown_name(path, root)
            if not state['closing'] and name not in watching and name not in pending \
                    and name != state['running']:
                work.put((path, False))

    async def on_at_start(msg):
        fields = decode_all(msg.tdata.value) if msg.tdata.value else []
        paths, names = [], []
        for n in (value_of(t)[1] for t in fields if value_of(t)[0] == 'Char'):
            try:
                path = find_program(n, root)
                n = shown_name(path, root)
                if n not in names:
                    paths.append(path)
            except LangError as e:                  # the others still run
                print(f'[U] at start: {e}', flush=True)
            if n not in names:
                names.append(n)
        state['at_start'] = names
        await agent.asend(mtype=args.type, subtype=ST_AT_START + 1, channel=msg.channel or 1,
                          tlvs=[make('Char', n, META_FILE) for n in names] or None)
        first, state['booted'] = not state['booted'], True
        # once only: startup messages come again if U loses the router and
        # finds it, and what has been halted since should stay so
        if first and paths and not any(value_of(t) == ('Bool', False) for t in fields):
            threading.Thread(target=boot, args=(paths,), daemon=True, name='U-at-start').start()

    async def on_halt(msg):
        fields = decode_all(msg.tdata.value) if msg.tdata.value else []
        names = [value_of(t)[1] for t in fields if value_of(t)[0] == 'Char']
        if not names:
            await failed(msg, 'Halt', 'give the programs to halt, as Char[file] fields')
            return
        halted = []
        for n in names:
            try:
                key = shown_name(find_program(n, root), root)
            except LangError:
                key = n
            interp = watching.get(key) or (state['interp'] if state['running'] == key else None)
            if interp is not None:
                interp.final = True
                interp.halt()                           # it ends, and says Finished
            timer = pending.pop(key, None)              # waiting to be run again
            if timer:
                timer.cancel()
            with work.mutex:                            # or waiting its turn
                queued = [w for w in work.queue if shown_name(w[0], root) == key]
                for w in queued:
                    work.queue.remove(w)
            if interp is None and (timer or queued):
                announce(ST_FINISHED, make('Char', key, META_FILE))
                print(f'[U] {key} halted before it ran again' if timer
                      else f'[U] {key} halted before it ran', flush=True)
            if interp is not None or timer or queued:
                failures.pop(key, None)
                halted.append(key)
        if not halted:
            await failed(msg, 'Halt', 'none of those programs is running: ' + ', '.join(names))
            return
        await agent.asend(mtype=args.type, subtype=ST_HALT + 1, channel=msg.channel or 1,
                          tlvs=[make('Char', n, META_FILE) for n in halted])

    def close():
        # the programs still running end first, with their on halt blocks
        # (from a thread: the main one has messages to deliver meanwhile)
        state['closing'] = True                     # nothing new starts
        with work.mutex:
            work.queue.clear()
        left = [i for i in (*watching.values(), state['interp']) if i is not None]
        for i in left:
            i.final = True
            i.halt()
        until = time.monotonic() + STOPPING
        while (watching or state['interp']) and time.monotonic() < until:
            time.sleep(0.05)
        try:
            agent.disconnect()
        finally:
            os._exit(0)

    def stop(*_):
        threading.Thread(target=close, daemon=True, name='U-stop').start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    threading.Thread(target=worker, daemon=True, name='U-programs').start()
    for st, fn in ((ST_RUN, on_run), (ST_STATUS, on_status), (ST_HALT, on_halt),
                   (ST_AT_START, on_at_start)):     # from U's own programs as well
        agent.register(mtype=args.type, subtype=st, callback=fn, channel=0, dont_send_self=False)
    from umm.capability import register_capability_handler
    register_capability_handler(agent, capability(args.type, args.name))
    print(f'[U] {args.name} (mtype {args.type}): ready; programs from '
          f'{", ".join(DIRECTORIES)}', flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        agent.disconnect()
    return 0


if __name__ == '__main__':
    sys.exit(main())
