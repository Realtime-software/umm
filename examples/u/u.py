#!/usr/bin/env python3
"""
examples/u/u.py
===============
U, a first prototype of UMM as a language: an interpreter that is itself a
UMM agent.  Built for flexibility, not speed: every value is a TLV, even
inside the interpreter, and every operator is a message to an agent.

    python3 examples/u/u.py examples/u/hello.u
    python3 examples/u/u.py examples/u/sums.u --trace

What a program can say:

    # a comment
    Char[greeting] = "Hello world"         a variable: a TLV with a type and a name
    send Display,Show greeting             a message, with nothing back
    Float[n] = ask NumberWords,ToNumber Char "fifteen"
                                           a message, waiting for its reply
    Int[c] = a + b * 4                     operators are messages (operators.conf)
    c = c + 1                              a variable keeps its type
    if c > 10  ...  else  ...  end
    while n < 6  ...  end

A message's fields are separated by commas, and each may start with a type
and a field name to give it, as in the send tool: Char[text] greeting.

Operators come from operators.conf: each is a message, and the agent that
answers decides what it means for the types it is given.  The whole of an
assignment's expression is asked for the variable's type (Char[want]); a
value of another type is passed to the conversion message.  The
interpreter itself never adds, compares or converts anything.
"""

from __future__ import annotations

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

KEYWORDS = {'send', 'ask', 'if', 'else', 'end', 'while', 'true', 'false'}


class LangError(Exception):
    """A program that cannot go on; str() says why."""

    def __init__(self, text: str, line: int = 0):
        super().__init__(text)
        self.line = line


# --- the operators file ---------------------------------------------------

CHANNELS = {'interpreter': 60, 'operators': 61, 'internal': 62, 'external': 1}
INTERNAL = set()          # U's own agents, by name or mtype: calls to them are Internal


def load_operators(path: Path) -> Tuple[Dict[str, Tuple[str, int]], Optional[str]]:
    """{symbol: (message, precedence)} and the conversion message; the
    [channels] section updates CHANNELS and [agents] fills INTERNAL."""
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

class Interpreter:
    def __init__(self, agent, ops, convert, timeout=3.0, trace=False, out=print):
        self.agent, self.ops, self.convert = agent, ops, convert
        self.timeout, self.trace, self.out = timeout, trace, out
        self.lexer = Lexer(ops)
        self.env: Dict[str, TLV] = {}
        self.types: Dict[str, str] = {}
        self.listening = set()
        self.messages: Dict[str, Tuple[int, int]] = {}
        self.expect = None
        self.got = None
        self.event = threading.Event()
        self.internal = None      # INTERNAL's mtypes, found on first use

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

    def on_reply(self, msg):
        exp = self.expect
        if exp and msg.mtype == exp[0] and msg.subtype != exp[1] \
                and msg.channel in (exp[2], 1):     # 1: agents that always answer there
            self.got = (msg.subtype, decode_all(msg.tdata.value) if msg.tdata.value else [])
            self.event.set()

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
        if mt in self.internal or name.split(',')[0].strip().lower() in INTERNAL:
            return CHANNELS['internal'], 'internal'
        return CHANNELS['external'], 'external'

    def send(self, name: str, fields: List[TLV], channel: Optional[int] = None) -> None:
        mt, st = self.resolve(name)
        ch, kind = (channel, 'operator') if channel else self.call_channel(name, mt)
        if self.trace:
            self.out(f'  -> {name}  {show(fields)}  (ch {ch}, {kind})')
        self.agent.send(mtype=mt, subtype=st, tlvs=fields or None, channel=ch)

    def ask(self, name: str, fields: List[TLV], channel: Optional[int] = None) -> List[TLV]:
        mt, st = self.resolve(name)
        ch, kind = (channel, 'operator') if channel else self.call_channel(name, mt)
        if mt not in self.listening:
            self.agent.register(mtype=mt, subtype=0, callback=self.on_reply, channel=0)
            self.listening.add(mt)
            time.sleep(0.3)                      # the subscription reaches the router
        self.event.clear()
        self.got = None
        self.expect = (mt, st, ch)
        if self.trace:
            self.out(f'  -> {name}  {show(fields)}  (ch {ch}, {kind})')
        self.agent.send(mtype=mt, subtype=st, tlvs=fields or None, channel=ch)
        ok = self.event.wait(self.timeout)
        self.expect = None
        if not ok:
            raise LangError(f'nobody answered {name} within {self.timeout:g} s: '
                            f'is its agent running?')
        sub, reply = self.got
        if self.trace:
            self.out(f'  <- {show(reply)}' + ('' if sub == st + 1 else f'  (subtype {sub})'))
        if sub != st + 1:
            why = [text_of(t) for t in reply if t.meta == META_TEXT and value_of(t)[0] == 'Char']
            raise LangError(f'{name} refused: ' + (why[0] if why else show(reply)))
        return reply

    # values
    def value(self, node, want: Optional[str] = None) -> TLV:
        kind = node[0]
        if kind == 'lit':
            return node[1]
        if kind == 'var':
            if node[1] not in self.env:
                raise LangError(f'"{node[1]}" has no value yet: give it one with '
                                f'Type[{node[1]}] = ...')
            return self.env[node[1]]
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
            raise LangError(f'a {value_of(t)[0]} is not a {tname}, and operators.conf '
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
        if tname is None:
            if name not in self.types:
                raise LangError(f'"{name}" is new: give its type, as in Int[{name}] = ...')
            tname = self.types[name]
        elif name in self.types and self.types[name] != tname:
            old = self.types[name]
            raise LangError(f'"{name}" is already {"an" if old[0] in "AEIOU" else "a"} {old}')
        if name in KEYWORDS:
            raise LangError(f'"{name}" is a word of the language, not a name')
        m = re.match(r'ask\s+(\S+)\s*(.*)$', rest)
        if m:
            reply = self.ask(m.group(1), self.fields(m.group(2)))
            if not reply:
                raise LangError(f'{m.group(1)} sent back nothing to put in {name}')
            t = self.as_type(reply[0], tname)
        else:
            t = self.expression(rest, tname)
        self.types[name] = tname
        self.env[name] = plain(t)

    def condition(self, text: str, word: str) -> bool:
        t = self.expression(text)
        tname, v = value_of(t)
        if tname != 'Bool':
            raise LangError(f'{word} needs true or false, not {tname} {text_of(t)}')
        return bool(v)

    def statement(self, text: str) -> None:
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
        self.lines = [(n, strip_comment(l).strip())
                      for n, l in enumerate(source.splitlines(), 1)]
        self.lines = [(n, l) for n, l in self.lines if l]
        self.block(0, len(self.lines))

    def matching(self, i: int) -> Tuple[Optional[int], int]:
        """For the if or while at line *i*: its else (or None) and its end."""
        depth, other = 0, None
        for j in range(i + 1, len(self.lines)):
            word = self.lines[j][1].split()[0]
            if word in ('if', 'while'):
                depth += 1
            elif word == 'end':
                if depth == 0:
                    return other, j
                depth -= 1
            elif word == 'else' and depth == 0:
                other = j
        raise LangError(f'"{self.lines[i][1].split()[0]}" has no end', self.lines[i][0])

    def block(self, start: int, stop: int) -> None:
        i = start
        while i < stop:
            n, text = self.lines[i]
            word = text.split()[0]
            try:
                if word in ('if', 'while'):
                    other, end = self.matching(i)
                    cond = text[len(word):].strip()
                    if word == 'if':
                        if self.condition(cond, 'if'):
                            self.block(i + 1, other if other is not None else end)
                        elif other is not None:
                            self.block(other + 1, end)
                    else:
                        if other is not None:
                            raise LangError('while has no else', self.lines[other][0])
                        while self.condition(cond, 'while'):
                            self.block(i + 1, end)
                    i = end + 1
                    continue
                if word in ('else', 'end'):
                    raise LangError(f'"{word}" with no if or while before it')
                self.statement(text)
            except LangError as e:
                if not e.line:
                    e.line = n
                raise
            i += 1


def main(argv=None) -> int:
    from umm.agent import UMMAgent
    from umm.cli import standard_parser, parse_standard, apply_permanent
    from umm.tools import send as sendtool

    p = standard_parser('Run a program written in the UMM language prototype',
                        default_type=6030, default_name='U')
    p.add_argument('program', help='the program file')
    p.add_argument('--trace', action='store_true', help='show every message and reply')
    p.add_argument('--operators', default=str(HERE / 'operators.conf'),
                   help='the operators file (default: operators.conf beside this file)')
    p.add_argument('--project', action='append', default=[],
                   help='another names file, for the messages a program sends')
    p.add_argument('--timeout', type=float, default=3.0,
                   help='seconds to wait for each reply (default 3)')
    args = parse_standard(p, argv)
    try:
        source = Path(args.program).read_text(encoding='utf-8')
        ops, convert = load_operators(Path(args.operators))
    except (OSError, LangError) as e:
        print(f'u: {e}', file=sys.stderr)
        return 2
    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    if not agent.connect():
        print(f'u: cannot reach the router on port {args.port}', file=sys.stderr)
        return 2
    sendtool._setup_names(agent, projects=[str(HERE / 'names.conf'), *args.project])
    code, prog = 0, Path(args.program).name
    announce = lambda st, *f: agent.send(mtype=args.type, subtype=st, channel=CHANNELS['interpreter'],  # noqa: E731
                                         tlvs=[make('Char', x, META_TEXT) for x in f])
    announce(101, prog)                          # Started
    try:
        Interpreter(agent, ops, convert, args.timeout, args.trace).run(source)
        announce(102, prog)                      # Finished
    except LangError as e:
        print(f'u: {prog} line {e.line}: {e}', file=sys.stderr)
        announce(103, prog, f'line {e.line}: {e}')   # Stopped
        code = 1
    finally:
        time.sleep(0.2)                          # the last send leaves
        agent.disconnect()
    return code


if __name__ == '__main__':
    sys.exit(main())
