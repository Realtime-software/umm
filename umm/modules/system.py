"""
umm.modules.system
==================
umm_system - answers questions about the machine it runs on: which
system it is, how much disk space is free, how busy it is.  The same
messages and the same answers on macOS, Linux, the Raspberry Pi and
Windows, with nothing to install.

mtype = 26  (System)

Receives (each may start with an Int request id, sent back first in the
answer; 0 if none was given):
    101  Info        [Int request]
    103  Disk        [Int request], [Char[path] a folder on the disk:
                     none for the main disk, / or C:]
    105  Load        [Int request]
Sends, on the channel the question came on:
    102  InfoAnswer  Int request, Char[os] macos, linux or windows,
                     Char[release] the system's name and version,
                     Char[hostname] this machine's name,
                     Char[machine] the processor: arm64, x86_64, ...,
                     Int[cpus] how many, Int[total] memory in MB,
                     Char[python] Python's version, Char[umm] UMM's
    104  DiskAnswer  Int request, Char[path] the disk asked about,
                     Int[total] MB, Int[free] MB, Char[text] "ok" or why not
    106  LoadAnswer  Int request, Float[load] how busy the processors
                     are, in % over half a second, Int[free] memory free
                     in MB, Int[total] memory in MB, Int[uptime] seconds
                     since the machine started

    runumm start system
    Send: System,Info
          System,Disk Char[path] "/"
          System,Load
    U:    Int[free] = ask System,Disk
          Char[os]  = ask System,Info

A question it cannot answer in part (memory on an unusual system, say)
gets 0 for that part, not silence.
"""

from __future__ import annotations

import ctypes
import os
import platform
import re
import shutil
import signal
import struct
import subprocess
import sys
import time
from typing import List, Optional, Tuple

from ..agent import UMMAgent, UMMConnectionError
from ..capability import make_capability, SubtypeSpec, TLVSpec, register_capability_handler
from ..cli import standard_parser, parse_standard, apply_permanent
from ..core.messages import MType, UMMMsg
from ..core.meta import (CHAR_META_HOSTNAME, CHAR_META_MACHINE, CHAR_META_OS,
                         CHAR_META_PATH, CHAR_META_PYTHON, CHAR_META_RELEASE,
                         CHAR_META_TEXT, CHAR_META_UMM, FLOAT_META_LOAD,
                         INT_META_CPUS, INT_META_FREE, INT_META_TOTAL, INT_META_UPTIME)
from ..core.tlv import TLV, TLV_FLOAT, TLV_INT, TLV_STRING, decode_all

ST_INFO, ST_INFO_ANSWER = 101, 102
ST_DISK, ST_DISK_ANSWER = 103, 104
ST_LOAD, ST_LOAD_ANSWER = 105, 106

MB = 1024 * 1024
SAMPLE = 0.5                  # seconds the processors are watched for Load
INT_MAX = 2 ** 31 - 1
ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', '..'))
WINDOWS = os.name == 'nt'
MACOS = sys.platform == 'darwin'


# -- what it finds out --------------------------------------------------------

def os_name() -> str:
    return 'windows' if WINDOWS else 'macos' if MACOS else 'linux'


def release() -> str:
    if MACOS:
        return f'macOS {platform.mac_ver()[0]}'.strip()
    if WINDOWS:
        return f'Windows {platform.release()} ({platform.version()})'
    try:
        with open('/etc/os-release', encoding='utf-8') as f:
            for line in f:
                if line.startswith('PRETTY_NAME='):
                    return line.split('=', 1)[1].strip().strip('"')
    except OSError:
        pass
    return f'{platform.system()} {platform.release()}'


def umm_version() -> str:
    try:
        with open(os.path.join(ROOT, 'VERSION'), encoding='utf-8') as f:
            return f.read().strip()
    except OSError:
        return ''


def main_disk() -> str:
    return (os.environ.get('SystemDrive', 'C:') + '\\') if WINDOWS else '/'


def disk(path: str) -> Tuple[str, int, int, str]:
    """(path, total MB, free MB, "ok" or why not).  Free is what this user
    can use, as df's Available."""
    path = path.strip() or main_disk()
    if WINDOWS and re.fullmatch(r'[A-Za-z]:', path):
        path += '\\'                     # C: alone is C's current folder, not C:\
    try:
        u = shutil.disk_usage(path)
    except OSError as exc:
        return path, 0, 0, f'{path}: {exc.strerror or exc}'
    return path, min(u.total // MB, INT_MAX), min(u.free // MB, INT_MAX), 'ok'


def _run(*cmd: str) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ''


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong),
                ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
                ('ullTotalPageFile', ctypes.c_ulonglong), ('ullAvailPageFile', ctypes.c_ulonglong),
                ('ullTotalVirtual', ctypes.c_ulonglong), ('ullAvailVirtual', ctypes.c_ulonglong),
                ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]


def memory() -> Tuple[int, int]:
    """(total MB, free MB): free is what programs could have without
    swapping (Linux MemAvailable; macOS free, inactive and purgeable)."""
    try:
        if WINDOWS:
            m = _MemoryStatusEx()
            m.dwLength = ctypes.sizeof(m)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            return m.ullTotalPhys // MB, m.ullAvailPhys // MB
        if MACOS:
            total = int(_run('sysctl', '-n', 'hw.memsize') or 0)
            out = _run('vm_stat')
            page = int((re.search(r'page size of (\d+)', out) or [0, 4096])[1])
            pages = {k.strip().lower(): int(v.strip().rstrip('.'))
                     for k, v in re.findall(r'^([^:\n]+):\s+(\d+)\.?$', out, re.M)}
            free = sum(pages.get(k, 0) for k in
                       ('pages free', 'pages inactive', 'pages speculative', 'pages purgeable'))
            return total // MB, free * page // MB
        info = {}
        with open('/proc/meminfo', encoding='utf-8') as f:
            for line in f:
                k, v = line.split(':', 1)
                info[k] = int(v.split()[0])          # kB
        return info['MemTotal'] // 1024, info.get('MemAvailable', info['MemFree']) // 1024
    except Exception:
        return 0, 0


def _cpu_times() -> Optional[Tuple[int, int]]:
    """(busy, total) processor time so far, in any unit."""
    if WINDOWS:
        idle, kernel, user = (ctypes.c_ulonglong() for _ in range(3))
        if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel),
                                                     ctypes.byref(user)):
            return None
        total = kernel.value + user.value                 # kernel time includes idle
        return total - idle.value, total
    if MACOS:
        libc = ctypes.CDLL('/usr/lib/libSystem.dylib')
        libc.mach_host_self.restype = ctypes.c_uint
        ticks = (ctypes.c_uint * 4)()                     # user, system, idle, nice
        count = ctypes.c_uint(4)
        if libc.host_statistics(libc.mach_host_self(), 3,  # HOST_CPU_LOAD_INFO
                                ctypes.byref(ticks), ctypes.byref(count)) != 0:
            return None
        user, system, idle, nice = ticks
        return user + system + nice, user + system + idle + nice
    with open('/proc/stat', encoding='utf-8') as f:
        parts = [int(x) for x in f.readline().split()[1:]]
    idle = parts[3] + (parts[4] if len(parts) > 4 else 0)  # idle + iowait
    return sum(parts) - idle, sum(parts)


def load(sample: float = SAMPLE) -> float:
    """How busy the processors are, in %, over the sample."""
    try:
        a = _cpu_times()
        time.sleep(sample)
        b = _cpu_times()
    except Exception:
        return 0.0
    if not a or not b or b[1] <= a[1]:
        return 0.0
    return round(100.0 * (b[0] - a[0]) / (b[1] - a[1]), 1)


def uptime() -> int:
    """Seconds since the machine started."""
    try:
        if WINDOWS:
            k = ctypes.windll.kernel32
            k.GetTickCount64.restype = ctypes.c_ulonglong
            return int(k.GetTickCount64() // 1000)
        if MACOS:
            m = re.search(r'sec = (\d+)', _run('sysctl', '-n', 'kern.boottime'))
            return int(time.time()) - int(m.group(1)) if m else 0
        with open('/proc/uptime', encoding='utf-8') as f:
            return int(float(f.read().split()[0]))
    except Exception:
        return 0


# -- messages -----------------------------------------------------------------

def _int(v: int, meta: int = 0) -> TLV:
    return TLV(type_id=TLV_INT, value=struct.pack('!i', max(-INT_MAX - 1, min(INT_MAX, int(v)))),
               meta=meta)


def _float(v: float, meta: int) -> TLV:
    return TLV(type_id=TLV_FLOAT, value=struct.pack('!d', float(v)), meta=meta)


def _text(s: str, meta: int) -> TLV:
    return TLV(type_id=TLV_STRING, value=s.encode('utf-8', 'replace') + b'\x00', meta=meta)


def question(msg: UMMMsg) -> Tuple[int, str]:
    """(request id, path): the first Int with no meta word, and Char[path]
    (or the first Char with no meta word)."""
    rid, path = 0, ''
    for t in (decode_all(msg.tdata.value) if msg.tdata.value else []):
        if t.type_id == TLV_INT and not t.meta and not rid:
            rid = struct.unpack('!i', t.value[:4])[0]
        elif t.type_id == TLV_STRING and t.meta in (0, CHAR_META_PATH) and not path:
            path = t.value.rstrip(b'\x00').decode('utf-8', 'replace')
    return rid, path


def info_tlvs(rid: int) -> List[TLV]:
    total, _free = memory()
    return [_int(rid), _text(os_name(), CHAR_META_OS), _text(release(), CHAR_META_RELEASE),
            _text(platform.node(), CHAR_META_HOSTNAME),
            _text(platform.machine().lower(), CHAR_META_MACHINE),
            _int(os.cpu_count() or 0, INT_META_CPUS), _int(total, INT_META_TOTAL),
            _text(platform.python_version(), CHAR_META_PYTHON),
            _text(umm_version(), CHAR_META_UMM)]


def disk_tlvs(rid: int, path: str) -> List[TLV]:
    path, total, free, why = disk(path)
    return [_int(rid), _text(path, CHAR_META_PATH), _int(total, INT_META_TOTAL),
            _int(free, INT_META_FREE), _text(why, CHAR_META_TEXT)]


def load_tlvs(rid: int, sample: float = SAMPLE) -> List[TLV]:
    busy = load(sample)
    total, free = memory()
    return [_int(rid), _float(busy, FLOAT_META_LOAD), _int(free, INT_META_FREE),
            _int(total, INT_META_TOTAL), _int(uptime(), INT_META_UPTIME)]


def capability(mtype: int, name: str):
    T = TLVSpec
    rid = T(2, 'Int', 'A request id, sent back first in the answer.', required=False)
    rid_out = T(2, 'Int', 'The request id the question gave (0: none).')
    return make_capability(
        what='System', instance=name, mtype=mtype,
        description='Answers questions about this machine: which system it is, '
                    'free disk space, how busy it is. The same on every system.',
        subtypes=[
            SubtypeSpec(ST_INFO, 'Info', 'Which system this is.', 'in',
                        input_tlvs=[rid], response_subtype=ST_INFO_ANSWER),
            SubtypeSpec(ST_INFO_ANSWER, 'InfoAnswer', 'Which system this is.', 'out',
                        responds_to=ST_INFO, output_tlvs=[
                rid_out,
                T(8, 'Char', 'macos, linux or windows.', meta=CHAR_META_OS),
                T(8, 'Char', "The system's name and version.", meta=CHAR_META_RELEASE),
                T(8, 'Char', "This machine's name.", meta=CHAR_META_HOSTNAME),
                T(8, 'Char', 'The processor: arm64, x86_64, ...', meta=CHAR_META_MACHINE),
                T(2, 'Int', 'How many processors.', meta=INT_META_CPUS),
                T(2, 'Int', 'Memory, in MB.', meta=INT_META_TOTAL, unit='MB'),
                T(8, 'Char', "Python's version.", meta=CHAR_META_PYTHON),
                T(8, 'Char', "UMM's version.", meta=CHAR_META_UMM)]),
            SubtypeSpec(ST_DISK, 'Disk', 'The space on a disk.', 'in',
                        input_tlvs=[rid, T(8, 'Char', 'A folder on the disk (none: the main '
                                                      'disk, / or C:).', meta=CHAR_META_PATH,
                                           required=False)],
                        response_subtype=ST_DISK_ANSWER),
            SubtypeSpec(ST_DISK_ANSWER, 'DiskAnswer', 'The space on the disk.', 'out',
                        responds_to=ST_DISK, output_tlvs=[
                rid_out,
                T(8, 'Char', 'The disk asked about.', meta=CHAR_META_PATH),
                T(2, 'Int', 'Its size, in MB.', meta=INT_META_TOTAL, unit='MB'),
                T(2, 'Int', 'Free, in MB: what programs can use.', meta=INT_META_FREE,
                  unit='MB'),
                T(8, 'Char', 'ok, or why not.', meta=CHAR_META_TEXT)]),
            SubtypeSpec(ST_LOAD, 'Load', 'How busy this machine is.', 'in',
                        input_tlvs=[rid], response_subtype=ST_LOAD_ANSWER),
            SubtypeSpec(ST_LOAD_ANSWER, 'LoadAnswer', 'How busy this machine is.', 'out',
                        responds_to=ST_LOAD, output_tlvs=[
                rid_out,
                T(6, 'Float', 'How busy the processors are, over half a second.',
                  meta=FLOAT_META_LOAD, unit='%'),
                T(2, 'Int', 'Memory free, in MB.', meta=INT_META_FREE, unit='MB'),
                T(2, 'Int', 'Memory, in MB.', meta=INT_META_TOTAL, unit='MB'),
                T(2, 'Int', 'Seconds since the machine started.', meta=INT_META_UPTIME,
                  unit='s')]),
        ])


class System:
    def __init__(self, agent: UMMAgent, mtype: int) -> None:
        self.agent, self.mtype = agent, mtype

    def _answer(self, msg: UMMMsg, subtype: int, make) -> None:
        ch = getattr(msg, 'channel', 1) or 1
        try:
            tlvs = make(*question(msg))
        except Exception as exc:                  # answer, never go quiet
            tlvs = [_int(question(msg)[0]), _text(f'could not find out: {exc}', CHAR_META_TEXT)]
        self.agent.send(self.mtype, subtype, tlvs, channel=ch)

    def on_info(self, msg: UMMMsg) -> None:
        self._answer(msg, ST_INFO_ANSWER, lambda rid, _p: info_tlvs(rid))

    def on_disk(self, msg: UMMMsg) -> None:
        self._answer(msg, ST_DISK_ANSWER, disk_tlvs)

    def on_load(self, msg: UMMMsg) -> None:
        # watched in a thread of its own: half a second, without holding others up
        import threading
        threading.Thread(target=self._answer, daemon=True,
                         args=(msg, ST_LOAD_ANSWER, lambda rid, _p: load_tlvs(rid))).start()


def main(argv=None) -> None:
    p = standard_parser('umm_system: answers questions about this machine: which system '
                        'it is, free disk space, how busy it is',
                        default_type=int(MType.SYSTEM), default_name='umm_system')
    args = parse_standard(p, argv)
    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type, reconnect=True)
    apply_permanent(agent, args)
    system = System(agent, args.type)

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    try:
        agent.connect()
    except UMMConnectionError as exc:
        print(f'umm_system: {exc}', file=sys.stderr)
        sys.exit(1)
    for st, cb in ((ST_INFO, system.on_info), (ST_DISK, system.on_disk),
                   (ST_LOAD, system.on_load)):
        agent.register_request(args.type, st, cb)
    register_capability_handler(agent, capability(args.type, args.name))
    print(f'[SYSTEM] {args.name} (mtype {args.type}): ready on {os_name()}, '
          f'{platform.node()}', flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
