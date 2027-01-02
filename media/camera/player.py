"""UMM Player on Linux: plays recordings, and is what opens .ummv files.

    umm_manager/umm-manager --player [FILE or FOLDER ...]

It is open_recordings.html in a window of its own (or in the browser, where
there is no window), with what a page cannot do by itself: be given files, and
put saved ones on the disk.  UMM need not be running.  The page reads only the
files that were opened with it, and writes only where a dialog has said; the
password stays in the page.

Opening one from the Files app needs three small files in the home folder,
which associate() writes: the kind of file (.ummv), the program, and that the
one opens the other.  UMM Surveillance does it when it is opened, and so does
this.

On a Mac it is UMM Player for Mac.app, which is a program of its own
(umm_manager/macos_player.m).
"""
from __future__ import annotations

import base64
import http.server
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import List, Optional

from media.camera.locked import opener

ROOT = Path(__file__).resolve().parents[2]
ENDING = '.ummv'
KINDS, MOST, DEEP = (ENDING, '.mp4'), 5000, 4
MIME = 'video/x-umm-recording'
ENTRY = 'umm-player.desktop'


def found(paths) -> tuple:
    """([the recordings at PATHS, and in those that are folders], any folder?)"""
    out: List[Path] = []
    folder = False

    def fits(p: Path) -> bool:
        return p.suffix.lower() in KINDS and not p.name.startswith('.')
    for p in (Path(os.path.abspath(os.path.expanduser(str(x)))) for x in paths):
        if not p.is_dir():
            if fits(p) and p.exists():
                out.append(p)
            continue
        folder = True
        for at, dirs, names in os.walk(p):
            dirs[:] = sorted(d for d in dirs if not d.startswith('.')) if len(Path(at).relative_to(p).parts) < DEEP else []
            out += [Path(at) / n for n in sorted(names) if fits(Path(n))]
            if len(out) >= MOST:
                return out[:MOST], folder
    return out, folder


def plain_name(name) -> str:
    """A file's name, and nothing that is a path."""
    s = str(name).replace('\\', '/').split('/')[-1].strip()
    return s if s and not s.startswith('.') else 'recording.mp4'


class Player:
    """What the page may read and write, and its window."""

    def __init__(self, paths=()):
        self.token = secrets.token_urlsafe(24)
        self.files: List[Path] = []
        self.targets: dict = {}
        self.start = [str(p) for p in paths]
        self.window = None

    def described(self, paths) -> list:
        out = []
        for p in paths:
            if p not in self.files:
                self.files.append(p)
            try:
                when = p.stat().st_mtime
            except OSError:
                continue
            out.append({'name': p.name, 'folder': str(p.parent), 'path': str(p), 'time': int(when * 1000),
                        'url': f'/file/{self.files.index(p)}?token={self.token}'})
        return out

    # ── what the page asks for ───────────────────────────────────────────────

    def do(self, d: dict) -> dict:
        what = d.get('what')
        if what == 'ready':
            files, folder = found(self.start)
            return {'files': self.described(files), 'folder': folder}
        if what == 'pick' and self.window:
            got = self.dialog('folder' if d.get('folder') else 'open')
            return {'files': self.described(found(got)[0])} if got else {}
        if what == 'where' and self.window:
            return self.where([plain_name(n) for n in d.get('names') or []])
        if what == 'write':
            return self.write(d)
        return {'why': 'That cannot be done here.'}

    def dialog(self, kind: str, name: str = '') -> list:
        import webview
        D = getattr(webview, 'FileDialog', None)
        which = {'open': D.OPEN if D else webview.OPEN_DIALOG, 'folder': D.FOLDER if D else webview.FOLDER_DIALOG,
                 'save': D.SAVE if D else webview.SAVE_DIALOG}[kind]
        home = Path.home() / 'umm' / 'Recordings'
        more = {'directory': str(home) if kind != 'save' and not self.files and home.is_dir() else ''}
        if kind == 'open':
            more.update(allow_multiple=True, file_types=('Recordings (*.ummv;*.mp4)', 'All files (*.*)'))
        if kind == 'save':
            more['save_filename'] = name
        got = self.window.create_file_dialog(which, **more)
        return [got] if isinstance(got, str) else list(got or [])

    def where(self, names: list) -> dict:
        """One: its name and place.  Several: a folder, and never over one there."""
        if not names:
            return {}
        got = self.dialog('save', names[0]) if len(names) == 1 else self.dialog('folder')
        if not got:
            return {}
        paths = [Path(got[0])]
        if len(names) > 1:
            folder, paths = paths[0], []
            for name in names:
                p, n = folder / name, 2
                while p in paths or p.exists():
                    p, n = folder / f'{Path(name).stem} {n}{Path(name).suffix}', n + 1
                paths.append(p)
        numbers = []
        for p in paths:
            numbers.append(len(self.targets) + 1)
            self.targets[numbers[-1]] = p
        return {'to': numbers}

    def write(self, d: dict) -> dict:
        path = self.targets.get(d.get('to'))
        if path is None:
            return {'why': 'It could not be saved.'}
        part = path.with_name(path.name + '.part')         # whole, or not there
        try:
            with open(part, 'wb' if d.get('first') else 'ab') as f:
                f.write(base64.b64decode(d.get('data') or ''))
            if d.get('last'):
                os.replace(part, path)
                self.targets[d['to']] = None
            return {}
        except (OSError, ValueError) as exc:
            try:
                part.unlink()
            except OSError:
                pass
            return {'why': f"It could not be saved: {getattr(exc, 'strerror', None) or exc}."}

    # ── its page ─────────────────────────────────────────────────────────────

    def page(self) -> bytes:
        return opener('window.ummHost=' + json.dumps(
            {'kind': 'local', 'token': self.token, 'dialogs': bool(self.window)}) + ';').encode()

    def serve(self, port: int = 0) -> http.server.ThreadingHTTPServer:
        me = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *a):
                pass

            def reply(self, body: bytes, kind: str, status: int = 200) -> None:
                self.send_response(status)
                for k, v in (('Content-Type', kind), ('Content-Length', str(len(body))), ('Cache-Control', 'no-store'),
                             ('Referrer-Policy', 'no-referrer'), ('X-Frame-Options', 'DENY'), ('X-Content-Type-Options', 'nosniff')):
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def allowed(self, token) -> bool:
                host = (self.headers.get('Host') or '').rsplit(':', 1)[0]
                return host in ('127.0.0.1', 'localhost') and secrets.compare_digest(str(token or ''), me.token)

            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                q = dict(urllib.parse.parse_qsl(url.query))
                if not self.allowed(q.get('token')):
                    return self.reply(b'Not allowed', 'text/plain', 403)
                if url.path == '/':
                    return self.reply(me.page(), 'text/html; charset=utf-8')
                try:
                    n = int(url.path.replace('/file/', '', 1))
                    with open(me.files[n] if n >= 0 else '', 'rb') as f:
                        self.reply(f.read(int(q.get('first') or -1)), 'application/octet-stream')
                except (OSError, ValueError, IndexError):
                    self.reply(b'Not there', 'text/plain', 404)

            def do_POST(self):
                if self.path != '/do' or not self.allowed(self.headers.get('X-UMM-Token')):
                    self.close_connection = True
                    return self.reply(b'{}', 'application/json', 403)
                try:
                    d = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)))
                    out = me.do(d) if isinstance(d, dict) else {}
                except Exception as exc:                    # said in the page, not lost
                    out = {'why': f'It did not work: {exc}'}
                self.reply(json.dumps(out).encode(), 'application/json')
        srv = http.server.ThreadingHTTPServer(('127.0.0.1', port), H)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.address = f'http://127.0.0.1:{srv.server_address[1]}/?token={self.token}'
        return srv


# ── what opens .ummv files ───────────────────────────────────────────────────

MIME_XML = f'''<?xml version="1.0" encoding="UTF-8"?>
<mime-info xmlns="http://www.freedesktop.org/standards/shared-mime-info">
  <mime-type type="{MIME}">
    <comment>UMM encrypted recording</comment>
    <generic-icon name="video-x-generic"/>
    <glob pattern="*{ENDING}"/>
  </mime-type>
</mime-info>
'''


def quoted(p: Path) -> str:
    """For Exec=: in quotes, where a % is a code unless it is doubled."""
    s = str(p)
    for a, b in (('\\', '\\\\\\\\'), ('"', '\\\\"'), ('`', '\\\\`'), ('$', '\\\\$'), ('%', '%%')):
        s = s.replace(a, b)
    return f'"{s}"'


def entry(folder: Path) -> str:
    return '\n'.join([
        '[Desktop Entry]', 'Type=Application', 'Name=UMM Player', "Comment=Play the cameras' recordings, encrypted or not",
        f"Exec={quoted(folder / 'umm_manager' / 'umm-manager')} --player %F",
        f"Icon={folder / 'umm_manager' / 'player.png'}", f'MimeType={MIME};', 'Terminal=false', 'Categories=AudioVideo;Video;Player;', ''])


def associate(folder: Path = ROOT, run=subprocess.run) -> Optional[str]:
    """Linux: UMM Player in the applications menu, opening .ummv files.  What
    was done, or None: it was already so, or another UMM folder's does it."""
    data = Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local' / 'share')
    kind, app = data / 'mime' / 'packages' / 'umm-recording.xml', data / 'applications' / ENTRY

    def call(*cmd) -> str:
        if not shutil.which(cmd[0]):
            return ''
        try:
            return (run(list(cmd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        timeout=30).stdout or b'').decode(errors='replace').strip()
        except (OSError, subprocess.SubprocessError):
            return ''

    def put(path: Path, text: str) -> bool:
        if path.exists() and path.read_text(encoding='utf-8') == text:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return True
    try:
        # a folder that has since been moved or deleted is no use
        was = app.read_text(encoding='utf-8') if app.exists() else ''
        icon = next((x[5:] for x in was.splitlines() if x.startswith('Icon=')), '')
        mine = not was or not Path(icon).exists() or icon == str(folder / 'umm_manager' / 'player.png')
        new = put(kind, MIME_XML)
        if new:
            call('update-mime-database', str(data / 'mime'))
        if mine and put(app, entry(folder)):
            app.chmod(0o755)
            call('update-desktop-database', str(app.parent))
            new = True
        if not new:
            return None
        if not call('xdg-mime', 'query', 'default', MIME):      # what someone has chosen stays
            call('xdg-mime', 'default', ENTRY, MIME)
        return f'{ENDING} files open in UMM Player'
    except (OSError, UnicodeError) as exc:
        return f'{ENDING} files will not open by themselves: {exc}'


def main(argv: list) -> int:
    """--player's: ARGV is the files and folders to open, or --associate."""
    if sys.platform == 'darwin':
        app = ROOT / 'UMM Player for Mac.app'
        if app.is_dir():
            return subprocess.call(['open', '-a', str(app), *[os.path.abspath(a) for a in argv if not a.startswith('--')]])
    linux = sys.platform.startswith('linux')
    if linux:
        said = associate()
        if said:
            print(said, flush=True)
    if '--associate' in argv:
        return 0
    import umm_manager as M
    me = Player(urllib.parse.unquote(urllib.parse.urlsplit(a).path) if a.startswith('file://') else a
                for a in argv if not a.startswith('--'))
    me.serve()
    if M.has_display() and '--browser' not in argv:
        M.linux_window()
        try:
            import webview
            M.window_downloads()
            me.window = webview.create_window('UMM Player', me.address, width=1100, height=720, min_size=(420, 420), text_select=True)
            M.linux_page_back(me.window, me.address)
            M.linux_name('umm-player')
            webview.start()                                  # private: it keeps nothing
            return 0
        except Exception as exc:
            print(f'  (no window: {exc})', flush=True)
            me.window = None
    print(f'UMM Player: {me.address}\n  (Ctrl-C ends it)', flush=True)
    M.open_in_browser(me.address)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        return 0
