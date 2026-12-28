"""
umm.tools.autostart - surveillance that comes back by itself
============================================================
What each system needs so that surveillance starts when the computer does,
and so that the computer does not go to sleep while it is on.  runumm
surveillance autostart, resume and keep use it (umm_ctl.py).

    macOS     a LaunchAgent that opens UMM Surveillance after login: the app,
              as macOS lets an app use the camera, not a script
    Windows   a file in the Startup folder that opens it after sign-in
    Linux     a systemd service of the user's own, which starts at boot

Nobody need be there: autostart.json, in .umm in the home folder, says which
UMM folder it is for.  On a Mac and Windows what runs at login leaves a mark
(at-login), and UMM Surveillance, once open, sees it and starts UMM.
"""

from __future__ import annotations

import getpass
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional

LABEL = 'net.braham.umm.surveillance'
MARK_FOR = 900              # seconds a mark left at login is good for
APP = 'UMM Surveillance for Mac.app'


def _home() -> Path:
    return Path.home() / '.umm'


def _note_path() -> Path:
    return _home() / 'autostart.json'


def _mark_path() -> Path:
    return _home() / 'at-login'


def login_file(system: str = sys.platform) -> Path:
    """The file that starts it."""
    if system == 'darwin':
        return Path.home() / 'Library' / 'LaunchAgents' / f'{LABEL}.plist'
    if system == 'win32':
        roaming = os.environ.get('APPDATA') or str(Path.home() / 'AppData' / 'Roaming')
        return Path(roaming) / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs' / 'Startup' / 'UMM Surveillance.cmd'
    base = os.environ.get('XDG_CONFIG_HOME') or str(Path.home() / '.config')
    return Path(base) / 'systemd' / 'user' / 'umm-surveillance.service'


def _unit_quote(text: str) -> str:
    text = text.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%')
    return f'"{text}"'


def login_text(folder: Path, config: str, mode: str, system: str = sys.platform) -> bytes:
    """What is in it."""
    if system == 'darwin':
        # The disk may not be there yet, so it is tried for five minutes.
        # An app that is open already (macOS opens again what was open) is
        # only brought forward, and sees the mark.
        script = ('mkdir -p "$HOME/.umm" && : > "$HOME/.umm/at-login"; n=0; '
                  'until /usr/bin/open -g "$1" 2>/dev/null; do n=$((n+1)); [ $n -ge 60 ] && exit 1; sleep 5; done')
        return plistlib.dumps({
            'Label': LABEL, 'RunAtLoad': True, 'AssociatedBundleIdentifiers': [LABEL],
            'ProgramArguments': ['/bin/sh', '-c', script, 'umm', str(folder / APP)]})
    if system == 'win32':
        run = str(folder / 'UMM Surveillance for Windows.cmd').replace('%', '%%')
        return ('@echo off\r\nchcp 65001 >nul\r\n'
                'if not exist "%USERPROFILE%\\.umm" mkdir "%USERPROFILE%\\.umm"\r\n'
                'type nul > "%USERPROFILE%\\.umm\\at-login"\r\n'
                f'call "{run}"\r\n').encode('utf-8')
    run = _unit_quote(str(folder / 'runumm')).replace('$', '$$')
    conf = _unit_quote(config).replace('$', '$$')
    # one-shot: runumm starts UMM in the background and ends.  systemd takes
    # WorkingDirectory as it is, without quotes
    return ('[Unit]\nDescription=UMM Surveillance\n\n[Service]\nType=oneshot\nRemainAfterExit=yes\n'
            f'WorkingDirectory={str(folder).replace("%", "%%")}\n'
            f'Environment=UMM_RESTRICTED_MODE={mode}\n'
            f'ExecStart={run} --config {conf} surveillance resume\n'
            f'ExecStop={run} --config {conf} stop\n'
            'TimeoutStopSec=60\n\n[Install]\nWantedBy=default.target\n').encode('utf-8')


def _systemctl(*words: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
    return subprocess.run(['systemctl', '--user', *words], env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)


def _note() -> dict:
    try:
        d = json.loads(_note_path().read_text(encoding='utf-8'))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def is_on(folder: Path) -> bool:
    return login_file().exists() and _note().get('folder') == str(folder)


def turn_on(folder: Path, config: str, mode: str) -> None:
    """Start it by itself from the next time.  OSError or ValueError: why not."""
    if sys.platform == 'darwin' and not (folder / APP).is_dir():
        raise ValueError(f'{APP} is not in {folder}')
    if sys.platform.startswith('linux') and not shutil.which('systemctl'):
        raise ValueError('this Linux has no systemd: start "runumm surveillance resume" its own way')
    path, text = login_file(), login_text(folder, config, mode)
    path.parent.mkdir(parents=True, exist_ok=True)
    _home().mkdir(parents=True, exist_ok=True)
    path.write_bytes(text)
    _note_path().write_text(json.dumps({'folder': str(folder), 'config': config, 'mode': mode}),
                            encoding='utf-8')
    if sys.platform.startswith('linux'):
        for words in (('daemon-reload',), ('enable', path.name)):
            r = _systemctl(*words)
            if r.returncode:
                turn_off()
                raise ValueError(r.stdout.decode('utf-8', 'replace').strip() or 'systemd refused it')
        # at boot, not at login; usually a user may ask this for themselves
        subprocess.run(['loginctl', 'enable-linger'], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)


def turn_off() -> None:
    """Not by itself any more.  What runs goes on running."""
    if sys.platform.startswith('linux') and login_file().exists():
        _systemctl('disable', login_file().name)
    for path in (login_file(), _note_path(), _mark_path()):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    if sys.platform.startswith('linux'):
        _systemctl('daemon-reload')


def keep_right(folder: Path, config: str, mode: str) -> None:
    """The mode may have been changed since it was turned on."""
    note = _note()
    if is_on(folder) and (note.get('config'), note.get('mode')) != (config, mode):
        turn_on(folder, config, mode)


def take_mark(folder: Path) -> Optional[dict]:
    """Whether the computer has just started and this folder's surveillance
    is to start with it: {'config', 'mode'}, once."""
    mark = _mark_path()
    try:
        fresh = 0 <= time.time() - mark.stat().st_mtime + 5 < MARK_FOR
    except OSError:
        return None
    if not is_on(folder):
        return None
    try:
        mark.unlink()
    except OSError:
        return None
    return _note() if fresh else None


# ── what would still stop it ─────────────────────────────────────────────────

def _said(*argv: str) -> Optional[str]:
    try:
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.decode('utf-8', 'replace').strip() if r.returncode == 0 else None


def _camera_groups(me: str) -> List[str]:
    """Linux: the groups that may use a camera and a microphone with nobody
    logged in, and that ME is not in (Raspberry Pi OS adds its user, Ubuntu
    doesn't).  None without a camera here."""
    if not list(Path('/dev').glob('video*')):
        return []
    import grp
    import pwd
    out = []
    for name in ('video', 'audio'):
        try:
            g = grp.getgrnam(name)
            if me not in g.gr_mem and pwd.getpwnam(me).pw_gid != g.gr_gid:
                out.append(name)
        except KeyError:
            pass
    return out


def obstacles() -> List[str]:
    """What on this computer would keep it from starting with nobody there."""
    out = []
    if sys.platform == 'darwin':
        if not _said('defaults', 'read', '/Library/Preferences/com.apple.loginwindow', 'autoLoginUser'):
            out.append('This Mac waits for someone to log in after a restart, and surveillance starts only then. '
                       'To change that, choose who to log in automatically, under Users & Groups in the Mac\'s '
                       'settings (not possible while FileVault is on).')
        power = _said('pmset', '-g') or ''
        if any(line.split()[:2] == ['autorestart', '0'] for line in power.splitlines()):
            out.append('This Mac stays off after a power cut. To change that, turn on "Start up automatically '
                       'after a power failure", under Energy in the Mac\'s settings.')
    elif sys.platform == 'win32':
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r'SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon') as key:
                alone = str(winreg.QueryValueEx(key, 'AutoAdminLogon')[0]) == '1'
        except OSError:
            alone = False
        if not alone:
            out.append('Windows waits for someone to sign in after a restart, and surveillance starts only then.')
    else:
        me = getpass.getuser()
        if _said('loginctl', 'show-user', me, '-p', 'Linger') != 'Linger=yes' \
                and not Path(f'/var/lib/systemd/linger/{me}').exists():
            out.append('Surveillance starts only when you log in. To start it when the computer does, '
                       f'type this once in a terminal: sudo loginctl enable-linger {me}')
        groups = _camera_groups(me)
        if groups:
            out.append('This computer lets you use the camera only while you are logged in, so it would be refused '
                       'after a restart. To change that, type this once in a terminal, then restart: '
                       f'sudo usermod -aG {",".join(groups)} {me}')
    return out


_state = {'at': 0.0, 'obstacles': []}


def state(folder: Path) -> dict:
    """{'on', 'other': another UMM folder it is set for, 'obstacles'}.  What is
    slow to ask is asked once a minute."""
    on, other = is_on(folder), None
    if not on and login_file().exists():
        other = _note().get('folder')
    if on and (not _state['at'] or time.monotonic() - _state['at'] > 60):
        _state.update(at=time.monotonic(), obstacles=obstacles())
    return {'on': on, 'other': other, 'obstacles': list(_state['obstacles']) if on else []}


# ── staying awake ────────────────────────────────────────────────────────────

class Awake:
    """Keeps the computer (not its screen) from going to sleep by itself, until
    released or until this program ends, however it ends."""

    def __init__(self) -> None:
        self.held: List[subprocess.Popen] = []
        self.by: List[str] = []

    def hold(self) -> List[str]:
        """What it is held by; nothing if this system has no way."""
        if sys.platform == 'win32':
            import ctypes
            if ctypes.windll.kernel32.SetThreadExecutionState(0x80000001):  # CONTINUOUS | SYSTEM_REQUIRED
                self.by.append('Windows')        # it lasts as long as this thread
            return self.by
        # each ends when its standard input does, so with this program
        why = 'Surveillance is on'
        ways = [['caffeinate', '-i', '-s', 'cat']] if sys.platform == 'darwin' else [
            ['systemd-inhibit', '--what=idle', '--who=UMM', f'--why={why}', 'cat'],
            ['gnome-session-inhibit', '--inhibit', 'suspend', '--app-id', 'umm', '--reason', why, 'cat']]
        for argv in ways:
            if not shutil.which(argv[0]):
                continue
            p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            time.sleep(0.3)
            if p.poll() is None:                 # not refused
                self.held.append(p)
                self.by.append(argv[0])
        return self.by

    def release(self) -> None:
        for p in self.held:
            try:
                p.stdin.close()
                p.wait(5)
            except (OSError, subprocess.SubprocessError):
                p.kill()
        self.held, self.by = [], []
