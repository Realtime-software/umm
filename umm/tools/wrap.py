"""
umm/tools/wrap.py
=================
Wrap a Python library as a UMM agent: writes a UMM Agent Library entry
whose agent answers one message per function, with its capability, names,
README and tests written from the functions' signatures and docstrings.

    python -m umm.tools.wrap math --functions hypot,sqrt,isclose
    python -m umm.tools.wrap textwrap --name TextWrap
    python -m umm.tools.wrap math --mtype 9010 --author "Your Name"    (to share)

Its mtype is a block of ten: left out, the next free one in 10000-10999,
the range for wrapped libraries of your own; to share it in the UMM Agent
Library, give it the block the library assigns, in 9000-9999.

It writes library/<entry>/ (the entry is the library's name, or --entry):

    agent.py       the agent: which function each message calls (umm/wrapper.py runs it)
    entry.conf     what the entry is, for the library, with wrapped = LIBRARY VERSION
    agent.conf     the [agent.<entry>] section to add to umm.local.conf
    names.conf     the message and field names, for the parser and send tool
    README.md      what it does, how to install it, its messages
    LICENSE        UMM's licence, naming the entry
    tests/         a test that the library loads and the names agree

Each function gets a request (subtype 101, 103, 105 ...) and its reply,
the next subtype up ("<Name>Result"); Failed (100) says when a call could not
be made.  The fields are named after the parameters, so a message can name
them (Float[x] 3 Float[y] 4) or give them in order (Float 3 Float 4).

The types come from the annotations, then from the defaults; a parameter
with neither takes any value, and its field's type is the caller's choice.
The agent converts what it can (an Int for a Float), and refuses the rest
with Failed: the receiving agent decides.

Review what it wrote before sharing it: the README's descriptions come from
the docstrings, and a function that needs an object (not a number, text or
JSON) will not be useful as a message.
"""

from __future__ import annotations

import argparse
import inspect
import json
import re
import shutil
import sys
import unicodedata
from pathlib import Path
from typing import List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from umm.wrapper import Function, Param, ST_FAILED, TYPE_IDS   # noqa: E402

FIRST_SUBTYPE = 101
MAX_FUNCTIONS = 40
HAND_RANGE = range(8000, 9000)          # library entries written by hand
SHARED_RANGE = range(9000, 10000)       # wrapped libraries shared in the library
LOCAL_RANGE = range(10000, 11000)       # wrapped libraries of one's own

_ANNOT = [
    (r'^(builtins\.)?bool$', 'Bool'), (r'^(builtins\.)?int$', 'Int'),
    (r'^(builtins\.)?float$', 'Float'), (r'^(builtins\.)?str$', 'Char'),
    (r'^(builtins\.)?(bytes|bytearray)$', 'Raw'),
    (r'^(typing\.)?(list|dict|tuple|set|List|Dict|Tuple|Set|Sequence|Mapping|Iterable)\b', 'JSON'),
]


# ── reading the library ──────────────────────────────────────────────────────

def type_of(annotation, default=inspect.Parameter.empty) -> str:
    """A parameter's UMM type, from its annotation, then its default."""
    if annotation is not inspect.Parameter.empty and annotation is not None:
        text = annotation if isinstance(annotation, str) else (
            getattr(annotation, '__qualname__', None) if isinstance(annotation, type)
            else str(annotation))
        text = str(text).replace('typing.', '').strip()
        m = re.match(r'^Optional\[(.*)\]$', text) or re.match(r'^(.*?)\s*\|\s*None$', text)
        if m:
            text = m.group(1).strip()
        if text in ('int | float', 'float | int', 'Union[int, float]', 'Union[float, int]'):
            return 'Float'
        for pat, t in _ANNOT:
            if re.match(pat, text):
                return t
    if default is not inspect.Parameter.empty and default is not None:
        for kind, t in ((bool, 'Bool'), (int, 'Int'), (float, 'Float'), (str, 'Char'),
                        ((bytes, bytearray), 'Raw'), ((list, tuple, dict, set), 'JSON')):
            if isinstance(default, kind):
                return t
    return 'Any'


def ascii_text(s: str) -> str:
    """*s* in plain ASCII, as UMM's data files are."""
    s = (s.replace('‘', "'").replace('’', "'").replace('“', '"')
          .replace('”', '"').replace('–', '-').replace('—', '-')
          .replace('−', '-').replace('…', '...').replace('×', 'x'))
    s = unicodedata.normalize('NFKD', s)
    return s.encode('ascii', 'ignore').decode('ascii')


def summary_of(obj) -> str:
    """The docstring's first paragraph, on one line."""
    doc = inspect.getdoc(obj) or ''
    paras = [p for p in re.split(r'\n\s*\n', doc) if p.strip()]
    # a builtin's docstring may begin with its signature: skip that
    if paras and re.match(r'^[\w.]+\(.*\)(\s*->.*)?$', paras[0].strip().splitlines()[0]):
        first = paras[0].strip().splitlines()
        paras = (['\n'.join(first[1:])] if len(first) > 1 else []) + paras[1:]
        paras = [p for p in paras if p.strip()]
    text = ' '.join(paras[0].split()) if paras else ''
    text = ascii_text(text)
    return text if len(text) <= 240 else text[:237].rstrip() + '...'


def message_name(call: str) -> str:
    """hypot -> Hypot, is_close -> IsClose, Path.home -> PathHome."""
    out = ''.join(w[:1].upper() + w[1:] for w in re.split(r'[_.]+', call) if w)
    return out or 'Call'


def params_of(obj) -> Tuple[List[Param], str]:
    """The parameters and the result's type; a builtin with no signature takes
    any number of values."""
    try:
        sig = inspect.signature(obj)
    except (TypeError, ValueError):
        return [Param(name='args', type='Any', kind='many', required=False,
                      description='The values, in order.')], 'Any'
    out = []
    for p in sig.parameters.values():
        if p.kind is p.VAR_KEYWORD:
            continue
        has_default = p.default is not p.empty
        out.append(Param(
            name=p.name,
            type=type_of(p.annotation, p.default),
            required=not has_default and p.kind is not p.VAR_POSITIONAL,
            default=None if not has_default or p.default is None else
                    (json.dumps(p.default) if isinstance(p.default, (list, dict, tuple))
                     else str(p.default)),
            kind='many' if p.kind is p.VAR_POSITIONAL else
                 'keyword' if p.kind is p.KEYWORD_ONLY else 'normal'))
    return out, type_of(sig.return_annotation)


def callables_of(module, names: Optional[List[str]]) -> List[Tuple[str, object]]:
    """The functions to wrap: those named, or the library's public ones."""
    if names:
        out = []
        for n in names:
            obj = module
            try:
                for part in n.split('.'):
                    obj = getattr(obj, part)
            except AttributeError:
                raise SystemExit(f'{module.__name__} has no {n}')
            if not callable(obj):
                raise SystemExit(f'{module.__name__}.{n} is not a function')
            out.append((n, obj))
        return out
    public = getattr(module, '__all__', None)
    names_ = list(public) if public else [n for n in dir(module) if not n.startswith('_')]
    out = []
    for n in names_:
        obj = getattr(module, n, None)
        if not (inspect.isfunction(obj) or inspect.isbuiltin(obj)):
            continue                     # classes, constants, submodules: name them
        home = getattr(obj, '__module__', None)
        if home and home != module.__name__ and not public and \
                not home.lstrip('_').startswith(module.__name__.split('.')[0]):
            continue                     # imported from elsewhere
        out.append((n, obj))
    return out


def functions_for(module, names: Optional[List[str]], meta_base: int) -> Tuple[List[Function], dict]:
    """The Function list, and {parameter name: meta} for names.conf."""
    found = callables_of(module, names)
    if not found:
        raise SystemExit(f'no functions found in {module.__name__}: name them with --functions')
    if len(found) > MAX_FUNCTIONS:
        raise SystemExit(f'{module.__name__} has {len(found)} functions: choose up to '
                         f'{MAX_FUNCTIONS} with --functions (wrap what an agent would ask for)')
    metas = {'result': meta_base + 1, 'call': meta_base + 2}
    fns, used = [], set()
    for i, (call, obj) in enumerate(found):
        params, result = params_of(obj)
        for p in params:
            if p.name not in metas:
                metas[p.name] = meta_base + 3 + len(metas) - 2
            p.meta = metas[p.name]
        name = message_name(call)
        while name in used or name == 'Failed':
            name += '_'
        used.add(name)
        fns.append(Function(call=call, subtype=FIRST_SUBTYPE + 2 * i, name=name,
                            description=summary_of(obj), params=params, result=result))
    if len(metas) > 99:
        raise SystemExit('too many different parameter names (over 97): choose fewer functions')
    return fns, metas


# ── writing the entry ────────────────────────────────────────────────────────

def _py(v) -> str:
    return repr(v)


def agent_source(entry: str, library: str, what: str, mtype: int, description: str,
                 fns: List[Function], metas: dict, author: str,
                 one_thread: bool = False) -> str:
    lines = [
        '"""',
        f'library/{entry}/agent.py',
        '=' * len(f'library/{entry}/agent.py'),
        f'{what}: the {library} library as a UMM agent.',
        '',
        f'Written by python -m umm.tools.wrap {library}.  Each entry in FUNCTIONS is one',
        'message: which function it calls, and its parameters (the fields).  Edit',
        'them freely: a description, a type (Int Long Float Char Bool Raw JSON Any), a',
        'function left out.  umm/wrapper.py does the rest.',
        '',
        f'    runumm start {entry}',
        '"""',
        '',
        'import sys',
        'from pathlib import Path',
        '',
        "sys.path.insert(0, str(Path(__file__).resolve().parents[2]))    # UMMProject",
        '',
        'from umm.wrapper import Function, Param, serve   # noqa: E402',
        '',
        f'LIBRARY     = {_py(library)}',
        f'WHAT        = {_py(what)}',
        f'MTYPE       = {mtype}',
        f'DESCRIPTION = {_py(description)}',
        f'AUTHOR      = {_py(author)}',
        f'RESULT_META = {metas["result"]}     # Any[result]: what a function returned',
        f'CALL_META   = {metas["call"]}     # Char[call]: the message that failed',
        f'ONE_THREAD  = {one_thread}     # True: every call in one thread, one at a time',
        '',
        'FUNCTIONS = [',
    ]
    for fn in fns:
        lines.append(f'    Function(call={_py(fn.call)}, subtype={fn.subtype}, name={_py(fn.name)},')
        lines.append(f'             description={_py(fn.description)},')
        lines.append(f'             result={_py(fn.result)},')
        if not fn.params:
            lines.append('             params=[]),')
            continue
        lines.append('             params=[')
        for p in fn.params:
            extra = ''
            if not p.required:
                extra += ', required=False'
            if p.default is not None:
                extra += f', default={_py(p.default)}'
            if p.kind != 'normal':
                extra += f', kind={_py(p.kind)}'
            if p.description:
                extra += f', description={_py(p.description)}'
            lines.append(f'                 Param({_py(p.name)}, {_py(p.type)}, meta={p.meta}{extra}),')
        lines.append('             ]),')
    lines += [
        ']',
        '',
        '',
        'def main() -> None:',
        '    from umm.cli import standard_parser, parse_standard',
        '    # the standard options: --type to move it off its mtype, --name, --port ...',
        "    args = parse_standard(standard_parser(f'{WHAT}: the {LIBRARY} library as a UMM agent',",
        '                                          default_type=MTYPE, default_name=WHAT))',
        '    serve(WHAT, LIBRARY, MTYPE, FUNCTIONS, description=DESCRIPTION,',
        '          result_meta=RESULT_META, call_meta=CALL_META, author=AUTHOR, args=args,',
        '          one_thread=ONE_THREAD)',
        '',
        '',
        "if __name__ == '__main__':",
        '    main()',
        '',
    ]
    return '\n'.join(lines)


def names_conf(entry: str, what: str, mtype: int, fns: List[Function], metas: dict) -> str:
    out = [f'# names.conf - names for the {what} agent (a --project file)',
           f'#     runumm start parser -- --project library/{entry}/names.conf',
           f'#     runumm start send -- --project library/{entry}/names.conf',
           '', '[names]', f'{mtype}  {what}', '']
    for fn in fns:
        out.append(f'{mtype} {fn.subtype:<4} {fn.name}')
        out.append(f'{mtype} {fn.subtype + 1:<4} {fn.reply_name}')
    out.append(f'{mtype} {ST_FAILED:<4} Failed')
    out += ['', '[meta]',
            '# TYPE  META  NAME  - this entry\'s field names (its mtype x 100 + n)']
    types_of = {}
    for fn in fns:
        for p in fn.params:
            types_of.setdefault(p.name, set()).add(p.type)
    all_types = 'Int,Long,Float,Char,Bool,Raw,JSON'
    out.append(f'{all_types}  {metas["result"]}  result')
    out.append(f'Char  {metas["call"]}  call')
    for name, meta in metas.items():
        if name in ('result', 'call'):
            continue
        ts = types_of.get(name, {'Any'})
        tlist = all_types if 'Any' in ts or len(ts) > 1 else ','.join(sorted(ts))
        out.append(f'{tlist}  {meta}  {name}')
    out += ['', '[colors]', f'mtype {mtype}  cyan', '']
    return '\n'.join(out)


def _field_text(p: Param) -> str:
    t = 'any value' if p.type == 'Any' else f'`{p.type}`'
    s = f'`{p.name}` ({t}'
    if p.kind == 'many':
        s += ', one or more'
    elif not p.required:
        s += ', optional' + (f', default {p.default}' if p.default is not None else '')
    return s + ')'


def readme(entry: str, library: str, what: str, mtype: int, description: str,
           fns: List[Function], umm_version: str, author: str,
           lib_version: str = '', lib_licence: str = '') -> str:
    shared = mtype in SHARED_RANGE
    if shared:
        install = f"""1. Download the entry's zip.
2. In the UMM Manager, press **Add from library...** on the Agents page and
   choose the zip.
3. Press **Start** on {entry}.

From a terminal:

    runumm library add ~/Downloads/{entry}-1.0.zip
    runumm start {entry}"""
    else:
        install = f"""This entry is for your own use: its mtype, {mtype}, is in 10000-10999,
the range for wrapped libraries you make yourself. Add the section in
`agent.conf` to `umm.local.conf` (the Manager's Files page), then:

    runumm start {entry}

To share it in the UMM Agent Library, make it again with the block the
library gives it, in 9000-9999 (`python -m umm.tools.wrap {library}
--mtype 9xx0`, with the same options), and make your edits to `agent.py`
again."""
    where = ('It is your own code, copied into this entry' if is_own(library) else
             'It is part of Python' if not needs_of(library) else 'runumm installs it')
    about = f"""`{library}` {lib_version}. {where}. Its licence: {lib_licence}.
This entry's LICENSE covers the agent around it; the library keeps its own."""
    if library.split('.')[0] in ('tkinter', 'turtle'):
        about += """

**Windows, macOS and Linux.** Its windows open on the desktop of the
machine the agent runs on, so start it there (from the Manager, or a
terminal on that desktop), not over SSH. Every call runs in one thread,
one after another; on macOS that is the main thread, as macOS requires.
tkinter comes with Python from python.org on Windows and macOS, and with
Raspberry Pi OS. Homebrew's Python on a Mac leaves it out: install it with
`brew install python-tk@3.X` (your Python's version), or use python.org's
Python. Elsewhere on Linux, `sudo apt install python3-tk`."""
    ex = fns[0]
    example = f'{what},{ex.name}'
    for p in ex.params:
        if p.kind == 'many':
            example += ' Float 3 Float 4'
            break
        if not p.required:
            break
        example += {'Int': f' Int[{p.name}] 1', 'Float': f' Float[{p.name}] 2.5',
                    'Bool': f' Bool[{p.name}] true', 'Char': f' Char[{p.name}] "text"',
                    'Raw': f' Char[{p.name}] "text"', 'JSON': f' JSON[{p.name}] "[1, 2]"',
                    }.get(p.type, f' Float[{p.name}] 2')
    rows = []
    for fn in fns:
        fields = '; '.join(_field_text(p) for p in fn.params) or 'none'
        desc = (fn.description or fn.call).replace('|', '/')
        rows.append(f'| {fn.name} | {fn.subtype} | anyone | {fields}. {desc} |')
        rows.append(f'| {fn.reply_name} | {fn.subtype + 1} | {what} | `[result]`: what '
                    f'`{library}.{fn.call}` returned |')
    rows.append(f'| Failed | {ST_FAILED} | {what} | `Char[call]`, the message; '
                f'`Char[text]`, why it could not be called |')
    body = f"""# {what}

The Python `{library}` library as a UMM agent: each of its functions
below is a message, and its result comes back as the reply.

{description}

Version 1.0{', by ' + author if author else ''}. Written by UMM's wrapper generator
(`python -m umm.tools.wrap {library}`). Needs UMM {umm_version} or later.


## Install it

{install}


## The wrapped library

{about}


## Try it

Start the parser with this entry's names, and the send tool:

    runumm start parser -- --project library/{entry}/names.conf
    runumm start send -- --project library/{entry}/names.conf

Then type into the send tool:

    {example}

The parser shows the reply, {what},{ex.reply_name}, with the result.


## Its messages

mtype {mtype}, {what}. Move it with `type =` in its section if {mtype} is
taken. Its field names are meta words {mtype * 100 + 1} upward (`names.conf`).

| Message | Subtype | From | Fields |
|---|---|---|---|
""" + '\n'.join(rows) + f"""

Each reply's subtype is its request's plus one, and replies go on the
channel the request came on.

**Fields** can be named, such as `Float[x] 3`, or given in order with no
name, such as `Float 3 Float 4`. The agent converts what it can: an `Int`
where a `Float` is wanted, a whole `Float` where an `Int` is, or text
that reads as a number. A field marked "any value" is passed as it comes,
so send a number as `Int` or `Float`; a `JSON` field, or text that starts
with `[` or `{{` such as `"[1, 2, 3]"`, is read as JSON.

**The result** comes back as one field: `Bool`, `Int`, `Long` for a whole
number past `Int`'s 32 bits, `Float`, `Char`, `Raw`, or `JSON` for a list
or a dictionary.
A function that returns nothing gives a reply with no fields.

**Failed** (100) is the answer when a message cannot be turned into a
call, or the function raises an error: `Char[call]` names the message and
`Char[text]` says why.
"""
    return ascii_text(body)


def entry_conf(entry: str, library: str, what: str, mtype: int, description: str,
               umm_version: str, author: str, category: str, needs: str,
               lib_version: str = '') -> str:
    title = what
    summary = ascii_text(description) or f'The {library} library as a UMM agent.'
    if len(summary) > 120:
        summary = summary[:117].rstrip() + '...'
    return f"""# entry.conf - what this library entry is (UMM Agent Library)
[entry]
name        = {entry}
title       = {title}
summary     = {summary}
version     = 1.0
author      = {author or 'unknown'}
language    = Python
umm         = {umm_version}
mtype       = {mtype}
needs       = {needs}
visibility  = public
category    = {category}
# Made by UMM's wrapper generator: the library it wraps, and its version
wrapped     = {library} {lib_version or '?'}
"""


def agent_conf(entry: str, what: str, mtype: int, needs: str) -> str:
    return f"""# agent.conf - add this section to umm.local.conf (Manager: Files page)
# Unzip the entry into UMMProject/library/ first.

[agent.{entry}]
module    = library.{entry}.agent
after     = manual
name      = {what}
type      = {mtype}
restart   = on-failure
restart_delay = 3
""" + (f'needs     = {needs}\n' if needs else '')


def test_source(entry: str) -> str:
    return f'''"""Tests for the {entry} library entry: the library loads, each message
calls a function it has, and names.conf agrees with the agent."""
import re
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent      # the entry's folder
sys.path.insert(0, str(HERE.parents[1]))            # UMMProject, once installed
sys.path.insert(0, str(HERE))

import agent                                         # noqa: E402
from umm.wrapper import resolve, capability          # noqa: E402
import importlib                                     # noqa: E402


class EntryTest(unittest.TestCase):
    def test_functions_exist(self):
        lib = importlib.import_module(agent.LIBRARY)
        for fn in agent.FUNCTIONS:
            self.assertTrue(callable(resolve(lib, fn.call)), fn.call)

    def test_subtypes(self):
        subs = [fn.subtype for fn in agent.FUNCTIONS]
        self.assertEqual(len(subs), len(set(subs)))
        for s in subs:
            self.assertTrue(s > 100 and s % 2 == 1, s)

    def test_names_conf_agrees(self):
        text = (HERE / 'names.conf').read_text()
        names = dict((int(s), n) for m, s, n in
                     re.findall(r'^(\\d+)\\s+(\\d+)\\s+(\\w+)', text, re.M)
                     if int(m) == agent.MTYPE)
        for fn in agent.FUNCTIONS:
            self.assertEqual(names.get(fn.subtype), fn.name)
            self.assertEqual(names.get(fn.subtype + 1), fn.name + 'Result')
        self.assertEqual(names.get(100), 'Failed')

    def test_capability(self):
        cap = capability(agent.WHAT, agent.MTYPE, agent.DESCRIPTION, agent.FUNCTIONS,
                         agent.RESULT_META, agent.CALL_META)
        self.assertEqual(len(cap.subtypes), 2 * len(agent.FUNCTIONS) + 1)


if __name__ == '__main__':
    unittest.main()
'''


def licence(entry: str, what: str, library: str, author: str) -> str:
    src = (ROOT / 'LICENSE').read_text('utf-8')
    year = '2026'
    holder = author or 'the author'
    new = (f'Licensed Work:        {what} ({entry}), the {library} library wrapped as\n'
           f'                      an agent for the UMM Agent Library, shared under the\n'
           f'                      same licence as Universal Message Manager (UMM).\n'
           f'                      The Licensed Work is (c) {year} {holder}.\n')
    return re.sub(r'Licensed Work:.*?\n(?=\S)', new, src, count=1, flags=re.S)


def umm_version() -> str:
    try:
        return (ROOT / 'VERSION').read_text().strip()
    except OSError:
        return '1.4.0'


def needs_of(library: str) -> str:
    if is_own(library):
        return ''
    top = library.split('.')[0]
    if top in getattr(sys, 'stdlib_module_names', ()):
        return ''
    return f'python:{top}'


def _dist_of(library: str) -> Optional[str]:
    try:
        from importlib.metadata import packages_distributions
        d = packages_distributions().get(library.split('.')[0])
        return d[0] if d else None
    except Exception:
        return None


def library_version(library: str, module=None) -> str:
    """The wrapped library's version; Python's for a standard library."""
    import platform
    if is_own(library):
        v = getattr(module, '__version__', '') if module is not None else ''
        return str(v) if v else '1.0'
    if not needs_of(library):
        return platform.python_version()
    dist = _dist_of(library)
    if dist:
        try:
            from importlib.metadata import version
            return version(dist)
        except Exception:
            pass
    v = getattr(module, '__version__', '') if module is not None else ''
    return str(v) if v else '?'


def library_licence(library: str) -> str:
    """The wrapped library's licence, as its package states it."""
    if is_own(library):
        return 'your own: the code is yours, copied into this entry'
    if not needs_of(library):
        return 'the Python Software Foundation License'
    dist = _dist_of(library)
    if dist:
        try:
            from importlib.metadata import metadata
            md = metadata(dist)
            for key in ('License-Expression', 'License'):
                v = (md.get(key) or '').strip()
                if v and len(v) <= 80 and '\n' not in v and v.upper() != 'UNKNOWN':
                    return ascii_text(v)
            for c in md.get_all('Classifier') or []:
                if c.startswith('License ::'):
                    return ascii_text(c.split('::')[-1].strip())
        except Exception:
            pass
    return 'not stated in its package: check it before sharing this entry'


def used_mtypes(out: Path) -> set:
    """mtypes this UMM uses: agents' type = lines, and library entries'."""
    used = set()
    for conf in (ROOT / 'umm.conf', ROOT / 'umm.local.conf'):
        try:
            used |= {int(m) for m in re.findall(r'^\s*type\s*=\s*(\d+)',
                                                conf.read_text('utf-8', errors='replace'), re.M)}
        except OSError:
            pass
    for lib in {ROOT / 'library', out}:
        for ec in Path(lib).glob('*/entry.conf'):
            m = re.search(r'^\s*mtype\s*=\s*(\d+)', ec.read_text('utf-8', errors='replace'), re.M)
            if m:
                used.add(int(m.group(1)))
    return used


def free_local_block(out: Path, entry: str = '') -> int:
    """The next block of ten in 10000-10999 that nothing here uses (an entry
    of the same name being written again keeps its own)."""
    ec = out / entry / 'entry.conf' if entry else None
    if ec is not None and ec.is_file():
        m = re.search(r'^\s*mtype\s*=\s*(\d+)', ec.read_text('utf-8', errors='replace'), re.M)
        if m and int(m.group(1)) in LOCAL_RANGE:
            return int(m.group(1))
    used = used_mtypes(out)
    for b in range(LOCAL_RANGE.start, LOCAL_RANGE.stop, 10):
        if not used & set(range(b, b + 10)):
            return b
    raise SystemExit('no free block left in 10000-10999: give one with --mtype')


def check_mtype(mtype: int) -> None:
    if mtype in HAND_RANGE:
        raise SystemExit(f'{mtype} is in 8000-8999, for library entries written by hand. A '
                         'wrapped library takes a block in 9000-9999 to share it, or in '
                         '10000-10999 for your own (leave --mtype out for the next free one)')
    if mtype not in SHARED_RANGE and mtype not in LOCAL_RANGE:
        raise SystemExit(f'{mtype} is outside the wrapped ranges: 9000-9999 to share it in the '
                         'library, 10000-10999 for your own (leave --mtype out for the next '
                         'free one)')
    if mtype % 10:
        raise SystemExit(f'wrapped libraries take blocks of ten: use {mtype - mtype % 10}')


def load_source(source: Path):
    """(module name, module) for a .py file or a package folder of your own,
    loaded from where it is to read its functions; the entry gets a copy."""
    import importlib.util
    source = Path(source).expanduser().resolve()
    if source.is_dir():
        init, mod = source / '__init__.py', source.name
        if not init.is_file():
            raise SystemExit(f'{source} is a folder without __init__.py: give a .py file, '
                             'or a package folder')
        spec = importlib.util.spec_from_file_location(mod, init,
                                                      submodule_search_locations=[str(source)])
    elif source.is_file() and source.suffix == '.py':
        mod = source.stem
        spec = importlib.util.spec_from_file_location(mod, source)
    else:
        raise SystemExit(f'{source}: not a .py file or a package folder')
    if not mod.isidentifier():
        raise SystemExit(f'{mod!r} cannot be imported as a Python name: rename it')
    if mod in ('agent', 'tests', 'names', 'entry'):
        raise SystemExit(f'{mod!r} is a name the entry uses itself: rename your file')
    if mod in sys.modules and getattr(sys.modules[mod], '__file__', '') != str(spec.origin):
        raise SystemExit(f'{mod!r} is also the name of a library Python has: rename your file')
    module = importlib.util.module_from_spec(spec)
    old = list(sys.path)
    sys.path.insert(0, str(source.parent))          # its own neighbours, while it loads
    try:
        spec.loader.exec_module(module)
    except Exception as e:
        raise SystemExit(f'cannot load {source}: {type(e).__name__}: {e}')
    finally:
        sys.path[:] = old
    return mod, module


def is_own(library: str) -> bool:
    """A wrapped file or folder of your own, copied into its entry."""
    return library.startswith('library.')


def write_entry(library: str, mtype: Optional[int], out: Path, entry: Optional[str] = None,
                what: Optional[str] = None, names: Optional[List[str]] = None,
                author: str = '', category: str = 'Utilities',
                force: bool = False, one_thread: bool = False,
                source: Optional[Path] = None) -> Path:
    """source: a .py file or package folder of your own, wrapped in place
    of LIBRARY (give library=''): it is copied into the entry, and the agent
    imports it from there as library.ENTRY.NAME."""
    import importlib
    if source is not None:
        modname, module = load_source(source)
        entry = entry or re.sub(r'[^a-z0-9_-]', '_', modname.lower())
        library = f'library.{entry}.{modname}'
    else:
        try:
            module = importlib.import_module(library)
        except ImportError as e:
            raise SystemExit(f'cannot import {library}: {e} (install it first)')
        entry = entry or re.sub(r'[^a-z0-9_-]', '_', library.lower().replace('.', '_'))
    what = what or message_name(library.split('.')[-1])
    # tkinter's windows must all be made in one thread
    one_thread = one_thread or library.split('.')[0] in ('tkinter', 'turtle')
    if not re.match(r'^[a-z0-9_][a-z0-9_-]*$', entry):
        raise SystemExit(f'the entry name {entry!r} must be lower case letters, digits, - or _')
    if mtype is None:
        mtype = free_local_block(out, entry)
    check_mtype(mtype)
    folder = out / entry
    if folder.exists() and any(folder.iterdir()) and not force:
        raise SystemExit(f'{folder} already exists: add --force to write over it')
    fns, metas = functions_for(module, names, mtype * 100)
    description = summary_of(module) or f'The {library} library.'
    needs = needs_of(library)
    version = umm_version()
    lib_version = library_version(library, module)
    lib_licence = library_licence(library)
    (folder / 'tests').mkdir(parents=True, exist_ok=True)
    if source is not None:
        src = Path(source).expanduser().resolve()
        if src.is_dir():
            shutil.copytree(src, folder / src.name, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '.*'))
        else:
            shutil.copy2(src, folder / src.name)
    files = {
        'agent.py': agent_source(entry, library, what, mtype, description, fns, metas, author,
                                 one_thread),
        '__init__.py': '',
        'entry.conf': entry_conf(entry, library, what, mtype, description, version,
                                 author, category, needs, lib_version),
        'agent.conf': agent_conf(entry, what, mtype, needs),
        'names.conf': names_conf(entry, what, mtype, fns, metas),
        'README.md': readme(entry, library, what, mtype, description, fns, version, author,
                            lib_version, lib_licence),
        'LICENSE': licence(entry, what, library, author),
        'tests/__init__.py': '',
        f'tests/test_{entry}.py': test_source(entry),
    }
    for name, text in files.items():
        (folder / name).write_text(text, encoding='utf-8')
    return folder


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog='python -m umm.tools.wrap',
        description='Wrap a Python library as a UMM agent: writes a UMM Agent '
                    'Library entry with one message per function.')
    ap.add_argument('library', help='the library to wrap, as you would import it (math, '
                                    'textwrap), or a .py file or package folder of your own')
    ap.add_argument('--mtype', type=int, default=None,
                    help='its mtype, a block of ten: 9000-9999 to share it in the library '
                         '(the block the library gives it); default: the next free one in '
                         '10000-10999, for your own use')
    ap.add_argument('--functions', default='',
                    help='the functions to wrap, comma-separated (Path.home for a '
                         "class's); default: the library's public functions")
    ap.add_argument('--name', default='', help='the agent\'s name (default: from the library)')
    ap.add_argument('--entry', default='', help='the entry\'s folder name (default: the library\'s)')
    ap.add_argument('--author', default='', help='your name, for entry.conf and the README')
    ap.add_argument('--category', default='Utilities',
                    choices=['Utilities', 'Devices', 'Teaching', 'Examples', 'Games'])
    ap.add_argument('--out', default=str(ROOT / 'library'),
                    help='where to write the entry (default: UMMProject/library)')
    ap.add_argument('--force', action='store_true', help='write over an entry already there')
    ap.add_argument('--one-thread', action='store_true',
                    help='run every call in one thread, one at a time: for a library that '
                         'is not thread-safe, or keeps what it made in one thread (tkinter)')
    a = ap.parse_args(argv)
    names = [n.strip() for n in a.functions.split(',') if n.strip()] or None
    src = Path(a.library).expanduser()
    own = a.library.endswith('.py') or '/' in a.library or '\\' in a.library or src.is_dir()
    folder = write_entry('' if own else a.library, a.mtype, Path(a.out).expanduser(),
                         a.entry or None, a.name or None, names, a.author, a.category,
                         a.force, a.one_thread, src if own else None)
    import importlib
    mod = importlib.import_module(f'{folder.parent.name}.{folder.name}.agent') \
        if folder.parent.resolve() == (ROOT / 'library').resolve() else None
    fns = mod.FUNCTIONS if mod else []
    mt = re.search(r'^mtype\s*=\s*(\d+)', (folder / 'entry.conf').read_text(), re.M).group(1)
    print(f'Wrote {folder}  (mtype {mt}'
          + (', for your own use' if int(mt) in LOCAL_RANGE else ', to share') + ')')
    if fns:
        for fn in fns:
            print(f'  {fn.subtype}  {fn.name:<22} {fn.call}')
    print(f'\nTo try it: add the section in {folder.name}/agent.conf to umm.local.conf, then')
    print(f'    runumm start {folder.name}')
    print(f'    runumm start send -- --project library/{folder.name}/names.conf')
    print('Read the README and the descriptions before sharing it.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
