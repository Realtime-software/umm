"""
media/camera/network.py
=======================
Network (IP) cameras: the ones named in cameras.local.conf, each with its
address, user name and password.

That file is this machine's own and private (see cameras.conf.example).  A
camera is chosen by its name there, Char[device] "front-door", and the name is
all that UMM's messages, tabs and logs ever say: never the address or the
password.
"""

from __future__ import annotations

import configparser
import errno
import os
import sys
import time
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional
from urllib.parse import quote, unquote, urlsplit

CONF = Path(__file__).resolve().parents[2] / 'cameras.local.conf'
SCHEMES = ('rtsp', 'rtsps')
TAKEN = ('default', 'test')
PORT = 554
REFUSED_WAIT = 1800.0   # seconds before a password a camera refused is tried
#                         again: a few wrong ones lock many cameras
_refused: dict = {}     # (url) -> when


class NetworkCamera(NamedTuple):
    name: str
    address: str            # rtsp://host[:port]/path, with no user or password
    user: str
    password: str

    @property
    def host(self) -> str:
        return where(self.address)

    def url(self) -> str:
        """What FFmpeg opens.  It has the password in it: never shown."""
        if not self.user:
            return self.address
        scheme, rest = self.address.split('://', 1)
        who = quote(self.user, safe='')
        if self.password:
            who += ':' + quote(self.password, safe='')
        return f'{scheme}://{who}@{rest}'


def where(address: str) -> str:
    return address.split('://', 1)[-1].split('/', 1)[0]


def _camera(name: str, s) -> tuple:
    """(NetworkCamera or None, what is wrong with its section or '')."""
    address = (s.get('address') or '').strip()
    user, password = (s.get('user') or '').strip(), (s.get('password') or '').strip()
    if name.lower() in TAKEN or name.isdigit():
        return None, f'[{name}]: give the camera another name'
    if address and '://' not in address:
        address = 'rtsp://' + address
    scheme, _, rest = address.partition('://')
    if not rest or scheme.lower() not in SCHEMES:
        return None, f'[{name}] address: give one like rtsp://192.168.1.168/ch01/1'
    authority, slash, path = rest.partition('/')
    if '@' in authority:                # user:password@ as other programs have it
        who, _, authority = authority.rpartition('@')
        u, _, p = who.partition(':')
        user, password = user or unquote(u), password or unquote(p)
    try:
        bad = not authority or urlsplit(f'//{authority}').port == 0
    except ValueError:
        bad = True
    if bad:
        return None, f'[{name}] address: give one like rtsp://192.168.1.168/ch01/1'
    return NetworkCamera(name, f'{scheme.lower()}://{authority}{slash}{path}', user, password), ''


def load(path: Optional[Path] = None) -> tuple:
    """({name in lower case: NetworkCamera}, [what is wrong with the file])."""
    path = path or CONF
    found: Dict[str, NetworkCamera] = {}
    problems: List[str] = []
    try:
        text = path.read_text(encoding='utf-8-sig')
    except FileNotFoundError:
        return found, problems
    except (OSError, UnicodeDecodeError) as exc:
        return found, [f'{path.name} cannot be read: {exc.__class__.__name__}']
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read_string(text)
    except configparser.Error as exc:       # its text can quote a line: a password
        line = getattr(exc, 'lineno', None) or (getattr(exc, 'errors', None) or [(None,)])[0][0]
        return found, [f'{path.name} has a mistake' + (f' at line {line}' if line else '')]
    for name in cp.sections():
        camera, wrong = _camera(name.strip(), cp[name])
        if wrong:
            problems.append(f'{path.name}: {wrong}')
        else:
            found[camera.name.lower()] = camera
    try:
        from umm.core.private import others_can, fix_hint
        if found and (path.stat().st_mode & 0o077 if os.name == 'posix' else others_can(path)):
            problems.append(f'{path.name} can be read by other users, and holds passwords: '
                            f'run  {fix_hint(path)}')
    except OSError:
        pass
    return found, problems


def find(device: str) -> Optional[NetworkCamera]:
    """The network camera of this name, or None."""
    return load()[0].get(str(device).strip().lower())


# -- opening one --------------------------------------------------------------------

class NetworkError(Exception):
    """Said to the user as it is: nothing in it is private."""


def connect(av, camera: NetworkCamera, wait: float = 8.0):
    """An open PyAV container, or NetworkError."""
    url = camera.url()
    if time.time() - _refused.get(url, -REFUSED_WAIT) < REFUSED_WAIT:
        raise NetworkError(refusal(camera))
    try:
        # by TCP: over Wi-Fi, UDP loses packets and the picture breaks up
        box = av.open(url, format='rtsp', options={'rtsp_transport': 'tcp'}, timeout=(wait, wait))
    except Exception as exc:
        if type(exc).__name__ in ('HTTPUnauthorizedError', 'HTTPForbiddenError'):
            _refused[url] = time.time()
        raise NetworkError(explain(exc, camera)) from None
    _refused.pop(url, None)
    return box


def refusal(camera: NetworkCamera) -> str:
    return (f'{camera.name} refused the user name or password in {CONF.name}. Put them right there '
            '(it is not tried again with these for half an hour, as a few wrong tries lock many cameras)')


def explain(exc: Exception, camera: NetworkCamera) -> str:
    """Why it could not be opened or read.  PyAV's own text has the address in
    it, and so the password: only what kind of error it is gets used."""
    kind, code = type(exc).__name__, getattr(exc, 'errno', None)
    name = camera.name
    if isinstance(exc, NetworkError):
        return str(exc)
    if kind in ('HTTPUnauthorizedError', 'HTTPForbiddenError'):
        return refusal(camera)
    if kind in ('HTTPNotFoundError', 'HTTPBadRequestError'):
        return (f'{name} has no video at that address: check the part after its name or number '
                f'in {CONF.name} (a maker\'s own, such as /ch01/1)')
    if code in (errno.EHOSTUNREACH, errno.ENETUNREACH):
        return (f'{name} cannot be reached: no way to its address from this computer'
                + ('. Or macOS is keeping UMM from your network: restart the camera agent, which is '
                   'then started by way of Terminal' if sys.platform == 'darwin' else ''))
    if code == errno.ECONNREFUSED:
        return f'{name} is there, but takes no video connections at that address'
    if kind == 'ExitError' or isinstance(exc, TimeoutError) or code == errno.ETIMEDOUT:
        return f'{name} does not answer: check that it is on and connected, and its address'
    return f'{name} could not be read ({getattr(exc, "strerror", None) or kind})'
