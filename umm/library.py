"""
umm.library - Agent Library entries: unpacking, checking, their names
=====================================================================

An entry is a zip from the Agent Library (umm.braham.net/library/) holding
one folder, named after it:

    numberwords/
        entry.conf    what it is: name, title, version, mtype, umm, needs ...
        agent.conf    the sections it adds: [agent.X], [startup.X], [group.X]
        names.conf    names of its messages and fields (a --project file)
        README.md, LICENSE, its source

``runumm library add`` installs one into ``library/NAME/`` and adds its
sections to umm.local.conf; the library's check script uses the same rules
before an entry is published.  This module holds what both need:

- ``unpack(zip, dest)``: refuses paths outside the folder, links, special
  files and zip bombs; drops what macOS Finder's Compress adds; nothing
  unpacked is executable.
- ``read_entry(root)``: entry.conf as a dict, checked.
- ``entry_sections(root, entry)``: agent.conf's sections, refusing anything
  an entry may not add (security: its start-up lines are sent by the
  supervisor, which may be privileged).
- ``load_library_names(...)``: every installed entry's names.conf, keeping
  only the names in its own mtype block, so an entry cannot rename UMM's.
"""
from __future__ import annotations

import configparser
import os
import re
import shutil
import stat
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# ── limits ───────────────────────────────────────────────────────────────────

# The same as the library's check script (Build/check-library-entry.py)
MAX_FILES = 300
MAX_FILE = 5 * 1024 * 1024
MAX_TOTAL = 20 * 1024 * 1024            # unpacked
MAX_RATIO = 100                         # unpacked / packed, per file

LIBRARY_RANGE = range(8000, 9000)       # library entries' mtypes, blocks of 10
WRAPPED_RANGE = range(9000, 10000)      # wrapped libraries shared in the library (wrapped = ...)
LOCAL_WRAPPED_RANGE = range(10000, 11000)   # wrapped libraries for one's own use: never shared
TEACHING_RANGE = range(3000, 3080)      # Teaching Projects keep theirs
BLOCK = 10
META_BLOCK = 100                        # an entry also owns meta words mtype x 100 + 0..99

NAME_RE = re.compile(r'^[a-z][a-z0-9_-]{0,40}$')
VERSION_RE = re.compile(r'^\d+(\.\d+){0,3}$')

# Keys an entry's [agent.X] section may set.  Not: binary, python, identity,
# router, node, copy_of, library (the user's, or runumm's own marks).
AGENT_KEYS = {'module', 'name', 'type', 'after', 'group', 'required', 'singleton',
              'restart', 'restart_delay', 'needs', 'options', 'foreground'}
# Options an entry's agent may not be given: where it attaches, who it is,
# what it is allowed.
REFUSED_OPTIONS = ('--port', '--router', '--host', '--id', '--identity', '--password',
                   '--allow', '--permissions', '--auth', '--trusted', '--router-b',
                   '--identity-b', '--open-a', '--node', '--bind')
GROUP_KEYS = {'startup_delay', 'cancel_relays'}


class LibraryError(Exception):
    """An entry that cannot be added: .problems says why, one line each."""

    def __init__(self, problems: List[str]):
        super().__init__('; '.join(problems))
        self.problems = problems


# ── unpacking ────────────────────────────────────────────────────────────────

def is_mac_leftover(name: str) -> bool:
    """True for what macOS Finder's Compress adds: the __MACOSX folder,
    .DS_Store and ._ (AppleDouble) files.  They are dropped, not refused."""
    parts = [p for p in name.split('/') if p]
    return bool(parts) and (parts[0] == '__MACOSX' or parts[-1] == '.DS_Store'
                            or parts[-1].startswith('._'))


def check_zip(zf: zipfile.ZipFile) -> Tuple[List[zipfile.ZipInfo], int, List[str]]:
    """(the entries to unpack, how many Mac leftovers were set aside, problems)."""
    every = zf.infolist()
    kept = [i for i in every if not is_mac_leftover(i.filename)]
    mac = len([i for i in every if is_mac_leftover(i.filename) and not i.filename.endswith('/')])
    files = [i for i in kept if not i.filename.endswith('/')]
    bad = []
    if len(files) > MAX_FILES:
        bad.append(f'{len(files)} files: the most is {MAX_FILES}')
    total = sum(i.file_size for i in files)
    if total > MAX_TOTAL:
        bad.append(f'{total // 1024} KB unpacked: the most is {MAX_TOTAL // 1024 // 1024} MB')
    for i in kept:
        n = i.filename
        mode = (i.external_attr >> 16) & 0o170000
        if n.startswith('/') or n.startswith('\\') or re.match(r'^[A-Za-z]:', n) \
                or '..' in Path(n).parts or '\\' in n:
            bad.append(f'{n}: a path outside the entry')
        elif mode == stat.S_IFLNK:
            bad.append(f'{n}: a symbolic link')
        elif mode and mode not in (stat.S_IFREG, stat.S_IFDIR):
            bad.append(f'{n}: not a plain file')
        elif i.file_size > MAX_FILE:
            bad.append(f'{n}: {i.file_size // 1024} KB, the most for one file is '
                       f'{MAX_FILE // 1024 // 1024} MB')
        elif i.compress_size and i.file_size / i.compress_size > MAX_RATIO \
                and i.file_size > 1024 * 1024:
            bad.append(f'{n}: unpacks {i.file_size // i.compress_size}x its size')
    tops = {Path(i.filename).parts[0] for i in kept if Path(i.filename).parts}
    if len(tops) != 1 or not any('/' in i.filename.rstrip('/') or i.filename.endswith('/')
                                 for i in kept):
        bad.append('the zip must hold one folder, named after the entry (it holds: '
                   f'{", ".join(sorted(tops)) or "nothing"})')
    return kept, mac, bad


def unpack(zip_path: Path, dest: Path) -> Tuple[Path, int]:
    """Unpack ZIP_PATH into DEST (which must exist).  Returns (the entry's
    folder, how many Mac leftovers were dropped); LibraryError if the zip is
    not one to unpack."""
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise LibraryError([f'{Path(zip_path).name} is not a zip file ({exc})'])
    with zf:
        kept, mac, bad = check_zip(zf)
        if bad:
            raise LibraryError(bad)
        for i in kept:
            target = dest / i.filename
            if i.filename.endswith('/'):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(i) as src, open(target, 'wb') as out:
                shutil.copyfileobj(src, out)
            os.chmod(target, 0o644)          # nothing executable from the zip
    top = Path(kept[0].filename).parts[0]
    return dest / top, mac


# ── entry.conf ───────────────────────────────────────────────────────────────

def _conf(path: Path) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(allow_no_value=True, inline_comment_prefixes=('#',),
                                   interpolation=None, strict=False)
    cp.read_string(path.read_text(encoding='utf-8', errors='replace'), source=str(path))
    return cp


def read_entry(root: Path, local_ok: bool = False) -> dict:
    """entry.conf's [entry] keys, checked: name (the folder's), version,
    mtype (a block of 10 in 8000-8999, or 9000-9999 for a wrapped library,
    or a Teaching Projects one), umm.  local_ok: also a wrapped library of
    one's own (10000-10999), which is in library/ but is never added from a zip."""
    p = root / 'entry.conf'
    if not p.is_file():
        raise LibraryError([f'{root.name}/entry.conf is missing: this is not a library entry'])
    try:
        cp = _conf(p)
    except configparser.Error as exc:
        raise LibraryError([f'entry.conf cannot be read: {exc}'])
    if not cp.has_section('entry'):
        raise LibraryError(['entry.conf has no [entry] section'])
    e = {k: (v or '').strip() for k, v in cp.items('entry')}
    bad = []
    name = e.get('name', '')
    if not NAME_RE.match(name):
        bad.append(f'entry.conf: name = {name!r} is not a name (lower-case letters, '
                   'digits, - and _)')
    elif name != root.name:
        bad.append(f'entry.conf: name = {name}, but the folder is {root.name}')
    if not VERSION_RE.match(e.get('version', '')):
        bad.append(f'entry.conf: version = {e.get("version")!r} is not a version (1.0)')
    try:
        mt = int(e.get('mtype', ''))
        wrapped = bool(e.get('wrapped'))
        if mt in LOCAL_WRAPPED_RANGE and local_ok and wrapped and mt % BLOCK == 0:
            pass
        elif mt in LOCAL_WRAPPED_RANGE:
            bad.append(f'entry.conf: mtype = {mt} is for wrapped libraries of your own: '
                       'add its agent.conf section to umm.local.conf yourself, or give it '
                       'a block in 9000-9999 to share it')
        elif mt in WRAPPED_RANGE and not wrapped:
            bad.append(f'entry.conf: mtype = {mt} is for wrapped libraries (a wrapped = '
                       'line); other entries take a block in 8000-8999')
        elif not (((mt in LIBRARY_RANGE or mt in WRAPPED_RANGE) and mt % BLOCK == 0)
                  or mt in TEACHING_RANGE):
            bad.append(f'entry.conf: mtype = {mt} is not a library block (8000, 8010, ... 8990; '
                       f'9000 ... 9990 for a wrapped library)')
        e['mtype'] = mt
    except ValueError:
        bad.append(f'entry.conf: mtype = {e.get("mtype")!r} is not a number')
    if e.get('umm') and not VERSION_RE.match(e['umm']):
        bad.append(f'entry.conf: umm = {e["umm"]!r} is not a UMM release (1.3.8)')
    if bad:
        raise LibraryError(bad)
    e.setdefault('title', name)
    return e


def block_of(entry: dict) -> range:
    """The mtypes (and meta words) an entry owns."""
    mt = int(entry['mtype'])
    return range(mt, mt + BLOCK)


def meta_block_of(entry: dict) -> range:
    """The further meta words an entry owns: mtype x 100 + 0..99, for an
    entry with more fields than its block of ten (a wrapped library)."""
    mt = int(entry['mtype'])
    return range(mt * META_BLOCK, mt * META_BLOCK + META_BLOCK)


def version_tuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r'\d+', v or '')[:4])


# ── agent.conf ───────────────────────────────────────────────────────────────

@dataclass
class Section:
    kind: str                     # agent, startup, stop or group
    name: str                     # the part after the dot
    lines: List[str] = field(default_factory=list)     # as written, header included

    @property
    def header(self) -> str:
        return f'[{self.kind}.{self.name}]'


_HEADER = re.compile(r'^\[([A-Za-z]+)\.([^\]]+)\]\s*(?:#.*)?$')


def split_sections(text: str) -> Tuple[List[Section], List[str]]:
    """agent.conf's sections, as written (startup lines are messages, not
    key = value, so they are not read as INI).  Returns (sections, problems)."""
    sections: List[Section] = []
    bad: List[str] = []
    cur: Optional[Section] = None
    for n, line in enumerate(text.splitlines(), 1):
        st = line.strip()
        if st.startswith('[') and not line[:1].isspace():
            m = _HEADER.match(st)
            if not m:
                bad.append(f'agent.conf line {n}: {st} - an entry may add only '
                           '[agent.X], [startup.X], [stop.X] and [group.X] sections')
                cur = None
                continue
            kind, name = m.group(1).lower(), m.group(2).strip().lower()
            if kind not in ('agent', 'startup', 'stop', 'group'):
                bad.append(f'agent.conf line {n}: [{kind}.{name}] - an entry may add only '
                           '[agent.X], [startup.X], [stop.X] and [group.X] sections')
                cur = None
                continue
            cur = Section(kind, name, [line])
            sections.append(cur)
            continue
        if cur is not None:
            cur.lines.append(line)
        elif st and not st.startswith(('#', ';')):
            bad.append(f'agent.conf line {n}: {st!r} is outside any section')
    for s in sections:                       # trailing blank and comment lines go
        while len(s.lines) > 1 and (not s.lines[-1].strip() or s.lines[-1].lstrip().startswith('#')):
            s.lines.pop()
    return sections, bad


def _strip_comment(line: str) -> str:
    """A message line without its # comment (a # inside quotes stays)."""
    out, quote = [], None
    for ch in line:
        if quote:
            if ch == quote:
                quote = None
        elif ch in '"\'':
            quote = ch
        elif ch == '#':
            break
        out.append(ch)
    return ''.join(out).strip()


def line_target(line: str) -> Optional[int]:
    """The mtype a start-up line sends to: '8000,110 ...', '8000 110 ...',
    'timer 5 -> 8000 101 ...'; None for 'wait N'.  ValueError if it does
    not name its mtype as a number."""
    msg = _strip_comment(line)
    if not msg:
        return None
    words = msg.split()
    if words[0].lower() == 'wait':
        return None
    if words[0].lower() == 'timer':
        if '->' not in words:
            raise ValueError('a timer line needs -> MTYPE SUBTYPE')
        words = words[words.index('->') + 1:]
        if not words:
            raise ValueError('nothing after ->')
    m = re.match(r'^(\d+)(?:[,\s]|$)', words[0])
    if not m:
        raise ValueError('write the mtype it sends to as a number (8000,110)')
    return int(m.group(1))


def _kv(section: Section) -> Tuple[Dict[str, str], List[str]]:
    """An [agent.X] or [group.X] section's keys (a key = value per line)."""
    keys, bad = {}, []
    for raw in section.lines[1:]:
        st = raw.strip()
        if not st or st.startswith(('#', ';')):
            continue
        if raw[:1].isspace() and keys:      # a continuation line
            last = list(keys)[-1]
            keys[last] += ' ' + st
            continue
        m = re.match(r'^([A-Za-z_][A-Za-z0-9_]*)\s*[=:]\s*(.*)$', st)
        if not m:
            bad.append(f'{section.header}: {st!r} is not key = value')
            continue
        val = m.group(2)
        val = re.split(r'\s+#', val, maxsplit=1)[0].strip()
        keys[m.group(1).lower()] = val
    return keys, bad


@dataclass
class EntrySections:
    sections: List[Section]
    agents: Dict[str, Dict[str, str]]        # agent name -> its keys
    groups: List[str]                        # groups it names (group = or [group.X])
    mtypes: Dict[str, int]                   # agent name -> its mtype


def entry_sections(root: Path, entry: dict) -> EntrySections:
    """agent.conf's sections, checked against what an entry may add
    (design: UMM_Manager_Library_and_Agents_Design.md section 6.2).
    LibraryError lists every line refused."""
    p = root / 'agent.conf'
    if not p.is_file():
        raise LibraryError(['agent.conf is missing'])
    sections, bad = split_sections(p.read_text(encoding='utf-8', errors='replace'))
    name, block = entry['name'], block_of(entry)
    agents: Dict[str, Dict[str, str]] = {}
    mtypes: Dict[str, int] = {}
    groups: List[str] = []

    def check_lines(where: str, lines: List[str]) -> None:
        for line in lines:
            msg = _strip_comment(line)
            if not msg or msg.startswith(';'):
                continue
            try:
                t = line_target(msg)
            except ValueError as exc:
                bad.append(f'{where}: {msg!r}: {exc}')
                continue
            if t is not None and t not in block:
                bad.append(f'{where}: {msg!r} sends to mtype {t}; an entry\'s start-up '
                           f'lines may send only to its own mtypes ({block.start}-{block.stop - 1})')

    for s in sections:
        if s.kind == 'agent':
            if not NAME_RE.match(s.name):
                bad.append(f'{s.header}: not an agent name (lower-case letters, digits, - and _)')
                continue
            if s.name in agents:
                bad.append(f'{s.header} twice')
                continue
            keys, b = _kv(s)
            bad += b
            agents[s.name] = keys
            for k in keys:
                if k not in AGENT_KEYS and not (k == 'startup_msg' or k.startswith('startup_msg_')):
                    bad.append(f'{s.header}: {k} = is not for an entry to set')
            mod = keys.get('module', '')
            if not mod:
                bad.append(f'{s.header}: no module =')
            elif not re.match(rf'^library\.{re.escape(name)}(\.[A-Za-z_][A-Za-z0-9_]*)+$', mod):
                bad.append(f'{s.header}: module = {mod} must be inside the entry '
                           f'(library.{name}. ...)')
            else:
                f = root.joinpath(*mod.split('.')[2:]).with_suffix('.py')
                if not f.is_file() and not (root.joinpath(*mod.split('.')[2:]) / '__init__.py').is_file():
                    bad.append(f'{s.header}: module = {mod}, but the entry has no '
                               f'{f.relative_to(root)}')
            try:
                t = int(keys.get('type', ''))
                if t not in block:
                    bad.append(f'{s.header}: type = {t} is outside its block '
                               f'{block.start}-{block.stop - 1}')
                mtypes[s.name] = t
            except ValueError:
                bad.append(f'{s.header}: type = must be its mtype ({block.start}-{block.stop - 1})')
            opts = keys.get('options', '')
            for o in re.findall(r'(?<!\S)--[\w-]+', opts):
                if o.startswith(REFUSED_OPTIONS):
                    bad.append(f'{s.header}: options {o} is not for an entry to set '
                               '(where it attaches and what it may do are the user\'s)')
            check_lines(s.header, [v for k, v in keys.items()
                                   if k == 'startup_msg' or k.startswith('startup_msg_')])
            groups += keys.get('group', '').split()
        elif s.kind == 'group':
            keys, b = _kv(s)
            bad += b
            groups.append(s.name)
            for k, v in keys.items():
                if k.startswith(('startup_msg', 'stop_msg')):
                    check_lines(s.header, [v])
                elif k not in GROUP_KEYS:
                    bad.append(f'{s.header}: {k} = is not for an entry to set')
        else:                                # startup / stop: message lines
            check_lines(s.header, s.lines[1:])
    for s in sections:
        if s.kind in ('startup', 'stop') and s.name not in agents and s.name not in groups:
            bad.append(f'{s.header} is for {s.name}, which is not one of this entry\'s '
                       'agents or groups')
    for g in groups:
        if not NAME_RE.match(g):
            bad.append(f'group {g!r}: not a group name')
    if not agents:
        bad.append('agent.conf has no [agent.NAME] section')
    if bad:
        raise LibraryError(bad)
    return EntrySections(sections, agents, sorted(set(groups)), mtypes)


# ── the block runumm writes into umm.local.conf ─────────────────────────────

def begin_mark(name: str) -> str:
    return f'# >>> library {name}'


def end_mark(name: str) -> str:
    return f'# <<< library {name}'


def conf_block(entry: dict, es: EntrySections) -> str:
    """The text added to umm.local.conf: the entry's sections between two
    marks, each [agent.X] marked library = NAME."""
    name = entry['name']
    out = [begin_mark(name),
           f"# {entry.get('title', name)} {entry.get('version', '')}, from the Agent Library. "
           f"runumm library remove {name} takes this out."]
    for s in es.sections:
        out.append('')
        out += s.lines
        if s.kind == 'agent':
            out.append(f'library = {name}')
    out += ['', end_mark(name)]
    return '\n'.join(out) + '\n'


def without_block(text: str, name: str) -> Tuple[str, bool]:
    """TEXT without NAME's marked block; (text, whether one was there)."""
    lines = text.splitlines()
    out, skip, found = [], False, False
    for line in lines:
        st = line.strip()
        if st == begin_mark(name):
            skip, found = True, True
            while out and not out[-1].strip():
                out.pop()
            continue
        if skip:
            if st == end_mark(name):
                skip = False
            continue
        out.append(line)
    return ('\n'.join(out) + '\n' if out else ''), found


def installed_blocks(text: str) -> List[str]:
    """The names of the entries with a block in TEXT."""
    return re.findall(r'^# >>> library (\S+)\s*$', text, re.M)


# ── names ────────────────────────────────────────────────────────────────────

def filtered_names(path: Path, block: range,
                   metas: range = range(0)) -> Tuple[str, List[str]]:
    """names.conf with only the lines inside BLOCK: [names] mtypes, [meta]
    words (in BLOCK or METAS) and [colors] mtype lines.  Returns (text, what
    was left out)."""
    out, dropped, section = [], [], 'names'
    for raw in path.read_text(encoding='utf-8', errors='replace').splitlines():
        line = raw.split('#')[0].strip()
        if not line:
            continue
        if line.startswith('[') and line.endswith(']'):
            section = line[1:-1].strip().lower()
            out.append(line)
            continue
        parts = line.split()
        try:
            if section == 'names':
                keep = int(parts[0]) in block
            elif section == 'meta':
                keep = len(parts) >= 3 and (int(parts[1]) in block or int(parts[1]) in metas)
            elif section == 'colors':
                keep = parts[0].lower() == 'mtype' and len(parts) >= 2 and int(parts[1]) in block
            else:
                keep = False
        except (ValueError, IndexError):
            keep = False
        if keep:
            out.append(line)
        else:
            dropped.append(f'[{section}] {line}')
    return '\n'.join(out) + '\n', dropped


def library_dir(project_root: Path) -> Path:
    return Path(project_root) / 'library'


def installed_entries(project_root: Path) -> List[Tuple[Path, dict]]:
    """(folder, entry) for each entry in library/ that reads; others skipped."""
    found = []
    lib = library_dir(project_root)
    if not lib.is_dir():
        return found
    for d in sorted(lib.iterdir()):
        if not d.is_dir() or d.name.startswith(('.', '_')):
            continue
        try:
            found.append((d, read_entry(d, local_ok=True)))
        except LibraryError:
            continue
    return found


def load_library_names(project_root: Path, names=None, color_rules=None,
                       metas=None) -> List[str]:
    """Load every installed entry's names.conf into NAMES (and the meta
    registry, or METAS if given, and COLOR_RULES if given), only inside each entry's block.
    Returns warnings (lines left out)."""
    from umm.project import load_project
    warns = []
    for d, e in installed_entries(project_root):
        nc = d / 'names.conf'
        if not nc.is_file():
            continue
        mb = meta_block_of(e)
        text, dropped = filtered_names(nc, block_of(e), mb)
        warns += [f'library/{d.name}/names.conf: left out {x} (outside its mtypes '
                  f'{e["mtype"]}-{e["mtype"] + BLOCK - 1} and meta words '
                  f'{mb.start}-{mb.stop - 1})' for x in dropped]
        fd, tmp = tempfile.mkstemp(suffix='.conf', prefix=f'umm-lib-{d.name}-')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(text)
            if color_rules is None:
                names_reg = names
                if names_reg is not None:
                    names_reg.load_file(tmp)
                from umm.core.meta import meta_registry
                (metas or meta_registry).load_file(tmp)
            else:
                load_project(tmp, names, color_rules, metas)
        except Exception as exc:                 # a bad file never stops UMM
            warns.append(f'library/{d.name}/names.conf not loaded: {exc}')
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return warns
