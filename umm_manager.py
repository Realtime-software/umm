#!/usr/bin/env python3
"""
UMM Manager - start, stop and look after a UMM system without the command line.

    python3 umm_manager.py                # opens the Manager in your browser
    python3 umm_manager.py --no-browser   # prints the address instead

It sits on top of runumm: every button runs a runumm command (start, stop,
restart, a group, an agent), and what it shows comes from
``runumm --json status``.  So runumm keeps working exactly as before, and
the two never disagree.

Standard library only, so it works before ``runumm setup`` has run.  It
listens on 127.0.0.1 only, on a free port, and every API call must carry the
token it makes at start (in the address it opens): a web page in your
browser cannot drive it.  (UMM Manager design, stage 2.)
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
PAGE = HERE / 'umm_manager' / 'index.html'
ACTIONS = ('start', 'stop', 'restart')
LOG_LINES_MAX = 2000


class Runumm:
    """runumm for one UMM folder: --json reads, and one action at a time."""

    def __init__(self, folder: Path, python: str = sys.executable,
                 config: Optional[str] = None) -> None:
        self.folder = folder
        self.python = python
        self.config = config
        self._lock = threading.Lock()
        self._job: Optional[dict] = None
        self._job_counter = 0
        self._status: Optional[dict] = None
        self._status_at = 0.0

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
        return env

    def json(self, what: str, timeout: float = 30) -> dict:
        r = subprocess.run(self.command('--json', what), cwd=str(self.folder),
                           capture_output=True, text=True, timeout=timeout, env=self.env())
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
        return data

    # ── actions ──────────────────────────────────────────────────────────────

    def known_targets(self) -> Dict[str, dict]:
        """Agents and groups by name, from status: what an action may name."""
        st = self.status(max_age=5)
        out = {a['name']: a for a in st.get('agents', [])}
        for g in st.get('groups', []):
            out.setdefault(g['name'], {'group': True, **g})
        return out

    def check(self, action: str, target: Optional[str]) -> Optional[str]:
        """Why this action may not run, or None."""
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
        return None

    def run(self, action: str, target: Optional[str] = None) -> dict:
        """Start a runumm action in the background; its output is the job's."""
        why = self.check(action, target)
        if why:
            raise ValueError(why)
        with self._lock:
            if self._job and self._job['running']:
                raise RuntimeError(f"busy: {self._job['title']} is still running")
            self._job_counter += 1
            title = f"{action} {target}" if target else action
            job = {'id': self._job_counter, 'title': title, 'running': True,
                   'code': None, 'lines': [], 'started': time.time()}
            self._job = job
        args = [action] + ([target] if target else [])
        threading.Thread(target=self._run_job, args=(job, args), daemon=True).start()
        return self.job_view(job)

    def _run_job(self, job: dict, args: List[str]) -> None:
        try:
            proc = subprocess.Popen(self.command(*args), cwd=str(self.folder),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, env=self.env())
            for raw in proc.stdout:
                line = raw.decode('utf-8', errors='replace').rstrip()
                if line.strip():
                    job['lines'].append(line)
            job['code'] = proc.wait()
        except Exception as exc:
            job['lines'].append(f"[Manager] could not run runumm: {exc}")
            job['code'] = -1
        finally:
            job['running'] = False
            with self._lock:
                self._status = None           # what changed shows at once

    def job(self) -> Optional[dict]:
        with self._lock:
            return self.job_view(self._job) if self._job else None

    @staticmethod
    def job_view(job: dict) -> dict:
        return {k: (list(v) if k == 'lines' else v) for k, v in job.items()}

    # ── agents that run in a terminal ────────────────────────────────────────

    def terminal(self, target: str, system: Optional[str] = None,
                 launch=subprocess.Popen) -> dict:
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
        if a is None or a.get('group'):
            raise ValueError(f"no agent named '{target}'")
        if not a.get('foreground'):
            raise ValueError(f"{target} runs in the background: use Start")
        system = system or sys.platform
        script = self.terminal_script(target, system)
        typed = f"./runumm start {target}" if system != 'win32' else f"runumm.cmd start {target}"
        argv = terminal_argv(system, script, f"UMM {target}", env=os.environ)
        if argv is None:
            return {'opened': False, 'command': typed,
                    'why': 'no desktop to open a terminal on (no DISPLAY)'}
        try:
            launch(argv, cwd=str(self.folder), stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            return {'opened': False, 'command': typed, 'why': f'could not open a terminal: {exc}'}
        return {'opened': True, 'command': typed, 'terminal': argv[0]}

    def terminal_script(self, target: str, system: str) -> Path:
        pids = self.folder / '.pids'
        pids.mkdir(exist_ok=True)
        cmd = self.command('start', target)
        umm_vars = {k: v for k, v in os.environ.items()
                    if k.startswith('UMM_') and k.replace('_', '').isalnum()}
        if system == 'win32':
            path = pids / f'terminal-{target}.cmd'
            lines = ['@echo off', f'title UMM {target}', f'cd /d "{self.folder}"']
            lines += [f'set "{k}={v}"' for k, v in sorted(umm_vars.items())]
            lines.append(subprocess.list2cmdline(cmd))
            path.write_text('\r\n'.join(lines) + '\r\n', encoding='utf-8')
            return path
        path = pids / (f'terminal-{target}.command' if system == 'darwin'
                       else f'terminal-{target}.sh')
        lines = ['#!/bin/sh', f"printf '\\033]0;UMM {target}\\007'",
                 f'cd {shlex.quote(str(self.folder))} || exit 1']
        lines += [f'export {k}={shlex.quote(v)}' for k, v in sorted(umm_vars.items())]
        lines += [' '.join(shlex.quote(c) for c in cmd),
                  'echo', "printf 'UMM: %s has stopped. Press Enter to close.' "
                          + shlex.quote(target), 'read _']
        path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        path.chmod(0o700)
        return path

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
                    line = raw.decode('utf-8', errors='replace').rstrip('\n')
                    if tag is None or tag in line:
                        out.append(line)
        except OSError as exc:
            return {'file': path, 'lines': [], 'error': str(exc)}
        return {'file': path, 'lines': out[-lines:]}


# Linux terminals, first found wins; each takes the command its own way.
LINUX_TERMINALS = (
    ('gnome-terminal', lambda t, sh: ['--title', t, '--', 'sh', sh]),
    ('konsole', lambda t, sh: ['-p', f'tabtitle={t}', '-e', 'sh', sh]),
    ('xfce4-terminal', lambda t, sh: ['--title', t, '-x', 'sh', sh]),
    ('lxterminal', lambda t, sh: ['--title', t, '-e', f'sh {shlex.quote(sh)}']),
    ('mate-terminal', lambda t, sh: ['--title', t, '-x', 'sh', sh]),
    ('x-terminal-emulator', lambda t, sh: ['-e', 'sh', sh]),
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

    def do_GET(self) -> None:
        if not self._guard():
            return
        url = urlsplit(self.path)
        q = parse_qs(url.query)
        try:
            if url.path == '/':
                self._send(200, PAGE.read_bytes(), 'text/html; charset=utf-8')
            elif url.path == '/api/status':
                self._json(200, self.runumm.status())
            elif url.path == '/api/validate':
                self._json(200, self.runumm.json('validate'))
            elif url.path == '/api/job':
                self._json(200, {'job': self.runumm.job()})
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
        try:
            n = int(self.headers.get('Content-Length') or 0)
            body = json.loads(self.rfile.read(min(n, 65536)) or b'{}')
        except ValueError:
            self._json(400, {'error': 'not JSON'})
            return
        if url.path == '/api/terminal':
            try:
                self._json(200, self.runumm.terminal(str(body.get('target'))))
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
            return
        if url.path != '/api/run':
            self._json(404, {'error': 'not found'})
            return
        try:
            target = body.get('target') or None
            self._json(200, {'job': self.runumm.run(str(body.get('action')),
                                                    str(target) if target else None)})
        except ValueError as exc:
            self._json(400, {'error': str(exc)})
        except RuntimeError as exc:
            self._json(409, {'error': str(exc)})


def make_server(folder: Path, port: int = 0, python: str = sys.executable,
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
    srv.RequestHandlerClass = H
    return srv, token


def main() -> None:
    p = argparse.ArgumentParser(description='UMM Manager: start and look after UMM '
                                            'without the command line')
    p.add_argument('--port', type=int, default=0,
                   help='Port on 127.0.0.1 (default: any free one)')
    p.add_argument('--no-browser', action='store_true',
                   help='Print the address instead of opening it')
    p.add_argument('--folder', default=str(HERE), metavar='DIR',
                   help='The UMM folder to manage (default: this one)')
    p.add_argument('--config', default=None, metavar='FILE',
                   help="runumm's --config (default: umm.conf)")
    args = p.parse_args()
    folder = Path(args.folder).expanduser().resolve()
    if not (folder / 'umm_ctl.py').exists():
        p.error(f"{folder} is not a UMM folder (no umm_ctl.py)")
    srv, token = make_server(folder, args.port, config=args.config)
    url = f"http://127.0.0.1:{srv.server_address[1]}/#token={token}"
    print(f"UMM Manager for {folder}")
    print(f"  {url}")
    print("  (only this machine can open it; Ctrl-C stops the Manager, not UMM)", flush=True)
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nUMM Manager stopped (UMM itself is left as it was).")


if __name__ == '__main__':
    main()
