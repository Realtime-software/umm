#!/usr/bin/env python3
"""
UMM Manager - start, stop and look after a UMM system without the command line.

    python3 umm_manager.py                # opens the Manager (its window, or the browser)
    python3 umm_manager.py --browser      # in the browser, even with the window installed
    python3 umm_manager.py --no-browser   # prints the address instead
    python3 umm_manager.py --install-window   # pywebview into .venv, for the window
    python3 umm_manager.py --install-desktop  # Linux: add it to the applications menu

It sits on top of runumm: every button runs a runumm command (start, stop,
restart, a group, an agent), and what it shows comes from
``runumm --json status``.  So runumm keeps working exactly as before, and
the two never disagree.

Standard library only, so it works before ``runumm setup`` has run.  It
listens on 127.0.0.1 only, on a free port, and every API call must carry the
token it makes at start (in the address it opens): a web page in your
browser cannot drive it.

With pywebview installed (Setup page, or --install-window) it opens in a
window of its own, with menus; without it, in the browser.  Closing the
window closes the Manager, not UMM.  (UMM Manager design, stages 2 and 3.)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlsplit

HERE = Path(__file__).resolve().parent
PAGE = HERE / 'umm_manager' / 'index.html'
SURVEILLANCE_PAGE = HERE / 'umm_manager' / 'surveillance.html'
COMPAT = HERE / 'umm_gui' / 'compat.js'         # for older browsers
UNLOCK = HERE / 'media' / 'camera' / 'unlock.js'  # makes the key for encrypted recordings
ACTIONS = ('start', 'stop', 'restart')
AGENT_NAME = re.compile(r'[A-Za-z0-9][\w.-]{0,62}')
OTHER_ADDRESS = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::\d{1,5})?')
WATCH_FOR = 30.0           # seconds surveillance is still watched after a page last asked
RECENT = 50                # recordings in the Surveillance page's list
NODES_EVERY = 10.0         # seconds between asking the router which nodes answer
NODE_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$')
# runumm setup, as the Setup page's buttons run it: no terminal to ask in, so
# --defaults (install what is missing, build what is not built); setup all
# asks nothing anyway
SETUP_JOBS = {'setup': ['setup', '--defaults'], 'setup-all': ['setup', 'all']}
# what runumm prints when an install needed sudo's password and there was no
# terminal to type it in: the job then offers to finish in a terminal
SUDO_ASKS = 'sudo needs a password'
# the Manager's own jobs, run as umm_manager.py --FLAG
MANAGER_JOBS = {'install-window': '--install-window', 'install-desktop': '--install-desktop'}
# under pythonw (UMM Manager for Windows.cmd) every console program would flash a window
NO_WINDOW = {'creationflags': 0x08000000} if sys.platform == 'win32' else {}   # CREATE_NO_WINDOW
# web browsers to look for on Linux when the desktop names no default one
LINUX_BROWSERS = ('firefox', 'google-chrome', 'google-chrome-stable', 'chromium',
                  'chromium-browser', 'brave-browser', 'microsoft-edge', 'vivaldi',
                  'opera', 'epiphany', 'falkon', 'konqueror')


def setup_args(action: str, system: str = sys.platform) -> List[str]:
    """runumm's arguments for a Setup button.  On Linux with a desktop,
    unless the window was declined, the Manager's own window comes in the
    same run: its system packages then go with the rest, under one sudo."""
    args = list(SETUP_JOBS[action])
    if (system.startswith('linux') and has_display()
            and load_prefs().get('window_offer') != 'no'):
        args.append('--window')
    return args


def desktop_file(name: str) -> Optional[Path]:
    """Where the desktop entry NAME (firefox_firefox.desktop, say) is."""
    homes = [os.environ.get('XDG_DATA_HOME') or str(Path.home() / '.local' / 'share')]
    homes += (os.environ.get('XDG_DATA_DIRS') or '/usr/local/share:/usr/share').split(':')
    homes += ['/var/lib/snapd/desktop', '/var/lib/flatpak/exports/share',
              str(Path.home() / '.local' / 'share' / 'flatpak' / 'exports' / 'share')]
    for h in homes:
        p = Path(h) / 'applications' / name
        if h and p.is_file():
            return p
    return None


def linux_browser(which=shutil.which) -> Optional[List[str]]:
    """The command that opens an address in a web browser on Linux, without
    the address: the desktop's default browser, else the first one found.
    Not xdg-open or gio open: they go by what the address serves, and an
    HTML page can land in the desktop's HTML editor (LibreOffice Writer)."""
    try:
        r = subprocess.run(['xdg-settings', 'get', 'default-web-browser'],
                           capture_output=True, text=True, timeout=5)
        name = r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        name = ''
    if name.endswith('.desktop'):
        if which('gtk-launch'):
            return ['gtk-launch', name]
        path = desktop_file(name)
        if path and which('gio'):
            return ['gio', 'launch', str(path)]
    for b in LINUX_BROWSERS:
        if which(b):
            return [b]
    return None


def open_in_browser(url: str) -> None:
    """URL in the user's web browser."""
    if sys.platform.startswith('linux'):
        cmd = linux_browser()
        if cmd:
            try:
                subprocess.Popen(cmd + [url], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
                return
            except OSError:
                pass
    webbrowser.open(url)
MODE_VAR = 'UMM_RESTRICTED_MODE'
# set where the Manager was started: then that wins, and the Manager does not
# offer to change it (design section 5)
ENV_MODE = os.environ.get(MODE_VAR)


def prefs_path() -> Path:
    """The Manager's own preferences: the user's, outside every UMM folder."""
    return Path(os.environ.get('UMM_MANAGER_PREFS') or Path.home() / '.umm' / 'manager.json')


def load_prefs() -> dict:
    try:
        d = json.loads(prefs_path().read_text(encoding='utf-8'))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_prefs(**changes) -> dict:
    d = load_prefs()
    d.update(changes)
    path = prefs_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(d, indent=2) + '\n', encoding='utf-8')
    return d




def linux_window_command(ensurepip: Optional[bool] = None) -> Optional[List[str]]:
    """Linux: the one command that installs what the window needs from the
    system (GTK's WebKit, and venv support where it is missing), with this
    machine's installer; None where UMM knows no installer here."""
    from umm.tools.needs import installer, system_command, WINDOW_PACKAGES, VENV_PACKAGES
    inst = installer()
    if inst is None or inst.name not in WINDOW_PACKAGES:
        return None
    if ensurepip is None:
        ensurepip = has_module(sys.executable, 'ensurepip')
    pkgs = WINDOW_PACKAGES[inst.name] + ([] if ensurepip else VENV_PACKAGES.get(inst.name, []))
    return system_command(pkgs, inst)


def linux_window_packages() -> str:
    """What to show for the window's system packages: the command."""
    cmd = linux_window_command()
    return ' '.join(cmd) if cmd else ("PyGObject (python3-gi) and WebKit2GTK 4.1, "
                                      "with your package manager")
# the Files page: these files in the UMM folder (identities.conf has its own
# commands, runumm identity), at most this big
FILE_SUFFIXES = ('.conf', '.allow')
FILE_NOT = ('identities.conf',)
# NAME.conf.example is the start of NAME.local.conf, an agent's own settings
# (notify.conf.example -> notify.local.conf): listed even before it is made
FILE_EXAMPLE = '.conf.example'
FILE_MAX = 1 << 20
# Add from library: the zip as uploaded (the library's own limit is 20 MB),
# kept in .pids/incoming/ until it is added or an hour has passed; a file in
# it shown when it is text and no bigger than this
LIBRARY_ZIP_MAX = 20 << 20
LIBRARY_KEEP = 3600
LIBRARY_SHOW_MAX = 256 << 10
# --browser given: the user wants the browser, so the window is not offered
BROWSER_CHOSEN = {'yes': False}
LOG_LINES_MAX = 2000
PAGES = {'/': PAGE, '/surveillance': SURVEILLANCE_PAGE}


def console_python(exe: str = sys.executable) -> str:
    """The Python to run runumm with: under pythonw (UMM Manager for Windows.cmd) the
    python.exe beside it, so runumm and its agents get the usual one."""
    path = Path(exe)
    if path.name.lower() == 'pythonw.exe' and (path.parent / 'python.exe').exists():
        return str(path.parent / 'python.exe')
    return exe



def open_in_editor(path, launch=subprocess.Popen, startfile=None) -> None:
    """A text file in the user's own text editor.  On Windows, the editor
    set for its kind of file; .conf and .allow have none, so Notepad,
    which every Windows has."""
    if sys.platform == 'win32':
        startfile = startfile or os.startfile          # type: ignore[attr-defined]
        try:
            startfile(str(path), 'edit')
        except OSError:                                 # no editor for this kind
            launch(['notepad.exe', str(path)])
    elif sys.platform == 'darwin':
        launch(['open', '-t', str(path)])
    else:
        launch(['xdg-open', str(path)])

class Runumm:
    """runumm for one UMM folder: --json reads, and one action at a time."""

    def __init__(self, folder: Path, python: Optional[str] = None,
                 config: Optional[str] = None) -> None:
        self.folder = folder
        self.python = python or console_python()
        self.config = config
        self._lock = threading.Lock()
        self._job: Optional[dict] = None
        self._job_counter = 0
        self._job_proc: Optional[subprocess.Popen] = None
        self._status: Optional[dict] = None
        self._status_at = 0.0
        self._last_status: Optional[dict] = None     # never cleared: for the window's close
        self._nodes: Dict[tuple, dict] = {}     # (node, host): last answer and when
        self._nodes_at = 0.0
        self._nodes_busy = False
        self._nodes_error: Optional[str] = None
        self._watch: Optional[subprocess.Popen] = None
        self._watched: dict = {}                # what surveillance watch said last
        self._watch_asked = 0.0
        self._asking = False                 # whether to turn surveillance off
        self._boards_lock = threading.Lock()
        self.address = ''                       # this Manager's own, with its token

    def command(self, *args: str) -> List[str]:
        cmd = [self.python, str(self.folder / 'umm_ctl.py')]
        if self.config:
            cmd += ['--config', self.config]
        return cmd + list(args)

    @staticmethod
    def env() -> dict:
        env = dict(os.environ)
        env['NO_COLOR'] = '1'                 # plain text in the job's output
        env['PYTHONUNBUFFERED'] = '1'         # its lines as they come
        env['PYTHONIOENCODING'] = 'utf-8'     # and in UTF-8, as they are read (Windows)
        # the mode the user chose here, for what the Manager starts, unless
        # the environment the Manager came from says
        mode = load_prefs().get('mode')
        if not ENV_MODE and mode in ('open', 'restricted'):
            env[MODE_VAR] = mode.upper()
        return env

    def run_now(self, args: List[str], stdin_text: Optional[str] = None) -> dict:
        """A short runumm command (set, copy, console-password), waited for;
        not while an action runs.  stdin_text goes to its standard input,
        never on its command line."""
        with self._lock:
            if self._job and self._job['running']:
                raise RuntimeError(f"busy: {self._job['title']} is still running")
        r = subprocess.run(self.command(*args), cwd=str(self.folder), input=stdin_text or '',
                           capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120, env=self.env(),
                           **NO_WINDOW)
        with self._lock:
            self._status = None
        return {'code': r.returncode,
                'lines': [l.rstrip() for l in (r.stdout + r.stderr).splitlines() if l.strip()]}

    def set_mode(self, mode: str) -> dict:
        if mode not in ('open', 'restricted'):
            raise ValueError("the mode is 'open' or 'restricted'")
        if ENV_MODE:
            raise ValueError(f"{MODE_VAR}={ENV_MODE} where the Manager was started: "
                             "change it there")
        save_prefs(mode=mode)
        with self._lock:
            self._status = None
        return {'mode': mode}

    def local_conf(self) -> Path:
        if self.config:
            conf = Path(self.config)
            conf = conf if conf.is_absolute() else self.folder / conf
            return conf.with_name(conf.stem + '.local' + conf.suffix)
        return self.folder / 'umm.local.conf'

    def edit_local(self, launch=subprocess.Popen) -> dict:
        """Open umm.local.conf in the user's text editor (made if missing)."""
        path = self.local_conf()
        if not path.exists():
            path.write_text("# This machine's settings, laid over umm.conf "
                            "(umm.local.conf.example has examples).\n", encoding='utf-8')
        open_in_editor(path, launch)
        return {'file': str(path)}

    # -- the configuration files, edited on the Files page --------------------

    def main_conf(self) -> Path:
        if self.config:
            conf = Path(self.config)
            return conf if conf.is_absolute() else self.folder / conf
        return self.folder / 'umm.conf'

    def _file_map(self) -> Dict[str, Path]:
        """Name shown -> path: umm.conf, umm.local.conf, then the folder's
        other .conf and .allow files, and the NAME.local.conf of each
        NAME.conf.example, made or not.  Only these can be read or saved."""
        out: Dict[str, Path] = {}
        for path in (self.main_conf(), self.local_conf()):
            try:
                name = str(path.relative_to(self.folder))
            except ValueError:
                name = str(path)
            out[name] = path
        try:
            others = sorted(self.folder.iterdir(), key=lambda q: q.name.lower())
        except OSError:
            others = []
        for path in others:
            if (path.suffix in FILE_SUFFIXES and path.name not in FILE_NOT
                    and path.name not in out and path.is_file()):
                out[path.name] = path
        for name in self._examples():
            out.setdefault(name, self.folder / name)
        return dict(sorted(out.items(), key=lambda kv: (kv[1] not in
                                                        (self.main_conf(), self.local_conf()),
                                                        kv[0].lower())))

    def _examples(self) -> Dict[str, Path]:
        """NAME.local.conf -> NAME.conf.example, for each example in the folder
        (umm.local.conf.example is examples to copy from, not a start)."""
        out: Dict[str, Path] = {}
        try:
            found = list(self.folder.glob('*' + FILE_EXAMPLE))
        except OSError:
            found = []
        for ex in found:
            stem = ex.name[:-len(FILE_EXAMPLE)]
            if stem and '.' not in stem and ex.is_file() and stem + '.conf' not in FILE_NOT:
                out[stem + '.local.conf'] = ex
        out.pop(self.local_conf().name, None)
        return out

    def _start_text(self, name: str) -> str:
        """What a file not made yet starts as: its example, or nothing."""
        ex = self._examples().get(name)
        try:
            return ex.read_text(encoding='utf-8', errors='replace').replace('\r\n', '\n') if ex else ''
        except OSError:
            return ''

    @staticmethod
    def _private(path: Path) -> None:
        """A NAME.local.conf made here may hold passwords: only its owner reads it."""
        if path.name.endswith('.local.conf'):
            try:
                from umm.core.private import make_private
                make_private(path)
            except OSError:
                pass

    def _file(self, name: str) -> Path:
        path = self._file_map().get(str(name))
        if path is None:
            raise ValueError(f"{name}: not a file the Manager edits")
        return path

    @staticmethod
    def _stamp(data: Optional[bytes]) -> str:
        return hashlib.sha256(data).hexdigest() if data is not None else ''

    @staticmethod
    def _what(path: Path) -> str:
        """What a file is for: its first comment that says more than its name."""
        try:
            with open(path, encoding='utf-8', errors='replace') as f:
                head = [next(f, '') for _ in range(8)]
        except OSError:
            return ''
        for line in head:
            t = line.strip()
            if not t.startswith('#'):
                continue
            t = t.lstrip('#').strip()
            # its own name, or its example's (a file made from one keeps its first line)
            for own in (path.name, path.name.replace('.local.conf', FILE_EXAMPLE)):
                for sep in (' - ', ' -- ', ' \u2014 ', ': '):
                    if t.startswith(own + sep):
                        t = t[len(own) + len(sep):].strip()
            if t and t != path.name and any(c.isalnum() for c in t):
                return t[:120]
        return ''

    def files(self) -> dict:
        main, local = self.main_conf(), self.local_conf()
        out = []
        for name, path in self._file_map().items():
            ex = self._examples().get(name)
            what = ('the agents, groups and settings' if path == main
                    else f"this machine's settings, laid over {main.name}" if path == local
                    else self._what(path) or (self._what(ex) if ex else ''))
            out.append({'name': name, 'what': what, 'exists': path.exists(),
                        'checked': path in (main, local),
                        'example': ex.name if ex else None})
        return {'files': out, 'folder': str(self.folder)}

    def read_file(self, name: str) -> dict:
        path = self._file(name)
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            data = None
        if data is not None and len(data) > FILE_MAX:
            raise ValueError(f"{name} is too big to edit here: use a text editor")
        text = (self._start_text(name) if data is None
                else data.decode('utf-8', errors='replace').replace('\r\n', '\n'))
        return {'name': name, 'text': text, 'stamp': self._stamp(data), 'exists': data is not None,
                'example': None if data is not None else
                (self._examples()[name].name if name in self._examples() else None)}

    def file_stamp(self, name: str) -> dict:
        """The file as it is on disk now (changed in a text editor?)."""
        try:
            return {'stamp': self._stamp(self._file(name).read_bytes())}
        except FileNotFoundError:
            return {'stamp': ''}

    def save_file(self, name: str, text: str, stamp: str) -> dict:
        """Save a file edited on the Files page.  Refused if it changed on disk
        since it was read (stamp).  The old one is kept as NAME.bak.  umm.conf
        and umm.local.conf are kept only if runumm can use the result: a
        change that brings new errors is undone."""
        if not isinstance(text, str):
            raise ValueError('text is needed')
        path = self._file(name)
        try:
            old = path.read_bytes()
        except FileNotFoundError:
            old = None
        if self._stamp(old) != (stamp or ''):
            raise RuntimeError(f"{name} has changed since you opened it: open it again "
                               "(what you typed is lost if you do; copy it first)")
        if old is not None and b'\r\n' in old:
            text = text.replace('\r\n', '\n').replace('\n', '\r\n')
        new = text.encode('utf-8')
        if len(new) > FILE_MAX:
            raise ValueError(f"{name}: too big")
        if new == old:      # (a file not made yet is made, even unchanged)
            return {'saved': True, 'stamp': stamp, 'unchanged': True, 'errors': [], 'warnings': []}
        checked = path in (self.main_conf(), self.local_conf())
        before = set(self.json('validate').get('errors', [])) if checked else set()
        bak = path.with_name(path.name + '.bak')
        try:
            old_bak = bak.read_bytes()        # put back if this save is undone
        except OSError:
            old_bak = None
        if old is not None:
            bak.write_bytes(old)
        path.write_bytes(new)
        if old is None:
            self._private(path)
        with self._lock:
            self._status = None
        result = {'saved': True, 'stamp': self._stamp(new), 'errors': [], 'warnings': [],
                  'backup': bak.name if old is not None else None}
        if checked:
            try:
                v = self.json('validate')
            except RuntimeError as exc:
                v = {'errors': [str(exc)], 'warnings': []}
            fresh = [e for e in v.get('errors', []) if e not in before]
            if fresh:
                if old is None:
                    path.unlink()
                else:
                    path.write_bytes(old)
                    if old_bak is None:
                        bak.unlink()
                    else:
                        bak.write_bytes(old_bak)
                return {'saved': False, 'stamp': self._stamp(old), 'errors': fresh,
                        'warnings': []}
            result['errors'] = v.get('errors', [])
            result['warnings'] = v.get('warnings', [])
        return result

    def edit_file(self, name: str, launch=subprocess.Popen) -> dict:
        """A Files page file in the user's own text editor."""
        path = self._file(name)
        if not path.exists():
            path.write_text(self._start_text(name), encoding='utf-8')
            self._private(path)
        open_in_editor(path, launch)
        return {'file': str(path)}

    def json(self, what: str, timeout: float = 30) -> dict:
        r = subprocess.run(self.command('--json', what), cwd=str(self.folder),
                           capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout, env=self.env(),
                           **NO_WINDOW)
        try:
            return json.loads(r.stdout)
        except ValueError:
            raise RuntimeError((r.stderr or r.stdout or f'runumm {what} failed').strip())

    def status(self, max_age: float = 1.0) -> dict:
        """runumm --json status, at most once a second however many ask."""
        with self._lock:
            if self._status is not None and time.time() - self._status_at < max_age:
                return self._status
        data = self.json('status')
        with self._lock:
            self._status, self._status_at = data, time.time()
            self._last_status = data
        return data

    def running_here(self) -> int:
        """How many agents run on this machine, as last seen (no runumm call:
        the window asks this while it closes, and must not wait)."""
        st = self._last_status or {}
        return sum(1 for a in st.get('agents', []) if a.get('state') in ('running', 'restarting'))

    # ── other nodes ──────────────────────────────────────────────────────────

    def nodes(self, fresh: bool = False) -> dict:
        """The other machines' supervisors on this router (runumm --json
        nodes), as last heard: asked again in the background every
        NODES_EVERY seconds, or now when fresh.  A node that stops answering
        stays in the list, with when it was last heard from."""
        st = self.status(max_age=5)
        here = (st.get('node') or '').lower()
        with self._lock:
            # a node asks the main node's router; the main node, its own
            reachable = st.get('router', {}).get('running') or st.get('main') is False
            due = fresh or time.time() - self._nodes_at >= NODES_EVERY
            if not reachable:
                for e in self._nodes.values():
                    e['answering'] = False
            elif due and not self._nodes_busy:
                self._nodes_busy = True
                threading.Thread(target=self._ask_nodes, daemon=True).start()
            out = []
            from umm.nodes import this_machine_names
            mine = this_machine_names()
            for (node, host), e in sorted(self._nodes.items()):
                if node == here and (host or '').split('.')[0].lower() in mine:
                    continue                  # this machine: its own status says more
                out.append(dict(e))
            return {'here': st.get('node'), 'nodes': out, 'checked': self._nodes_at or None,
                    'checking': self._nodes_busy, 'error': self._nodes_error}

    def _ask_nodes(self) -> None:
        try:
            found = self.json('nodes', timeout=30)
            if not isinstance(found, list):
                raise RuntimeError('runumm nodes gave no list')
            now = time.time()
            from umm.nodes import this_machine_names
            mine = this_machine_names()
            short = lambda h: (h or '').split('.')[0].strip().lower()
            with self._lock:
                seen = set()
                for e in found:
                    key = ((e.get('node') or '').lower(), e.get('host') or '')
                    seen.add(key)
                    self._nodes[key] = {**e, 'seen': now, 'answering': True}
                hosts_now = {short(h) for _, h in seen}
                for key in list(self._nodes):
                    if key in seen:
                        continue
                    # gone quiet: forget it if it was a machine that answers
                    # now under another name (a node renamed), or this
                    # machine (whose own status says more); else keep it,
                    # with when it was last heard from
                    if short(key[1]) in hosts_now or short(key[1]) in mine:
                        del self._nodes[key]
                    else:
                        self._nodes[key]['answering'] = False
                self._nodes_error = None
        except Exception as exc:
            with self._lock:
                for e in self._nodes.values():
                    e['answering'] = False
                self._nodes_error = str(exc).splitlines()[-1] if str(exc) else 'runumm nodes failed'
        finally:
            with self._lock:
                self._nodes_at, self._nodes_busy = time.time(), False

    def forget_node(self, node: str, host: str) -> dict:
        """Take a machine that no longer answers off the list (one that has
        gone for good).  One that still answers cannot be: it would be back
        at the next look.  If it answers again later, it comes back."""
        key = (node.lower(), host)
        with self._lock:
            e = self._nodes.get(key)
            if e is None:
                raise ValueError(f"no node '{node}' on {host or 'an unknown host'} in the list")
            if e.get('answering'):
                raise ValueError(f"{node} still answers: stop its supervisor first")
            del self._nodes[key]
        return {'forgotten': node}

    def node_targets(self, node: str) -> Optional[Dict[str, dict]]:
        """Agents and groups on another node, from its last answer, or None
        when no node of that name has answered."""
        with self._lock:
            e = next((e for (n, _), e in self._nodes.items() if n == node.lower()), None)
        if e is None:
            return None
        rep = e.get('report') or {}
        out = {a['name']: a for a in rep.get('agents', []) if a.get('name')}
        for g in rep.get('groups', []):
            out.setdefault(g['name'], {'group': True, **g})
        return out

    # ── actions ──────────────────────────────────────────────────────────────

    def known_targets(self) -> Dict[str, dict]:
        """Agents and groups by name, from status: what an action may name."""
        st = self.status(max_age=5)
        out = {a['name']: a for a in st.get('agents', [])}
        for g in st.get('groups', []):
            out.setdefault(g['name'], {'group': True, **g})
        return out

    def check(self, action: str, target: Optional[str],
              node: Optional[str] = None) -> Optional[str]:
        """Why this action may not run, or None."""
        if node is not None:
            return self.check_node(action, target, node)
        if action in SETUP_JOBS or action in MANAGER_JOBS:
            return f"{action} takes no agent" if target else None
        if action == 'install':
            return None if target is None or target in self.known_targets() \
                else f"no agent or group named '{target}'"
        if action not in ACTIONS:
            return f"unknown action '{action}'"
        if target is None:
            return None
        known = self.known_targets()
        if target not in known:
            return f"no agent or group named '{target}'"
        a = known[target]
        if a.get('foreground') and action != 'stop':
            return (f"{target} runs in a terminal: start it from the command line "
                    f"(./runumm start {target})")
        if a.get('group') and action != 'stop' and a.get('agents') and all(
                (known.get(n) or {}).get('foreground') for n in a['agents']):
            return (f"the agents in {target} each run in a terminal: open each "
                    f"with Open in Terminal")
        return None

    def check_node(self, action: str, target: Optional[str], node: str) -> Optional[str]:
        if not NODE_NAME.match(node):
            return f"'{node}' is not a node name"
        if action not in ACTIONS:
            return f"'{action}' is not for another node (start, stop or restart)"
        known = self.node_targets(node)
        if known is None:
            return f"no node named '{node}' has answered"
        if not target:
            # start with no name: that node's default agents not running
            return None if action == 'start' else f"{action} on {node} needs an agent or group"
        if target not in known:
            return f"no agent or group named '{target}' on {node}"
        a = known[target]
        if a.get('foreground') and action != 'stop':
            return f"{target} runs in a terminal: start it on {node} itself"
        return None

    def run(self, action: str, target: Optional[str] = None,
            node: Optional[str] = None) -> dict:
        """Start a runumm action in the background; its output is the job's.
        With node, runumm --node NODE asks that machine's supervisor."""
        why = self.check(action, target, node)
        if why:
            raise ValueError(why)
        with self._lock:
            if self._job and self._job['running']:
                raise RuntimeError(f"busy: {self._job['title']} is still running")
            self._job_counter += 1
            if action in SETUP_JOBS:
                args = setup_args(action)
                argv = self.command(*args)
                title = ' '.join(args)
            elif action in MANAGER_JOBS:
                argv = [self.python, str(self.manager_script()), MANAGER_JOBS[action],
                        '--folder', str(self.folder)]
                title = action.replace('-', ' ')
            elif action == 'install':
                # what the agents need, installed without asking (the user said
                # yes in the window); sudo may not ask for a password here
                argv = self.command('needs', *([target] if target else []), '--install', '--yes')
                title = f"needs {target + ' ' if target else ''}--install"
            elif node:
                argv = self.command('--node', node, action, *([target] if target else []))
                title = f"--node {node} {action}" + (f" {target}" if target else '')
            else:
                argv = self.command(action, *([target] if target else []))
                title = f"{action} {target}" if target else action
            job = self._new_job(title, action, target, node)
        threading.Thread(target=self._run_job, args=(job, argv), daemon=True).start()
        return self.job_view(job)

    def _new_job(self, title: str, action: str, target=None, node=None) -> dict:
        self._job = {'id': self._job_counter, 'title': title, 'running': True,
                     'code': None, 'lines': [], 'started': time.time(), 'node': node,
                     'action': action, 'target': target, 'sudo': False}
        return self._job

    # ── surveillance ─────────────────────────────────────────────────────────

    def surveillance(self) -> dict:
        """What the Surveillance page shows: runumm surveillance watch says it
        every few seconds, for as long as a page asks."""
        self._watch_asked = time.time()
        with self._lock:
            if self._watch is None or self._watch.poll() is not None:
                self._watched = {}
                self._watch = subprocess.Popen(
                    self.command('surveillance', 'watch'), cwd=str(self.folder), env=self.env(),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **NO_WINDOW)
                threading.Thread(target=self._read_watch, args=(self._watch,), daemon=True).start()
        w = self._watched
        return {'report': w.get('report'), 'why': w.get('why'),
                'age': round(time.time() - w['at'], 1) if w.get('at') else None, 'job': self.job(),
                'listen': self.listening()}

    def listening(self) -> list:
        """The cameras whose sound is heard on the Surveillance page: kept
        here, as the page's own address, and so its storage, changes."""
        try:
            kept = json.loads((self.folder / '.pids' / 'surveillance-listen.json').read_text(encoding='utf-8'))
            return sorted(n for n in kept if isinstance(n, int))
        except (OSError, ValueError, TypeError):
            return []

    def listen(self, camera, on: bool) -> dict:
        """Hear this camera on the Surveillance page, or not."""
        if isinstance(camera, bool) or not isinstance(camera, int) or not 0 <= camera < 1 << 31:
            raise ValueError('a camera is a number')
        with self._lock:
            now = set(self.listening()) - {camera} | ({camera} if on else set())
            note = self.folder / '.pids' / 'surveillance-listen.json'
            note.parent.mkdir(exist_ok=True)
            note.write_text(json.dumps(sorted(now)), encoding='utf-8')
        return {'listen': sorted(now)}

    def _read_watch(self, proc: subprocess.Popen) -> None:
        said = ''
        for raw in proc.stdout:
            line = raw.decode('utf-8', errors='replace').strip()
            try:
                doc = json.loads(line) if line.startswith('{') else None
            except ValueError:
                doc = None
            if doc is None:
                said = line or said                # why it ended, if it does
            elif 'error' in doc:
                self._watched = {**self._watched, 'why': doc['error']}
            else:
                self._watched = {'report': doc, 'at': time.time(), 'why': None}
            if time.time() - self._watch_asked > WATCH_FOR:
                proc.stdin.close()                 # nobody is looking: it ends
                break
        proc.stdout.close()
        proc.wait()
        if said and not self._watched.get('report'):
            self._watched = {'why': said}

    def surveillance_do(self, do: str, agents=None, more=None) -> dict:
        """on, off, choose (agents), controls, add (more: device), remove, record or forget (more: camera,
        and for record how, with, after, watched and also), other (more:
        address, or '' for none), as a job."""
        def number(v):
            if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v < 1 << 31:
                raise ValueError('a camera is a number')
            return str(v)
        more = more or {}
        words = {'on': ['start'], 'setup': ['setup'] + (['window'] if (more or {}).get('window') is True else []), 'off': ['stop'], 'choose': ['choose'], 'controls': ['controls'],
                 'add': ['add'], 'remove': ['remove'], 'record': ['record'], 'forget': ['forget'], 'resume': ['resume'],
                 'encrypt': ['encrypt', 'on' if (more or {}).get('yes') is True else 'off'],
                 'autostart': ['autostart', 'on' if (more or {}).get('yes') is True else 'off']}.get(do)
        if do == 'other':
            address = str(more.get('address') or '').strip()
            if address and not OTHER_ADDRESS.fullmatch(address):
                raise ValueError('an address is like 192.168.1.50, or a name like attic.local')
            words = ['other', address or 'off']
        if words is None:
            raise ValueError(f"unknown action '{do}'")
        if do == 'add':
            device = more.get('device')
            if not isinstance(device, str) or not device.strip() or len(device) > 200 or device.startswith('-') or not device.isprintable():
                raise ValueError('choose a camera')
            words = ['add', device.strip()]
        if do == 'choose':
            if not isinstance(agents, list) or not agents \
                    or not all(isinstance(a, str) and AGENT_NAME.fullmatch(a) for a in agents):
                raise ValueError('choose at least one agent')
            words = words + agents
        if do in ('record', 'forget', 'remove'):
            words = words + (['first'] if do == 'remove' and more.get('first') is True else [number(more.get('camera'))])
        if do == 'record':
            how, also = more.get('how'), more.get('also')
            if how not in ('itself', 'with', 'always', 'never') or not isinstance(also, list):
                raise ValueError('say when to record it')
            after = more.get('after')
            if after is not None and (isinstance(after, bool) or not isinstance(after, int) or not 0 <= after <= 86400):
                raise ValueError('how long to go on is a number of seconds')
            words += [how] + ([number(more.get('with'))] if how == 'with' else []) \
                + (['after', str(after)] if after is not None and how in ('itself', 'with') else []) + (['watched'] if more.get('watched') else []) + ['also'] + ([number(n) for n in also] or ['none'])
        with self._lock:
            if self._job and self._job['running']:
                raise RuntimeError(f"busy: {self._job['title']} is still running")
            self._job_counter += 1
            job = self._new_job('surveillance ' + ' '.join(words), 'surveillance-' + do)
        threading.Thread(target=self._run_job, args=(job, self.command('surveillance', *words)),
                         daemon=True).start()
        return self.job_view(job)

    def surveillance_off(self) -> dict:
        """Ask first, in umm_dialog's window; then turn it off, if that was the
        answer: here, so it is done even if the page has gone.  'answer' is
        None if it could not be asked, for the page to ask instead."""
        with self._lock:
            if self._asking:
                return {'answer': 'on', 'why': 'already asking', 'job': None}
            self._asking = True
        try:
            r = subprocess.run(self.command('surveillance', 'ask'), cwd=str(self.folder), stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180, env=self.env(), **NO_WINDOW)
            last = r.stdout.decode('utf-8', errors='replace').strip().splitlines()[-1:]
            said = json.loads(last[0]) if last else {}
            answer, why = said.get('answer'), str(said.get('why') or '')
        except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired) as exc:
            answer, why = None, str(exc)
        finally:
            self._asking = False
        return {'answer': answer, 'why': why, 'job': self.surveillance_do('off') if answer == 'off' else None}

    def recording_key(self, key) -> dict:
        """The key recordings are to be locked with, which the page has just
        made.  The private half is in it only as the password and the recovery
        key lock it, and neither of those is ever sent here."""
        if not isinstance(key, dict):
            raise ValueError('that is not a key')
        folder = str(self.folder)
        code = ('import json, sys; sys.path.insert(0, sys.argv[1]); from media.camera import locked\n'
                'try: old = locked.load()\n'
                'except (OSError, ValueError): old = None\n'
                'try: locked.save({**json.load(sys.stdin), "on": bool(old and old["on"])}); print("saved")\n'
                'except (OSError, ValueError) as exc: print(exc)')
        import platform
        node = (self._watched.get('report') or {}).get('node') or platform.node().split('.')[0]
        r = subprocess.run([sys.executable, '-c', code, folder], cwd=folder, env=self.env(), stdout=subprocess.PIPE,
                           input=json.dumps({**key, 'node': node}).encode('utf-8'),
                           stderr=subprocess.STDOUT, timeout=60, **NO_WINDOW)
        said = r.stdout.decode('utf-8', errors='replace').strip()
        if said != 'saved':
            raise ValueError(said[-300:] or 'it could not be saved')
        return {'ok': True}

    def boards(self) -> dict:
        """The UMM boards plugged in by USB (runumm board)."""
        return self._board(['list'])

    def board_set(self, port: str, changes) -> dict:
        """Save settings on a board.  They hold a Wi-Fi password, so they go
        to runumm's standard input, never on its command line."""
        if not port or port.startswith('-') or not isinstance(changes, dict):
            raise ValueError('say which board, and what to set')
        return self._board(['set', '--port', port, '--stdin'], json.dumps(changes))

    def _board(self, words: List[str], stdin_text: str = '') -> dict:
        with self._boards_lock:                   # one at a time on the USB port
            r = subprocess.run(self.command('--json', 'board', *words), cwd=str(self.folder),
                               input=stdin_text.encode('utf-8'), stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=60, env=self.env(), **NO_WINDOW)
        said = r.stdout.decode('utf-8', errors='replace').strip()
        try:
            d = json.loads(said.splitlines()[-1])
        except (ValueError, IndexError):
            raise ValueError((said or r.stderr.decode('utf-8', errors='replace').strip())[-500:]
                             or 'runumm board said nothing')
        if d.get('error'):
            raise ValueError(d['error'])
        return d

    def surveillance_needs(self) -> dict:
        """What has to be installed before it can be turned on; and whether to
        install the app's own window with it."""
        r = subprocess.run(self.command('--json', 'surveillance', 'setup', 'check'), cwd=str(self.folder),
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=120, env=self.env(), **NO_WINDOW)
        said = r.stdout.decode('utf-8', errors='replace')
        try:
            info = self.manager_info()
            return {**json.loads(said), 'window': bool(info['offer_window']),
                    # its window is installed, and this one is in the browser
                    'can_move': bool(info['webview'] and not info['window'] and not info['browser_chosen'])}
        except ValueError:
            raise ValueError(said.strip()[-500:] or 'it could not be checked')

    def resume_at_login(self, wait: float = 900) -> None:
        """UMM Surveillance has been opened: if that is because the computer
        has just started, surveillance starts too.  macOS may have opened the
        app by itself first, so the mark login leaves is looked for a while."""
        from umm.tools import autostart
        until = time.monotonic() + wait
        while time.monotonic() < until:
            note = autostart.take_mark(self.folder)
            if note:
                env = {**self.env(), MODE_VAR: str(note.get('mode') or 'RESTRICTED')}
                print('Starting surveillance, as this computer has just started', flush=True)
                subprocess.run(self.command('surveillance', 'resume'), cwd=str(self.folder), env=env,
                               stdin=subprocess.DEVNULL, **NO_WINDOW)
                return
            time.sleep(3)

    def recordings(self) -> list:
        """The newest recordings, from the recording viewer on this machine."""
        from urllib.request import urlopen
        url = ((self._watched.get('report') or {}).get('replay')) or ''
        if not re.fullmatch(r'http://localhost:\d+/', url):
            raise ValueError('the recording viewer is not running on this computer')
        try:
            with urlopen(url + 'recordings.json?known=1', timeout=12) as r:
                got = json.loads(r.read())
                # a camera that is always recorded would fill the list by itself
                return ([x for x in got if x.get('cause') != 'always'] or got)[:RECENT]
        except (OSError, ValueError):
            raise ValueError('nothing that keeps recordings is answering')

    def manager_script(self) -> Path:
        own = self.folder / 'umm_manager.py'
        return own if own.exists() else HERE / 'umm_manager.py'

    def _run_job(self, job: dict, argv: List[str]) -> None:
        try:
            proc = subprocess.Popen(argv, cwd=str(self.folder),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, env=self.env(), **NO_WINDOW)
            self._job_proc = proc
            for raw in proc.stdout:
                line = raw.decode('utf-8', errors='replace').rstrip()
                if line.strip():
                    job['lines'].append(line)
                    if SUDO_ASKS in line:      # an install sudo could not ask for
                        job['sudo'] = True
                    if len(job['lines']) > 2 * LOG_LINES_MAX:     # a job that goes on and on
                        del job['lines'][:-LOG_LINES_MAX]
            job['code'] = proc.wait()
            proc.stdout.close()
        except Exception as exc:
            job['lines'].append(f"[Manager] could not run runumm: {exc}")
            job['code'] = -1
        finally:
            job['running'] = False
            self._job_proc = None
            with self._lock:
                self._status = None           # what changed shows at once
                if job.get('node'):
                    self._nodes_at = 0.0      # and on the other node

    def stop_job(self) -> dict:
        """Stop the running job (one that goes on: runumm itself, not the
        agents it has started, which run apart from it)."""
        job, proc = self._job, self._job_proc
        if not job or not job['running'] or proc is None:
            raise ValueError('nothing is running')
        job['lines'].append('[Manager] stopped')
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        return {'stopped': True}

    def job(self) -> Optional[dict]:
        with self._lock:
            return self.job_view(self._job) if self._job else None

    @staticmethod
    def job_view(job: dict) -> dict:
        return {k: (list(v) if k == 'lines' else v) for k, v in job.items()}

    # ── what the agents need ─────────────────────────────────────────────────

    def needs(self, target: Optional[str]) -> dict:
        """runumm needs TARGET --json: what starting it needs that is missing."""
        if target is not None and target not in self.known_targets():
            raise ValueError(f"no agent or group named '{target}'")
        r = subprocess.run(self.command('--json', 'needs', *([target] if target else [])),
                           cwd=str(self.folder), stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120, env=self.env(),
                           **NO_WINDOW)
        try:
            return json.loads(r.stdout)
        except ValueError:
            raise ValueError((r.stdout + r.stderr).strip()[-500:] or 'runumm needs failed')

    # ── setup ────────────────────────────────────────────────────────────────

    def setup_check(self) -> dict:
        """runumm setup check: what is installed and built (changes nothing)."""
        r = subprocess.run(self.command('setup', 'check'), cwd=str(self.folder),
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding='utf-8', errors='replace',
                           timeout=180, env=self.env(), **NO_WINDOW)
        lines = [l.rstrip() for l in (r.stdout + r.stderr).splitlines()]
        return {'code': r.returncode, 'lines': lines}

    def manager_info(self) -> dict:
        """The Manager itself: its window, and what the Setup page offers."""
        vpy = venv_python(self.folder)
        python = str(vpy) if vpy.exists() else self.python
        linux = sys.platform.startswith('linux')
        return {
            'window': WINDOW['open'],
            'browser_chosen': BROWSER_CHOSEN['yes'],
            'system': sys.platform,
            'python': self.python,
            'window_python': python,
            'webview': window_ready(python),
            'webkit': linux_window_ready(self.folder) if linux else None,
            'display': has_display(),
            'linux_packages': linux_window_packages() if linux else None,
            'desktop_entry': str(desktop_entry_path()) if linux else None,
            'desktop_installed': linux and desktop_entry_path().exists(),
            'env_mode': ENV_MODE,
            'chosen_mode': load_prefs().get('mode'),
            'local_conf': str(self.local_conf()),
            'needs_setup': needs_setup(self),
            # offer the window when the Manager starts in the browser
            'offer_window': (not WINDOW['open'] and not BROWSER_CHOSEN['yes'] and has_display()
                             and load_prefs().get('window_offer') != 'no'
                             and not window_ready(python)
                             # Linux: Setup brings its system packages, with the rest
                             and (not linux or linux_window_ready(self.folder))),
        }

    # ── agents that run in a terminal ────────────────────────────────────────

    def terminal(self, target: str, system: Optional[str] = None,
                 launch=subprocess.Popen, install: bool = False,
                 window: bool = False, options: str = '',
                 setup: Optional[str] = None, surveillance: bool = False) -> dict:
        """Open a terminal window running ``runumm start TARGET``, for the
        agents that need one (the parser, the send tool).

        The window gets a small script in .pids/ rather than a long command:
        it goes to the UMM folder, sets the UMM_ variables the Manager has
        (the mode above all: a terminal opened by macOS does not inherit
        them), and waits for Enter at the end so an error can be read.
        Where there is no desktop to open a window on, it says so and gives
        the command to type."""
        known = self.known_targets()
        a = known.get(target)
        system = system or sys.platform
        if window:
            # the app window's system packages and pywebview, where sudo can
            # ask for the password
            run = ([self.python, str(self.folder / 'umm_manager.py')] if system == 'win32'
                   else [str(manager_script(self.folder))])
            script = self.terminal_script('window', system, argv=[*run, '--install-window'])
            typed = ('./runumm ' if system != 'win32' else 'runumm.cmd ') + 'manager --install-window'
            target = 'window'
        elif surveillance:
            # what the cameras need, where sudo can ask for the password
            args = ['surveillance', 'setup', 'window']
            script = self.terminal_script('surveillance-setup', system, args=args)
            typed = ('./runumm ' if system != 'win32' else 'runumm.cmd ') + ' '.join(args)
            target = 'Surveillance'
        elif setup:
            # Set up (everything) again, where sudo can ask for the password
            # that the job had nobody to type
            if setup not in SETUP_JOBS:
                raise ValueError(f"unknown setup '{setup}'")
            args = setup_args(setup, system)
            script = self.terminal_script('setup', system, args=args)
            typed = ('./runumm ' if system != 'win32' else 'runumm.cmd ') + ' '.join(args)
            target = 'setup'
        elif install:
            # installing what TARGET needs, where sudo can ask for the password
            if target and a is None:
                raise ValueError(f"no agent or group named '{target}'")
            args = ['needs', *([target] if target else []), '--install']
            script = self.terminal_script(target or 'umm', system, args=args)
            typed = ('./runumm ' if system != 'win32' else 'runumm.cmd ') + ' '.join(args)
        else:
            if a is None or a.get('group'):
                raise ValueError(f"no agent named '{target}'")
            if not a.get('foreground'):
                raise ValueError(f"{target} runs in the background: use Start")
            extra = agent_options(options, system)
            args = ['start', target, *(['--', *extra] if extra else [])]
            script = self.terminal_script(target, system, args=args, start=True)
            typed = (('./runumm ' if system != 'win32' else 'runumm.cmd ')
                     + ' '.join(shlex.quote(x) for x in args))
        argv = terminal_argv(system, script, f"UMM {target}", env=os.environ)
        if argv is None:
            return {'opened': False, 'command': typed,
                    'why': ('no terminal program found to open'
                            if system.startswith('linux') and has_display()
                            else 'no desktop to open a terminal on (no DISPLAY)')}
        try:
            launch(argv, cwd=str(self.folder), stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **NO_WINDOW)
        except OSError as exc:
            return {'opened': False, 'command': typed, 'why': f'could not open a terminal: {exc}'}
        return {'opened': True, 'command': typed, 'terminal': argv[0]}

    def terminal_script(self, target: str, system: str,
                        args: Optional[List[str]] = None,
                        argv: Optional[List[str]] = None,
                        start: bool = False) -> Path:
        """argv: a command of its own instead of runumm's.  start: args
        start an agent (with its options), rather than install."""
        pids = self.folder / '.pids'
        pids.mkdir(exist_ok=True)
        cmd = argv or self.command(*(args or ['start', target]))
        args = None if start else (args or (['window'] if argv else None))
        umm_vars = {k: v for k, v in os.environ.items()
                    if k.startswith('UMM_') and k.replace('_', '').isalnum()}
        if system == 'win32':
            path = pids / f'terminal-{target}.cmd'
            lines = ['@echo off', f'title UMM {target}', f'cd /d "{self.folder}"']
            lines += [f'set "{k}={v}"' for k, v in sorted(umm_vars.items())]
            lines.append(subprocess.list2cmdline(cmd))
            path.write_text('\r\n'.join(lines) + '\r\n', encoding='utf-8')
            return path
        name = f"{'install-' if args else 'terminal-'}{target}"
        path = pids / (f'{name}.command' if system == 'darwin' else f'{name}.sh')
        lines = ['#!/bin/sh', f"printf '\\033]0;UMM {target}\\007'",
                 f'cd {shlex.quote(str(self.folder))} || exit 1']
        lines += [f'export {k}={shlex.quote(v)}' for k, v in sorted(umm_vars.items())]
        lines += [' '.join(shlex.quote(c) for c in cmd),
                  'echo', ("printf 'UMM: finished. Press Enter to close. The UMM Manager "
                           "opens in its window by itself.'" if argv else
                           "printf 'UMM: finished. Press Enter to close, then Start in the "
                           "UMM Manager.'" if args else
                           "printf 'UMM: %s has stopped. Press Enter to close.' "
                           + shlex.quote(target)), 'read _']
        path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        path.chmod(0o700)
        return path

    def agent_help(self, target: str) -> dict:
        """runumm help TARGET: an agent's own options, for the options box."""
        if target not in self.known_targets():
            raise ValueError(f"no agent named '{target}'")
        try:
            r = subprocess.run(self.command('help', target), cwd=str(self.folder),
                               env=self.env(), capture_output=True, text=True, encoding='utf-8', errors='replace',
                               timeout=30, stdin=subprocess.DEVNULL, **NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {'text': f'could not ask: {exc}'}
        return {'text': (r.stdout + r.stderr).strip()}

    # ── logs ─────────────────────────────────────────────────────────────────

    def log(self, agent: Optional[str], lines: int) -> dict:
        st = self.status(max_age=5)
        path = st.get('log_file')
        if not path:
            return {'file': None, 'lines': []}
        tag = None
        if agent:
            a = next((x for x in st.get('agents', []) if x['name'] == agent), None)
            if a is None:
                raise ValueError(f"no agent named '{agent}'")
            tag = f"[{a['display_name']}"
        out: List[str] = []
        try:
            with open(path, 'rb') as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 4_000_000))      # the last 4 MB is plenty
                for raw in f:
                    line = raw.decode('utf-8', errors='replace').rstrip('\r\n')
                    if tag is None or tag in line:
                        out.append(line)
        except OSError as exc:
            return {'file': path, 'lines': [], 'error': str(exc)}
        return {'file': path, 'lines': out[-lines:]}


    # ── Add from library (runumm library) ─────────────────────────────────────

    def _incoming(self) -> Path:
        # beside the confs runumm uses (as its library/ is)
        conf = (self.folder / self.config).resolve() if self.config else self.folder
        return (conf.parent if self.config else conf) / '.pids' / 'incoming'

    def _upload(self, upload: str) -> Path:
        if not re.fullmatch(r'[\w-]{8,64}', upload or ''):
            raise ValueError('choose the zip again')
        path = self._incoming() / f'{upload}.zip'
        if not path.is_file():
            raise ValueError('choose the zip again (the one chosen is no longer here)')
        return path

    def library_upload(self, data: bytes, filename: str = '') -> dict:
        """Keep an uploaded zip for library_check / library_add; returns its id."""
        if not data:
            raise ValueError('the file is empty')
        if len(data) > LIBRARY_ZIP_MAX:
            raise ValueError('too big for a library entry (20 MB at most)')
        if not data.startswith(b'PK'):
            raise ValueError(f"{filename or 'that file'} is not a zip")
        inc = self._incoming()
        inc.mkdir(parents=True, exist_ok=True)
        now = time.time()
        for old in inc.glob('*.zip'):          # ones never added
            try:
                if now - old.stat().st_mtime > LIBRARY_KEEP:
                    old.unlink()
            except OSError:
                pass
        upload = secrets.token_urlsafe(12)
        path = inc / f'{upload}.zip'
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        return {'upload': upload, 'filename': filename}

    def _library_json(self, args: List[str]) -> dict:
        r = subprocess.run(self.command('--json', 'library', *args), cwd=str(self.folder),
                           capture_output=True, text=True, encoding='utf-8', errors='replace',
                           timeout=120, env=self.env(), **NO_WINDOW)
        try:
            return json.loads(r.stdout)
        except ValueError:
            raise RuntimeError((r.stderr or r.stdout or 'runumm library failed').strip())

    @staticmethod
    def _zip_files(path: Path) -> List[dict]:
        import zipfile
        with zipfile.ZipFile(path) as z:
            return [{'path': i.filename, 'size': i.file_size} for i in z.infolist()
                    if not i.is_dir() and not library_leftover(i.filename)]

    def library_check(self, upload: str) -> dict:
        """runumm library add ZIP --check --json, and the files in it."""
        path = self._upload(upload)
        rep = self._library_json(['add', str(path), '--check'])
        try:
            rep['files'] = self._zip_files(path)
        except Exception:
            rep['files'] = []
        return rep

    def library_file(self, upload: str, name: str) -> dict:
        """One file of an uploaded zip, to read before adding it: text only."""
        import zipfile
        path = self._upload(upload)
        with zipfile.ZipFile(path) as z:
            try:
                info = z.getinfo(name)
            except KeyError:
                raise ValueError(f'no {name} in the zip')
            if info.file_size > LIBRARY_SHOW_MAX:
                return {'name': name, 'text': None, 'why': f'{info.file_size // 1024} KB: too big to show here'}
            data = z.read(info)
        if b'\0' in data:
            return {'name': name, 'text': None, 'why': 'not text'}
        return {'name': name, 'text': data.decode('utf-8', errors='replace')}

    def library_add(self, upload: str, open_permissions: bool = False) -> dict:
        path = self._upload(upload)
        r = self.run_now(['library', 'add', str(path), '--yes']
                         + (['--open-permissions'] if open_permissions else []))
        if r['code'] == 0:
            self.library_cancel(upload)
        return r

    def library_cancel(self, upload: str) -> dict:
        try:
            self._upload(upload).unlink()
        except (ValueError, OSError):
            pass
        return {'ok': True}

    def library_remove(self, name: str) -> dict:
        return self.run_now(['library', 'remove', name])


# what cmd.exe would act on in a .cmd file, whatever the quoting
CMD_SPECIAL = set('&|<>^%!"')


def library_leftover(name: str) -> bool:
    """What Finder's Compress adds: runumm library add sets these aside."""
    parts = name.split('/')
    return parts[0] == '__MACOSX' or parts[-1] == '.DS_Store' or parts[-1].startswith('._')


def agent_options(text: str, system: str = sys.platform) -> List[str]:
    """The options typed for one start of a terminal agent, as words.
    They go to the agent after '--', each quoted in the terminal's script,
    so the shell runs nothing of them.  ValueError if they cannot be read."""
    text = (text or '').strip()
    if not text:
        return []
    # a Mac types typographic quotes; they mean plain ones here
    text = text.translate(str.maketrans({'\u201c': '"', '\u201d': '"', '\u2018': "'", '\u2019': "'"}))
    try:
        if system == 'win32':
            # a backslash is part of a path there (examples\tank\tank.conf),
            # not an escape: split as cmd does, then take the quotes off
            words = [w[1:-1] if len(w) > 1 and w[0] == w[-1] and w[0] in '"\'' else w
                     for w in shlex.split(text, posix=False)]
        else:
            words = shlex.split(text)
    except ValueError as exc:
        raise ValueError(f"cannot read the options: {exc}") from None
    if system == 'win32' and any(c in CMD_SPECIAL for w in words for c in w):
        raise ValueError("on Windows the options cannot contain & | < > ^ % ! or quotes "
                         "inside a value: type the command in a terminal instead")
    if len(words) > 40 or any(len(w) > 500 for w in words):
        raise ValueError("too many options")
    return words


WINDOW = {'open': False, 'main': None}       # set once the Manager is in its own window
# closing the window while UMM runs: the page asks first (Cancel, leave it
# running, or stop it); closed again while it asks, the window closes
CLOSE = {'ok': False, 'asked': 0.0, 'now': None}
CLOSE_ASK_FOR = 60.0


def window_closing(runumm: 'Runumm', ask, now: Optional[float] = None) -> bool:
    """The window is closing: True lets it close, False keeps it open while
    the page asks (ask() does that)."""
    now = time.time() if now is None else now
    if CLOSE['ok'] or runumm.running_here() == 0:
        return True
    if now - CLOSE['asked'] < CLOSE_ASK_FOR:      # asked already: closed again
        return True
    CLOSE['asked'] = now
    threading.Thread(target=ask, daemon=True).start()
    return False


def close_answer(action: str) -> dict:
    """The page's answer: cancel (stay open), or close (UMM left as it is,
    or already stopped by the page)."""
    if action == 'cancel':
        CLOSE['asked'] = 0.0
        return {'closing': False}
    if action != 'close':
        raise ValueError(f"unknown answer '{action}'")
    if CLOSE['now'] is None:
        raise ValueError('the Manager is not in a window')
    CLOSE['ok'] = True
    threading.Timer(0.3, CLOSE['now']).start()     # the page gets its answer first
    return {'closing': True}
# the console's pages, each in a window of its own once the Manager has one
WEB_PAGES = {'': 'UMM Console', '/agents': 'UMM Agents', '/surveillance': 'UMM Surveillance',
             # the demos' own pages (the Agents page links them for their groups)
             '/chess': 'UMM Chess', '/tank': 'UMM Tank', '/conveyor': 'UMM Conveyor', '/feed': 'UMM Feeds'}
# one agent's panel (the Agents page's Own window): the console's Agents page
# embedded for that agent only
AGENT_PANEL = re.compile(r'/agents\?embed=1&agent=([\w.%-]{1,80})(?:&mtype=(\d{1,6}))?(?:&node=([\w.%-]{1,120}))?')
WEB_WINDOWS: Dict[str, object] = {}
WEB_TITLES: Dict[str, str] = {}
WEB_LOCK = threading.Lock()


def webview_storage() -> Path:
    """Where the windows keep their pages' storage (as a browser would), so
    localStorage works in them: without it the window on Linux has none."""
    return Path(os.environ.get('UMM_MANAGER_PREFS') or Path.home() / '.umm' / 'manager.json'
                ).parent / 'webview'


NEEDS_SETUP = ('UMM is not set up yet: the web console needs Python packages (websockets) '
               'that Setup installs. Press Setup, then Set up, then Start UMM.')


def umm_python(runumm: 'Runumm') -> str:
    """The Python UMM's agents run with: the folder's .venv, else the Manager's."""
    vpy = venv_python(runumm.folder)
    return str(vpy) if vpy.exists() else runumm.python


def needs_setup(runumm: 'Runumm') -> bool:
    """Setup has not installed the packages UMM needs (the console's
    websockets the sign of them)."""
    return not has_module(umm_python(runumm), 'websockets')


CONSOLE_READY = 'Each browser tab connects'     # the last line it prints as it starts


def console_state(runumm: 'Runumm') -> dict:
    """Whether the web console answers on its port; if not, why, from its
    log (the agents' panels and Own window are its pages)."""
    import socket
    st = runumm.status()
    port = st.get('gui_port')
    if not port:
        return {'up': False, 'why': 'UMM has no console port (gui_port in umm.conf).'}
    host = (st.get('gui_host') or 'localhost').strip()
    if host in ('', 'all', '*', '0.0.0.0', '127.0.0.1', '::1'):
        host = 'localhost'
    try:
        with socket.create_connection((host, int(port)), timeout=0.8):
            return {'up': True, 'why': ''}
    except OSError:
        pass
    if needs_setup(runumm):
        return {'up': False, 'why': NEEDS_SETUP, 'setup': True}
    if not st.get('router', {}).get('running') and st.get('main') is not False:
        return {'up': False, 'why': 'UMM is not running: press Start UMM (Home) first.'}
    log = Path(st.get('log_dir') or runumm.folder / 'logs')
    if not log.is_absolute():
        log = runumm.folder / log
    tail = ''
    try:
        tail = (log / 'umm_gui' / 'server.log').read_text('utf-8', errors='replace')[-2000:]
    except OSError:
        pass
    if 'websockets module not found' in tail:
        why = ('The web console is not running: the websockets package it needs is not '
               'installed. Press Setup, then Set up everything, then Restart UMM.')
    elif tail.strip():
        last = [ln.strip() for ln in tail.splitlines() if ln.strip()][-1][:200]
        why = ('The web console has stopped. UMM starts it again by itself within a few seconds: '
               'wait a moment, then try again. If it is still not running after a minute, press '
               'Restart on Home.')
        if not last.startswith(CONSOLE_READY):      # its usual last line says nothing is wrong
            why += f' Its log (logs/umm_gui/server.log) ends: {last}'
    else:
        why = (f'The web console is not answering on port {port}. If UMM has just started, '
               'wait a moment; otherwise see Logs.')
    return {'up': False, 'why': why, 'setup': 'websockets module not found' in tail}


def group_links(runumm: 'Runumm') -> dict:
    """The pages that groups link to (link = in [group.NAME]): {page: label}."""
    return {g['link']['page']: g['link']['label'] for g in runumm.status().get('groups', []) if g.get('link')}


def open_web(runumm: 'Runumm', path: str) -> dict:
    """The console (path '') or the Agents page ('/agents'): in a window of
    its own when the Manager has one, one window each; else the address,
    for the page to open in the browser."""
    panel = AGENT_PANEL.fullmatch(path)
    links = {} if path in WEB_PAGES or panel else group_links(runumm)
    if path not in WEB_PAGES and path not in links and not panel:
        raise ValueError(f"{path!r}: not one of the console's pages")
    title = f"UMM - {unquote(panel.group(1))}" if panel else WEB_PAGES.get(path) or links[path]
    if not path.startswith('/') and path:       # a page of some agent's own
        return open_page(path, title, path)
    if path == '/surveillance':                 # the Manager's own, which needs no console
        if WINDOW['open'] and not runumm.config:
            open_app(runumm.folder, 'Surveillance')     # the app itself, or its window if it is open
            return {'window': True, 'url': ''}
        return open_page(path, title, runumm.address.replace('/#', path + '#'))
    cs = console_state(runumm)
    if not cs['up']:
        raise ValueError(cs['why'])
    st = runumm.status()
    port = st.get('gui_port')
    if not port:
        raise ValueError('UMM has no console port')
    host = (st.get('gui_host') or 'localhost').strip()
    if host in ('', 'all', '*', '0.0.0.0', '127.0.0.1', '::1'):
        host = 'localhost'
    url = f"http://{'[' + host + ']' if ':' in host else host}:{port}{path}"
    return open_page(path, title, url, panel)


def open_page(path: str, title: str, url: str, panel=None) -> dict:
    if not WINDOW['open']:
        return {'window': False, 'url': url}
    import webview
    with WEB_LOCK:
        w = WEB_WINDOWS.get(path)
        if w is not None:
            try:
                # already open: brought forward as it is, not loaded again;
                # unless it has gone on to another page (Chess, say): then
                # back to this one
                cur = urlsplit(w.get_current_url() or '')
                there = urlsplit(url)
                if (cur.netloc, cur.path.rstrip('/')) != (there.netloc, there.path.rstrip('/')) \
                        or (there.query and cur.query != there.query):
                    w.load_url(url)
                w.restore()
                w.show()
                return {'window': True, 'url': url}
            except Exception:
                WEB_WINDOWS.pop(path, None)
        w = webview.create_window(title, url, width=1000 if panel else 1280, height=820,
                                  min_size=(640, 420), text_select=True, zoomable=True)
        WEB_WINDOWS[path], WEB_TITLES[path] = w, title
        linux_page_back(w, url)
        try:
            w.events.closed += lambda: WEB_WINDOWS.pop(path, None)
        except Exception:
            pass
    return {'window': True, 'url': url}


def web_window_list() -> list:
    """The open windows as (path, label), for a menu: the agents' panels by
    name, each with its machine, then the console's pages."""
    agents, pages = [], []
    for path in list(WEB_WINDOWS):
        panel = AGENT_PANEL.fullmatch(path)
        if panel:
            node = panel.group(3)
            agents.append((path, unquote(panel.group(1)) + (f' ({unquote(node)})' if node else '')))
        else:
            pages.append((path, WEB_PAGES.get(path) or WEB_TITLES.get(path, path)))
    return sorted(agents, key=lambda a: a[1].lower()) + sorted(pages, key=lambda a: a[1])


def bring_forward(path: str) -> bool:
    """The window of that path in front, out of the Dock if it was there."""
    w = WEB_WINDOWS.get(path)
    if w is None:
        return False
    try:
        w.restore()
        w.show()
    except Exception:
        return False                         # closed as it was chosen
    return True


def close_web(path: str) -> dict:
    """Close the window an agent's panel (or a console page) has."""
    with WEB_LOCK:
        w = WEB_WINDOWS.pop(path, None)
    if w is not None:
        try:
            w.destroy()
        except Exception:
            pass                             # closed already
    return {'closed': w is not None}


def venv_python(folder: Path) -> Path:
    """The UMM folder's own Python (.venv), where the window's pywebview goes."""
    return folder / '.venv' / ('Scripts/python.exe' if sys.platform == 'win32' else 'bin/python3')


def has_module(python: str, module: str) -> bool:
    try:
        return subprocess.run([python, '-c', f'import {module}'], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=60, **NO_WINDOW).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# GTK's WebKit for Python, which pywebview needs on Linux (python3-gi alone
# is not enough: without gir1.2-webkit2 pywebview falls back to nothing)
WEBKIT_CHECK = ("import gi\n"
                "for v in ('4.1', '4.0'):\n"
                "    try:\n"
                "        gi.require_version('WebKit2', v)\n"
                "        raise SystemExit(0)\n"
                "    except ValueError:\n"
                "        pass\n"
                "raise SystemExit(1)\n")


def has_webkit(python: str) -> bool:
    """Linux: whether PYTHON can load GTK's WebKit, for the window."""
    try:
        return subprocess.run([python, '-c', WEBKIT_CHECK], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def window_ready(python: str, system: str = sys.platform) -> bool:
    """Whether the Manager can open in a window with PYTHON."""
    if not has_module(python, 'webview'):
        return False
    return has_webkit(python) if system.startswith('linux') else True


def has_display(env=os.environ) -> bool:
    if sys.platform.startswith('linux'):
        return bool(env.get('DISPLAY') or env.get('WAYLAND_DISPLAY'))
    return True


def linux_window_ready(folder: Path) -> bool:
    """Linux: whether the system has what the window needs before pip:
    GTK's WebKit, and venv support (a .venv with pip, or ensurepip, which
    Debian and Ubuntu leave out until python3-venv is installed)."""
    vpy = venv_python(folder)
    has_venv = vpy.exists() and has_module(str(vpy), 'pip')
    python = str(vpy) if has_venv else sys.executable
    return has_webkit(python) and (has_venv or has_module(sys.executable, 'ensurepip'))


def window_packages(platform: str = sys.platform) -> list:
    """What pip is asked to install for the window.  On a Mac, pywebview uses
    PyObjC: only ready-made versions of it, as the newest has none for an
    older Python, and pip would try to build it with a compiler."""
    if platform != 'darwin':
        return ['pywebview']
    parts = ['core'] + ['framework-' + f for f in ('Cocoa', 'Quartz', 'WebKit', 'security',
                                                   'UniformTypeIdentifiers')]
    return ['--only-binary=' + ','.join('pyobjc-' + p for p in parts), 'pywebview']


def install_window(folder: Path, ask: Optional[bool] = None) -> int:
    """pywebview into FOLDER/.venv (made with the system's packages visible,
    as runumm setup makes it), so the Manager can open in a window.  On
    Linux it first needs GTK's WebKit: with someone at a terminal (ask) it
    installs that with sudo apt-get, which asks for the password."""
    if ask is None:
        ask = sys.stdin.isatty()
    vpy = venv_python(folder)
    if sys.platform.startswith('linux') and not linux_window_ready(folder):
        print("On Linux the window needs GTK's WebKit and Python's venv support, "
              "system packages that only an administrator can install:", flush=True)
        cmd = linux_window_command()
        print(f"  {linux_window_packages()}", flush=True)
        if not (ask and cmd):
            print("Type that in a terminal, then install the app window again "
                  "(or press Install in a terminal in the Manager).", flush=True)
            return 1
        r = subprocess.run(cmd)
        if r.returncode != 0 or not linux_window_ready(folder):
            print("They were not installed: the Manager keeps opening in the browser.",
                  flush=True)
            return 1
    fresh = not vpy.exists()
    # one left without pip (venv support was missing when it was made) is
    # made again over itself
    if fresh or not has_module(str(vpy), 'pip'):
        print(f"Making a virtual environment in {folder / '.venv'}", flush=True)
        r = subprocess.run([sys.executable, '-m', 'venv', '--system-site-packages',
                            str(folder / '.venv')])
        if r.returncode != 0 or not vpy.exists() or not has_module(str(vpy), 'pip'):
            print("Could not make the virtual environment.", flush=True)
            if fresh:           # not left half made: the launcher would use it
                shutil.rmtree(folder / '.venv', ignore_errors=True)
            if sys.platform.startswith('linux'):
                print("Install venv support with:  sudo apt-get install -y python3-venv", flush=True)
            return 1
    print(f"{vpy} -m pip install pywebview", flush=True)
    r = subprocess.run([str(vpy), '-m', 'pip', 'install', *window_packages()])
    if r.returncode != 0 or not has_module(str(vpy), 'webview'):
        print("pip could not install pywebview: the Manager keeps opening in the browser.",
              flush=True)
        return 1
    if sys.platform.startswith('linux') and not window_ready(str(vpy)):
        print("pywebview is installed but cannot open a window here.", flush=True)
        return 1
    print("Installed. Close the Manager and open it again: it opens in its own window.",
          flush=True)
    return 0


def open_app(folder: Path, name: str = 'Manager') -> None:
    """Open UMM Manager (or Surveillance) as double-clicking it would."""
    env = Runumm.env()
    if sys.platform == 'win32':
        subprocess.Popen(['cmd', '/c', str(folder / f'UMM {name} for Windows.cmd')], env=env, **NO_WINDOW)
        return
    app = folder / f'UMM {name} for Mac.app'
    if sys.platform == 'darwin' and app.is_dir():
        subprocess.Popen(['open', str(app)], env=env)
        return
    more = ['--surveillance'] if name == 'Surveillance' else []
    subprocess.Popen(['/bin/sh', str(manager_script(folder)), *more], env=env, start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def desktop_entry_path(name: str = 'manager') -> Path:
    data = os.environ.get('XDG_DATA_HOME') or str(Path.home() / '.local' / 'share')
    return Path(data) / 'applications' / f'umm-{name}.desktop'


def manager_script(folder: Path) -> Path:
    return folder / 'umm_manager' / 'umm-manager'


def desktop_quote(p: Path) -> str:
    return '"' + str(p).replace('\\', '\\\\').replace('"', '\\"') + '"'


def desktop_entry(folder: Path, surveillance: bool = False) -> str:
    icon = folder / 'umm_manager' / ('surveillance.png' if surveillance else 'icon.png')
    name, does = (('UMM Surveillance', 'Watch the cameras, and what they recorded') if surveillance
                  else ('UMM Manager', 'Start, stop and look after UMM'))
    more = ' --surveillance' if surveillance else ''
    return "\n".join([
        '[Desktop Entry]', 'Type=Application', f'Name={name}',
        f'Comment={does}', f'Exec={desktop_quote(manager_script(folder))}{more}', f'Path={folder}',
        *( [f'Icon={icon}'] if icon.exists() else [] ),
        'Terminal=false', 'Categories=Utility;Network;', ''])


def refresh_desktop(folder: Path) -> bool:
    """Linux: an applications-menu entry made for this folder by an older
    UMM, whose script was in the folder itself and which had no icon."""
    path = desktop_entry_path()
    try:
        old = f"Exec={desktop_quote(folder / 'umm-manager')}"
        if old not in path.read_text(encoding='utf-8').splitlines():
            return False
        path.write_text(desktop_entry(folder), encoding='utf-8')
        return True
    except (OSError, ValueError):
        return False


def surveillance_desktop(folder: Path) -> None:
    """Linux: UMM Surveillance in the applications menu, once it has been opened."""
    path = desktop_entry_path('surveillance')
    try:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(desktop_entry(folder, True), encoding='utf-8')
            path.chmod(0o755)
        from media.camera.player import associate      # .ummv files open in UMM Player
        if folder == HERE:
            associate(folder)
    except (OSError, ImportError):
        pass


def install_desktop(folder: Path) -> int:
    """Linux: UMM Manager in the applications menu, for this folder."""
    path = desktop_entry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(desktop_entry(folder), encoding='utf-8')
    path.chmod(0o755)
    print(f"Added UMM Manager to the applications menu ({path}).", flush=True)
    return 0


def mac_identity(name: str = 'UMM Manager', icon: str = 'icon.png') -> None:
    """macOS: the Manager's own name in the menu bar and icon in the Dock.  The
    program macOS sees running is Python, with Python's name and icon.  Before
    the window library is started: it makes the menu from this name."""
    if sys.platform != 'darwin':
        return
    try:
        from AppKit import NSApplication, NSBundle, NSImage     # pywebview brings it
        bundle = NSBundle.mainBundle()
        for info in (bundle.localizedInfoDictionary(), bundle.infoDictionary()):
            if info:
                info['CFBundleName'] = info['CFBundleDisplayName'] = name
        image = NSImage.alloc().initWithContentsOfFile_(
            str(Path(__file__).resolve().parent / 'umm_manager' / icon))
        if image is not None:
            NSApplication.sharedApplication().setApplicationIconImage_(image)
    except Exception:
        pass                                 # a name and an icon are not worth a failure


def opened_again(rn: 'Runumm', url: str, name: str = 'manager') -> None:
    """Opened again while it is in the browser: the page once more, or its own
    window if that has been installed since."""
    vpy = venv_python(rn.folder)
    if not BROWSER_CHOSEN['yes'] and vpy.exists() and window_ready(str(vpy)):
        reopen_in_window(rn, name)
    else:
        open_in_browser(url)


def mac_browser_app(again, name: str = 'UMM Manager', icon: str = 'icon.png') -> None:
    """macOS, the Manager in the browser: be an app all the same, with a Dock
    icon that opens it again (AGAIN is called) and can be told to quit.  Without this macOS waits
    for ever for the app to say it has opened, and double-clicking it again
    says that it "is not open anymore".  Runs until it quits.  Through ctypes:
    there is no PyObjC here, or there would be a window."""
    import ctypes
    import ctypes.util
    from ctypes import c_bool, c_char_p, c_long, c_void_p
    ctypes.CDLL(ctypes.util.find_library('AppKit'))
    objc = ctypes.CDLL(ctypes.util.find_library('objc'))
    for f, args in (('objc_getClass', [c_char_p]), ('sel_registerName', [c_char_p]),
                    ('objc_allocateClassPair', [c_void_p, c_char_p, ctypes.c_size_t])):
        getattr(objc, f).restype, getattr(objc, f).argtypes = c_void_p, args
    objc.objc_registerClassPair.argtypes = [c_void_p]
    objc.objc_registerClassPair.restype = None
    objc.class_addMethod.argtypes = [c_void_p, c_void_p, c_void_p, c_char_p]
    objc.class_addMethod.restype = c_bool
    address = ctypes.cast(objc.objc_msgSend, c_void_p).value

    def send(to, selector, *args, types=()):
        call = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p, *types)(address)
        return call(to, objc.sel_registerName(selector), *args)

    def cls(which):
        return objc.objc_getClass(which)

    def text(s):
        return send(cls(b'NSString'), b'stringWithUTF8String:', s.encode(), types=[c_char_p])

    send(cls(b'NSAutoreleasePool'), b'new')
    bundle = send(cls(b'NSBundle'), b'mainBundle')
    for which in (b'infoDictionary', b'localizedInfoDictionary'):
        info = send(bundle, which)
        for key in ('CFBundleName', 'CFBundleDisplayName') if info else ():
            send(info, b'setObject:forKey:', text(name), text(key), types=[c_void_p, c_void_p])
    app = send(cls(b'NSApplication'), b'sharedApplication')
    send(app, b'setActivationPolicy:', 0, types=[c_long])
    image = send(send(cls(b'NSImage'), b'alloc'), b'initWithContentsOfFile:',
                 text(str(Path(__file__).resolve().parent / 'umm_manager' / icon)), types=[c_void_p])
    if image:
        send(app, b'setApplicationIconImage:', image, types=[c_void_p])

    # its Dock icon clicked, or the app double-clicked again
    @ctypes.CFUNCTYPE(c_bool, c_void_p, c_void_p, c_void_p, c_bool)
    def reopen(_self, _cmd, _app, _visible):
        threading.Thread(target=again, daemon=True).start()
        return False
    kind = objc.objc_allocateClassPair(cls(b'NSObject'), b'UMMBrowserApp', 0)
    objc.class_addMethod(kind, objc.sel_registerName(b'applicationShouldHandleReopen:hasVisibleWindows:'),
                         ctypes.cast(reopen, c_void_p), b'B@:@B')
    objc.objc_registerClassPair(kind)
    send(app, b'setDelegate:', send(kind, b'new'), types=[c_void_p])
    send(app, b'run')


AGENTS_MENU = 'Agents'
MAC_MENU: Dict[str, object] = {}             # kept: the notifications do not keep it


def mac_agents_menu() -> None:
    """macOS: the Agents menu lists the windows that are open now, a tick by
    the one in front.  The window library's menus cannot change once made, so
    this one is filled as the menu bar is opened, and as windows come and go."""
    if sys.platform != 'darwin' or MAC_MENU:
        return
    try:
        from AppKit import NSApp, NSMenuItem, NSNotificationCenter, NSObject

        class UMMAgentsMenu(NSObject):
            def changed_(self, _note):
                # after the library's own handling: a window closing is still
                # listed until then
                self.performSelector_withObject_afterDelay_('fill:', None, 0.1)

            def fill_(self, _note):
                bar = NSApp().mainMenu()
                item = bar.itemWithTitle_(AGENTS_MENU) if bar else None
                if item is None:
                    return
                menu, front = item.submenu(), NSApp().keyWindow()
                menu.removeAllItems()
                last = None
                for path, label in web_window_list():
                    panel = bool(AGENT_PANEL.fullmatch(path))
                    if last and not panel:
                        menu.addItem_(NSMenuItem.separatorItem())
                    last = panel
                    row = menu.addItemWithTitle_action_keyEquivalent_(label, 'choose:', '')
                    row.setTarget_(self)
                    row.setRepresentedObject_(path)
                    w = WEB_WINDOWS.get(path)
                    row.setState_(int(front is not None and getattr(w, 'native', None) == front))
                if last is None:
                    menu.addItemWithTitle_action_keyEquivalent_('No agent windows open', None, '')

            def choose_(self, row):
                threading.Thread(target=bring_forward, args=(str(row.representedObject()),),
                                 daemon=True).start()
        me = MAC_MENU['me'] = UMMAgentsMenu.alloc().init()
        center = NSNotificationCenter.defaultCenter()
        for name, does in (('NSMenuDidBeginTrackingNotification', 'fill:'),
                           ('NSWindowDidBecomeKeyNotification', 'changed:'),
                           ('NSWindowWillCloseNotification', 'changed:')):
            center.addObserver_selector_name_object_(me, does, name, None)
    except Exception:
        pass                                 # the menu says none are open; the rest works


def mac_older_webkit() -> None:
    """macOS before 11.3: the window library asks each page load whether it is
    a download, which WebKit there cannot answer, and the window stays empty.
    So it is given the answer: no."""
    if sys.platform != 'darwin':
        return
    try:
        import objc
        from WebKit import WKNavigationAction
        if WKNavigationAction.instancesRespondToSelector_('shouldPerformDownload'):
            return

        def shouldPerformDownload(self):
            return False
        objc.classAddMethods(WKNavigationAction, [
            objc.selector(shouldPerformDownload, selector=b'shouldPerformDownload', signature=b'Z@:')])
    except Exception as exc:
        print(f"  (older WebKit: {exc})", flush=True)


def window_downloads(older: Optional[bool] = None) -> None:
    """Save, on the pages in the window (a recording, a picture), asks where to
    put the file, as a browser does.  The window library otherwise shows the
    file in place of the page, which leaves the window blank."""
    import webview
    try:
        webview.settings['ALLOW_DOWNLOADS'] = True
    except (AttributeError, TypeError, KeyError):    # an older window library
        return
    if sys.platform != 'darwin':
        return
    try:
        import objc
        from WebKit import WKNavigationResponse
        from webview.platforms.cocoa import BrowserView
        if older is None:
            try:
                objc.lookUpClass('WKDownload')
                older = False
            except objc.error:
                older = True

        def replaced(path) -> None:
            """The one being replaced, as the save panel has asked: a download
            will not write over a file, and says nothing."""
            try:
                os.unlink(path)
            except OSError:
                pass

        class UMMDownload(BrowserView.DownloadDelegate):
            def download_decideDestinationUsingResponse_suggestedFilename_completionHandler_(
                    self, download, response, name, handler):
                def chosen(url):
                    if url is not None:
                        replaced(url.path())
                    handler(url)
                objc.super(UMMDownload, self).download_decideDestinationUsingResponse_suggestedFilename_completionHandler_(
                    download, response, name, chosen)

        class UMMBrowser(BrowserView.BrowserDelegate):
            def download_completionHandler_error_(self, temporary, response, error):
                if error is None and temporary is not None and self._file_name:
                    replaced(self._file_name)
                objc.super(UMMBrowser, self).download_completionHandler_error_(temporary, response, error)
        BrowserView.DownloadDelegate, BrowserView.BrowserDelegate = UMMDownload, UMMBrowser
        if older:
            # no downloads of WebKit's own before macOS 11.3: a file sent to be
            # saved is one it cannot show, and the library then fetches it
            def canShowMIMEType(self):
                said = self.response()
                headers = dict(said.allHeaderFields()) if said.respondsToSelector_('allHeaderFields') else {}
                return not any(str(k).lower() == 'content-disposition' and str(v).lower().startswith('attachment')
                               for k, v in headers.items())
            objc.classAddMethods(WKNavigationResponse, [
                objc.selector(canShowMIMEType, selector=b'canShowMIMEType', signature=b'Z@:')])
    except Exception as exc:
        print(f"  (saving from the window: {exc})", flush=True)


CRASHES = 3            # a page that ends this often in a minute is left as it is


def may_reload(ended: list, now: float) -> bool:
    """Whether to load a page again that has just ENDED, by when it did before."""
    ended[:] = [t for t in ended if now - t < 60] + [now]
    return len(ended) <= CRASHES


def linux_page_back(window, url: str) -> None:
    """Load the page again if its process ends (WebKitGTK runs each page in
    its own): the window stays as it was, and would look frozen for ever."""
    if not sys.platform.startswith('linux'):
        return
    ended: list = []

    def connect():
        try:
            look = [window.native]
            while look:
                w = look.pop()
                if hasattr(w, 'load_uri') and hasattr(w, 'get_settings'):
                    w.connect('web-process-terminated', lambda v, why: (
                        print('The page stopped and was loaded again', file=sys.stderr, flush=True),
                        v.load_uri(url)) if may_reload(ended, time.time()) else None)
                    return False
                look += list(w.get_children()) if hasattr(w, 'get_children') else []
        except Exception:
            pass                               # Qt, or another pywebview
        return False

    def shown():
        try:
            from gi.repository import GLib
            GLib.idle_add(connect)
        except Exception:
            pass
    try:
        window.events.shown += shown
    except Exception:
        pass


def linux_window() -> None:
    """Linux: how WebKitGTK is to draw, before the window library is loaded."""
    if not sys.platform.startswith('linux'):
        return
    # WebKitGTK's GPU (DMA-BUF) renderer draws a garbled page on a
    # Raspberry Pi, above all over VNC; the plain renderer is right
    # everywhere and quick enough for these pages
    os.environ.setdefault('WEBKIT_DISABLE_DMABUF_RENDERER', '1')
    # and a Raspberry Pi's hardware video decoder, in WebKitGTK, ends the
    # page's process as it starts, two times in three: decode in software
    os.environ.setdefault('GST_PLUGIN_FEATURE_RANK', 'v4l2h264dec:NONE')


def linux_name(name: str) -> None:
    """Linux: the program's name, by which a desktop finds its icon."""
    if not sys.platform.startswith('linux'):
        return
    try:
        from gi.repository import GLib
        GLib.set_prgname(name)
    except Exception:
        pass


def open_window(url: str, runumm: 'Runumm', surveillance: bool = False) -> bool:
    """The Manager in its own window (pywebview), with menus.  False where
    there is no pywebview or no desktop: then the browser it is.  Returns
    when the window is closed.  SURVEILLANCE: that page instead, on its own;
    closing it asks nothing, as the cameras go on being recorded."""
    if not has_display():
        return False
    linux_window()
    try:
        import webview
    except Exception:
        return False
    mac_older_webkit()
    window_downloads()
    window = webview.create_window('UMM Surveillance' if surveillance else 'UMM Manager', url,
                                   width=1180, height=860 if surveillance else 800,
                                   min_size=(520 if surveillance else 760, 520), text_select=True)
    WINDOW['main'] = window
    linux_page_back(window, url)

    def close_now():
        for w in list(WEB_WINDOWS.values()):     # the console's windows go too
            try:
                w.destroy()
            except Exception:
                pass
        window.destroy()

    def ask():
        try:
            window.evaluate_js("window.ummAskClose && ummAskClose()")
        except Exception:
            pass
    CLOSE['now'] = close_now
    try:
        if surveillance:
            window.events.closing += lambda: True
        else:
            window.events.closing += lambda: window_closing(runumm, ask)
    except Exception:
        pass

    def page(cmd: str):
        def go():
            window.evaluate_js(f"window.ummMenu && ummMenu({json.dumps(cmd)})")
            if cmd.startswith('page:'):
                # used from a page's window: the Manager comes forward, or
                # the change happens out of sight
                try:
                    window.restore()
                    window.show()
                except Exception:
                    pass
        return go

    def in_front(js: str):
        # Back, Forward, Reload: in the window being used (a page window has
        # no buttons of its own)
        def go():
            try:
                w = webview.active_window() or window
                w.evaluate_js(js)
            except Exception:
                pass
        return go

    def console(path: str = ''):
        # through the page, which says so if UMM is not running
        return page('web:' + path)
    menu = None
    try:
        from webview.menu import Menu, MenuAction, MenuSeparator
        menu = [
            Menu('UMM', [MenuAction('Start UMM', page('start')),
                         MenuAction('Restart UMM', page('restart')),
                         MenuAction('Stop UMM', page('stop')),
                         MenuSeparator(),
                         MenuAction('Add from library...', page('library')),
                         MenuSeparator(),
                         MenuAction('Open the console', console())]),
            Menu('Go', [MenuAction('Home', page('page:home')),
                        MenuAction('Agents', page('page:agents')),
                        MenuAction('Boards', page('page:boards')),
                        MenuAction('Setup', page('page:setup')),
                        MenuAction('Security', page('page:security')),
                        MenuAction('Settings', page('page:settings')),
                        MenuAction('Files', page('page:files')),
                        MenuAction('Logs', page('page:logs')),
                        MenuSeparator(),
                        MenuAction('Console', console())]),
            Menu('Page', [MenuAction('Back', in_front('history.back()')),
                          MenuAction('Forward', in_front('history.forward()')),
                          MenuAction('Reload', in_front('location.reload()'))]),
        ]
        if sys.platform == 'darwin':         # filled by mac_agents_menu
            menu.insert(2, Menu(AGENTS_MENU, [MenuAction('No agent windows open', lambda: None)]))
        if surveillance:                     # the rest are the Manager's
            menu = [Menu('UMM', [MenuAction('Open the UMM Manager', lambda: open_app(runumm.folder)),
                                 MenuAction('Reload', in_front('location.reload()'))])]
    except Exception:
        menu = None
    WINDOW['open'] = True
    # kept storage (cookies, localStorage) for the Manager's and the console's
    # pages, as in a browser
    store = webview_storage()
    try:
        store.mkdir(parents=True, exist_ok=True)
        opts = {'private_mode': False, 'storage_path': str(store)}
    except OSError:
        opts = {}
    if surveillance:
        mac_identity('UMM Surveillance', 'surveillance.png')
    else:
        mac_identity()
        mac_agents_menu()
    try:
        webview.start(menu=menu, **opts) if menu else webview.start(**opts)
    except TypeError:                      # an older pywebview
        webview.start()
    return True


# ── one Manager per UMM folder ───────────────────────────────────────────────

def code_stamp() -> str:
    """This Manager's code: changed by an update, so an older Manager still
    running (a browser tab closed does not end it) is not the one shown."""
    parts = []
    for path in (Path(__file__).resolve(), PAGE, SURVEILLANCE_PAGE, COMPAT):
        try:
            st = path.stat()
            parts.append(f"{st.st_size}:{int(st.st_mtime)}")
        except OSError:
            parts.append('-')
    return '/'.join(parts)


def ask_manager(d: dict, path: str, post: bool = False):
    """Ask a Manager, from its note, over HTTP: its answer, or None."""
    import http.client
    c = http.client.HTTPConnection('127.0.0.1', int(d['port']), timeout=3)
    try:
        c.request('POST' if post else 'GET', path, body='{}' if post else None,
                  headers={'Host': f"127.0.0.1:{d['port']}", 'X-UMM-Token': d['token']})
        r = c.getresponse()
        return json.loads(r.read()) if r.status == 200 else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        c.close()


def come_forward() -> dict:
    """The window, in front of the others; False with none (it is in a browser)."""
    w = WINDOW['main']
    if not WINDOW['open'] or w is None:
        return {'window': False}
    try:
        w.restore()
        w.show()
    except Exception:
        return {'window': False}
    return {'window': True}


# UMM Surveillance has a note of its own: it and the Manager can both be open
def manager_note(folder: Path, name: str = 'manager') -> Optional[dict]:
    """The note of a Manager running for this folder that answers, if any."""
    note = folder / '.pids' / f'{name}.json'
    try:
        d = json.loads(note.read_text(encoding='utf-8'))
        if ask_manager(d, '/api/job') is not None:
            return d
    except Exception:
        pass
    return None


def running_manager(folder: Path, name: str = 'manager') -> Optional[str]:
    """The address of a Manager already running for this folder, if any."""
    d = manager_note(folder, name)
    page = 'surveillance' if name == 'surveillance' else ''
    return f"http://127.0.0.1:{d['port']}/{page}#token={d['token']}" if d else None


def end_older_manager(folder: Path, wait: float = 6.0, name: str = 'manager') -> bool:
    """A Manager running for this folder with older code than this one is
    ended, so the new code is what opens.  True if one was ended."""
    d = manager_note(folder, name)
    if not d or d.get('code') == code_stamp() or not isinstance(d.get('pid'), int):
        return False
    if d['pid'] == os.getpid():
        return False
    try:
        import signal
        os.kill(d['pid'], signal.SIGTERM)
    except OSError:
        return False
    until = time.time() + wait
    while time.time() < until and manager_note(folder, name):
        time.sleep(0.2)
    return True


def note_manager(folder: Path, port: int, token: str, name: str = 'manager') -> Path:
    pids = folder / '.pids'
    pids.mkdir(exist_ok=True)
    note = pids / f'{name}.json'
    fd = os.open(str(note), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump({'pid': os.getpid(), 'port': port, 'token': token, 'code': code_stamp()}, f)
    try:
        from umm.core.private import make_private
        make_private(note)                 # the token lets anyone drive the Manager
    except OSError:
        pass
    return note


# Linux terminals, first found wins; each takes the command its own way.
LINUX_TERMINALS = (
    ('gnome-terminal', lambda t, sh: ['--title', t, '--', 'sh', sh]),
    # Fedora's and newer Ubuntu's own terminal, and GNOME Console
    ('ptyxis', lambda t, sh: ['--new-window', '-x', f'sh {shlex.quote(sh)}']),
    ('kgx', lambda t, sh: ['--title', t, '--', 'sh', sh]),
    ('konsole', lambda t, sh: ['-p', f'tabtitle={t}', '-e', 'sh', sh]),
    ('xfce4-terminal', lambda t, sh: ['--title', t, '-x', 'sh', sh]),
    ('lxterminal', lambda t, sh: ['--title', t, '-e', f'sh {shlex.quote(sh)}']),
    ('mate-terminal', lambda t, sh: ['--title', t, '-x', 'sh', sh]),
    ('x-terminal-emulator', lambda t, sh: ['-e', 'sh', sh]),
    ('tilix', lambda t, sh: ['-t', t, '-e', f'sh {shlex.quote(sh)}']),
    ('kitty', lambda t, sh: ['--title', t, 'sh', sh]),
    ('alacritty', lambda t, sh: ['--title', t, '-e', 'sh', sh]),
    ('foot', lambda t, sh: ['--title', t, 'sh', sh]),
    ('xterm', lambda t, sh: ['-T', t, '-e', 'sh', sh]),
)


def terminal_argv(system: str, script: Path, title: str, env=os.environ,
                  which=shutil.which) -> Optional[List[str]]:
    """The command that opens a terminal window running SCRIPT, or None
    where there is no desktop."""
    sh = str(script)
    if system == 'darwin':
        return ['open', '-a', 'Terminal', sh]     # no Automation permission needed
    if system == 'win32':
        if which('wt'):
            return ['wt', 'new-tab', '--title', title, 'cmd', '/k', sh]
        return ['cmd', '/c', 'start', title, 'cmd', '/k', sh]
    if not (env.get('DISPLAY') or env.get('WAYLAND_DISPLAY')):
        return None
    own = env.get('TERMINAL')
    if own and which(own):
        return [own, '-e', 'sh', sh]
    for name, args in LINUX_TERMINALS:
        if which(name):
            return [name] + args(title, sh)
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = 'UMMManager'
    runumm: Runumm
    token: str
    port: int

    def log_message(self, fmt, *args):        # quiet: no line per request
        pass

    # ── checks ───────────────────────────────────────────────────────────────

    def _host_ok(self) -> bool:
        """Only this machine's own names: a page that renames itself to
        127.0.0.1 (DNS rebinding) gets nothing."""
        host = (self.headers.get('Host') or '').lower()
        return host in (f'127.0.0.1:{self.port}', f'localhost:{self.port}')

    def _origin_ok(self) -> bool:
        origin = self.headers.get('Origin')
        return origin is None or origin in (f'http://127.0.0.1:{self.port}',
                                            f'http://localhost:{self.port}')

    def _token_ok(self) -> bool:
        return secrets.compare_digest(self.headers.get('X-UMM-Token') or '', self.token)

    # ── replies ──────────────────────────────────────────────────────────────

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Frame-Options', 'DENY')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def _json(self, code: int, data) -> None:
        self._send(code, json.dumps(data, default=str).encode('utf-8'),
                   'application/json; charset=utf-8')

    def _guard(self) -> bool:
        if not self._host_ok():
            self._json(403, {'error': 'wrong host'})
            return False
        if self.path.startswith('/api/') and not (self._origin_ok() and self._token_ok()):
            self._json(403, {'error': 'not allowed: open the Manager from its own address'})
            return False
        return True

    # ── routes ───────────────────────────────────────────────────────────────

    def do_HEAD(self) -> None:
        """The page's headers without the page.  Ubuntu opens a link with
        gio, which asks with HEAD first and opens nothing if that fails."""
        if not self._host_ok():
            self._json(403, {'error': 'wrong host'})
        elif urlsplit(self.path).path in PAGES:
            self._send(200, PAGES[urlsplit(self.path).path].read_bytes(), 'text/html; charset=utf-8')
        else:
            self._json(404, {'error': 'not found'})

    def do_GET(self) -> None:
        if not self._guard():
            return
        url = urlsplit(self.path)
        q = parse_qs(url.query)
        try:
            if url.path in PAGES:
                self._send(200, PAGES[url.path].read_bytes(), 'text/html; charset=utf-8')
            elif url.path == '/compat.js':
                self._send(200, COMPAT.read_bytes(), 'application/javascript; charset=utf-8')
            elif url.path == '/unlock.js' and UNLOCK.exists():
                self._send(200, UNLOCK.read_bytes(), 'application/javascript; charset=utf-8')
            elif url.path == '/api/surveillance':
                self._json(200, self.runumm.surveillance())
            elif url.path == '/api/surveillance-needs':
                self._json(200, self.runumm.surveillance_needs())
            elif url.path == '/api/recordings':
                self._json(200, {'recordings': self.runumm.recordings()})
            elif url.path == '/api/status':
                self._json(200, self.runumm.status())
            elif url.path == '/api/boards':
                self._json(200, self.runumm.boards())
            elif url.path == '/api/console':
                self._json(200, console_state(self.runumm))
            elif url.path == '/api/windows':
                self._json(200, {'open': list(WEB_WINDOWS)})
            elif url.path == '/api/validate':
                self._json(200, self.runumm.json('validate'))
            elif url.path == '/api/setup':
                self._json(200, self.runumm.setup_check())
            elif url.path == '/api/show':
                self._json(200, self.runumm.json('show'))
            elif url.path == '/api/manager':
                self._json(200, self.runumm.manager_info())
            elif url.path == '/api/nodes':
                self._json(200, self.runumm.nodes(fresh=bool(q.get('fresh'))))
            elif url.path == '/api/needs':
                self._json(200, self.runumm.needs((q.get('target') or [None])[0] or None))
            elif url.path == '/api/job':
                self._json(200, {'job': self.runumm.job()})
            elif url.path == '/api/files':
                self._json(200, self.runumm.files())
            elif url.path == '/api/file':
                self._json(200, self.runumm.read_file((q.get('name') or [''])[0]))
            elif url.path == '/api/file-stamp':
                self._json(200, self.runumm.file_stamp((q.get('name') or [''])[0]))
            elif url.path == '/api/agent-help':
                self._json(200, self.runumm.agent_help((q.get('target') or [''])[0]))
            elif url.path == '/api/library-check':
                self._json(200, self.runumm.library_check((q.get('upload') or [''])[0]))
            elif url.path == '/api/library-file':
                self._json(200, self.runumm.library_file((q.get('upload') or [''])[0],
                                                         (q.get('name') or [''])[0]))
            elif url.path == '/api/log':
                n = min(int((q.get('lines') or ['300'])[0]), LOG_LINES_MAX)
                self._json(200, self.runumm.log((q.get('agent') or [None])[0], n))
            else:
                self._json(404, {'error': 'not found'})
        except ValueError as exc:
            self._json(400, {'error': str(exc)})
        except Exception as exc:
            self._json(500, {'error': str(exc)})

    def do_POST(self) -> None:
        if not self._guard():
            return
        url = urlsplit(self.path)
        if url.path == '/api/library-upload':
            # the zip itself, not JSON
            try:
                n = int(self.headers.get('Content-Length') or 0)
                if n > LIBRARY_ZIP_MAX:
                    self._json(413, {'error': 'too big for a library entry (20 MB at most)'})
                    return
                name = os.path.basename(unquote(self.headers.get('X-File-Name') or ''))
                self._json(200, self.runumm.library_upload(self.rfile.read(n), name))
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
            except OSError as exc:
                self._json(500, {'error': str(exc)})
            return
        try:
            n = int(self.headers.get('Content-Length') or 0)
            if n > (FILE_MAX * 2 if url.path == '/api/file' else 65536):
                self._json(413, {'error': 'too big'})
                return
            body = json.loads(self.rfile.read(n) or b'{}')
        except ValueError:
            self._json(400, {'error': 'not JSON'})
            return
        if url.path in POST_NOW:
            try:
                self._json(200, POST_NOW[url.path](self.runumm, body))
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
            except RuntimeError as exc:
                self._json(409, {'error': str(exc)})
            return
        if url.path == '/api/reopen':
            # the window is installed: this Manager makes way for one in it
            if WINDOW['open']:
                self._json(400, {'error': 'already in its own window'})
                return
            self._json(200, {'reopening': True})
            which = ('surveillance',) if body.get('surveillance') is True else ()
            threading.Thread(target=REOPEN['do'], args=(self.runumm, *which), daemon=True).start()
            return
        if url.path == '/api/terminal':
            try:
                install = bool(body.get('install'))
                target = body.get('target') or None
                self._json(200, self.runumm.terminal(str(target) if target else '',
                                                     install=install,
                                                     window=bool(body.get('window')),
                                                     options=str(body.get('options') or ''),
                                                     setup=body.get('setup') or None,
                                                     surveillance=body.get('surveillance') is True))
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
            return
        if url.path != '/api/run':
            self._json(404, {'error': 'not found'})
            return
        try:
            target = body.get('target') or None
            node = body.get('node') or None
            self._json(200, {'job': self.runumm.run(str(body.get('action')),
                                                    str(target) if target else None,
                                                    str(node) if node else None)})
        except ValueError as exc:
            self._json(400, {'error': str(exc)})
        except RuntimeError as exc:
            self._json(409, {'error': str(exc)})


def _text(body: dict, key: str, required: bool = True) -> Optional[str]:
    v = body.get(key)
    if v is None or v == '':
        if required:
            raise ValueError(f"{key} is needed")
        return None
    if not isinstance(v, (str, int)):
        raise ValueError(f"{key}: not text")
    v = str(v)
    if '\n' in v or '\r' in v or v.startswith('-'):
        raise ValueError(f"{key}: not a value runumm takes")
    return v


def _set(rn: Runumm, body: dict) -> dict:
    changes = body.get('changes')
    if not isinstance(changes, dict) or not changes:
        raise ValueError('changes is needed')
    words = []
    for k, v in changes.items():
        if not isinstance(k, str) or not k or '=' in k or k.startswith('-'):
            raise ValueError(f"{k!r} is not a key")
        v = '' if v is None else str(v)
        if '\n' in v or '\r' in v:
            raise ValueError(f"{k}: one line only")
        words.append(f"{k}={v}")
    return rn.run_now(['set', *words])


def _copy(rn: Runumm, body: dict) -> dict:
    args = ['copy', _text(body, 'source'), _text(body, 'name'), _text(body, 'mtype')]
    group = _text(body, 'group', required=False)
    return rn.run_now(args + (['--group', group] if group else []))


def _uncopy(rn: Runumm, body: dict) -> dict:
    return rn.run_now(['copy', _text(body, 'name'), '--remove'])


def _console_password(rn: Runumm, body: dict) -> dict:
    if body.get('off'):
        return rn.run_now(['console-password', 'off'])
    pw = body.get('password')
    if not isinstance(pw, str) or not pw or '\n' in pw or '\r' in pw:
        raise ValueError('give the password')
    return rn.run_now(['console-password', '--stdin'], stdin_text=pw + '\n')


def _window_offer(rn: Runumm, body: dict) -> dict:
    if body.get('answer') == 'no':
        save_prefs(window_offer='no')
    return {'ok': True}


def reopen_in_window(rn: Runumm, name: str = 'manager') -> None:
    """Start a Manager for this folder in its own window, and end this one.
    The note of this Manager goes first, so the new one does not find it."""
    time.sleep(0.5)                       # the page gets its answer
    folder = rn.folder
    try:
        (folder / '.pids' / f'{name}.json').unlink()
    except OSError:
        pass
    vpy = venv_python(folder)
    cmd = [str(vpy) if vpy.exists() else sys.executable, str(folder / 'umm_manager.py'),
           '--folder', str(folder)] + (['--config', rn.config] if rn.config else []) \
        + (['--surveillance'] if name == 'surveillance' else [])
    log = folder / '.pids' / 'manager.log'
    try:
        out = open(log, 'ab')
    except OSError:
        out = subprocess.DEVNULL
    kw = {'start_new_session': True} if sys.platform != 'win32' else {}
    subprocess.Popen(cmd, cwd=str(folder), stdin=subprocess.DEVNULL, stdout=out,
                     stderr=subprocess.STDOUT, **kw, **NO_WINDOW)
    os._exit(0)


REOPEN = {'do': reopen_in_window}     # tests put something harmless here


def _router_check(rn: Runumm, body: dict) -> dict:
    """Whether a router answers at an address, before UMM is told to join it."""
    import socket
    host = _text(body, 'host')
    try:
        port = int(body.get('port') or 5300)
    except (TypeError, ValueError):
        raise ValueError('the port is a number')
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError, OverflowError):
        return {'here': False, 'answers': False}
    for family, kind, proto, _name, addr in found:
        try:                             # only an address of this machine can be bound
            with socket.socket(family, kind, proto) as sk:
                sk.bind((addr[0], 0, *addr[2:]))
            return {'here': True, 'answers': False}
        except OSError:
            pass
    try:
        socket.create_connection((host, port), timeout=3).close()
        return {'here': False, 'answers': True}
    except (OSError, OverflowError):
        return {'here': False, 'answers': False}


POST_NOW = {
    '/api/set': _set,
    '/api/router-check': _router_check,
    '/api/copy': _copy,
    '/api/uncopy': _uncopy,
    '/api/console-password': _console_password,
    '/api/board-set': lambda rn, body: rn.board_set(str(body.get('port') or ''), body.get('changes')),
    '/api/mode': lambda rn, body: rn.set_mode(str(body.get('mode'))),
    '/api/edit-local': lambda rn, body: rn.edit_local(),
    '/api/job-stop': lambda rn, body: rn.stop_job(),
    '/api/node-forget': lambda rn, body: rn.forget_node(str(body.get('node') or ''),
                                                        str(body.get('host') or '')),
    '/api/close': lambda rn, body: close_answer(str(body.get('action') or '')),
    '/api/edit-file': lambda rn, body: rn.edit_file(str(body.get('name') or '')),
    '/api/file': lambda rn, body: rn.save_file(str(body.get('name') or ''), body.get('text'),
                                               str(body.get('stamp') or '')),
    '/api/window-offer': _window_offer,
    '/api/surveillance': lambda rn, body: {'job': rn.surveillance_do(str(body.get('do')), body.get('agents'), body)},
    '/api/recording-key': lambda rn, body: rn.recording_key(body.get('key')),
    '/api/surveillance-off': lambda rn, body: rn.surveillance_off(),
    '/api/surveillance-listen': lambda rn, body: rn.listen(body.get('camera'), body.get('on') is True),
    '/api/open-manager': lambda rn, body: open_app(rn.folder) or {'opening': True},
    '/api/front': lambda rn, body: come_forward(),
    '/api/open-web': lambda rn, body: open_web(rn, str(body.get('path') or '')),
    '/api/close-web': lambda rn, body: close_web(str(body.get('path') or '')),
    '/api/library-add': lambda rn, body: rn.library_add(str(body.get('upload') or ''),
                                                        bool(body.get('open_permissions'))),
    '/api/library-cancel': lambda rn, body: rn.library_cancel(str(body.get('upload') or '')),
    '/api/library-remove': lambda rn, body: rn.library_remove(_text(body, 'name')),
}


def make_server(folder: Path, port: int = 0, python: Optional[str] = None,
                config: Optional[str] = None, token: Optional[str] = None):
    """The Manager's server for this UMM folder (not yet serving), its token."""
    token = token or secrets.token_urlsafe(24)
    srv = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    srv.daemon_threads = True

    class H(Handler):
        pass
    H.runumm = Runumm(folder, python, config)
    H.token = token
    H.port = srv.server_address[1]
    H.runumm.address = f'http://127.0.0.1:{H.port}/#token={token}'
    srv.RequestHandlerClass = H
    return srv, token


def main() -> None:
    if sys.argv[1:2] == ['--player']:          # UMM Player: media/camera/player.py
        from media.camera.player import main as player
        sys.exit(player(sys.argv[2:]))
    p = argparse.ArgumentParser(description='UMM Manager: start and look after UMM '
                                            'without the command line')
    p.add_argument('--port', type=int, default=0,
                   help='Port on 127.0.0.1 (default: any free one)')
    p.add_argument('--no-browser', action='store_true',
                   help='Print the address instead of opening it')
    p.add_argument('--browser', action='store_true',
                   help='Open in the browser even when the window (pywebview) is installed')
    p.add_argument('--terminal', action='store_true',
                   help='macOS: run in this terminal, not as UMM Manager for Mac.app')
    p.add_argument('--surveillance', action='store_true',
                   help='UMM Surveillance: the cameras, their recordings, on and off')
    p.add_argument('--install-window', action='store_true',
                   help="Install pywebview into the folder's .venv, for a window of its own")
    p.add_argument('--install-desktop', action='store_true',
                   help='Linux: add UMM Manager to the applications menu')
    p.add_argument('--folder', default=str(HERE), metavar='DIR',
                   help='The UMM folder to manage (default: this one)')
    p.add_argument('--config', default=None, metavar='FILE',
                   help="runumm's --config (default: umm.conf)")
    args = p.parse_args()
    folder = Path(args.folder).expanduser().resolve()
    if not (folder / 'umm_ctl.py').exists():
        p.error(f"{folder} is not a UMM folder (no umm_ctl.py)")
    BROWSER_CHOSEN['yes'] = bool(args.browser or args.no_browser)
    if args.install_window:
        sys.exit(install_window(folder))
    if args.install_desktop:
        sys.exit(install_desktop(folder))
    if sys.platform.startswith('linux'):
        refresh_desktop(folder)
        if args.surveillance and has_display():
            surveillance_desktop(folder)
    name, title = (('surveillance', 'UMM Surveillance') if args.surveillance
                   else ('manager', 'UMM Manager'))
    if end_older_manager(folder, name=name):
        print(f"Closed the {title} that was running here: it was an older version.",
              flush=True)
    other = running_manager(folder, name)
    if other:
        print(f"{title} is already open for {folder}:\n  {other}", flush=True)
        there = manager_note(folder, name) or {'port': 0, 'token': ''}
        if args.no_browser or (ask_manager(there, '/api/front', post=True) or {}).get('window'):
            return
        m = ask_manager(there, '/api/manager') or {}
        if m.get('window'):                   # slow to come forward: still not for the browser
            return
        if not args.browser and name == 'manager':
            # it is in the browser, and the window has been installed since
            if m.get('webview') and not m.get('browser_chosen') \
                    and ask_manager(there, '/api/reopen', post=True) is not None:
                return
        open_in_browser(other)
        return
    srv, token = make_server(folder, args.port, config=args.config)
    url = f"http://127.0.0.1:{srv.server_address[1]}/{'surveillance' if args.surveillance else ''}#token={token}"
    note = note_manager(folder, srv.server_address[1], token, name)
    print(f"{title} for {folder}")
    print(f"  {url}")
    print("  (only this machine can open it; closing it stops the Manager, not UMM)", flush=True)
    if args.surveillance:
        threading.Thread(target=srv.RequestHandlerClass.runumm.resume_at_login, daemon=True).start()
    try:
        if not args.no_browser and not args.browser:
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                windowed = open_window(url, srv.RequestHandlerClass.runumm, args.surveillance)
            except Exception as exc:          # no GUI to be had: the browser it is
                print(f"  (no window: {exc})", flush=True)
                windowed = WINDOW['open'] = False
            if windowed:
                return
            open_in_browser(url)
            if sys.platform == 'darwin' and has_display() and not sys.stdin.isatty():
                try:
                    rn = srv.RequestHandlerClass.runumm
                    mac_browser_app(lambda: opened_again(rn, url, name), title, f"{'surveillance' if args.surveillance else 'icon'}.png")
                except Exception as exc:
                    print(f"  (not shown in the Dock: {exc})", flush=True)
            threading.Event().wait()           # the server thread does the work
        if args.browser:
            threading.Timer(0.5, open_in_browser, args=(url,)).start()
        srv.serve_forever()
    except KeyboardInterrupt:
        print(f"\n{title} stopped (UMM itself is left as it was).")
    finally:
        srv.shutdown() if WINDOW['open'] else None
        try:
            if json.loads(note.read_text(encoding='utf-8')).get('pid') == os.getpid():
                note.unlink()
        except (OSError, ValueError):
            pass


if __name__ == '__main__':
    main()
