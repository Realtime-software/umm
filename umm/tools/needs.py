"""What agents need that UMM does not ship, and how to install it.

A *need* is a Python package an agent imports, a program it runs, or a
part runumm setup installs (Whisper).  The agents shipped with UMM have
their needs here (NEEDS, by module); an agent of your own lists its
needs in its section of umm.conf or umm.local.conf::

    [agent.my-agent]
    module = my_agent
    needs  = python:serial=pyserial, program:espeak-ng|espeak

``python:MODULE=PACKAGE`` is a module to import and the pip package that
has it (PACKAGE defaults to MODULE).  ``program:NAME|OTHER=PACKAGE`` is a
program on PATH (any one of the names will do) and the package that has
it, for the system's installer (PACKAGE defaults to the first name).

runumm start checks the needs of the agents it is starting; runumm
needs shows them and installs what is missing.  Whether start installs by
itself is the auto_install setting: ask, yes or no.
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class Need:
    kind:     str                  # python, program or setup
    name:     str                  # module; program names 'a|b'; setup target
    package:  str = ''             # pip package, or the system's package
    purpose:  str = ''
    systems:  Tuple[str, ...] = ('darwin', 'linux', 'win32')
    # the package's name for one installer, where it is not `package`
    # (winget wants an id; None there = no package: install it by hand)
    names:    Tuple[Tuple[str, Optional[str]], ...] = ()
    url:      str = ''             # where to get it by hand

    @property
    def label(self) -> str:
        return self.package or self.name.split('|')[0]

    def package_for(self, installer: str) -> Optional[str]:
        return dict(self.names).get(installer, self.label)

    def key(self) -> tuple:
        return (self.kind, self.name, self.package)


def _py(module: str, package: str = '', purpose: str = '') -> Need:
    return Need('python', module, package or module, purpose)


SPEECH = Need('program', 'espeak-ng|espeak', 'espeak-ng', 'speaking text',
              systems=('linux',), url='https://github.com/espeak-ng/espeak-ng')
# Fedora and openSUSE carry ffmpeg only in extra repositories: mpg123 plays
# the sounds too
PLAYER = Need('program', 'ffplay|mpv|mpg123|paplay|aplay', 'ffmpeg',
              'playing sound files', systems=('linux',), url='https://ffmpeg.org',
              names=(('dnf', 'mpg123'), ('zypper', 'mpg123')))
CHESS = _py('chess', 'python-chess', 'the chess rules and engines')
WHISPER = Need('setup', 'whisper', 'faster-whisper', 'turning speech into text '
               '(runumm setup whisper)')

CAMERA = Need('setup', 'camera', 'av', 'cameras, microphones and video (runumm setup camera)')

# The agents shipped with UMM, by module
NEEDS: Dict[str, List[Need]] = {
    'umm.modules.speaker':          [SPEECH, PLAYER],
    'umm.modules.feed':             [_py('feedparser', 'feedparser', 'reading RSS and Atom feeds')],
    'examples.chess.rules_agent':   [CHESS],
    'examples.chess.engine_agent':  [CHESS],
    'examples.chess.playback':      [CHESS],
    'media.radio.transcriber':   [WHISPER],
    'media.radio.mic':           [CAMERA],
    'media.camera.camera':       [CAMERA],
    'media.camera.observer':     [CAMERA],
    'media.video.video':         [CAMERA],
    'examples/tankLevel/pump.rb':   [Need('program', 'ruby', 'ruby', 'running the Ruby pump',
                                          names=(('winget', 'RubyInstallerTeam.Ruby.3.3'),),
                                          url='https://www.ruby-lang.org')],
}


def parse_needs(text: str) -> List[Need]:
    """``python:mod=pkg, program:a|b=pkg`` -> Needs.  Raises ValueError."""
    out = []
    for item in text.replace(';', ',').split(','):
        item = item.strip()
        if not item:
            continue
        kind, _, rest = item.partition(':')
        kind = kind.strip().lower()
        if kind not in ('python', 'program') or not rest.strip():
            raise ValueError(f"'{item}': write python:MODULE=PACKAGE or program:NAME=PACKAGE")
        name, _, package = rest.partition('=')
        name, package = name.strip(), package.strip()
        out.append(Need(kind, name, package or name.split('|')[0], 'this agent'))
    return out


def for_system(needs: List[Need], system: str = sys.platform) -> List[Need]:
    plat = 'linux' if system.startswith('linux') else system
    return [n for n in needs if plat in n.systems]


def have_program(need: Need) -> bool:
    return any(shutil.which(n) for n in need.name.split('|'))


# ── the system's installer ──────────────────────────────────────────────────

@dataclass
class Installer:
    name:   str                    # brew, apt, dnf, winget
    argv:   List[str]              # before the package names
    sudo:   bool = False           # runs with sudo
    one_at_a_time: bool = False    # winget: one id per command

    def commands(self, packages: List[str], ask: bool = True) -> List[List[str]]:
        """The commands that install packages.  ask=False: sudo may not
        ask for a password (sudo -n), as when there is nobody to type it."""
        pre = (['sudo'] if ask else ['sudo', '-n']) if self.sudo else []
        if self.one_at_a_time:
            return [pre + self.argv + [p] for p in packages]
        return [pre + self.argv + packages] if packages else []


def installer(system: str = sys.platform, which=shutil.which) -> Optional[Installer]:
    """The machine's package installer, or None."""
    root = hasattr(os, 'geteuid') and os.geteuid() == 0
    if system == 'darwin':
        return Installer('brew', ['brew', 'install']) if which('brew') else None
    if system == 'win32':
        return Installer('winget', ['winget', 'install', '-e', '--accept-package-agreements',
                                    '--accept-source-agreements', '--id'],
                         one_at_a_time=True) if which('winget') else None
    if which('apt-get'):
        return Installer('apt', ['apt-get', 'install', '-y'], sudo=not root)
    if which('dnf'):
        return Installer('dnf', ['dnf', 'install', '-y'], sudo=not root)
    if which('pacman'):
        return Installer('pacman', ['pacman', '-S', '--needed', '--noconfirm'], sudo=not root)
    if which('zypper'):
        return Installer('zypper', ['zypper', '--non-interactive', 'install'], sudo=not root)
    return None


# System packages UMM itself may need on Linux, by installer: Python's venv
# support (Debian and Ubuntu leave ensurepip out until python3-venv), and
# what the Manager's own window needs (GTK's WebKit for pywebview)
VENV_PACKAGES = {'apt': ['python3-venv'], 'dnf': ['python3-pip'],
                 'pacman': ['python-pip'], 'zypper': ['python3-pip']}
WINDOW_PACKAGES = {'apt': ['python3-gi', 'gir1.2-webkit2-4.1'],
                   'dnf': ['python3-gobject', 'webkit2gtk4.1'],
                   'pacman': ['python-gobject', 'webkit2gtk-4.1'],
                   'zypper': ['python3-gobject', 'typelib-1_0-WebKit2-4_1']}
# ... and for that window to play a camera's H.264 video: Ubuntu and Debian
# leave it out, Raspberry Pi OS doesn't.  Firefox and Chromium have their own
VIDEO_PACKAGES = {'apt': ['gstreamer1.0-libav', 'gstreamer1.0-plugins-bad'],
                  # Fedora comes with a fake libopenh264; the real one takes its place
                  'dnf': ['openh264', 'gstreamer1-plugin-openh264', 'gstreamer1-plugin-libav', 'gstreamer1-plugins-bad-free'],
                  'pacman': ['gst-libav', 'gst-plugins-bad'],
                  'zypper': ['gstreamer-plugins-libav', 'gstreamer-plugins-bad']}


def h264_works(find=None, load=None) -> Optional[bool]:
    """Whether FFmpeg's or Cisco's library here really decodes H.264, or None
    if neither can be asked.  Fedora has FFmpeg without it, and a fake
    libopenh264 (noopenh264) that loads and then does nothing."""
    import ctypes
    import ctypes.util
    find, load, said = find or ctypes.util.find_library, load or ctypes.CDLL, None
    try:
        name = find('openh264')
        if name:
            lib, it = load(name), ctypes.c_void_p()
            said = lib.WelsCreateDecoder(ctypes.byref(it)) == 0
            if said:
                lib.WelsDestroyDecoder(it)
                return True
    except (OSError, AttributeError):
        pass
    try:
        name = find('avcodec')
        if name:
            get = load(name).avcodec_find_decoder_by_name
            get.restype, get.argtypes = ctypes.c_void_p, [ctypes.c_char_p]
            said = bool(get(b'h264'))
    except (OSError, AttributeError):
        pass
    return said


def has_window_video(root: str = '/', works=h264_works) -> bool:
    """Linux: whether GTK's WebKit can play H.264, by GStreamer's plugins: one
    that decodes it and one that reads its frames."""
    from pathlib import Path
    found = set()
    for lib in ('usr/lib', 'usr/lib64'):
        for pattern in ('gstreamer-1.0/*.so', '*/gstreamer-1.0/*.so'):
            found |= {p.name for p in Path(root, lib).glob(pattern)}
    return 'libgstvideoparsersbad.so' in found and bool(found & {'libgstlibav.so', 'libgstopenh264.so'}) \
        and works() is not False


def system_command(packages: List[str], inst: Optional[Installer] = None,
                   ask: bool = True) -> Optional[List[str]]:
    """The one command that installs PACKAGES with this machine's
    installer (sudo where it needs it), or None where there is none."""
    inst = inst or installer()
    if inst is None or not packages:
        return None
    cmds = inst.commands(packages, ask=ask)
    return cmds[0] if len(cmds) == 1 else None


def by_hand(need: Need, system: str = sys.platform) -> str:
    """How to get a need when there is no installer for it."""
    if system == 'darwin':
        where = 'install Homebrew (https://brew.sh), then run this again'
    else:
        where = f'get it from {need.url}' if need.url else 'install it with your package manager'
    return f"{need.label}: {where}"


@dataclass
class Gap:
    """A need that is missing, and the agents that have it."""
    need:    Need
    python:  str = ''              # python needs: the Python that lacks it
    agents:  List[str] = field(default_factory=list)

    def describe(self) -> dict:
        n = self.need
        return {'kind': n.kind, 'name': n.name, 'package': n.label,
                'purpose': n.purpose, 'python': self.python, 'agents': list(self.agents)}
