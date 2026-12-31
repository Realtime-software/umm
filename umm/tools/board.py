"""
umm.tools.board - set up a UMM board (an ESP32 that is an agent, as in
examples/esp32) over its USB cable: its Wi-Fi, the computer whose UMM it
joins, its name and its mtype.  They are kept on the board.

    ./runumm board                     the boards plugged in, and their state
    ./runumm board set --wifi NAME     asks for the password, and saves it
    ./runumm board set --name GarageRelays --mtype 5104
    ./runumm board forget              back to the program's own settings

The UMM Manager's Boards page does the same.  What is said over the cable is
in examples/esp32/common/board_setup.h: one line each way.  Nothing has to be
installed: the serial port is opened with what Python has.

(c) Philip Braham.  Business Source Licence 1.1 - see LICENSE.
"""

from __future__ import annotations

import argparse
import getpass
import glob
import json
import os
import re
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional

ASK_FOR = 4.0                  # seconds to wait for a board's answer
TEXT = ('wifi', 'password', 'router', 'address', 'name')      # sent in hex
NUMBERS = ('port', 'mtype')
LOCAL = ('', 'localhost', '127.0.0.1', '::1', '0.0.0.0')
FIRST_MTYPE = 5101
EXTRA_PORTS = 'UMM_BOARD_PORTS'       # more ports to look at (the tests' pretend board)

# why the Wi-Fi was not joined: Espressif's reason numbers
WIFI_REASONS = {
    2: 'the Wi-Fi password was not accepted',
    15: 'the Wi-Fi password was not accepted',
    201: 'no Wi-Fi network with that name was found',
    202: 'the Wi-Fi refused it.  Just after a restart that passes by itself; if not, check the password',
    204: 'the Wi-Fi password was not accepted',
    205: 'the Wi-Fi did not answer properly',
    210: 'no Wi-Fi network with that name and kind of security was found',
    211: 'no Wi-Fi network with that name and kind of security was found',
}


class BoardError(Exception):
    """Said to the user as it is."""


# -- the serial port ---------------------------------------------------------------

class _Posix:
    """A serial port on macOS and Linux."""

    def __init__(self, port: str) -> None:
        import termios
        try:
            self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except PermissionError:
            raise BoardError(f"{port} is not open to you.  On Linux: "
                             "sudo usermod -aG dialout $USER, then log out and in again")
        try:
            import fcntl
            fcntl.ioctl(self.fd, termios.TIOCEXCL)          # nobody else meanwhile
            a = termios.tcgetattr(self.fd)
            a[0] = a[1] = a[3] = 0                           # raw, both ways, no echo
            # without HUPCL the port's lines stay as they are when it is
            # closed: changing them restarts an ESP32
            a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            a[4] = a[5] = termios.B115200
            a[6][termios.VMIN] = a[6][termios.VTIME] = 0
            termios.tcsetattr(self.fd, termios.TCSANOW, a)
        except (OSError, termios.error) as exc:
            self.close()
            raise OSError(str(exc))

    def read(self, wait: float) -> bytes:
        import select
        if not select.select([self.fd], [], [], wait)[0]:
            return b''
        data = os.read(self.fd, 4096)
        if not data:
            raise OSError('unplugged')
        return data

    def write(self, data: bytes) -> None:
        import select
        while data:
            if not select.select([], [self.fd], [], 2)[1]:
                raise OSError('it takes nothing')
            data = data[os.write(self.fd, data):]

    def close(self) -> None:
        import fcntl
        import termios
        try:
            # Linux keeps it reserved after this while anything else has it open
            fcntl.ioctl(self.fd, termios.TIOCNXCL)
        except OSError:
            pass                                    # unplugged
        os.close(self.fd)


class _Windows:
    """A serial port on Windows, by its own calls."""

    def __init__(self, port: str) -> None:
        import ctypes
        from ctypes import wintypes as w

        class DCB(ctypes.Structure):
            _fields_ = [('DCBlength', w.DWORD), ('BaudRate', w.DWORD), ('flags', w.DWORD),
                        ('wReserved', w.WORD), ('XonLim', w.WORD), ('XoffLim', w.WORD),
                        ('ByteSize', ctypes.c_ubyte), ('Parity', ctypes.c_ubyte), ('StopBits', ctypes.c_ubyte),
                        ('XonChar', ctypes.c_char), ('XoffChar', ctypes.c_char), ('ErrorChar', ctypes.c_char),
                        ('EofChar', ctypes.c_char), ('EvtChar', ctypes.c_char), ('wReserved1', w.WORD)]

        self.c, self.w = ctypes, w
        self.k = k = ctypes.WinDLL('kernel32', use_last_error=True)
        k.CreateFileW.restype = w.HANDLE
        k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
        for f in ('ReadFile', 'WriteFile'):
            getattr(k, f).argtypes = [w.HANDLE, w.LPVOID, w.DWORD, w.LPVOID, w.LPVOID]
        for f in ('GetCommState', 'SetCommState', 'SetCommTimeouts'):
            getattr(k, f).argtypes = [w.HANDLE, w.LPVOID]
        k.CloseHandle.argtypes = [w.HANDLE]
        # read and write, nobody else meanwhile, one that exists
        self.h = k.CreateFileW('\\\\.\\' + port, 0xC0000000, 0, None, 3, 0, None)
        if self.h in (None, w.HANDLE(-1).value):
            raise OSError('it is in use' if ctypes.get_last_error() == 5 else 'it cannot be opened')
        dcb = DCB()
        dcb.DCBlength = ctypes.sizeof(DCB)
        # binary; DTR and RTS both on, which leaves an ESP32 running
        ok = k.GetCommState(self.h, ctypes.byref(dcb))
        dcb.BaudRate, dcb.flags, dcb.ByteSize, dcb.Parity, dcb.StopBits = 115200, 0x1 | 0x10 | 0x1000, 8, 0, 0
        waits = (w.DWORD * 5)(0xFFFFFFFF, 0, 0, 0, 2000)     # read what is there; write in 2 s
        if not (ok and k.SetCommState(self.h, ctypes.byref(dcb)) and k.SetCommTimeouts(self.h, waits)):
            self.close()
            raise OSError('it cannot be set up')

    def read(self, wait: float) -> bytes:
        buf, n = self.c.create_string_buffer(4096), self.w.DWORD()
        until = time.monotonic() + wait
        while True:
            if not self.k.ReadFile(self.h, buf, 4096, self.c.byref(n), None):
                raise OSError('unplugged')
            if n.value or time.monotonic() >= until:
                return buf.raw[:n.value]
            time.sleep(0.02)

    def write(self, data: bytes) -> None:
        n = self.w.DWORD()
        if not self.k.WriteFile(self.h, data, len(data), self.c.byref(n), None) or n.value != len(data):
            raise OSError('it takes nothing')

    def close(self) -> None:
        self.k.CloseHandle(self.h)


def ports() -> List[str]:
    """The USB serial ports there are."""
    extra = [p for p in os.environ.get(EXTRA_PORTS, '').split(os.pathsep) if p]
    if EXTRA_PORTS in os.environ:
        return extra
    if sys.platform == 'win32':
        import winreg
        found = []
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'HARDWARE\DEVICEMAP\SERIALCOMM') as key:
                for i in range(winreg.QueryInfoKey(key)[1]):
                    device, name, _ = winreg.EnumValue(key, i)
                    if 'USB' in device.upper() or 'VCP' in device.upper() or 'SER' in device.upper():
                        found.append(str(name))
        except OSError:
            pass
        return sorted(found)
    kinds = (('/dev/cu.usbmodem*', '/dev/cu.usbserial*', '/dev/cu.wchusbserial*', '/dev/cu.SLAB*')
             if sys.platform == 'darwin' else ('/dev/ttyACM*', '/dev/ttyUSB*'))
    return sorted(p for k in kinds for p in glob.glob(k))


# -- asking a board -----------------------------------------------------------------

def _answer(text: str) -> Optional[tuple]:
    """(word, what it said) from the first whole answer in text."""
    for m in re.finditer(r'@UMM (info|ok|error) (\{[^\n]*\})', text):
        try:
            said = json.loads(m.group(2))
        except ValueError:
            continue                        # another line got into it: ask again
        if isinstance(said, dict):
            return m.group(1), said
    return None


def ask(port: str, line: str, wait: float = ASK_FOR, again: bool = True) -> dict:
    """What the board on port says to line; BoardError if it says no, or
    nothing."""
    try:
        s = (_Windows if sys.platform == 'win32' else _Posix)(port)
    except OSError as exc:
        raise BoardError(f"{port} cannot be used: is another program using it?  ({exc})")
    try:
        got, until, next_ask = b'', time.monotonic() + wait, 0.0
        while time.monotonic() < until:
            if time.monotonic() >= next_ask:
                # the empty line first ends anything half said
                s.write(b'\n@UMM ' + line.encode('ascii') + b'\n')
                next_ask = time.monotonic() + 1.0 if again else until
            got = (got + s.read(0.1))[-65536:]
            a = _answer(got.decode('utf-8', 'replace'))
            if a:
                if a[0] == 'error':
                    raise BoardError(str(a[1].get('why') or 'the board said no'))
                return a[1]
    except OSError as exc:
        raise BoardError(f"the board on {port} went away ({exc})")
    finally:
        s.close()
    raise BoardError(f"nothing on {port} answers as a UMM board: its program may be an older one, or not UMM's")


def why(info: dict) -> str:
    """What the board is doing, in words."""
    state, reason = info.get('state'), info.get('reason') or 0
    if state == 'new':
        return 'not set up yet'
    if state == 'wifi':
        return (f"not on the Wi-Fi: {WIFI_REASONS.get(reason, f'reason {reason}')}" if reason
                else 'joining the Wi-Fi')
    if state == 'router':
        return (f"on the Wi-Fi, but UMM does not answer at {info.get('router')}, port {info.get('port')}: "
                'is it running there?')
    return f"connected to UMM at {info.get('router')}"


def board_info(port: str, wait: float = ASK_FOR) -> dict:
    d = ask(port, 'info', wait)
    try:
        d['wifi'] = bytes.fromhex(str(d.get('wifi') or '')).decode('utf-8', 'replace')
    except ValueError:
        d['wifi'] = ''
    return {**d, 'port_name': port, 'says': why(d)}


def boards(wait: float = 2.5) -> List[dict]:
    """Each port's board, or why there is none on it."""
    def one(port: str) -> dict:
        try:
            return board_info(port, wait)
        except BoardError as exc:
            return {'port_name': port, 'why': str(exc)}
    found = ports()
    if not found:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(found))) as pool:
        return list(pool.map(one, found))


def line_for(changes: Dict[str, object]) -> str:
    """The set line, checked here first so that what is wrong is said well."""
    words = []
    for k, v in changes.items():
        if k in TEXT:
            t = str(v)
            size = len(t.encode('utf-8'))
            if k == 'wifi' and not 1 <= size <= 32:
                raise BoardError("a Wi-Fi network's name is 1 to 32 characters")
            if k == 'password' and t and not 8 <= size <= 64:
                raise BoardError('a Wi-Fi password is 8 to 64 characters')
            if k == 'router' and not re.fullmatch(r'[A-Za-z0-9._-]{1,64}', t):
                raise BoardError("UMM's computer is a name like mac-mini.local, or an address like 192.168.1.20")
            if k == 'name' and not re.fullmatch(r'[A-Za-z0-9_-]{1,31}', t):
                raise BoardError("the board's name is 1 to 31 letters, digits, - or _, with no spaces")
            if k == 'address' and not re.fullmatch(r'[0-9.]{0,45}', t):
                raise BoardError('the address is like 192.168.1.20')
            if '\0' in t:
                raise BoardError(f'{k}: not text')
            words.append(f"{k}={t.encode('utf-8').hex()}")
        elif k in NUMBERS:
            top = 65535 if k == 'port' else 2147483647
            if isinstance(v, bool) or not re.fullmatch(r'\d{1,10}', str(v)) or not 1 <= int(str(v)) <= top:
                raise BoardError(f'the {k} is a number from 1 to {top}')
            words.append(f'{k}={int(str(v))}')
        else:
            raise BoardError(f"a board has no setting '{k}'")
    if not words:
        raise BoardError('nothing to set')
    return 'set ' + ' '.join(words)


def board_set(port: str, changes: Dict[str, object]) -> None:
    """Save them on the board, which then restarts."""
    if port not in ports():
        raise BoardError(f'{port} is not there: is the board plugged in?')
    ask(port, line_for(changes), again=False)


# -- this computer ---------------------------------------------------------------------

def own_address() -> str:
    """This computer's address on its network ('' if it is on none).  Nothing
    is sent: a UDP socket only chooses its way out."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(('192.0.2.1', 9))
            ip = s.getsockname()[0]
    except OSError:
        return ''
    return '' if ip.startswith('127.') or ip == '0.0.0.0' else ip


def umm_here(cfg) -> dict:
    """Where a board finds the UMM this computer uses: its own router by the
    computer's name, so a new address does not matter; or the one it joins."""
    from umm.nodes import default_node_name
    host = str(getattr(cfg, 'router', '') or '')
    if host.lower() not in LOCAL:
        return {'router': host, 'address': '', 'port': cfg.port, 'here': False}
    return {'router': default_node_name() + '.local', 'address': own_address(), 'port': cfg.port, 'here': True}


def remembered(there: List[dict]) -> Dict[str, dict]:
    """The boards set up on this computer, by id, with those plugged in now
    added: a board that is away keeps its mtype.  No Wi-Fi details."""
    path = Path.home() / '.umm' / 'boards.json'
    try:
        known = json.loads(path.read_text(encoding='utf-8'))
        known = {k: v for k, v in known.items() if isinstance(v, dict)}
    except (OSError, ValueError, AttributeError):
        known = {}
    now = {**known, **{b['id']: {'name': b.get('name'), 'mtype': b.get('mtype')} for b in there
                       if b.get('id') and b.get('state') not in (None, 'new')}}
    if now != known:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(now, indent=1) + '\n', encoding='utf-8')
        except OSError:
            pass                                 # only a convenience
    return now


def free_mtype(cfg, there: List[dict]) -> int:
    """The first from 5101 that no agent here, and no board known here, uses."""
    used = ({a.agent_type for a in cfg.agents.values()} | {b.get('mtype') for b in there}
            | {b.get('mtype') for b in remembered(there).values()})
    n = FIRST_MTYPE
    while n in used:
        n += 1
    return n


def report(cfg) -> dict:
    there = boards()
    return {'boards': there, 'umm': umm_here(cfg), 'free_mtype': free_mtype(cfg, there)}


# -- runumm board ------------------------------------------------------------------------

def _the_port(given: Optional[str]) -> str:
    if given:
        return given
    found = [b['port_name'] for b in boards() if 'why' not in b]
    if len(found) == 1:
        return found[0]
    raise BoardError('no UMM board is plugged in: use a USB cable that carries data' if not found
                     else 'several boards are plugged in: say which with --port (' + ', '.join(found) + ')')


def main(cfg, words: List[str], as_json: bool = False) -> int:
    ap = argparse.ArgumentParser(prog='runumm board', description=__doc__.split('\n\n')[0].split(' - ', 1)[1])
    ap.add_argument('do', nargs='?', default='list', choices=['list', 'info', 'set', 'forget'])
    ap.add_argument('--port', help='the USB port, when several boards are plugged in')
    ap.add_argument('--wifi', help="the Wi-Fi network's name; the password is asked for")
    ap.add_argument('--open-wifi', action='store_true', help='the network has no password')
    ap.add_argument('--umm', metavar='HOST', help='the computer whose UMM it joins (default, with --wifi: this one)')
    ap.add_argument('--umm-port', type=int, help='the port of its router')
    ap.add_argument('--name', help="the board's name, as GarageRelays")
    ap.add_argument('--mtype', type=int, help='its mtype: a different one for each board')
    ap.add_argument('--stdin', action='store_true', help=argparse.SUPPRESS)      # the Manager: JSON
    a = ap.parse_args(words)
    try:
        if a.do == 'list':
            r = report(cfg)
            if as_json:
                print(json.dumps(r))
                return 0
            if not r['boards']:
                print('No board is plugged in.  Use a USB cable that carries data, not only power.')
            for b in r['boards']:
                if 'why' in b:
                    print(b['why'][:1].upper() + b['why'][1:])
                else:
                    print(f"{b['name']} (mtype {b['mtype']}) on {b['port_name']}: {b['says']}")
                    print(f"    Wi-Fi \"{b['wifi']}\", UMM at {b['router']}:{b['port']}, {b['chip']}, "
                          f"pins {b['pins']}, its address {b['ip'] or 'none yet'}")
            return 0
        if a.do == 'info':
            print(json.dumps(board_info(_the_port(a.port))))
            return 0
        port = _the_port(a.port)
        if a.do == 'forget':
            ask(port, 'forget', again=False)
            print('Forgotten: the board starts again with the settings its program came with.')
            return 0
        changes: Dict[str, object] = {}
        if a.stdin:
            changes = json.loads(sys.stdin.read() or '{}')
            if not isinstance(changes, dict):
                raise BoardError('nothing to set')
        else:
            if a.wifi is not None:
                changes['wifi'] = a.wifi
                changes['password'] = '' if a.open_wifi else getpass.getpass(f'Password of "{a.wifi}": ')
                if not (changes['password'] or a.open_wifi):
                    raise BoardError('no password: for a network without one, add --open-wifi')
            if a.umm:
                changes.update(router=a.umm, address='')
            elif a.wifi is not None:
                here = umm_here(cfg)
                changes.update({k: here[k] for k in ('router', 'address', 'port')})
            for k, v in (('port', a.umm_port), ('name', a.name), ('mtype', a.mtype)):
                if v is not None:
                    changes[k] = v
        board_set(port, changes)
        print(json.dumps({'saved': True}) if as_json
              else 'Saved on the board, which is starting again.  ./runumm board says whether it connected.')
        return 0
    except (BoardError, ValueError) as exc:
        print(json.dumps({'error': str(exc)}) if as_json else f'[ERR]  {exc}', file=sys.stdout if as_json else sys.stderr)
        return 1
