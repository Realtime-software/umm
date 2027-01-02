#!/usr/bin/env python3
"""
umm_ctl.py — UMM Service Manager
==================================
Reads a configuration file and manages UMM agent processes.

Usage::
    runumm [--config umm.conf] [--local-conf FILE | --no-local-conf] <command> [target]

umm.local.conf, beside umm.conf, is read after it when present: this
machine's settings, kept out of the release.

Commands::
    start [target]      Start all auto agents, a named group, or a named agent
    stop  [target]      Stop all, a group, or a named agent
    restart [target]    Stop then start
    status [target]     Show process status
    validate            Check config for errors and type conflicts
    show                Display parsed configuration

Target::
    (none)              All non-manual agents
    core                All agents in 'core' group
    sorting             All agents in 'sorting' group (the sorting demo)
    router              Named agent
    all                 All agents including manual

Examples::
    runumm start              # start core agents
    runumm start sorting      # start sorting demo group
    runumm stop  sorting
    runumm start ConveyorTimer
    runumm status
    runumm validate

Config file format (INI-style)::

    [settings]
    router  = localhost
    port    = 5300

    [agent.router]
    module   = umm.router      # python module to run with -m
    group    = core            # group membership (space-separated for multiple)
    after    = -               # dependency: -, manual, or agent-name
    required = true            # abort startup if this fails
    singleton = true           # only one instance allowed
    main_only = true           # starts by itself only where the router is
    restart  = always          # always / on-failure / never
    restart_delay = 3          # seconds before restart attempt
    type     = 1050            # agent primary mtype (--type argument)
    name     = ConveyorTimer   # process name (--name argument)
    options  = --debug         # extra CLI options
    binary   = false           # true → module is an executable path, not a python -m module

    # Example binary agent (compiled C router or custom agent):
    [agent.c-router]
    module   = build/umm_router_bin   # path to executable (relative to umm.conf dir)
    binary   = true
    router   = true                   # pass --port/--id/--host instead of --router/--port
    group    = core
    after    = -
    restart  = always

    after values:
        -           no dependency, start immediately
        manual      never auto-start, must be named explicitly
        <name>      start after agent <name> is running
"""

from __future__ import annotations

import argparse
import configparser
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set

# On Windows, stdout defaults to the console code page which cannot represent
# the Unicode characters used in status and log output.
if sys.platform == 'win32' and hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass


# ── colours ───────────────────────────────────────────────────────────────────
# Enable ANSI escape codes on Windows (no-op on macOS/Linux).
# os.system('') triggers the Windows console to enter VT processing mode.
if sys.platform == 'win32':
    os.system('')

RED    = '\033[0;31m'
GREEN  = '\033[0;32m'
YELLOW = '\033[0;33m'
CYAN   = '\033[0;36m'
BOLD   = '\033[1m'
RESET  = '\033[0m'

# Plain text into a pipe or file (umm_cmd running "runumm status | umm_ms",
# a log), or when NO_COLOR is set.
if not sys.stdout.isatty() or os.environ.get('NO_COLOR'):
    RED = GREEN = YELLOW = CYAN = BOLD = RESET = ''

# ── cross-platform process utilities ─────────────────────────────────────────
# Windows does not support os.kill(pid, 0) for existence checks, has no
# SIGKILL, and pgrep/ps are unavailable. These helpers work on both platforms.

def _proc_is_running(pid: int) -> bool:
    """Return True if a process with this PID exists and is running."""
    if sys.platform == 'win32':
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        SYNCHRONIZE                       = 0x00100000
        WAIT_OBJECT_0                     = 0x00000000
        WAIT_TIMEOUT                      = 0x00000102
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
        if not handle:
            return False
        try:
            # WaitForSingleObject with timeout=0: returns WAIT_OBJECT_0 if the
            # process has exited (handle is signaled), WAIT_TIMEOUT if still running.
            # This is more reliable than GetExitCodeProcess because exit code 259
            # (STILL_ACTIVE) is also a valid application exit code.
            result = ctypes.windll.kernel32.WaitForSingleObject(handle, 0)
            return result == WAIT_TIMEOUT   # WAIT_TIMEOUT means still running
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
            return True
        except (ProcessLookupError, OSError):
            return False

def _proc_terminate(pid: int) -> None:
    """Send SIGTERM (Unix) or TerminateProcess (Windows)."""
    if sys.platform == 'win32':
        import ctypes
        PROCESS_TERMINATE = 0x0001
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
        if handle:
            ctypes.windll.kernel32.TerminateProcess(handle, 1)
            ctypes.windll.kernel32.CloseHandle(handle)
    else:
        os.kill(pid, signal.SIGTERM)

def _proc_kill(pid: int) -> None:
    """Force-kill (SIGKILL on Unix; TerminateProcess is already forceful on Windows)."""
    if sys.platform == 'win32':
        _proc_terminate(pid)
    else:
        os.kill(pid, signal.SIGKILL)

def _get_ppid(pid: int) -> int:
    """Return the parent PID of the given process, or 0 on failure."""
    try:
        if sys.platform == 'win32':
            import subprocess
            # Try wmic first (available on Windows 10 and earlier)
            r = subprocess.run(
                ['wmic', 'process', 'where', f'ProcessId={pid}',
                 'get', 'ParentProcessId', '/value'],
                capture_output=True, text=True)
            for line in r.stdout.splitlines():
                if line.startswith('ParentProcessId='):
                    val = line.split('=')[1].strip()
                    if val.isdigit():
                        return int(val)
            # Fallback: PowerShell (available everywhere on Windows 11+)
            r = subprocess.run(
                ['powershell', '-NoProfile', '-Command',
                 f'(Get-Process -Id {pid}).Parent.Id'],
                capture_output=True, text=True)
            val = r.stdout.strip()
            if val.isdigit():
                return int(val)
            return 0
        else:
            import subprocess
            r = subprocess.run(['ps', '-p', str(pid), '-o', 'ppid='],
                               capture_output=True, text=True)
            return int(r.stdout.strip()) if r.stdout.strip() else 0
    except Exception:
        return 0

def _is_launcher_process(pid: int) -> bool:
    """Return True if the process looks like a umm_ctl launcher wrapper."""
    try:
        if sys.platform == 'win32':
            import subprocess
            cmd = ''
            # Try wmic first
            r = subprocess.run(
                ['wmic', 'process', 'where', f'ProcessId={pid}',
                 'get', 'CommandLine', '/value'],
                capture_output=True, text=True)
            for line in r.stdout.splitlines():
                if line.startswith('CommandLine='):
                    cmd = line.split('=', 1)[1]
                    break
            if not cmd:
                # Fallback: PowerShell
                r = subprocess.run(
                    ['powershell', '-NoProfile', '-Command',
                     f'(Get-Process -Id {pid}).CommandLine'],
                    capture_output=True, text=True)
                cmd = r.stdout
        else:
            import subprocess
            r = subprocess.run(['ps', '-p', str(pid), '-o', 'command='],
                               capture_output=True, text=True)
            cmd = r.stdout
        return 'import subprocess, sys, os' in cmd and 'pid_file' in cmd
    except Exception:
        return False


def _child_map() -> Dict[int, List[int]]:
    """Parent PID → child PIDs for every process on the machine (best effort)."""
    kids: Dict[int, List[int]] = {}
    try:
        if sys.platform == 'win32':
            r = subprocess.run(
                ['powershell', '-NoProfile', '-Command',
                 'Get-CimInstance Win32_Process | ForEach-Object '
                 '{ "$($_.ProcessId) $($_.ParentProcessId)" }'],
                capture_output=True, text=True)
        else:
            r = subprocess.run(['ps', '-ax', '-o', 'pid=,ppid='],
                               capture_output=True, text=True)
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                kids.setdefault(int(parts[1]), []).append(int(parts[0]))
    except Exception:
        pass
    return kids


def _descendants(pid: int) -> List[int]:
    """Every process started, directly or not, by `pid`."""
    kids = _child_map()
    found: List[int] = []
    todo = [pid]
    while todo:
        for child in kids.get(todo.pop(), []):
            if child != pid and child not in found:
                found.append(child)
                todo.append(child)
    return found


def _proc_cwds(pids: List[int]) -> Dict[int, str]:
    """Working directory of each process, where the OS lets us read it.

    Linux reads /proc; macOS asks lsof.  Windows offers no simple way, so it
    returns nothing there and callers fall back to the router port alone.
    """
    out: Dict[int, str] = {}
    if not pids or sys.platform == 'win32':
        return out
    if Path('/proc/self/cwd').exists():
        for pid in pids:
            try:
                out[pid] = os.readlink(f'/proc/{pid}/cwd')
            except OSError:
                pass
        return out
    try:
        r = subprocess.run(['lsof', '-a', '-d', 'cwd', '-Fpn',
                            '-p', ','.join(str(p) for p in pids)],
                           capture_output=True, text=True)
        current = None
        for line in r.stdout.splitlines():
            if line.startswith('p') and line[1:].isdigit():
                current = int(line[1:])
            elif line.startswith('n') and current is not None:
                out[current] = line[1:]
    except Exception:
        pass
    return out


# Command-line fragments that identify a UMM process.
UMM_PROCESS_PATTERNS = [
    'umm.router', 'umm.modules.', 'umm.plugins.', 'umm.tools.',
    'umm_gui/server', 'umm_gui.server', 'umm_gui\\server',
    'umm_start.py', 'examples.',
]


def _list_umm_processes() -> List[tuple]:
    """(pid, command line) for every UMM process on the machine, any install."""
    procs: List[tuple] = []
    my_pid = os.getpid()
    if sys.platform == 'win32':
        rows: List[tuple] = []
        try:
            r = subprocess.run(
                ['wmic', 'process', 'where', 'name like "%python%"',
                 'get', 'ProcessId,CommandLine', '/format:csv'],
                capture_output=True, text=True)
            for line in r.stdout.splitlines():
                parts = line.strip().split(',', 2)
                if len(parts) == 3 and parts[2].strip().isdigit():
                    rows.append((int(parts[2].strip()), parts[1].strip()))
        except Exception:
            pass
        if not rows:
            try:
                r = subprocess.run(
                    ['powershell', '-NoProfile', '-Command',
                     'Get-CimInstance Win32_Process | Where-Object '
                     '{ $_.Name -like "*py*" } | Select-Object ProcessId,CommandLine '
                     '| ConvertTo-Csv -NoTypeInformation'],
                    capture_output=True, text=True)
                import csv                    # it doubles the quotes within a value
                for parts in list(csv.reader(r.stdout.splitlines()))[1:]:
                    if len(parts) == 2 and parts[0].isdigit():
                        rows.append((int(parts[0]), parts[1].strip()))
            except Exception:
                pass
    else:
        rows = []
        try:
            r = subprocess.run(['ps', '-ax', '-o', 'pid=,command='],
                               capture_output=True, text=True)
            for line in r.stdout.splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) == 2 and parts[0].isdigit():
                    rows.append((int(parts[0]), parts[1]))
        except Exception:
            pass
    for pid, cmd_line in rows:
        if pid == my_pid or _is_launcher_process_cmd(cmd_line):
            continue
        if not _is_umm_executable(cmd_line):
            continue      # a shell or editor that merely mentions UMM
        if any(pat in cmd_line for pat in UMM_PROCESS_PATTERNS):
            procs.append((pid, cmd_line))
    return procs


def _is_umm_executable(cmd_line: str) -> bool:
    """True if the program itself is Python or a UMM C binary.

    The patterns are matched against the whole command line, so without this
    a shell, grep or editor whose arguments happen to mention umm.router or
    umm_gui/server would count as a UMM process.
    """
    cmd_line = cmd_line.strip()
    if cmd_line.startswith('"'):              # Windows, a path with spaces in it
        exe = cmd_line[1:].split('"', 1)[0]
    else:
        exe = cmd_line.split(None, 1)[0] if cmd_line else ''
    name = re.split(r'[\\/]', exe)[-1].lower()
    return 'python' in name or name.startswith('py') or 'umm' in name


def _is_launcher_process_cmd(cmd_line: str) -> bool:
    return 'import subprocess, sys, os' in cmd_line and 'pid_file' in cmd_line


def _arg_value(tokens: List[str], flag: str) -> Optional[str]:
    for i, tok in enumerate(tokens):
        if tok == flag and i + 1 < len(tokens):
            return tokens[i + 1]
        if tok.startswith(flag + '='):
            return tok.split('=', 1)[1]
    return None


def _router_port_of(cmd_line: str) -> Optional[int]:
    """The router port a UMM process uses, read from its command line."""
    tokens = cmd_line.split()
    value = _arg_value(tokens, '--port')
    if value is None:                        # the bridge names router A instead
        a = _arg_value(tokens, '--router-a')
        if a and ':' in a:
            value = a.rpartition(':')[2]
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _split_by_owner(cfg: 'Config', procs: List[tuple]):
    """Split UMM processes into (ours, others).

    Ours means started from this installation for this configuration: its
    working directory is this project folder (runumm and the supervisor both
    start agents there), and its router port is the one in our umm.conf.
    Either test alone is not enough — two copies of UMM can share a port
    (only one can run at a time), and one folder can hold two configs on
    different ports.  Where the OS hides the working directory (Windows) the
    port has to do on its own; on Linux and macOS a process whose folder we
    cannot read is left alone.
    """
    project = Path(__file__).resolve().parent
    cwds = _proc_cwds([pid for pid, _ in procs])
    ours, others = [], []
    for pid, cmd_line in procs:
        port = _router_port_of(cmd_line)
        cwd  = cwds.get(pid)
        if cwd is not None:
            try:
                here = Path(cwd).resolve() == project
            except Exception:
                here = False
            mine = here and (port is None or port == cfg.port)
        elif sys.platform == 'win32':
            mine = port == cfg.port
        else:
            mine = False   # can't see where it runs from: not provably ours
        (ours if mine else others).append((pid, cmd_line, cwd))
    return ours, others

# ── output helpers ────────────────────────────────────────────────────────────

def ok(msg):    print(f"{GREEN}[OK]  {RESET} {msg}")
def err(msg):   print(f"{RED}[ERR] {RESET} {msg}")
def warn(msg):  print(f"{YELLOW}[WARN]{RESET} {msg}")
def info(msg):  print(f"{CYAN}[UMM] {RESET} {msg}")
def head(msg):  print(f"\n{BOLD}{msg}{RESET}")


# ── mtype range table (for validation) ───────────────────────────────────────

MTYPE_RANGES = [
    (1,   1,   "UMM router control",    False),  # reserved
    (2,   2,   "Timer",                 True),   # standard, ok for single instance
    (3,   3,   "Command",               True),
    (4,   4,   "Metadata",              True),
    (5,   5,   "FSM",                   True),
    (6,   7,   "File transfer",         True),
    (8,   8,   "Database",              True),
    (9,   9,   "Microbilling",          True),
    (10,  10,  "Type directory",        True),
    (11,  11,  "Bridge",                True),
    (12,  99,  "Reserved",              False),
    (100, 199, "Sensor family",         True),
    (200, 299, "Actuator family",       True),
    (300, 399, "Alarm family",          True),
    (400, 499, "Process control",       True),
    (500, 999, "Reserved",              False),
]

def mtype_info(mtype: int):
    for lo, hi, desc, ok_for_app in MTYPE_RANGES:
        if lo <= mtype <= hi:
            return desc, ok_for_app
    if mtype >= 1000:
        return "Application range", True
    return "Unknown", True


# ── agent definition ──────────────────────────────────────────────────────────

@dataclass
class AgentDef:
    """Definition of one agent from the config file."""
    name:          str           # config key e.g. "conveyor-timer"
    module:        str           # python module e.g. "umm.modules.timer"
    display_name:  str           # --name argument e.g. "ConveyorTimer"
    groups:        List[str]     # group memberships
    after:         str           # dependency: '-', 'manual', or agent name
    required:      bool          # abort startup if fails
    singleton:     bool          # only one instance
    restart:       str           # always / on-failure / never
    restart_delay: float         # seconds before restart
    agent_type:    Optional[int] # --type mtype argument
    options:       List[str]     # extra CLI arguments
    foreground:    bool          = False  # run in terminal, not background
    start_from:    str           = ''     # 'terminal': on a Mac, started by way of Terminal
    binary:        bool          = False  # True → run as a compiled binary, not python3 -m
    is_router:     bool          = False  # True → this agent IS the router (gets --port/--id/--host instead of --router/--port)
    bridge_env:    dict          = field(default_factory=dict)  # parsed UMM_BRIDGE_* env
    identity:      Optional[str] = None   # attach on auth_port, proving this identity
    python:        Optional[str] = None   # this agent's own interpreter (else [settings] python)
    surveillance:  bool          = False  # started by runumm surveillance on this machine
    copy_of:       Optional[str] = None   # made by runumm copy (UMM Manager's Add another)
    library:       Optional[str] = None   # added by runumm library add: the entry's name
    needs:         list          = field(default_factory=list)  # Needs from its needs = line
    description:   str           = ''     # what it does, in a line: shown by the Manager
    # startup_msg lines: sent by the supervisor each time this agent attaches
    startup_messages: List[str] = field(default_factory=list)
    main_only:     bool          = False  # starts by itself only where the router is
    several:       bool          = False  # several run on one router, with this mtype (cameras)
    # Runtime state
    pid:           Optional[int] = None
    pid_file:      Optional[Path] = None

    @property
    def is_manual(self) -> bool:
        return self.after == 'manual'

    @property
    def lines_to_send(self) -> List[str]:
        """Its startup lines, for the supervisor: marked to say whom they are
        for if several such agents would receive them."""
        from umm.modules.onattach import TO
        return [TO + m for m in self.startup_messages] if self.several else self.startup_messages

    @property
    def dependency(self) -> Optional[str]:
        """Agent name this depends on, or None."""
        if self.after in ('-', 'manual', ''):
            return None
        return self.after

    def launcher_pid(self) -> Optional[int]:
        """PID of this agent's runumm launcher while it is alive, else None.
        Between restarts the agent itself is not running, but its launcher
        is, and will start it again after restart_delay."""
        if not self.pid_file:
            return None
        lf = Path(str(self.pid_file) + '.launcher')
        try:
            pid = int(lf.read_text(encoding='utf-8').strip())
        except (OSError, ValueError):
            return None
        if pid > 1 and _proc_is_running(pid) and _is_launcher_process(pid):
            return pid
        try:
            lf.unlink()
        except OSError:
            pass
        return None

    def last_exit(self) -> Optional[dict]:
        """The exit its launcher recorded (an exit nobody asked for), or None."""
        if not self.pid_file:
            return None
        try:
            rec = json.loads(Path(str(self.pid_file) + '.exit').read_text(encoding='utf-8'))
            return rec if isinstance(rec, dict) and 'code' in rec else None
        except (OSError, ValueError):
            return None

    def forget_exit(self) -> None:
        if self.pid_file:
            try:
                Path(str(self.pid_file) + '.exit').unlink()
            except OSError:
                pass

    def state(self) -> dict:
        """Its state for status and the Manager: 'running'; 'restarting' (its
        launcher will start it again); 'failed' (it exited with an error, or
        was given up on); 'finished' (it exited by itself with code 0); or
        'stopped'.  With pid, since (when it started) and exit (the record)."""
        out: dict = {'state': 'stopped', 'pid': None, 'since': None, 'exit': None}
        st = self.status()
        rec = self.last_exit()
        if st == 'running':
            out.update(state='running', pid=self.pid)
            try:
                out['since'] = self.pid_file.stat().st_mtime
            except OSError:
                pass
        elif self.launcher_pid():
            out['state'] = 'restarting'
        elif rec is not None:
            out['state'] = 'failed' if rec.get('code') != 0 or rec.get('gave_up') else 'finished'
        out['exit'] = rec
        return out

    def status(self) -> str:
        """Return 'running', 'stopped', or 'unknown'."""
        if self.pid_file and self.pid_file.exists():
            try:
                pid = int(self.pid_file.read_text(encoding='utf-8').strip())
                if _proc_is_running(pid):
                    self.pid = pid
                    return 'running'
                else:
                    self.pid_file.unlink() if self.pid_file.exists() else None
            except ValueError:
                self.pid_file.unlink() if self.pid_file.exists() else None


@dataclass
class StartupMessage:
    """One line to execute when a group finishes starting.
    Uses the same syntax as the Send tool's interactive mode."""
    raw_line: str


@dataclass
class GroupDef:
    """Per-group configuration, from [group.<name>] sections."""
    name:             str
    startup_messages: List[StartupMessage] = field(default_factory=list)
    startup_delay:    float = 0.5   # seconds to wait after agents start before sending
    # stop_msg lines: sent when the group is stopped, before its agents stop
    stop_messages:    List[StartupMessage] = field(default_factory=list)
    # cancel each relay the group's startup_msg lines made when it stops
    cancel_relays:    bool  = True
    description:      str   = ''    # what it is for, in a line: shown by the Manager
    link:             tuple = ()    # (words, page): a link to its page, in the Manager

    def stop_lines(self) -> List[str]:
        """What stopping the group sends: its stop_msg lines, then a
        RelayCancel for each RelayRequest or RelayReplace it sent at start-up."""
        lines = [m.raw_line for m in self.stop_messages]
        if self.cancel_relays:
            lines += [c for c in (_cancel_line(m.raw_line) for m in self.startup_messages) if c]
        return lines

    def uses_relay(self) -> bool:
        """Whether its start-up lines give rules to the relay agent."""
        return any(_cancel_line(m.raw_line) for m in self.startup_messages)


LINK_PAGE = re.compile(r'(?:/|https?://[^\s/?#"<>]+)[^\s"<>]*')


def _group_link(text: str) -> tuple:
    """link = WORDS PAGE, as (words, page): PAGE one of the console's (/chess),
    or an http address.  () for none; ValueError if it is not that."""
    *words, page = text.split() or ['']
    if not page:
        return ()
    if not words or not LINK_PAGE.fullmatch(page) or page.startswith('//'):
        raise ValueError('the words to show, then a page (/chess) or an http address')
    return ' '.join(words), page


# ── config parser ─────────────────────────────────────────────────────────────

@dataclass
class Config:
    """Parsed configuration."""
    router:        str           = 'localhost'   # address clients use to connect
    bind:          str           = ''            # address router binds to (from config only)
    port:          int           = 5300
    router_id:     str           = '1.1'      # site.node format
    log_dir:       Path          = Path('logs')
    gui_port:      int           = 8765
    gui_host:      str           = 'localhost'  # console interface; 'all' = every one
    gui_host_set:  bool          = False        # gui_host given, rather than the mode's default
    # Open or Restricted (security design §11), from the environment
    # variable UMM_RESTRICTED_MODE: Open ignores [permissions], identities and
    # sealing; Restricted (the default) enforces them
    mode:          str           = 'restricted'
    mode_error:    str           = ''           # a mode that cannot run here
    mode_note:     str           = ''           # e.g. an unknown value, ignored
    mode_in_file:  bool          = False        # 'mode =' in [settings]: not used
    open_bridges:  bool          = True         # Restricted: bridges to Open routers allowed
    auto_install:  str           = 'ask'        # what start does about missing needs: ask, yes, no
    console_password: str        = ''           # Open mode console: scrypt hash, or ''
    auth_port:     int           = 5310   # the authenticated link (umm_link --auth)
    python:        str           = sys.executable   # the Python running runumm
    router_b:      str           = ''         # remote router for bridge (empty = not configured)
    port_b:        int           = 5300
    node:          str           = ''         # this machine's node name (else the host name)
    # [surveillance], written by runumm surveillance
    surveillance_on:   bool      = False      # its agents start with UMM, its cameras turned on
    surveillance_issues: List[str] = field(default_factory=list)
    link_issues: List[str] = field(default_factory=list)   # [group.NAME] link lines that are wrong
    surveillance_other: str      = ''         # the other surveillance computer, HOST[:PORT]
    cameras_expected:  List[int] = field(default_factory=list)   # there should be these
    cameras_unwatched: List[int] = field(default_factory=list)   # the Observer leaves these out
    agents:        Dict[str, AgentDef] = field(default_factory=dict)
    groups:        Dict[str, GroupDef] = field(default_factory=dict)
    pid_dir:       Path          = Path('.pids')
    log_file:      Optional[Path] = None
    config_files:  List[Path]    = field(default_factory=list)  # umm.conf, then any local overlay
    # [startup.NAME] / [stop.NAME]: (kind, name) -> (file, [(line, message)])
    message_sections: Dict[tuple, tuple] = field(default_factory=dict)
    permissions:   Optional[object] = None   # umm.core.permissions.Permissions, from [permissions]
    permissions_error: str        = ''       # why [permissions] could not be read
    key_grants:    Optional[dict] = None     # [keys]: key name → identities / @tiers
    key_grants_error: str         = ''

    @property
    def link_dir(self) -> Optional[str]:
        """Where the router opens its link sockets for link plug-ins (umm_link).

        A private directory beside the pid files; if that path is too long for
        a Unix socket name (about 100 bytes), a per-installation directory in
        the system temporary folder.  On Windows (no Unix sockets) the
        folder holds link.json instead: the router's link ports and token.
        """
        d = str(self.pid_dir / 'link')
        from umm.core.linkpath import loopback
        if loopback():
            return d
        if len(d) + len('/link-control.sock') >= 100:
            import hashlib, tempfile
            tag = hashlib.sha1(str(self.pid_dir.resolve()).encode()).hexdigest()[:10]
            d = os.path.join(tempfile.gettempdir(), f'umm-link-{os.getuid()}-{tag}')
        return d

    def get_group(self, group: str) -> List[AgentDef]:
        """Return agents in a group, in dependency order."""
        members = [a for a in self.agents.values()
                   if group in a.groups]
        return self._order(members)

    def get_auto(self) -> List[AgentDef]:
        """Return non-manual agents in dependency order."""
        auto = [a for a in self.agents.values() if not a.is_manual]
        return self._order(auto)

    def _order(self, agents: List[AgentDef]) -> List[AgentDef]:
        """Topological sort by 'after' dependencies."""
        result = []
        remaining = list(agents)
        started: Set[str] = set()
        max_iter = len(remaining) + 1
        i = 0
        while remaining and i < max_iter:
            i += 1
            for agent in list(remaining):
                dep = agent.dependency
                if dep is None or dep in started:
                    result.append(agent)
                    started.add(agent.name)
                    remaining.remove(agent)
        # Append any with unresolved deps at the end
        result.extend(remaining)
        return result

    def _key_grant_issues(self) -> List[str]:
        """[keys]: a malformed section, a key not here, an identity not known."""
        if self.key_grants_error:
            return [f"ERROR  {self.key_grants_error}"]
        if not self.key_grants:
            return []
        from umm.core import identity as _id
        root = self.config_files[0].parent if self.config_files else Path(__file__).parent
        try:
            known = _id.load_identities(root / 'identities.conf')
        except (OSError, ValueError):
            known = {}
        out = []
        for name, who in sorted(self.key_grants.items()):
            if not (root / 'keys' / 'seal' / f'{name}.key').exists():
                out.append(f"WARN   [keys] {name}: no key keys/seal/{name}.key "
                           f"(runumm key new {name})")
            for w in who:
                if not w.startswith('@') and w not in known:
                    out.append(f"WARN   [keys] {name}: '{w}' is not in identities.conf")
        if not any(a.module == 'umm.modules.keyservice' for a in self.agents.values()):
            out.append("WARN   [keys] is set but no agent runs umm.modules.keyservice")
        return out

    def _file_issues(self) -> List[str]:
        """Security files anyone but this user could change (or read, for keys).

        Whoever can edit these controls the system: permissions, identities,
        what runs.  Like ssh, warn when they are open to others."""
        import stat as _st
        out: List[str] = []
        root = self.config_files[0].parent if self.config_files else Path(__file__).parent
        checks = [(Path(f), 'config') for f in self.config_files]
        checks += [(root / 'identities.conf', 'identities'), (root / 'keys', 'keydir'),
                   (root, 'folder')]
        kd = root / 'keys'
        if kd.is_dir():
            checks += [(k, 'key') for k in sorted(kd.glob('*.key'))]
        sd = kd / 'seal'
        if sd.is_dir():
            checks += [(sd, 'keydir')] + [(k, 'key') for k in sorted(sd.glob('*.key'))]
        if os.name != 'posix':
            return out + self._file_issues_windows(root, checks)
        me = os.getuid()
        for path, kind in checks:
            try:
                st = os.stat(path)
            except OSError:
                continue
            mode = _st.S_IMODE(st.st_mode)
            name = path.name if path != root else f"the project folder {path}"
            if st.st_uid != me and st.st_uid != 0:
                out.append(f"WARN   {name} belongs to another user (uid {st.st_uid}), who "
                           f"could change how this system runs")
            if mode & 0o022:
                who = 'everyone' if mode & 0o002 else 'its group'
                out.append(f"WARN   {name} can be changed by {who} — anyone who can edit it "
                           f"controls this system (chmod go-w {path})")
            if kind == 'key' and mode & 0o077:
                out.append(f"WARN   {name} (a private key) can be read by others "
                           f"(chmod 600 {path})")
            if kind == 'keydir' and mode & 0o077:
                out.append(f"WARN   keys/ can be read by others (chmod 700 {path})")
        return out

    @staticmethod
    def _file_issues_windows(root: Path, checks) -> List[str]:
        """As _file_issues, from each file's access list (Windows)."""
        from umm.core.private import others_can, fix_hint
        out: List[str] = []
        for path, kind in checks:
            if not path.exists():
                continue
            try:
                can = others_can(path)
            except OSError:
                continue
            name = path.name if path != root else f"the project folder {path}"
            folder = kind in ('keydir', 'folder')
            if can == 'write':
                out.append(f"WARN   {name} can be changed by other users of this computer "
                           f"- anyone who can edit it controls this system "
                           f"({fix_hint(path, folder)})")
            elif can == 'read' and kind in ('key', 'keydir'):
                what = 'keys\\' if kind == 'keydir' else f"{name} (a private key)"
                out.append(f"WARN   {what} can be read by other users of this computer "
                           f"({fix_hint(path, kind == 'keydir')})")
        return out

    def _identity_issues(self) -> List[str]:
        """Agents with identity = NAME: can they, and will anything let them in?"""
        out: List[str] = []
        users = [a for a in self.agents.values() if a.identity]
        if not users:
            return out
        from umm.core import identity as _id
        root = self.config_files[0].parent if self.config_files else Path(__file__).parent
        try:
            known = _id.load_identities(root / 'identities.conf')
        except (OSError, ValueError) as exc:
            return [f"ERROR  identities.conf: {exc}"]
        auth_links = [a for a in self.agents.values() if a.module == 'umm.modules.link'
                      and '--auth' in a.options
                      and any(o.startswith(f'tcp:{self.auth_port}') for o in a.options)]
        for a in users:
            if a.binary or a.is_router or a.module == 'umm_gui.server':
                out.append(f"ERROR  [agent.{a.name}] identity = {a.identity}: only Python "
                           f"agents can prove an identity so far")
                continue
            if a.identity not in known:
                out.append(f"ERROR  [agent.{a.name}] identity = {a.identity}: not in "
                           f"identities.conf (runumm identity new {a.identity})")
            elif known[a.identity].kind == 'password':
                out.append(f"ERROR  [agent.{a.name}] identity = {a.identity}: a password "
                           f"identity — an agent started by runumm cannot type it; make it "
                           f"a key identity (runumm identity new {a.identity} --force)")
            elif not (root / 'keys' / f'{a.identity}.key').exists() \
                    and '--key-file' not in a.options:
                out.append(f"ERROR  [agent.{a.name}] identity = {a.identity}: no key file "
                           f"keys/{a.identity}.key")
            if not auth_links:
                out.append(f"ERROR  [agent.{a.name}] identity = {a.identity}: nothing listens "
                           f"on the authenticated port {self.auth_port} (umm_link --auth "
                           f"--listen tcp:{self.auth_port})")
            elif all(l.is_manual for l in auth_links) and not a.is_manual:
                out.append(f"WARN   [agent.{a.name}] identity = {a.identity}: starts "
                           f"automatically but [agent.{auth_links[0].name}] is manual — "
                           f"set its after = supervisor")
        return out

    def _startup_msg_issues(self) -> List[str]:
        """Agents' startup_msg lines that are not messages, and the request
        options they replace."""
        out: List[str] = []
        retired = {'umm.modules.bridge': ('--forward-to-a', '--forward-to-b'),
                   'umm.modules.relay': ('--relay',)}
        for a in self.agents.values():
            for opt in retired.get(a.module, ()):
                if opt in a.options:
                    out.append(f"ERROR  [agent.{a.name}] {opt} is no longer an option: give "
                               f"its requests in a [startup.{a.name}] section, one per line "
                               f"(Volume 2, §8.10/§8.14), e.g. " +
                               ("Bridge,ForwardRequest Int 5001 Int 0" if 'forward' in opt else
                                "Relay,RelayRequest Msg{5001,0,7} Msg{5002,0}"))
            # lines from a [startup.NAME] section are checked, with their
            # line numbers, by _message_section_issues
            from_section = {m for _, m in self.message_sections.get(('startup', a.name), ('', []))[1]}
            keyed = [m for m in a.startup_messages if m not in from_section]
            if not a.startup_messages:
                continue
            try:
                from umm.tools.send import parse_message
                import contextlib, io
                for line in keyed:
                    try:
                        with contextlib.redirect_stdout(io.StringIO()):
                            mt, st, fields = parse_message(line)
                    except Exception as exc:
                        out.append(f"ERROR  [agent.{a.name}] startup_msg {line!r}: {exc}")
                        continue
                    if a.module == 'umm.modules.relay' and st == 101:
                        # A relay in the retired named-Int form: say how to write it
                        from umm.modules.relay import parse_fields
                        why = parse_fields(fields).error
                        if why:
                            out.append(f"ERROR  [agent.{a.name}] startup_msg {line!r}: {why}")
            except ImportError:
                pass
            if not any(x.module == 'umm.modules.supervisor' for x in self.agents.values()):
                out.append(f"WARN   [agent.{a.name}] startup_msg needs the supervisor, which "
                           f"sends them; none is configured")
        return out

    def ignored_in_open(self) -> List[str]:
        """The Restricted settings present here that Open mode leaves unenforced."""
        out = []
        if self.permissions is not None and (self.permissions.active or self.permissions.protected):
            out.append('[permissions]')
        if (self.config_files and (self.config_files[0].parent / 'identities.conf').exists()) \
                or any(a.identity for a in self.agents.values()):
            out.append('identities')
        if self.key_grants:
            out.append('[keys]')
        return out

    def _mode_issues(self) -> List[str]:
        out = []
        if self.mode_note:
            out.append(f"WARN   {self.mode_note} (UMM runs Restricted)")
        if self.mode_in_file:
            out.append(f"WARN   mode in [settings] is not used: the mode comes from the "
                       f"environment variable {MODE_VAR} (OPEN or RESTRICTED)")
        if self.mode == 'open':
            ignored = self.ignored_in_open()
            if ignored:
                out.append(f"WARN   Open mode: {', '.join(ignored)} present but not enforced "
                           f"({MODE_VAR}=RESTRICTED enforces them again)")
        else:
            if self.console_password:
                out.append("WARN   console_password is set but only used in Open mode "
                           "(Restricted mode uses the console login)")
            if not self.open_bridges:
                for a in self.agents.values():
                    if a.module == 'umm.modules.bridge' and '--identity-b' not in a.options:
                        out.append(f"WARN   [agent.{a.name}] open_bridges = no: the bridge starts "
                                   f"only with --identity-b NAME (a Restricted far router)")
        if self.console_password:
            from umm.core.console_password import valid, checkable
            if valid(self.console_password) and not checkable(self.console_password):
                out.append("WARN   console_password was set by another Python, and this one cannot "
                           "check it, so nobody can unlock the console from another machine: "
                           "set it again with 'runumm console-password'")
            if not valid(self.console_password):
                out.append("ERROR  console_password in [settings] is not a console password "
                           "hash: set it with 'runumm console-password'")
        if self.node:
            from umm.nodes import NODE_NAME
            if not NODE_NAME.match(self.node):
                out.append(f"ERROR  node = {self.node!r} in [settings]: a node name is letters, "
                           f"digits, '.', '-' and '_', starting with a letter or digit")
        return out

    def _message_section_issues(self) -> List[str]:
        """[startup.NAME] and [stop.NAME]: each line must be a message the
        send tool can read (or, for a group, a timer or wait line)."""
        out: List[str] = []
        try:
            from umm.tools.send import parse_message
        except ImportError:
            return out
        import contextlib, io
        for (kind, name), (fname, lines) in self.message_sections.items():
            agent = self.agents.get(name)
            is_group = name in self.groups and (agent is None or kind == 'stop')
            where = f"[{kind}.{name}]"
            if kind == 'stop' and agent is not None and not is_group:
                out.append(f"ERROR  {fname}: {where} {name} is an agent: only a group has stop "
                           f"messages (an agent's [startup.{name}] lines are sent each time it attaches)")
                continue
            for n, line in lines:
                word = line.split(None, 1)[0].lower()
                if word in ('wait', 'timer'):
                    if kind == 'startup' and agent is not None:
                        out.append(f"ERROR  {fname}:{n}: {where} '{word}' lines are for groups; an "
                                   f"agent's startup lines are messages only")
                    continue
                try:
                    with contextlib.redirect_stdout(io.StringIO()):
                        parse_message(line)
                except Exception as exc:
                    out.append(f"ERROR  {fname}:{n}: {where} {line!r}: {exc}")
        return out

    def _protected_issues(self) -> List[str]:
        """Names on [permissions] protected that no identity has."""
        names = self.permissions.protected if self.permissions is not None else []
        if not names or not self.config_files:
            return []
        from umm.core.identity import load_identities
        try:
            known = load_identities(self.config_files[0].parent / 'identities.conf')
        except (OSError, ValueError):
            return []                           # reported with the identities
        return [f"WARN   [permissions] protected: no identity is called {n!r}, so nothing can "
                f"use the protected channel as it" for n in names if n not in known]

    def validate(self) -> List[str]:
        """Return list of error/warning strings. Empty = valid."""
        issues = []
        if self.mode_error:
            issues.append(f"ERROR  {self.mode_error}")
        issues += self._mode_issues()
        issues += self.surveillance_issues + self.link_issues
        issues += self._message_section_issues()
        if self.permissions_error:
            issues.append(f"ERROR  {self.permissions_error}")
        issues += self._startup_msg_issues()
        issues += self._identity_issues()
        issues += self._protected_issues()
        issues += self._file_issues()
        issues += self._key_grant_issues()

        # Check dependencies exist
        for agent in self.agents.values():
            dep = agent.dependency
            if dep and dep not in self.agents:
                issues.append(
                    f"ERROR  [{agent.name}] after={dep!r} — "
                    f"no such agent in config")

        # Check mtype conflicts. A manual agent sharing an mtype is a drop-in
        # alternative (pump-ruby for the Python pump), started by hand instead
        # of the other, so only agents that start automatically can clash;
        # and not those that are made to share it (several = yes: cameras).
        mtype_owners: Dict[int, str] = {}
        for agent in self.agents.values():
            if agent.agent_type is not None:
                mt = agent.agent_type
                desc, ok_range = mtype_info(mt)
                if not ok_range:
                    issues.append(
                        f"WARN   [{agent.name}] type={mt} is in "
                        f"reserved range '{desc}'")
                if agent.is_manual:
                    continue
                if mt in mtype_owners:
                    if agent.several and self.agents[mtype_owners[mt]].several:
                        continue
                    issues.append(
                        f"ERROR  [{agent.name}] type={mt} conflicts with "
                        f"[{mtype_owners[mt]}] — both claim mtype {mt}")
                else:
                    mtype_owners[mt] = agent.name

        # Warn about standard range mtypes used for named instances
        for agent in self.agents.values():
            if agent.agent_type is not None:
                mt = agent.agent_type
                desc, _ = mtype_info(mt)
                if 2 <= mt <= 99 and agent.display_name:
                    issues.append(
                        f"WARN   [{agent.name}] type={mt} ({desc}) is a "
                        f"standard range — consider using 1000+ for named instances")

        # Check binary agents: executable must exist and be executable
        import os as _os
        for agent in self.agents.values():
            if not agent.binary:
                continue
            exe = Path(agent.module)
            if not exe.is_absolute():
                exe = Path(__file__).parent / exe
            if not exe.exists():
                if agent.is_manual:
                    # An optional agent that has not been built (the COBOL
                    # services, the Rust pump): not a fault in the
                    # configuration, only something to know before starting
                    # it, so a note.  Where the tools to build it are not on
                    # this machine, Set up cannot build it, and says so.
                    missing = _build_tools_missing(agent.module)
                    issues.append(
                        f"NOTE   [{agent.name}] not built"
                        + (f": it needs {missing}, which this machine does not have"
                           if missing else ": Set up builds it (runumm setup)"))
                else:
                    issues.append(
                        f"ERROR  [{agent.name}] binary={agent.module!r} — "
                        f"file not found (resolved: {exe})")
            elif not _os.access(exe, _os.X_OK):
                issues.append(
                    f"WARN   [{agent.name}] binary={agent.module!r} — "
                    f"file exists but is not executable (chmod +x {exe})")

        return issues


def node_name(cfg: 'Config') -> str:
    """This machine's node name: node = in [settings], else the host name."""
    from umm.nodes import default_node_name
    return cfg.node or default_node_name()


def router_here(cfg: 'Config') -> bool:
    """Whether this runumm runs the router its agents use: this is the main
    node.  Not when the router address is another machine
    (UMM_ROUTER=mac.local, say), or when the supervisor's options say
    --node-only (a second copy on one machine, for a test).  A configuration
    with no router section runs as before, as the main node."""
    if not any(a.is_router for a in cfg.agents.values()):
        return True
    if any(a.module == 'umm.modules.supervisor' and '--node-only' in a.options
           for a in cfg.agents.values()):
        return False
    return _local_address(cfg.router)


def _local_address(host: str) -> bool:
    import socket
    host = (host or '').strip().lower().strip('[]')
    if host in ('', 'localhost', '127.0.0.1', '::1', '0.0.0.0'):
        return True
    me = socket.gethostname().lower()
    if host in (me, me.split('.')[0], me.split('.')[0] + '.local'):
        return True
    return host == (_primary_ip() or '')


def _port_open(host: str, port: int) -> bool:
    """Whether something accepts connections at host:port."""
    import socket
    for family, addr in [(socket.AF_INET, (host, port)),
                         (socket.AF_INET6, (host, port, 0, 0))]:
        try:
            s = socket.socket(family)
            s.settimeout(1)
            s.connect(addr)
            s.close()
            return True
        except Exception:
            pass
    return False


def _primary_ip() -> Optional[str]:
    """Return the primary non-loopback IP address of this machine."""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return None


def _auto_router_id() -> str:
    """
    Derive router_id from the primary IP address.
    192.168.0.31 → '0.31'  (last two octets as site.node)
    Falls back to '1.1' if IP cannot be determined.
    """
    ip = _primary_ip()
    if ip:
        parts = ip.split('.')
        if len(parts) == 4:
            return f"{parts[2]}.{parts[3]}"
    return '1.1'


def _auto_bind() -> str:
    """Return the primary IP for binding, or '' (all interfaces) if not determinable."""
    return _primary_ip() or ''


def split_options(text: str) -> List[str]:
    """An options line as a shell would split it: quotes keep a value with
    spaces together (--files "/Volumes/My Disk/audio").  On Windows a
    backslash is part of a path, not an escape."""
    import shlex
    if not text or not text.strip():
        return []
    if os.name == 'nt':
        return [w[1:-1] if len(w) > 1 and w[0] == w[-1] and w[0] in '"\'' else w
                for w in shlex.split(text, posix=False)]
    return shlex.split(text)


def default_local_conf(path: Path) -> Path:
    """The overlay that goes with a config file: umm.conf -> umm.local.conf,
    umm-plant-b.conf -> umm-plant-b.local.conf."""
    return path.with_name(f"{path.stem}.local{path.suffix}")


# Sections that belong to Notify's own settings file (notify.local.conf)
NOTIFY_SECTIONS = ('recipient', 'email', 'ntfy', 'twilio')

_MSG_SECTION = re.compile(r'^\[(startup|stop)\.([^\]\s]+)\]\s*(?:[#;].*)?$')


def _strip_comment(line: str) -> str:
    """A message line without a trailing '# comment' (a '#' inside quotes,
    as in Char "a#b", is kept)."""
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == '#' and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
    return line.rstrip()


def _message_sections(text: str):
    """Take the [startup.NAME] and [stop.NAME] sections out of a settings
    file: their lines are messages, one per line, as the send tool takes
    them, not key = value.  Returns the text for the INI reader (those
    sections blanked, so its line numbers still hold) and
    {(kind, name): [(line number, message), ...]}."""
    out, sections, current = [], {}, None
    for n, line in enumerate(text.splitlines(), 1):
        m = _MSG_SECTION.match(line.strip())
        if m:
            current = (m.group(1), m.group(2).lower())
            sections[current] = []
            out.append('')
            continue
        if current is not None and line.strip().startswith('[') and line.strip().endswith(']') \
                and not line[:1].isspace():
            current = None                       # the next ordinary section
        if current is None:
            out.append(line)
            continue
        out.append('')
        msg = _strip_comment(line.strip())
        if msg and not msg.startswith(';'):
            sections[current].append((n, msg))
    return '\n'.join(out) + '\n', sections


def parse_config(path: Path, local: Optional[Path] = None) -> Config:
    """Parse a umm.conf file, then the local overlay if given, and return a
    Config object.

    The overlay holds this machine's settings and is never shipped: each key
    it sets replaces the same key in the same section of umm.conf, and any
    section it adds is added.  So ``router_id = 1.1`` under [settings], or
    ``options = --router-b pi:5300`` under [agent.bridge-pi], changes just
    that key and leaves the rest of the release configuration alone.
    """
    cfg_parser = configparser.ConfigParser(
        allow_no_value=True,
        inline_comment_prefixes=('#',),
    )
    files = [path] + ([local] if local else [])
    # [startup.NAME] / [stop.NAME]: a later file's section replaces an
    # earlier one's whole (umm.local.conf over umm.conf)
    msg_sections: Dict[tuple, tuple] = {}
    for f in files:
        try:
            text = Path(f).read_text(encoding='utf-8')
        except OSError:
            continue
        rest, found = _message_sections(text)
        cfg_parser.read_string(rest, source=str(f))
        if f is not files[0]:
            # startup_msg / stop_msg keys in umm.local.conf override umm.conf
            # as they always did: an earlier file's [startup.NAME] (or
            # [stop.NAME]) gives way to them
            own = configparser.ConfigParser(allow_no_value=True, inline_comment_prefixes=('#',))
            own.read_string(rest, source=str(f))
            for section in own.sections():
                if '.' not in section:
                    continue
                name = section.split('.', 1)[1].lower()
                keys = list(own[section].keys())
                for kind, prefix in (('startup', 'startup_msg'), ('stop', 'stop_msg')):
                    if any(k == prefix or k.startswith(prefix + '_') for k in keys) \
                            and (kind, name) in msg_sections and (kind, name) not in found:
                        del msg_sections[(kind, name)]
        for key, lines in found.items():
            msg_sections[key] = (Path(f).name, lines)

    cfg = Config()
    cfg.config_files = files
    cfg.message_sections = msg_sections
    cfg.pid_dir   = path.parent / '.pids'
    cfg.log_dir   = path.parent / 'logs'
    cfg.router_id = _auto_router_id()   # auto from IP; overridden by config/env
    cfg.bind      = _primary_ip() or '' # auto from IP; overridden by config

    if cfg_parser.has_section('settings'):
        s = cfg_parser['settings']
        cfg.router    = s.get('router',    'localhost')
        cfg.bind      = s.get('router',    cfg.bind)
        cfg.port      = int(s.get('port',  '5300'))
        cfg.router_id = s.get('router_id', cfg.router_id)
        cfg.gui_port  = int(s.get('gui_port', '8765'))
        cfg.gui_host_set = bool(s.get('gui_host', '').strip())
        cfg.gui_host  = s.get('gui_host', '').strip() or 'localhost'
        cfg.mode_in_file = bool(s.get('mode', '').strip())
        cfg.open_bridges = s.get('open_bridges', 'yes').strip().lower() not in ('no', 'false', 'off', '0')
        ai = s.get('auto_install', 'ask').strip().lower()
        ai = {'true': 'yes', 'on': 'yes', '1': 'yes', 'false': 'no', 'off': 'no', '0': 'no'}.get(ai, ai)
        if ai not in ('ask', 'yes', 'no'):
            raise ValueError(f"auto_install = {ai}: write ask, yes or no")
        cfg.auto_install = ai
        cfg.console_password = s.get('console_password', '').strip()
        cfg.auth_port = int(s.get('auth_port', '5310').strip() or 5310)
        # not set: the project's own .venv if there is one (Setup and the
        # Manager install UMM's packages there), else the Python running runumm
        cfg.python    = s.get('python', '').strip() or _project_venv_python(path.parent) \
            or sys.executable
        cfg.router_b  = s.get('router_b', '').strip()
        cfg.port_b    = int(s.get('port_b', '5300'))
        cfg.node      = s.get('node', '').strip()
        log = s.get('log_dir', 'logs')
        cfg.log_dir  = path.parent / log

    # UMM_ROUTER env var overrides umm.conf — format: host:port or host
    env_router = os.environ.get('UMM_ROUTER', '').strip()
    if env_router:
        if ':' in env_router:
            env_host, _, env_port_str = env_router.rpartition(':')
            try:
                cfg.router = env_host.strip()
                cfg.port   = int(env_port_str.strip())
            except ValueError:
                print(f"[WARN] UMM_ROUTER={env_router!r} — port is not an integer, ignoring")
        else:
            cfg.router = env_router   # host only, keep port from config

    # UMM_ROUTER_ID env var overrides umm.conf — format: site.node or integer
    env_id = os.environ.get('UMM_ROUTER_ID', '').strip()
    if env_id:
        cfg.router_id = env_id

    # Notify's settings in the wrong file: a recipient or a mail service in
    # umm.conf/umm.local.conf would be ignored, so it is refused with where it goes.
    for section in cfg_parser.sections():
        if section.split('.')[0] in NOTIFY_SECTIONS:
            raise ValueError(f"[{section}] is a Notify setting: it goes in notify.local.conf "
                             f"(copy notify.conf.example to it), not in umm.conf or umm.local.conf")

    for section in cfg_parser.sections():
        if not section.startswith('agent.'):
            continue
        aname = section[6:]   # strip "agent."
        s     = cfg_parser[section]

        module       = s.get('module', '').strip()
        display_name = s.get('name',   aname).strip()
        groups_str   = s.get('group',  '').strip()
        groups       = groups_str.split() if groups_str else []
        after        = s.get('after',  '').strip() or '-'
        required     = s.get('required',  'false').lower() in ('true','1','yes')
        singleton    = s.get('singleton', 'false').lower() in ('true','1','yes')
        restart      = s.get('restart',   'never').strip()
        restart_delay= float(s.get('restart_delay', '3'))
        type_str     = s.get('type', '').strip()
        agent_type   = int(type_str) if type_str else None
        options_str  = s.get('options', '').strip()
        options      = split_options(options_str)
        foreground   = s.get('foreground', 'false').lower() in ('true','1','yes')
        start_from   = s.get('start_from', '').strip().lower()
        if start_from not in ('', 'terminal'):
            raise ValueError(f"[agent.{aname}] start_from: give terminal, or leave it out "
                             f"(not {start_from!r})")
        binary       = s.get('binary',     'false').lower() in ('true','1','yes')
        # is_router: explicit in config, or auto-detected for the built-in Python router
        is_router    = s.get('router',     'false').lower() in ('true','1','yes')
        identity     = s.get('identity', '').strip() or None
        agent_python = s.get('python', '').strip() or None
        if agent_python and not Path(agent_python).is_absolute() and os.sep in agent_python:
            agent_python = str(Path(__file__).parent / agent_python)
        if module == 'umm.router':
            is_router = True
        try:
            from umm.tools.needs import parse_needs
            agent_needs = parse_needs(s.get('needs', ''))
        except ValueError as exc:
            raise ValueError(f"[agent.{aname}] needs: {exc}")

        pid_file = cfg.pid_dir / f"{aname}.pid"

        agent = AgentDef(
            name          = aname,
            module        = module,
            display_name  = display_name,
            groups        = groups,
            after         = after,
            required      = required,
            singleton     = singleton,
            main_only     = s.get('main_only', 'false').lower() in ('true', '1', 'yes'),
            restart        = restart,
            restart_delay  = restart_delay,
            agent_type    = agent_type,
            options       = options,
            foreground    = foreground,
            start_from    = start_from,
            binary        = binary,
            is_router     = is_router,
            pid_file      = pid_file,
            identity      = identity,
            python        = agent_python,
            copy_of       = s.get('copy_of', '').strip() or None,
            library       = s.get('library', '').strip() or None,
            needs         = agent_needs,
            description   = s.get('description', '').strip(),
            several       = s.get('several', 'no').strip().lower() in ('yes', 'true', '1', 'on'),
            # startup_msg, startup_msg_2, ... — sent by the supervisor every
            # time this agent attaches (start, restart), as group ones are once
            startup_messages = [v.strip() for k, v in s.items()
                                if (k == 'startup_msg' or k.startswith('startup_msg_'))
                                and v.strip()],
        )
        cfg.agents[aname] = agent

    # The radio transcriber needs Whisper, which setup whisper keeps in a
    # Python of its own in the home folder, shared by every copy of UMM.  A
    # new copy with no python = for it finds that one by itself.  The
    # microphone, camera, video and observer agents use it too: it has PyAV and numpy.
    # So does a second of one (a second camera): the same module.
    modules = {cfg.agents[n].module for n in (WHISPER_AGENT, MIC_AGENT, CAMERA_AGENT, VIDEO_AGENT,
                                              OBSERVER_AGENT) if n in cfg.agents}
    if _whisper_venv_python().exists():
        for a in cfg.agents.values():
            if a.module in modules and not a.python:
                a.python = str(_whisper_venv_python())

    # [permissions] — who may send what (security stage 3); umm.local.conf
    # can add or tighten rules for one machine (keys merge as usual)
    if cfg_parser.has_section('permissions'):
        from umm.core.permissions import parse_section
        try:
            cfg.permissions = parse_section(cfg_parser.items('permissions'))
        except ValueError as exc:
            cfg.permissions_error = str(exc)

    # [keys] — which identities the key service gives each sealing key to
    if cfg_parser.has_section('keys'):
        from umm.modules.keyservice import parse_grants
        try:
            cfg.key_grants = parse_grants(cfg_parser.items('keys'))
        except ValueError as exc:
            cfg.key_grants_error = str(exc)

    # Parse [group.<name>] sections — per-group config (startup messages etc.)
    for section in cfg_parser.sections():
        if not section.startswith('group.'):
            continue
        gname = section[6:]   # strip "group."
        s     = cfg_parser[section]
        gdef  = GroupDef(name=gname)
        gdef.startup_delay = float(s.get('startup_delay', '0.5'))
        gdef.cancel_relays = s.get('cancel_relays', 'yes').strip().lower() not in (
            'no', 'false', 'off', '0')
        gdef.description = s.get('description', '').strip()
        try:
            gdef.link = _group_link(s.get('link', '') or '')
        except ValueError as exc:
            cfg.link_issues.append(f"WARN   [{section}] link: {exc}, not '{s['link']}'")

        # startup_msg lines — same syntax as the Send tool interactive mode:
        #   mtype subtype [TLV spec]
        #   timer interval [repeat N] -> mtype subtype [TLVs]
        #   wait seconds
        # Keys: startup_msg, startup_msg_2, startup_msg_3, ... (any suffix)
        for key, value in s.items():
            if key == 'startup_msg' or key.startswith('startup_msg_'):
                if not value:
                    continue
                gdef.startup_messages.append(StartupMessage(raw_line=value.strip()))
            elif key == 'stop_msg' or key.startswith('stop_msg_'):
                if value:
                    gdef.stop_messages.append(StartupMessage(raw_line=value.strip()))
        cfg.groups[gname] = gdef

    # [startup.NAME] and [stop.NAME]: an agent's messages (sent each time it
    # attaches, after its startup_msg lines), or a group's (sent when it
    # starts or stops; a name that is neither makes a group of messages only)
    for (kind, name), (fname, lines) in msg_sections.items():
        if kind == 'startup' and name in cfg.agents:
            cfg.agents[name].startup_messages += [m for _, m in lines]
            continue
        if kind == 'stop' and name in cfg.agents and name not in cfg.groups \
                and not any(name in a.groups for a in cfg.agents.values()):
            continue                             # reported by validate()
        gdef = cfg.groups.setdefault(name, GroupDef(name=name))
        target = gdef.startup_messages if kind == 'startup' else gdef.stop_messages
        target += [StartupMessage(raw_line=m) for _, m in lines]

    # Scan UMM_BRIDGE_<NAME> environment variables.
    # Formats: "host:port"  or  "host:port,mtype_b=N"  or  "host:port,mtype_a=N,mtype_b=N"
    # If a matching [agent.bridge-<name>] section exists, attach the env to it.
    # If not, auto-create a bridge agent entry from the env var alone.
    for key, value in os.environ.items():
        if not key.startswith('UMM_BRIDGE_'):
            continue
        suffix       = key[len('UMM_BRIDGE_'):]
        agent_suffix = suffix.lower().replace('_', '-')
        agent_name   = f'bridge-{agent_suffix}'
        parsed = _parse_bridge_env(key, value)
        if parsed is None:
            continue
        if agent_name not in cfg.agents:
            # Auto-create agent entry from env var
            display = ''.join(w.capitalize() for w in agent_suffix.split('-'))
            agent = AgentDef(
                name          = agent_name,
                module        = 'umm.modules.bridge',
                display_name  = f'Bridge{display}',
                groups        = ['bridge'],
                after         = 'manual',
                restart       = 'always',
                restart_delay = 5,
            )
            agent.bridge_env = parsed
            cfg.agents[agent_name] = agent
        else:
            cfg.agents[agent_name].bridge_env = parsed
    if not router_here(cfg):
        for a in cfg.agents.values():
            if a.main_only and not a.is_manual:
                a.after = 'manual'
    if cfg_parser.has_section('surveillance'):
        _apply_surveillance(cfg, cfg_parser['surveillance'])
    else:
        _apply_surveillance(cfg, {})
    _network_cameras(cfg)
    _settle_mode(cfg)
    return cfg




CAMERA_MODULE = 'media.camera.camera'
OBSERVER_MODULE = 'media.camera.observer'
SURVEILLANCE = 'surveillance'               # the group, the section and the command
OTHER, OTHER_DOWN = 'surveillance-bridge', 'other-down'      # with a second surveillance computer
ENCRYPTION = 'recording-encryption'          # started while recordings are to be encrypted
OTHER_LINK = 5522                           # the bridge's mtype here
_ADDRESS = re.compile(r'([A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)(?::(\d{1,5}))?')


def _surveillance_agents(cfg: Config, only: List[str], without: List[str]) -> tuple:
    """The agents surveillance has on this machine, and the names given that
    are no agent's.  With none given: the whole group on the machine with the
    router, only the camera on one that uses another's."""
    known = {}
    for a in cfg.agents.values():
        known[a.name.lower()] = known[a.display_name.lower()] = a
    unknown = [n for n in only + without if n.lower() not in known]
    if only:
        chosen = [known[n.lower()] for n in only if n.lower() in known]
    else:
        chosen = cfg.get_group(SURVEILLANCE)
        if not router_here(cfg):
            chosen = [a for a in chosen if a.module == CAMERA_MODULE]
    if cfg.surveillance_other and router_here(cfg):
        chosen = chosen + [cfg.agents[n] for n in (OTHER, OTHER_DOWN)
                           if n in cfg.agents and cfg.agents[n] not in chosen]
    leave = {known[n.lower()].name for n in without if n.lower() in known}
    chosen = [a for a in chosen if a.name not in leave]
    if _encrypting(cfg) and any(a.name == RECORDER for a in chosen) and cfg.agents[ENCRYPTION] not in chosen:
        chosen.append(cfg.agents[ENCRYPTION])      # whoever was left out: without it nothing is saved
    return chosen, unknown


RECORDER = 'camera-recorder'
RECORDING_KEY = Path(__file__).resolve().parent / 'keys' / 'recordings.json'      # media/camera/locked.py's


def _encrypting(cfg: Config) -> bool:
    """Whether recordings made here are to be encrypted (keys/recordings.json)."""
    if ENCRYPTION not in cfg.agents:
        return False
    try:
        from media.camera import locked
    except ImportError:
        return False                               # the example is not here
    return locked.Watch().on


def _lan_needs_terminal(system: str = sys.platform) -> bool:
    """Whether macOS keeps an app's agents from the local network (Local
    Network privacy, macOS 15 on), so that a bridge is started by way of
    Terminal."""
    if system != 'darwin':
        return False
    import platform
    return int((platform.mac_ver()[0] or '0').split('.')[0] or 0) >= 15


def _network_cameras(cfg: Config) -> None:
    """A camera agent whose startup lines choose a network camera (one named in
    cameras.local.conf) is started by way of Terminal where macOS needs it."""
    if not _lan_needs_terminal():
        return
    for agent in cfg.agents.values():
        if agent.module != CAMERA_MODULE or agent.start_from:
            continue
        device = ''
        for m in agent.startup_messages:
            found = re.findall(r'Char\[device\]\s+"([^"]*)"', m)
            device = found[-1].replace('%22', '"') if found else device
        if not device:
            continue
        try:
            from media.camera.network import find
            if find(device) is not None:
                agent.start_from = 'terminal'
        except Exception:
            pass                        # the camera agent says what is wrong


def _is_address(text: str) -> bool:
    m = _ADDRESS.fullmatch(text)
    return bool(m) and (m.group(2) is None or 0 < int(m.group(2)) < 65536)


def _apply_surveillance(cfg: Config, s) -> None:
    """The [surveillance] section: agents, without, on, cameras, unwatched, other.
    When it is on, its agents start with UMM (so after a power failure too),
    and its cameras are turned on each time they attach, sending H.264 unless
    set otherwise.  The Observer is told which cameras there should be, and
    which to leave out."""
    def names(key):
        return (s.get(key, '') or '').replace(',', ' ').split()
    other = (s.get('other', '') or '').strip()
    if other and not _is_address(other):
        cfg.surveillance_issues.append(f"ERROR  [surveillance] other: HOST or HOST:PORT, not '{other}'")
    elif other:
        cfg.surveillance_other = other
        if OTHER in cfg.agents:
            cfg.agents[OTHER].options += ['--router-b', other]
            if _lan_needs_terminal():
                cfg.agents[OTHER].start_from = 'terminal'
    chosen, unknown = _surveillance_agents(cfg, names('agents'), names('without'))
    cfg.surveillance_on = (s.get('on', '') or '').strip().lower() in ('yes', 'true', 'on', '1')
    for key, into in (('cameras', cfg.cameras_expected), ('unwatched', cfg.cameras_unwatched)):
        wrong = [w for w in names(key) if not w.isdigit()]
        into += sorted({int(w) for w in names(key) if w.isdigit()})
        if wrong:
            cfg.surveillance_issues.append(f"ERROR  [surveillance] {key}: camera numbers, not {' '.join(wrong)}")
    if unknown:
        cfg.surveillance_issues.append(f"ERROR  [surveillance]: no agent is called {', '.join(unknown)}")
    for a in chosen:
        a.surveillance = True
        if not cfg.surveillance_on:
            continue
        if a.is_manual:
            a.after = 'supervisor' if 'supervisor' in cfg.agents else 'router'
        if a.module == OBSERVER_MODULE:
            a.startup_messages += [f'Observer,Expect Int[index] {n}' for n in cfg.cameras_expected] \
                + [f'Observer,Ignore Int[index] {n}' for n in cfg.cameras_unwatched]
        if a.module == CAMERA_MODULE:
            said = ' '.join(a.startup_messages)
            if 'Char[codec]' not in said:
                a.startup_messages.append('Camera,Settings Char[codec] "h264"')
            if not re.search(r'\bCamera,Start\b', said):
                a.startup_messages.append('Camera,Start')


def _console_password_file(cfg: 'Config') -> Optional[str]:
    """In Open mode with a console password: its hash written to a file of
    this user's (not on a command line), and that file's path; else None."""
    path = cfg.pid_dir / 'console-password'
    if cfg.mode != 'open' or not cfg.console_password:
        try:
            path.unlink()
        except OSError:
            pass
        return None
    cfg.pid_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(cfg.console_password + '\n')
    from umm.core.private import make_private
    make_private(path)
    return str(path)


def export_mode(cfg: 'Config') -> None:
    """Tell what runumm starts the mode, through the environment: the web
    console is started by the supervisor from supervisor.conf, so it reads
    UMM_RESTRICTED_MODE and UMM_CONSOLE_PASSWORD_FILE (its --mode / --password-file
    defaults) rather than needing them in every supervisor.conf."""
    os.environ[MODE_VAR] = cfg.mode.upper()
    os.environ['UMM_NODE'] = node_name(cfg)     # umm_cmd's 'from' (NAME@NODE)
    # the confs in use: the console lists the agents that are not running
    # and keeps capabilities in their .pids
    os.environ['UMM_CONFIG'] = str(cfg.config_files[0].resolve())
    if len(cfg.config_files) > 1:
        os.environ['UMM_LOCAL_CONF'] = str(cfg.config_files[1].resolve())
    else:
        os.environ.pop('UMM_LOCAL_CONF', None)
    pw_file = _console_password_file(cfg)
    if pw_file:
        os.environ['UMM_CONSOLE_PASSWORD_FILE'] = pw_file
    else:
        os.environ.pop('UMM_CONSOLE_PASSWORD_FILE', None)


def _is_windows() -> bool:
    return sys.platform == 'win32'


MODE_VAR = 'UMM_RESTRICTED_MODE'


def _settle_mode(cfg: 'Config') -> None:
    """The mode and the settings whose defaults depend on it (design §11).

    The environment variable UMM_RESTRICTED_MODE says it: OPEN or RESTRICTED
    (any case).  Not set, or anything else, is RESTRICTED, on every system.
    gui_host, when not given, is 'all' in Open mode and 'localhost' in
    Restricted.
    """
    raw = os.environ.get(MODE_VAR, '').strip()
    value = raw.lower()
    if value not in ('open', 'restricted'):
        if raw:
            cfg.mode_note = (f"{MODE_VAR}={raw} is neither OPEN nor RESTRICTED: "
                             f"ignored")
        value = 'restricted'
    cfg.mode = value
    if not cfg.gui_host_set:
        cfg.gui_host = 'all' if cfg.mode == 'open' else 'localhost'


def _parse_bridge_env(key: str, value: str) -> Optional[dict]:
    """
    Parse a UMM_BRIDGE_<NAME> environment variable value.

    Formats accepted:
      host:port                             — defaults: mtype_a=11, mtype_b=11
      host:port,mtype_b=N                   — custom mtype on Router B
      host:port,mtype_a=N,mtype_b=N         — custom mtype on both routers
      router_b=host:port,mtype_b=N          — explicit key=value form

    mtype_a = mtype this bridge uses on Router A (local)
    mtype_b = mtype this bridge uses on Router B (remote)

    Returns a dict with keys: router_b, port_b, and optionally mtype_a, mtype_b.
    Returns None on parse error.
    """
    value = value.strip()
    result: dict = {}

    # Detect bare address form: first token has no '='
    # e.g. '192.168.64.3:5300' or '192.168.64.3:5300,mtype_b=11'
    parts = [p.strip() for p in value.split(',')]
    first = parts[0]
    if '=' not in first:
        # First token is bare host:port
        if ':' in first:
            host, _, port_str = first.rpartition(':')
            try:
                result['router_b'] = host.strip()
                result['port_b']   = int(port_str.strip())
            except ValueError:
                print(f"[WARN] {key}: port is not an integer in {first!r}")
                return None
        else:
            result['router_b'] = first
            result['port_b']   = 5300
        parts = parts[1:]   # remaining parts are key=value
    
    # Parse remaining key=value pairs
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if '=' not in part:
            print(f"[WARN] {key}: unexpected token {part!r} — expected key=value")
            return None
        k, _, v = part.partition('=')
        k, v = k.strip(), v.strip()
        if k == 'router_b':
            if ':' in v:
                host, _, port_str = v.rpartition(':')
                try:
                    result['router_b'] = host.strip()
                    result['port_b']   = int(port_str.strip())
                except ValueError:
                    print(f"[WARN] {key}: port not integer in {v!r}")
                    return None
            else:
                result['router_b'] = v
                result['port_b']   = 5300
        elif k in ('mtype_a', 'mtype_b'):
            try:
                result[k] = int(v)
            except ValueError:
                print(f"[WARN] {key}: {k} is not an integer in {v!r}")
                return None
        else:
            print(f"[WARN] {key}: unknown key {k!r} — expected router_b, mtype_a, mtype_b")
            return None

    if 'router_b' not in result:
        print(f"[WARN] {key}: no router address found — expected host:port")
        return None
    return result


# ── process management ────────────────────────────────────────────────────────

class ProcessManager:
    """Starts and stops agent processes."""

    def __init__(self, cfg: Config, debug: bool = False) -> None:
        self.cfg   = cfg
        self.debug = debug   # if True, appends --debug to every agent command
        cfg.pid_dir.mkdir(parents=True, exist_ok=True)
        cfg.log_dir.mkdir(parents=True, exist_ok=True)
        self._log_file = self._get_log_file()
        # Log version at startup
        try:
            sys.path.insert(0, str(Path(__file__).parent))
            from umm.core.messages import UMM_VERSION_STR
            self._log('umm_ctl', f"UMM Service Manager starting — {UMM_VERSION_STR}")
            self._log('umm_ctl', f"Config: {cfg.__class__.__module__}")
        except ImportError:
            self._log('umm_ctl', "UMM Service Manager starting")
        if debug:
            self._log('umm_ctl', "Debug mode ON — all agents will receive --debug")

    def _get_log_file(self) -> Path:
        """Get or create the log file for this session.

        A fresh timestamped file is created only when no 'current' pointer
        exists yet — i.e. the very first `start` of a new session.  Subsequent
        `start sorting`, `start ConveyorTimer` etc. append to the same file so
        that all agent output appears in one place.

        Use `logs reset` to explicitly rotate to a new file mid-session.
        The 'current' pointer is always written as an absolute path so it
        works correctly regardless of the working directory the caller used.
        """
        link = self.cfg.log_dir / 'current'
        if link.exists():
            try:
                existing = Path(link.read_text(encoding='utf-8').strip())
                # Only reuse if the file exists AND lives inside our log_dir.
                # A stale pointer from a different installation (different
                # base directory) is discarded so we don't inherit another
                # project's log file.
                log_dir_resolved = self.cfg.log_dir.resolve()
                if (existing.exists() and
                        existing.resolve().parent == log_dir_resolved):
                    return existing
            except Exception:
                pass
        # No valid current log — create a fresh one
        ts  = time.strftime('%Y%m%d_%H%M%S')
        log = (self.cfg.log_dir / f"umm_{ts}.log").resolve()
        log.touch()
        link.write_text(str(log), encoding='utf-8')
        return log

    def reset_log(self) -> Path:
        """Start a new log file immediately and return its path.

        Used by `./runumm logs reset` — lets operators open a clean log
        mid-session without restarting any agents.
        """
        self._log_file = self._get_log_file()
        self._log('umm_ctl', "Log reset by operator request")
        return self._log_file

    def _log(self, agent_name: str, message: str) -> None:
        ts = time.strftime('%Y-%m-%d %H:%M:%S')
        with open(self._log_file, 'a', encoding='utf-8') as f:
            f.write(f"{ts}  [{agent_name:<14}]  {message}\n")

    # Modules that are file paths (scripts), not python -m modules
    SCRIPT_MODULES = {
        'umm_gui.server',
    }

    # Modules that do NOT accept --name argument
    NO_NAME_ARG = {
        'umm_gui.server',
    }

    # Modules that do NOT accept --router / --port
    NO_ROUTER_ARG = {
        'umm.router',
        'umm_gui.server',   # uses --router and --port but different flag names
    }

    def _permissions_args(self, agent: AgentDef) -> List[str]:
        """['--permissions', FILE] for the router, writing the compiled rules
        from [permissions] into the pid directory; [] if nothing is restricted."""
        perms = self.cfg.permissions
        if self.cfg.mode == 'open' or perms is None \
                or not (perms.active or perms.protected) \
                or '--permissions' in agent.options:
            return []
        path = self.cfg.pid_dir / 'permissions'
        path.write_text(perms.compiled(), encoding='utf-8')
        return ['--permissions', str(path)]

    def _agent_port(self, agent: AgentDef) -> int:
        """An agent with an identity attaches on the authenticated port
        (in Restricted mode: Open mode has no identities)."""
        return self.cfg.auth_port if self._uses_identity(agent) else self.cfg.port

    def _uses_identity(self, agent: AgentDef) -> bool:
        return bool(agent.identity) and self.cfg.mode == 'restricted'

    def _identity_args(self, agent: AgentDef, cmd: List[str]) -> List[str]:
        if self._uses_identity(agent) and '--identity' not in cmd:
            return ['--identity', agent.identity]
        return []

    def mode_refusal(self, agent: AgentDef) -> Optional[str]:
        """Why this agent is not started in the current mode, or None."""
        if self.cfg.mode == 'open':
            if agent.module == 'umm.modules.link' and '--auth' in agent.options:
                return (f"{agent.display_name} is not started in Open mode: it is the "
                        f"authenticated port, and Open mode has no identities "
                        f"(UMM_RESTRICTED_MODE=RESTRICTED to use it)")
            if agent.module == 'umm.modules.keyservice':
                return (f"{agent.display_name} is not started in Open mode: the key "
                        f"service needs identities (UMM_RESTRICTED_MODE=RESTRICTED to use it)")
        return None

    def build_command(self, agent: AgentDef,
                      extra_args: Optional[List[str]] = None) -> List[str]:
        """Build the command list for an agent."""
        cfg = self.cfg
        mod = agent.module

        # ── Binary agent: module field is the executable path ──────────────
        # Resolve relative paths relative to the umm.conf directory.
        # If is_router=true, pass --port/--id/--host (same as the Python router).
        # Otherwise pass --router/--port/--name like any other agent.
        if agent.binary:
            exe = Path(mod)
            if not exe.is_absolute():
                exe = Path(__file__).parent / exe
            cmd = [str(exe)]
            if agent.is_router:
                cmd += ['--port', str(cfg.port),
                        '--id',   cfg.router_id]
                if cfg.bind and cfg.bind not in ('localhost', '127.0.0.1'):
                    cmd += ['--host', cfg.bind]
                if cfg.link_dir and '--link-dir' not in agent.options:
                    cmd += ['--link-dir', cfg.link_dir]
                cmd += self._permissions_args(agent)
            else:
                cmd += ['--router', cfg.router, '--port', str(cfg.port)]
                cmd += ['--name', agent.display_name]
                if agent.agent_type is not None:
                    cmd += ['--type', str(agent.agent_type)]
            cmd += agent.options
            if self.debug and '--debug' not in cmd:
                cmd += ['--debug']
            if extra_args:
                cmd += extra_args
            return cmd

        # GUI server is a script, not a -m module
        if mod == 'umm_gui.server':
            script = Path(__file__).parent / 'umm_gui' / 'server.py'
            cmd = [cfg.python, str(script)]
            cmd += ['--router', cfg.router,
                    '--port',   str(cfg.port)]
            # Only add --gui-port if not already in agent options
            if '--gui-port' not in agent.options:
                cmd += ['--gui-port', str(cfg.gui_port)]
            if '--gui-host' not in agent.options:
                cmd += ['--gui-host', cfg.gui_host]
            if '--auth-port' not in agent.options:
                cmd += ['--auth-port', str(cfg.auth_port)]
            if '--mode' not in agent.options:
                cmd += ['--mode', cfg.mode]
            pw_file = _console_password_file(cfg)
            if pw_file and '--password-file' not in agent.options:
                cmd += ['--password-file', pw_file]
            cmd += agent.options
            if extra_args:
                cmd += extra_args
            return cmd

        # Standard: python3 -m module (with the agent's own python, if it has one)
        cmd = [agent.python or cfg.python, '-m', mod]

        # Router gets --port, --id, and optionally --host
        if agent.is_router:
            cmd += ['--port', str(cfg.port),
                    '--id',   cfg.router_id]
            if cfg.bind and cfg.bind not in ('localhost', '127.0.0.1'):
                cmd += ['--host', cfg.bind]
            if cfg.link_dir and '--link-dir' not in agent.options:
                cmd += ['--link-dir', cfg.link_dir]
            cmd += self._permissions_args(agent)
        elif mod == 'umm.modules.bridge':
            # Bridge takes --router-a/--router-b instead of --router/--port.
            # Values come from three sources in increasing priority:
            #   1. [settings] router_b / port_b
            #   2. UMM_BRIDGE_<NAME> env var (attached to agent.bridge_env)
            #   3. options in [agent.bridge-*] (--mtype-b etc.)
            #   4. the command line: runumm start bridge-pi --router-b HOST[:PORT]

            # Start with config-file defaults
            b_router = cfg.router_b
            b_port   = cfg.port_b
            b_mtype_a: Optional[int] = None   # defaults to MType.BRIDGE (11) in bridge.py
            b_mtype_b: Optional[int] = None   # defaults to 111 in bridge.py

            # Layer env var values on top
            env = agent.bridge_env
            if env:
                b_router  = env.get('router_b', b_router)
                b_port    = env.get('port_b',   b_port)
                b_mtype_a = env.get('mtype_a',  b_mtype_a)
                b_mtype_b = env.get('mtype_b',  b_mtype_b)

            # Parse agent.options, then the command line, for explicit overrides
            remaining_opts: List[str] = []
            opts = list(agent.options) + list(extra_args or [])
            i = 0
            while i < len(opts):
                o = opts[i]
                if o == '--router-b' and i + 1 < len(opts):
                    addr = opts[i + 1]
                    if ':' in addr:
                        h, _, p = addr.rpartition(':')
                        b_router, b_port = h, int(p)
                    else:
                        b_router = addr
                    i += 2
                elif o == '--mtype-a' and i + 1 < len(opts):
                    b_mtype_a = int(opts[i + 1]); i += 2
                elif o == '--mtype-b' and i + 1 < len(opts):
                    b_mtype_b = int(opts[i + 1]); i += 2
                else:
                    remaining_opts.append(o); i += 1

            env_key = ('UMM_BRIDGE_' +
                       agent.name[len('bridge-'):].upper().replace('-', '_')
                       if agent.name.startswith('bridge-')
                       else agent.name.upper().replace('-', '_'))
            if not b_router:
                raise RuntimeError(
                    f"Bridge [{agent.name}]: router_b not set — "
                    f"give --router-b HOST[:PORT] on the command line or in its "
                    f"options, add router_b to [settings], or set {env_key}=host:port")

            # identity = NAME on a bridge: it attaches to this router on the
            # authenticated port, as NAME (the most this router trusts what
            # the bridge brings from the far side)
            router_a = f"{cfg.router}:{self._agent_port(agent)}"
            router_b = f"{b_router}:{b_port}"
            cmd += ['--router-a', router_a, '--router-b', router_b]
            if b_mtype_a is not None:
                cmd += ['--mtype-a', str(b_mtype_a)]
            if b_mtype_b is not None:
                cmd += ['--mtype-b', str(b_mtype_b)]
            cmd += remaining_opts
            # its configured name, so it attaches as NAME-A / NAME-B (startup_msg
            # lines are matched to an agent by this name)
            if '--name' not in cmd:
                cmd += ['--name', agent.display_name]
            if self._uses_identity(agent) and '--identity-a' not in cmd:
                cmd += ['--identity-a', agent.identity]
            # In Open mode a bridge may join anything; this router checks no
            # identities, so what the bridge brings from here counts as tier open
            if self.cfg.mode == 'open' and '--open-a' not in cmd:
                cmd += ['--open-a']
            if self.cfg.mode == 'restricted' and not cfg.open_bridges and '--identity-b' not in cmd:
                raise RuntimeError(
                    f"Bridge [{agent.name}]: with open_bridges = no a bridge must prove an "
                    f"identity to the far router (--identity-b NAME, with --router-b at "
                    f"its authenticated port), so it joins only Restricted systems.  To "
                    f"bridge to an Open system, remove open_bridges = no from [settings]: "
                    f"everything from it then counts as tier open.")
            if self.debug and '--debug' not in cmd:
                cmd += ['--debug']
            return cmd                  # the command line is in remaining_opts
        elif mod == 'umm.modules.supervisor':
            cmd += ['--router', cfg.router, '--port', str(self._agent_port(agent)),
                    '--gui-port', str(cfg.gui_port), '--gui-host', cfg.gui_host]
            # Resolve --config path relative to umm.conf directory
            for i, opt in enumerate(agent.options):
                if opt == '--config' and i + 1 < len(agent.options):
                    conf_path = Path(agent.options[i + 1])
                    if not conf_path.is_absolute():
                        conf_path = Path(__file__).parent / conf_path
                    cmd += ['--config', str(conf_path)]
                    cmd += agent.options[i + 2:]
                    break
            else:
                cmd += agent.options
            if '--name' not in cmd:
                cmd += ['--name', agent.display_name]
            # Nodes: it answers for this machine by name; where the router
            # is elsewhere it is a node's supervisor, not the main one
            if '--node' not in cmd:
                cmd += ['--node', node_name(cfg)]
            if '--node-only' not in cmd and not router_here(cfg):
                cmd += ['--node-only']
            # Agents' startup_msg lines, compiled for the supervisor to send
            # each time one of them attaches
            msgs = {a.display_name: a.lines_to_send for a in cfg.agents.values()
                    if a.startup_messages}
            if msgs and '--startup-messages' not in cmd:
                from umm.modules.onattach import compiled as _compiled
                cfg.pid_dir.mkdir(parents=True, exist_ok=True)
                path = cfg.pid_dir / 'startup-messages'
                path.write_text(_compiled(msgs), encoding='utf-8')
                cmd += ['--startup-messages', str(path)]
            # the files to read again on ReloadSettings (12,106)
            if cfg.config_files and '--umm-conf' not in cmd:
                cmd += ['--umm-conf', str(cfg.config_files[0])]
                if len(cfg.config_files) > 1:
                    cmd += ['--local-conf', str(cfg.config_files[1])]
            cmd += self._identity_args(agent, cmd)
            if extra_args:
                cmd += extra_args
            return cmd
        else:
            cmd += ['--router', cfg.router, '--port', str(self._agent_port(agent))]
            # A link plug-in relays through the router's link sockets
            if mod == 'umm.modules.link' and cfg.link_dir \
                    and '--link-dir' not in agent.options:
                cmd += ['--link-dir', cfg.link_dir]
            # The key service gets [keys], compiled into the pid directory
            if mod == 'umm.modules.keyservice' and '--grants' not in agent.options:
                from umm.modules.keyservice import compiled
                cfg.pid_dir.mkdir(parents=True, exist_ok=True)
                path = cfg.pid_dir / 'key-grants'
                path.write_text(compiled(cfg.key_grants or {}), encoding='utf-8')
                cmd += ['--grants', str(path)]

        # --name (most modules accept this)
        if mod not in self.NO_NAME_ARG:
            cmd += ['--name', agent.display_name]

        # --type (agent primary mtype) — only for modules that accept it
        TYPE_MODULES = {'umm.modules.timer', 'umm.modules.fsm',
                        'umm.modules.database'}
        if agent.agent_type is not None and mod in TYPE_MODULES:
            cmd += ['--type', str(agent.agent_type)]

        # Extra options from config
        cmd += agent.options
        cmd += self._identity_args(agent, cmd)

        # --debug: inject if global debug mode is on and not already present
        if self.debug and '--debug' not in cmd:
            cmd += ['--debug']

        # Extra args from the command line (passed after the agent name)
        if extra_args:
            cmd += extra_args

        return cmd

    def start_foreground(self, agent: AgentDef,
                         extra_args: Optional[List[str]] = None) -> None:
        """
        Start an agent in the foreground (replaces current process on Unix,
        runs as a child process on Windows since os.execvp is unreliable there).
        This never returns.

        Its pid goes in its pid file, as a background agent's does, so status
        shows it running (in the Manager too) and ``runumm stop NAME`` stops
        it.  On Unix exec keeps this process's pid; a stale file is removed
        by status once the agent has gone.
        """
        why = self.mode_refusal(agent)
        if why:
            err(why)
            sys.exit(1)
        cmd = self.build_command(agent, extra_args=extra_args)
        self._log(agent.display_name, f"Starting foreground: {' '.join(cmd)}")
        info(f"Starting {agent.display_name} in foreground...")
        info(f"Command: {' '.join(cmd)}")
        print()
        def note_pid(pid: int) -> None:
            if agent.pid_file:
                try:
                    agent.pid_file.parent.mkdir(parents=True, exist_ok=True)
                    agent.pid_file.write_text(str(pid), encoding='utf-8')
                    agent.forget_exit()
                    Path(str(agent.pid_file) + '.stop').unlink(missing_ok=True)
                except OSError:
                    pass
        if sys.platform == 'win32':
            import subprocess as _sp
            proc = _sp.Popen(cmd)
            note_pid(proc.pid)
            try:
                result = proc.wait()
            except KeyboardInterrupt:
                # Ctrl-C reaches both us and the child (shared console group).
                # Let the child run its own clean shutdown, then exit quietly
                # instead of dumping a KeyboardInterrupt traceback here.
                try:
                    result = proc.wait(timeout=10)
                except Exception:
                    result = 0
            try:
                agent.pid_file.unlink()
            except (OSError, AttributeError):
                pass
            sys.exit(result)
        else:
            note_pid(os.getpid())
            os.execvp(cmd[0], cmd)

    def start_by_terminal(self, agent: AgentDef, extra_args: Optional[List[str]] = None,
                          opener=subprocess.run, timeout: float = 30.0) -> bool:
        """Start AGENT by way of Terminal (start_from = terminal, on a Mac).

        macOS's Local Network privacy blocks an agent started from the UMM
        Manager from reaching other computers ("No route to host"), and
        cannot be told to allow it; one started from Terminal may.  So a
        script that runs 'runumm start NAME' is opened in Terminal: the agent
        runs in the background as usual, restarted by its launcher (which
        Terminal started too), and the window closes."""
        folder = Path(__file__).resolve().parent
        self.cfg.pid_dir.mkdir(parents=True, exist_ok=True)
        script = self.cfg.pid_dir / f"{agent.name}.start.command"
        argv = ['./runumm', *_global_args(), 'start', agent.name]
        if extra_args:
            argv += ['--', *extra_args]
        script.write_text("#!/bin/sh\n"
                          f"# Made by runumm: starts {agent.name} from Terminal "
                          f"(start_from = terminal).\n"
                          f"cd {shlex.quote(str(folder))} || exit 1\n"
                          f"{' '.join(shlex.quote(a) for a in argv)}\n"
                          "exit 0\n", encoding='utf-8')
        script.chmod(0o755)
        info(f"Starting {agent.display_name} from Terminal (start_from = terminal), "
             f"so that macOS lets it use the local network")
        self._log(agent.display_name, "Starting from Terminal (start_from = terminal)")
        try:
            opener(['open', '-a', 'Terminal', str(script)], check=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            err(f"Could not open Terminal to start {agent.display_name}: {exc}")
            return False
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if agent.status() == 'running':
                ok(f"{agent.display_name} started from Terminal (PID {agent.pid})")
                return True
            time.sleep(0.5)
        err(f"{agent.display_name} did not start from Terminal within {timeout:g} s: "
            f"see its Terminal window, or run {' '.join(argv)} there")
        return False

    def start(self, agent: AgentDef, wait: float = 1.0,
              extra_args: Optional[List[str]] = None) -> bool:
        """
        Start an agent as a background process.
        Returns True if started successfully.
        """
        if agent.status() == 'running':
            warn(f"{agent.display_name} is already running (PID {agent.pid})")
            return True
        lpid = agent.launcher_pid()
        if lpid:
            warn(f"{agent.display_name} is restarting (its launcher, PID {lpid}, "
                 f"will start it in {agent.restart_delay:g} s); "
                 f"'runumm stop {agent.name}' stops it")
            return True
        if from_terminal(agent):
            return self.start_by_terminal(agent, extra_args)

        # A router of ours is not running (checked above), so anything
        # answering on the port belongs to someone else — most often another
        # copy of UMM.  Say so instead of starting a router that cannot bind.
        if agent.is_router and self.check_router():
            err(f"Port {self.cfg.port} is already in use, so {agent.display_name} "
                f"cannot start.")
            _report_others(self.cfg, only_port=True)
            _, others = _split_by_owner(self.cfg, _list_umm_processes())
            folders = sorted({cwd for _, c, cwd in others
                              if cwd and _router_port_of(c) == self.cfg.port})
            if len(folders) == 1:
                runumm = 'runumm' if sys.platform == 'win32' else './runumm'
                info(f'Stop it with:  cd "{folders[0]}" && {runumm} stop')
                info("or give this one a different 'port' in umm.conf.")
            else:
                info("Stop that system, or give this one a different 'port' "
                     "in umm.conf.")
            return False

        why = self.mode_refusal(agent)
        if why:
            warn(why)
            return False

        cmd = self.build_command(agent, extra_args=extra_args)
        self._log(agent.display_name, f"Starting: {' '.join(cmd)}")
        agent.forget_exit()             # a new run: the last one's exit is history

        log_file = self._log_file
        name     = agent.display_name

        # Python launcher: starts real process, writes its PID (and its own,
        # in <pid file>.launcher, so runumm can find it between restarts), pipes output,
        # and restarts it as the agent's 'restart' setting says (always, or
        # on-failure: a non-zero exit or a signal), restart_delay seconds
        # later.  'runumm stop' leaves <pid file>.stop first, so an agent it
        # stops stays stopped.  Five restarts within a minute and it gives up.
        # An exit nobody asked for is recorded in <pid file>.exit (code, time,
        # restarts, gave_up), which status shows: failed, or finished.
        launcher = [
            self.cfg.python, '-c',
            f'''
import subprocess, sys, os
pid_file = sys.argv[1]
policy   = sys.argv[2]
delay    = float(sys.argv[3])
args     = sys.argv[4:]
stop_file = pid_file + ".stop"
launcher_file = pid_file + ".launcher"
exit_file = pid_file + ".exit"
import time, atexit, json
with open(launcher_file, "w", encoding="utf-8") as f:
    f.write(str(os.getpid()))
def _forget():
    try:
        with open(launcher_file, encoding="utf-8") as f:
            mine = f.read().strip() == str(os.getpid())
        if mine:
            os.remove(launcher_file)
    except OSError:
        pass
atexit.register(_forget)
def log(text):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    with open({str(log_file)!r}, "a", encoding="utf-8", errors="replace") as lf:
        lf.write(f"{{ts}}  [{name:<14}]  {{text}}\\n")
def stopped():
    if os.path.exists(stop_file):
        try:
            os.remove(stop_file)
        except OSError:
            pass
        return True
    return False
def record(code, gave_up=False):
    try:
        with open(exit_file, "w", encoding="utf-8") as f:
            json.dump({{"code": code, "time": time.time(), "restarts": total,
                       "gave_up": gave_up}}, f)
    except OSError:
        pass
stopped()
restarts = []
total = 0
while True:
    # no input: what started the launcher (a Terminal window, say) may be
    # gone by the time it restarts the agent, and Python cannot start with
    # a closed stdin ("init_sys_streams: Bad file descriptor")
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    with open(pid_file, "w", encoding='utf-8') as f:
        f.write(str(proc.pid))
    for line in proc.stdout:
        log(line.decode("utf-8", errors="replace").rstrip())
    code = proc.wait()
    if stopped():
        break
    record(code)
    if policy == "never" or (policy == "on-failure" and code == 0):
        break
    now = time.time()
    restarts = [t for t in restarts if now - t < 60]
    if len(restarts) >= 5:
        log(f"[runumm] Exited (code {{code}}) after 5 restarts in a minute: not restarting")
        record(code, True)
        break
    restarts.append(now)
    total += 1
    log(f"[runumm] Exited (code {{code}}): restarting in {{delay:g}} s (restart = {{policy}})")
    time.sleep(delay)
    if stopped():
        break
''',
            str(agent.pid_file), agent.restart or 'never', str(agent.restart_delay),
        ] + cmd

        # Detach the background agent from the console process group on Windows
        # so a later Ctrl-C in a foreground tool sharing the console does not
        # take it down.
        popen_kw = {}
        if sys.platform == 'win32':
            popen_kw['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            # a session of its own, as the supervisor gives its services: else
            # the router and the supervisor end with whatever started them (a
            # terminal closing, the Manager that ran runumm start), leaving
            # the services running with no router
            popen_kw['start_new_session'] = True

        # Run every agent from the project folder.  Relative paths in the
        # config then mean the same thing whatever directory runumm was typed
        # in, and the folder marks the process as this installation's when
        # stop and killall later decide what to clean up.
        proc = subprocess.Popen(
            launcher,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=str(Path(__file__).resolve().parent),
            **popen_kw,
        )

        # Wait for pid file
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if agent.pid_file.exists() and agent.pid_file.stat().st_size > 0:
                break
            time.sleep(0.1)

        if not agent.pid_file.exists():
            err(f"{agent.display_name} failed to start — check log: {log_file}")
            return False

        time.sleep(wait)

        if agent.status() == 'running':
            ok(f"{agent.display_name} started (PID {agent.pid})")
            self._log(agent.display_name, f"Started OK (PID {agent.pid})")
            return True
        elif agent.state()['state'] == 'finished':
            # a one-shot agent (a database setup, say) that did its job and
            # ended with code 0: done, not a failure
            ok(f"{agent.display_name} ran and finished")
            self._log(agent.display_name, "Finished (exit code 0)")
            return True
        else:
            err(f"{agent.display_name} exited immediately — check log: {log_file}")
            self._log(agent.display_name, "Exited immediately after start")
            return False

    def stop(self, agent: AgentDef) -> bool:
        """Stop a running agent. Returns True if stopped."""
        # Tell its launcher this is a stop, not a failure to restart from
        # (even if it is between restarts and so not running just now).
        if agent.pid_file:
            try:
                Path(str(agent.pid_file) + '.stop').write_text('stop', encoding='utf-8')
            except OSError:
                pass
        known_launcher = agent.launcher_pid()
        agent.forget_exit()             # stopped on purpose: not a failure
        if agent.status() != 'running':
            if known_launcher:
                _proc_terminate(known_launcher)
                self._log(agent.display_name,
                          f"Stopped while restarting (launcher PID {known_launcher})")
                ok(f"{agent.display_name} stopped (it was between restarts)")
                return True
            warn(f"{agent.display_name} is not running")
            return True

        pid = agent.pid
        try:
            # Also kill the launcher wrapper (the -c "import subprocess..." parent
            # process that tails the log). Its PID is the child's PPID.
            # We verify it is actually a launcher before killing it.
            launcher_pid = known_launcher or _get_ppid(pid)

            # Note what this agent has started (the supervisor's timer, web
            # console, plugins ...).  The supervisor stops them itself on
            # SIGTERM; anything still alive afterwards is stopped below, so
            # stopping an agent never leaves its children behind.
            children = _descendants(pid)

            _proc_terminate(pid)
            # Wait for clean exit (the supervisor needs a few seconds to stop
            # its own agents first)
            deadline = time.time() + 8.0
            while time.time() < deadline:
                if not _proc_is_running(pid):
                    break
                time.sleep(0.2)
            else:
                # Force kill
                _proc_kill(pid)

            leftovers = [c for c in children if _proc_is_running(c)]
            for child in leftovers:
                try:
                    _proc_terminate(child)
                except Exception:
                    pass
            deadline = time.time() + 3.0
            while time.time() < deadline and any(_proc_is_running(c) for c in leftovers):
                time.sleep(0.2)
            for child in leftovers:
                if _proc_is_running(child):
                    try:
                        _proc_kill(child)
                    except Exception:
                        pass

            # Kill launcher if it is still alive and looks like our wrapper
            if launcher_pid and launcher_pid > 1 and _proc_is_running(launcher_pid):
                if _is_launcher_process(launcher_pid):
                    _proc_terminate(launcher_pid)

            agent.pid_file.unlink() if agent.pid_file.exists() else None
            self._log(agent.display_name, f"Stopped (PID {pid})")
            ok(f"{agent.display_name} stopped (PID {pid})")
            return True

        except Exception as exc:
            err(f"Failed to stop {agent.display_name}: {exc}")
            return False

    def check_router(self) -> bool:
        """Return True if router port is reachable."""
        return _port_open(self.cfg.router, self.cfg.port)


# ── commands ──────────────────────────────────────────────────────────────────

def resolve_target(cfg: Config, target: Optional[str]) -> List[AgentDef]:
    """
    Resolve a target string to a list of agents.

    target=None   → all non-manual agents
    target='all'  → all agents including manual
    target='core' → agents in 'core' group
    target='ConveyorTimer' or 'conveyor-timer' → that specific agent
    """
    if target is None:
        return cfg.get_auto()

    if target == 'all':
        return cfg._order(list(cfg.agents.values()))

    # Group name?
    agents_in_group = cfg.get_group(target)
    if agents_in_group:
        return agents_in_group

    # Agent name (config key or display name)?
    for agent in cfg.agents.values():
        if (agent.name == target or
                agent.display_name.lower() == target.lower()):
            return [agent]

    err(f"Unknown target: {target!r}")
    info(f"Known agents:  {', '.join(cfg.agents.keys())}")
    info(f"Known groups:  {', '.join(_all_groups(cfg))}")
    return []


def _roll_logs(cfg: Config) -> None:
    """Move existing log files into logs/backup/ before starting fresh."""
    log_dir    = cfg.log_dir
    backup_dir = log_dir / 'backup'
    if not log_dir.exists():
        return
    logs = list(log_dir.glob('umm_*.log'))
    if not logs:
        return
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime('%Y%m%d_%H%M%S')
    for log in logs:
        dest = backup_dir / f"{log.stem}_{ts}{log.suffix}"
        try:
            log.rename(dest)
        except Exception as exc:
            print(f"[WARN] Could not roll log {log.name}: {exc}")
    # Remove the 'current' symlink so a fresh one is created on next start
    link = log_dir / 'current'
    if link.is_symlink():
        link.unlink()


def _send_startup_messages(cfg: Config, group_name: str) -> bool:
    """Send any startup_msg entries defined in [group.<group_name>].

    Each startup_msg value is a line in the same syntax as the Send tool's
    interactive mode:

        mtype subtype [TLV spec]          — plain message
        timer interval -> mtype subtype   — schedule a timer
        wait 2.0                          — pause between messages

    Examples in umm.conf::

        [group.tank]
        startup_delay = 1.0
        startup_msg   = 5001,101 Bool false
        startup_msg_2 = timer 10.0 -> 5000 201 Float 50.0
        startup_msg_3 = wait 0.5
        startup_msg_4 = 5000,202 Int 42
    """
    gdef = cfg.groups.get(group_name)
    if not gdef or not gdef.startup_messages:
        return False
    if gdef.startup_delay > 0 and cfg.get_group(group_name):
        time.sleep(gdef.startup_delay)       # let the group's agents subscribe
    return _send_lines(cfg, group_name, [m.raw_line for m in gdef.startup_messages], 'Startup')


def _all_groups(cfg: Config) -> List[str]:
    """Every group name: those agents belong to and [group.NAME] sections
    (a group of messages only has no agents)."""
    return sorted({g for a in cfg.agents.values() for g in a.groups} | set(cfg.groups))


def _message_group(cfg: Config, name: Optional[str]) -> Optional['GroupDef']:
    """The [group.NAME] section if NAME is a group of messages only: no
    agent is in it, so starting it sends its startup_msg lines and nothing
    else."""
    if not name or name not in cfg.groups or cfg.get_group(name):
        return None
    for agent in cfg.agents.values():
        if agent.name == name or agent.display_name.lower() == name.lower():
            return None
    return cfg.groups[name]


def _cancel_line(line: str) -> Optional[str]:
    """The RelayCancel that undoes a RelayRequest or RelayReplace line, else None."""
    m = re.match(r'\s*(Relay|21)\s*,\s*(RelayRequest|RelayReplace|101|107)\b', line)
    if not m:
        return None
    sub = '103' if m.group(2).isdigit() else 'RelayCancel'
    return f"{m.group(1)},{sub}" + line[m.end():]


def _send_lines(cfg: Config, group_name: str, lines: List[str], label: str) -> bool:
    """Send lines in the send tool's syntax from a short-lived agent.  False
    if it could not reach the router."""

    try:
        from umm.agent import UMMAgent, UMMConnectionError
        from umm.tools.send import _handle_line, _setup_names
    except ImportError as exc:
        warn(f"Cannot send startup messages — UMM not importable: {exc}")
        return False

    try:
        agent = UMMAgent(host=cfg.router, port=cfg.port,
                         process_name='umm_ctl-startup')
        if not agent.connect():
            warn(f"Could not connect to router — startup messages for "
                 f"group '{group_name}' not sent")
            return False
    except UMMConnectionError as exc:
        warn(f"Could not connect to router: {exc} — startup messages not sent")
        return False

    _setup_names(agent)                  # names, as in the send tool (Relay,RelayRequest)
    for line in lines:
        try:
            _handle_line(agent, line)
            info(f"{label}: {line}")
        except Exception as exc:
            warn(f"{label} message failed ({line!r}): {exc}")

    agent.disconnect()
    return True


RELAY_MODULE = 'umm.modules.relay'


def _relay_answers(cfg: Config, wait: float = 3.0) -> bool:
    """Whether a relay agent, on this machine or another on the same router,
    answers a Status request (21,104 -> 21,105)."""
    import threading
    try:
        from umm.agent import UMMAgent
        agent = UMMAgent(host=cfg.router, port=cfg.port, process_name='umm_ctl-relay')
        if not agent.connect():
            return False
        heard = threading.Event()
        try:
            agent.register(21, 105, lambda m: heard.set())
            time.sleep(0.2)
            until = time.monotonic() + wait
            while not heard.is_set() and time.monotonic() < until:
                agent.send(21, 104, [])      # again: it may only just be starting
                heard.wait(1)
        finally:
            agent.disconnect()
        return heard.is_set()
    except Exception as exc:
        warn(f"Could not ask for the relay agent: {exc}")
        return False


def _running_pids(cfg: Config, relays: bool) -> Dict[str, int]:
    """The pids of this copy's router and, if asked, its relay agents: what a
    group of messages needs to go on running for it to stay on."""
    return {a.name: a.pid for a in cfg.agents.values()
            if (a.is_router or (relays and a.module == RELAY_MODULE))
            and a.status() == 'running'}


def _groups_on(cfg: Config) -> dict:
    try:
        data = json.loads((cfg.pid_dir / 'message-groups.json').read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _set_group_on(cfg: Config, name: str, on: bool) -> None:
    """Note that a group of messages only was started, or stopped, here."""
    data = _groups_on(cfg)
    if on:
        data[name] = _running_pids(cfg, cfg.groups[name].uses_relay())
    elif data.pop(name, None) is None:
        return
    try:
        cfg.pid_dir.mkdir(parents=True, exist_ok=True)
        (cfg.pid_dir / 'message-groups.json').write_text(json.dumps(data), encoding='utf-8')
    except OSError as exc:
        warn(f"Could not note that '{name}' is {'on' if on else 'off'}: {exc}")


def _group_is_on(cfg: Config, name: str) -> bool:
    """Whether a group of messages only is on: started here and not stopped,
    with the router and relay it was sent to still running.  A relay that
    stops forgets its rules, even if it is started again."""
    pids = _groups_on(cfg).get(name)
    if not isinstance(pids, dict):
        return False
    for agent, pid in pids.items():
        a = cfg.agents.get(agent)
        if a is None or a.status() != 'running' or a.pid != pid:
            return False
    return _port_open(cfg.router, cfg.port)


def _reload_settings(cfg: Config) -> None:
    """Ask a running supervisor to read umm.conf and umm.local.conf again
    (ReloadSettings, 12,106).  Quiet when there is no supervisor to ask."""
    sup = cfg.agents.get('supervisor')
    if sup is None or sup.status() != 'running':
        return
    try:
        from umm.agent import UMMAgent
        import threading
        agent = UMMAgent(host=cfg.router, port=cfg.port, process_name='umm_ctl-reload')
        if not agent.connect():
            return
        done = threading.Event()
        try:
            agent.register(12, 107, lambda m: done.set())
            time.sleep(0.2)
            # this machine's supervisor, by node name: on a node the main
            # supervisor (on the same router) is not the one to read again
            from umm.core.tlv import TLV, TLV_STRING
            agent.send(12, 106, [TLV(type_id=TLV_STRING,
                                     value=node_name(cfg).encode() + b'\x00')])
            done.wait(5)                 # read before the agent attaches
        finally:
            agent.disconnect()
    except Exception as exc:
        warn(f"The supervisor was not asked to read the settings again: {exc}")


def from_terminal(agent: AgentDef, system: str = sys.platform, env=os.environ) -> bool:
    """Whether AGENT is to be started by way of Terminal: start_from =
    terminal, on a Mac, by a runumm not already running in a terminal app
    (TERM_PROGRAM is set in Terminal, iTerm and the like)."""
    return agent.start_from == 'terminal' and system == 'darwin' and not env.get('TERM_PROGRAM')


def _global_args(argv: Optional[List[str]] = None) -> List[str]:
    """The options this runumm was given that say which configuration and
    machine it uses (--config, --local-conf, --no-local-conf, --node), to
    pass on to another runumm."""
    argv = sys.argv[1:] if argv is None else argv
    out: List[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ('--config', '--local-conf', '--node') and i + 1 < len(argv):
            out += [a, argv[i + 1]]
            i += 2
            continue
        if a == '--no-local-conf' or a.startswith(('--config=', '--local-conf=', '--node=')):
            out.append(a)
        i += 1
    return out


def cmd_start(cfg: Config, target: Optional[str], pm: ProcessManager,
              extra_args: Optional[List[str]] = None,
              ask_if_running: bool = True, missing: bool = False,
              here: bool = False, only: Optional[set] = None) -> None:
    """only: with missing, just those of these names.
    missing: start the default agents that are not running, and stop
    nothing (what a node's supervisor runs for NodeStart with no name).
    here: on the main node, do not ask the other nodes to start theirs."""
    if cfg.mode_error:
        err(cfg.mode_error)
        return
    if missing and target is not None:
        err("--missing starts the default agents that are not running: give no "
            "agent or group with it")
        return
    if missing:
        ask_if_running = False
    mgroup = _message_group(cfg, target)
    if mgroup is not None:
        # A group of messages only: send them, if UMM is running to hear them
        if not mgroup.startup_messages:
            err(f"Group '{target}' has no agents and no startup messages ([startup.{target}])")
            return
        if not pm.check_router():
            err(f"UMM is not running: start it first ('runumm start'), "
                f"then 'runumm start {target}'")
            return
        if mgroup.uses_relay() and not _relay_answers(cfg):
            relay = next((a.name for a in cfg.agents.values() if a.module == RELAY_MODULE), None)
            err(f"'{target}' was not started: its rules are kept by the relay agent, "
                f"which is not running.")
            info(f"Start {relay or 'a relay agent'} first"
                 + (f" ('runumm start {relay}')" if relay else '')
                 + f", then start {target} again")
            return
        head(f"Sending {target}")
        print()
        if _send_startup_messages(cfg, target) and mgroup.stop_lines():
            _set_group_on(cfg, target, True)     # with nothing to undo, it is not on or off
        print()
        return

    agents = resolve_target(cfg, target)
    if only is not None:
        agents = [a for a in agents if a.name in only]
    if not agents:
        return

    # Starting the whole system while this copy is already running would
    # restart it: ask first (restart and cleanstart don't ask)
    if target is None and ask_if_running:
        ours, _ = _split_by_owner(cfg, _list_umm_processes())
        if ours and not pm.check_router():
            # no router: what is left (the supervisor's services, say, after
            # the router and supervisor were ended) is no running UMM, and
            # the start below clears it
            n = len(ours)
            info(f"Clearing {n} process{'es' if n != 1 else ''} left from an earlier run "
                 f"(the router is not running)")
            ours = []
        if ours:
            n = len(ours)
            info(f"UMM is already running here: {n} process{'es' if n != 1 else ''}, "
                 f"router port {cfg.port}.")
            restart = False
            if sys.stdin.isatty():
                try:
                    restart = input("  Restart it? [y/N] ").strip().lower().startswith('y')
                except (EOFError, KeyboardInterrupt):
                    print()
            if not restart:
                info("Left running. './runumm restart' restarts it, './runumm status' "
                     "shows it, and './runumm start <agent or group>' adds to it.")
                return

    # Full stack start (no specific target): kill stale processes and roll logs
    # (not with --missing, which adds to what runs)
    if target is None and not missing:
        # Other UMM systems are only worth a mention if they hold our port,
        # and the router start reports that itself.
        cmd_killall(cfg, quiet=True, report=False)
        _roll_logs(cfg)
        time.sleep(0.5)

    # Extra args only make sense for a single named agent
    if extra_args and len(agents) > 1:
        warn(f"Extra arguments {extra_args} ignored when starting a group — "
             f"target a single agent to pass extra arguments")
        extra_args = None

    # What they need that this machine lacks: said, and installed as
    # auto_install says, before anything starts
    node = not router_here(cfg)
    _check_needs(cfg, [a for a in agents
                       if not (a.is_manual and target is None)
                       and not (a.is_router and node)
                       and a.status() != 'running'], target)

    head(f"Starting {target or ('the default agents not running' if missing else 'default stack')}")
    print()

    # A running supervisor reads the settings again first, so startup_msg
    # lines changed in umm.local.conf since it started are the ones sent
    if target is not None and any(a.startup_messages for a in agents) \
            and not any(a.name == 'supervisor' for a in agents):
        _reload_settings(cfg)

    node = not router_here(cfg)
    # A terminal (foreground) agent takes over this terminal, so only one
    # named by itself runs: in a group it is left for its own terminal
    alone = target not in (None, 'all') and not cfg.get_group(target)
    in_terminal = []
    for agent in agents:
        if agent.is_manual and target is None:
            continue   # skip manual agents unless explicitly targeted
        if agent.foreground and not alone:
            if target is not None:
                in_terminal.append(agent.name)
            continue
        if missing and agent.status() == 'running':
            continue
        if agent.is_router and node:
            # A node: the router is the main node's, elsewhere
            info(f"Not starting a router here: this machine uses the one at "
                 f"{cfg.router}:{cfg.port}")
            continue

        # Check dependency
        dep = agent.dependency
        if dep and dep in cfg.agents:
            dep_agent = cfg.agents[dep]
            if dep_agent.is_router and dep_agent.status() != 'running' \
                    and not router_here(cfg):
                # A node: its agents use the main node's router, elsewhere
                if pm.check_router():
                    info(f"{agent.display_name}: using the router at "
                         f"{cfg.router}:{cfg.port} (not started here)")
                    dep = None
                else:
                    msg = f"No router answers at {cfg.router}:{cfg.port}"
                    if agent.required:
                        err(f"{msg} — aborting")
                        return
                    warn(f"{msg} — skipping {agent.display_name}")
                    continue
            if dep and dep_agent.status() != 'running':
                # Try to start the dependency first
                info(f"{agent.display_name} depends on {dep_agent.display_name} — starting dependency first")
                if not pm.start(dep_agent):
                    if agent.required:
                        err(f"Required dependency {dep} failed — aborting")
                        return
                    warn(f"Dependency {dep} failed — skipping {agent.display_name}")
                    continue

        # Special delay after router
        wait = 1.0 if agent.module == 'umm.router' else 0.5

        # Foreground agents run in the terminal: only one named by itself
        try:
            if agent.foreground:
                pm.start_foreground(agent, extra_args=extra_args)   # exec — never returns
                return
            success = pm.start(agent, wait=wait, extra_args=extra_args)
        except RuntimeError as exc:           # a configuration problem, e.g. no router_b
            err(str(exc))
            success = False
        if not success and agent.required:
            err(f"Required agent {agent.display_name} failed — aborting startup")
            return

    if in_terminal:
        info(f"Not started here, as each runs in a terminal of its own: "
             f"{', '.join(in_terminal)}. Start one with "
             f"'./runumm start {in_terminal[0]}' in another terminal, or "
             f"Open in Terminal in the UMM Manager.")

    # Send any startup messages defined for this group
    if target and target in cfg.groups:
        _send_startup_messages(cfg, target)

    # The main node's whole-system start asks the other nodes to start theirs
    if target is None and not missing and not here and router_here(cfg):
        _start_other_nodes(cfg)

    print()
    info(f"Log: {pm._log_file}")
    info("Status:  runumm status")
    info("Logs:    runumm logs")
    info("Stop:    runumm stop")
    print()


def _start_other_nodes(cfg: Config) -> None:
    """Ask each other machine whose supervisor answers on this router to
    start its own default agents, from its own configuration (runumm
    start --missing there).  A machine whose supervisor is not running is
    not reached: start it there."""
    from umm import nodes
    host = 'localhost' if _local_address(cfg.router) else cfg.router
    try:
        results = nodes.start_nodes(host, cfg.port, node_name(cfg))
    except Exception as exc:
        warn(f"Could not ask the other machines to start: {exc}")
        return
    if not results:
        return
    print()
    head("Other machines on this router")
    for r in results:
        last = [l for l in (r['text'] or '').splitlines() if l.strip()]
        if r['code'] == 0:
            started = [l for l in last if '[OK]' in l]
            ok(f"{r['node']}: " + (f"{len(started)} agent{'s' if len(started) != 1 else ''} "
                                  f"started" if started else "its agents were already running"))
        elif r['code'] is None:
            warn(f"{r['node']}: no answer ({r['text'] or 'timed out'})")
        else:
            warn(f"{r['node']}: " + (last[-1] if last else f"runumm ended with code {r['code']}"))
    _warn_releases(results)


def _warn_releases(found: List[dict]) -> None:
    """Warn about each machine on another UMM release than this one:
    modules and options can differ between releases."""
    from umm import nodes
    mine = _release().get('release') or ''
    for node, rel in nodes.other_releases(found, mine):
        warn(f"{node} has UMM {rel}, this machine {mine}: update one of them "
             f"(modules and options can differ between releases)")


def _send_stop_lines(cfg: Config, gdef: 'GroupDef', pm: 'ProcessManager') -> bool:
    """Send a group's stop_msg lines and relay cancels.  False if it has
    some but UMM is not running to hear them."""
    lines = gdef.stop_lines()
    if not lines:
        return True
    if not pm.check_router():
        info("UMM is not running, so there is nothing to clean up")
        return False
    _send_lines(cfg, gdef.name, lines, 'Stop')
    return True


def cmd_stop(cfg: Config, target: Optional[str], pm: ProcessManager) -> None:
    mgroup = _message_group(cfg, target)
    if mgroup is not None:
        # A group of messages only has no processes: stopping it is its
        # stop_msg lines and the cancels of the relays it made.
        head(f"Stopping {target}")
        print()
        if not mgroup.stop_lines():
            info(f"'{target}' sends messages only, and has nothing to undo: "
                 f"no stop_msg lines and no relays")
        else:
            _send_stop_lines(cfg, mgroup, pm)
        _set_group_on(cfg, target, False)
        print()
        return

    # With no target, everything this copy started — the manual agents too
    # (a bridge started by name, say), not just the ones `start` starts.
    agents = resolve_target(cfg, 'all' if target is None else target)
    if not agents:
        return

    head(f"Stopping {target or 'all agents'}")
    print()

    # A group's clean-up goes first, while its agents can still act on it
    # (a switch turning its lights off, say).  Not on a full stop: the
    # relay and everything else are going too.
    if target and target in cfg.groups:
        _send_stop_lines(cfg, cfg.groups[target], pm)

    # Stop any supervisor first — whether stopping everything or a group that
    # contains it — so it cannot restart agents we are about to stop.
    # Stopping it also stops the agents it started.
    supervisors = [a for a in agents if a.module == 'umm.modules.supervisor']
    for sup in supervisors:
        if sup.status() == 'running':
            pm.stop(sup)

    # Stop remaining agents in reverse dependency order
    for agent in reversed(agents):
        if agent in supervisors:
            continue   # already handled above
        if agent.status() == 'running':
            pm.stop(agent)

    # Stopping is also how a failure is acknowledged: those stopped (or
    # already down) show as stopped, not failed, from now on (the log keeps why)
    for agent in agents:
        if agent.status() != 'running':
            agent.forget_exit()

    # When stopping everything, also clear up anything of ours that the PID
    # files no longer track (left over from a crash, say).  Only this
    # installation's processes are touched; other UMM systems keep running.
    if target is None:
        cmd_killall(cfg, quiet=True)
        link = cfg.log_dir / 'current'
        if link.exists():
            link.unlink()

    print()


def cmd_restart(cfg: Config, target: Optional[str], pm: ProcessManager,
                here: bool = False) -> None:
    cmd_stop(cfg, target, pm)
    time.sleep(1)
    cmd_start(cfg, target, pm, ask_if_running=False, here=here)


def cmd_status(cfg: Config, target: Optional[str]) -> None:
    agents = resolve_target(cfg, target) if target else list(cfg.agents.values())
    if not agents:
        return

    head("UMM Agent Status")
    try:
        from umm.core.messages import UMM_VERSION_STR
        print(f"  {CYAN}{UMM_VERSION_STR}{RESET}")
    except ImportError:
        pass
    print()

    # System summary line
    router_agent = cfg.agents.get('router')
    router_st = router_agent.status() if router_agent else 'stopped'
    router_col = GREEN if router_st == 'running' else RED
    print(f"  Router:   {router_col}{cfg.router}:{cfg.port}{RESET}   "
          f"GUI: {cfg.gui_port}   "
          f"ID: {cfg.router_id}")
    if len(cfg.config_files) > 1:
        print(f"  Config:   {_config_line(cfg)}")
    for line in _mode_lines(cfg):
        print(f"  {line}")

    # Bridge summary
    bridge_agents = [a for a in cfg.agents.values()
                     if a.module == 'umm.modules.bridge'
                     and (a.name != OTHER or cfg.surveillance_other)]
    if bridge_agents:
        for b in bridge_agents:
            bst  = b.status()
            bcol = GREEN if bst == 'running' else RED
            rb   = _bridge_target(cfg, b) or f"{YELLOW}router_b not set{RESET}"
            print(f"  Bridge:   {bcol}{b.display_name}{RESET}  →  {rb}  "
                  f"[{bcol}{bst}{RESET}]")
    print()

    # Group by group membership for display
    shown: Set[str] = set()
    groups: Dict[str, List[AgentDef]] = {}
    ungrouped: List[AgentDef] = []

    for agent in agents:
        if agent.groups:
            for g in agent.groups:
                groups.setdefault(g, []).append(agent)
        else:
            ungrouped.append(agent)

    def show_agent(agent: AgentDef) -> None:
        if agent.name in shown:
            return
        shown.add(agent.name)
        stt = agent.state()
        st = stt['state']
        pid_str = f"PID {stt['pid']}" if st == 'running' else '       '
        colour = {'running': GREEN, 'restarting': YELLOW, 'failed': RED}.get(st, '')
        st_str  = f"{colour}{st:<7}{RESET}"
        mt_str  = f"  mtype={agent.agent_type}" if agent.agent_type else ''
        manual  = "  [manual]" if agent.is_manual else ''
        print(f"  {agent.display_name:<22} {st_str}  {pid_str}  {agent.module}{mt_str}{manual}")
        why = _exit_text(stt['exit'])
        if why:
            print(f"  {'':<22} {colour}{'last: ' if st == 'running' else ''}{why}{RESET}")

    for group_name, group_agents in sorted(groups.items()):
        print(f"  {CYAN}── {group_name} ──{RESET}")
        for agent in group_agents:
            show_agent(agent)
        if group_name == 'core' and not target:
            # the timer, type directory and console, which the supervisor starts
            for sv in supervisor_services(cfg):
                st = sv['state']
                colour = GREEN if st == 'running' else ''
                pid_str = f"PID {sv['pid']}" if st == 'running' else '       '
                mt_str = f"  mtype={sv['mtype']}" if sv['mtype'] else ''
                print(f"  {sv['display_name']:<22} {colour}{st:<7}{RESET}  {pid_str}  "
                      f"{sv['module']}{mt_str}  [by the supervisor]")
        print()

    if ungrouped:
        print(f"  {CYAN}── ungrouped ──{RESET}")
        for agent in ungrouped:
            show_agent(agent)
        print()


def _exit_text(rec: Optional[dict]) -> str:
    """'exit 1 at 22:41:07, gave up after 5 restarts' from a launcher's record."""
    if not rec:
        return ''
    code = rec.get('code')
    if isinstance(code, int) and code < 0:
        try:
            what = f"killed by {signal.Signals(-code).name}"
        except ValueError:
            what = f"killed by signal {-code}"
    else:
        what = f"exit {code}"
    try:
        when = time.strftime('%H:%M:%S', time.localtime(float(rec.get('time'))))
        what += f" at {when}"
    except (TypeError, ValueError):
        pass
    n = rec.get('restarts') or 0
    if rec.get('gave_up'):
        what += f", gave up after {n} restarts in a minute"
    elif n:
        what += f", restarted {n} time{'s' if n != 1 else ''}"
    return what


# ── --json: the same information as data, for the Manager and scripts ────────

def _release() -> dict:
    try:
        from umm.core.messages import UMM_RELEASE, UMM_VERSION_STR
        return {'release': UMM_RELEASE, 'version': UMM_VERSION_STR.strip()}
    except ImportError:
        return {'release': None, 'version': None}


def _agent_data(agent: AgentDef, with_state: bool = True) -> dict:
    d = {'name': agent.name, 'display_name': agent.display_name, 'module': agent.module,
         'groups': list(agent.groups), 'after': agent.after, 'manual': agent.is_manual,
         'mtype': agent.agent_type, 'restart': agent.restart,
         'router': agent.is_router, 'binary': agent.binary, 'identity': agent.identity,
         'foreground': agent.foreground, 'supervisor': agent.module == 'umm.modules.supervisor',
         'copy_of': agent.copy_of, 'library': agent.library, 'several': agent.several,
         'description': agent.description or _library_summary(agent.library)}
    if with_state:
        d.update(agent.state())
    return d


def _library_summary(entry: Optional[str]) -> str:
    """The summary in a library entry's entry.conf, for an agent added from it."""
    if not entry:
        return ''
    p = configparser.ConfigParser(interpolation=None)
    try:
        p.read(UMM_ROOT / 'library' / entry / 'entry.conf', encoding='utf-8')
        return p.get('entry', 'summary', fallback='').strip()
    except (configparser.Error, OSError, UnicodeDecodeError):
        return ''


def own_descriptions(cfg: Config) -> Dict[str, str]:
    """The descriptions only this machine has: those in umm.local.conf, by
    section name ('agent.x', 'group.y'), and those of its library agents.
    The ones in umm.conf come with UMM, so other machines have them too."""
    own = {f'agent.{a.name}': _library_summary(a.library)
           for a in cfg.agents.values() if a.library}
    for path in cfg.config_files[1:]:
        p = configparser.ConfigParser(allow_no_value=True, interpolation=None,
                                      inline_comment_prefixes=('#',))
        try:
            # without its message sections, whose lines are not key = value
            p.read_string(_message_sections(Path(path).read_text(encoding='utf-8'))[0])
        except (configparser.Error, OSError, UnicodeDecodeError):
            continue
        for sec in p.sections():
            if p.has_option(sec, 'description'):
                own[sec] = (p.get(sec, 'description') or '').strip()
    return {k: v for k, v in own.items() if v}


def _group_data(cfg: Config, name: str, with_state: bool = True) -> dict:
    gdef = cfg.groups.get(name)
    state = {'on': _group_is_on(cfg, name)} if with_state and _message_group(cfg, name) else {}
    link = {'link': dict(zip(('label', 'page'), gdef.link))} if gdef and gdef.link else {}
    return {**state, **link, 'name': name, 'agents': [a.name for a in cfg.get_group(name)],
            'description': gdef.description if gdef else '',
            'startup_messages': len(gdef.startup_messages) if gdef else 0,
            'stop_messages': len(gdef.stop_lines()) if gdef else 0}


# The services the supervisor starts from supervisor.conf (the core timer, the
# type directory and the web console) are not agents of umm.conf, but they run with core: status
# and the Manager show them there, and runumm copy can make another of one.
SERVICE_MTYPES = {'umm.modules.timer': 2, 'umm.modules.typedir': 10}
CONSOLE = 'umm_gui.server'              # run as a script, umm_gui/server.py
SERVICE_NAMES = {'umm.modules.timer': 'Timer', 'umm.modules.typedir': 'TypeDirectory',
                 CONSOLE: 'Console'}
SERVICE_DESCRIPTIONS = {
    'umm.modules.timer': 'Sends messages at the times you ask for: once, or again and again',
    'umm.modules.typedir': 'Keeps the list of value types that agents use, and gives out numbers for new ones',
    CONSOLE: 'The web console: shows the messages, and the panels of the agents'}
_START_LINE = re.compile(r"""^\s*start\s+(["'])(.+?)\1\s*(.*)$""", re.I)


def _supervisor_conf(cfg: Config) -> Optional[Path]:
    """The supervisor.conf the supervisor reads (its --config), if it has one."""
    sup = next((a for a in cfg.agents.values() if a.module == 'umm.modules.supervisor'), None)
    if sup is None:
        return None
    p = Path('supervisor.conf')
    for i, opt in enumerate(sup.options):
        if opt == '--config' and i + 1 < len(sup.options):
            p = Path(sup.options[i + 1])
            break
    return p if p.is_absolute() else Path(__file__).resolve().parent / p


def supervisor_services(cfg: Config, procs: Optional[List[tuple]] = None) -> List[dict]:
    """The UMM modules supervisor.conf starts (Start "python3 -m umm.modules.X
    ... --name N"), each as status shows an agent, with service = True, in
    core; running when a process of that module and name is on this router's
    port.  The web console (Start "python3 umm_gui/server.py ...") is one too;
    one-off tools are left out.  On a node (its router elsewhere) the console
    is the only one the supervisor starts, so the only one listed.  procs:
    the UMM processes, if already listed; [] skips looking (no state), and
    lists them all."""
    path = _supervisor_conf(cfg)
    try:
        lines = path.read_text(encoding='utf-8', errors='replace').splitlines() if path else []
    except OSError:
        return []
    import shlex
    out: List[dict] = []
    for raw in lines:
        m = _START_LINE.match(raw)
        if not m:
            continue
        try:
            words = split_options(m.group(2))     # Windows paths keep their backslashes
        except ValueError:
            continue
        i = next((k for k, w in enumerate(words)
                  if w.replace('\\', '/').endswith('umm_gui/server.py')), None)
        if i is not None:
            module, words = CONSOLE, words[:i] + ['-m'] + words[i:]
        elif '-m' in words:
            i = words.index('-m')
            module = words[i + 1] if i + 1 < len(words) else ''
        else:
            continue
        if module != CONSOLE and not module.startswith('umm.modules.'):
            continue
        if module != CONSOLE and procs != [] and not router_here(cfg):
            continue
        rest, name, opts, j = words[i + 2:], None, [], 0
        while j < len(rest):
            if rest[j] in ('--router', '--port', '--name') and j + 1 < len(rest):
                if rest[j] == '--name':
                    name = rest[j + 1]
                j += 2
                continue
            opts.append(rest[j])
            j += 1
        name = name or ('console' if module == CONSOLE else module.rsplit('.', 1)[-1])
        if name in cfg.agents or any(x['name'] == name for x in out):
            continue
        flags = m.group(3).upper().split()
        out.append({'name': name, 'display_name': SERVICE_NAMES.get(module, _display_from(name)),
                    'module': module, 'groups': ['core'], 'after': 'supervisor', 'manual': False,
                    'mtype': SERVICE_MTYPES.get(module),
                    'description': SERVICE_DESCRIPTIONS.get(module, ''),
                    'restart': 'always' if ('C' in flags or 'E' in flags) else 'never',
                    'router': False, 'binary': False, 'identity': None, 'foreground': False,
                    'supervisor': False, 'copy_of': None, 'library': None,
                    'service': True, 'options': opts,
                    'state': 'stopped', 'pid': None, 'since': None, 'exit': None})
    if out and procs != []:
        procs = _list_umm_processes() if procs is None else procs
        port = re.compile(rf"--port\s+{int(cfg.port)}(\s|$)")
        gui = re.compile(rf"umm_gui[/\\]server\.py.*--gui-port\s+{int(cfg.gui_port)}(\s|$)")
        for x in out:
            if x['module'] == CONSOLE:
                pid = next((p for p, c in procs if gui.search(c) and port.search(c)), None)
                if pid:
                    x.update(state='running', pid=pid)
                continue
            named = re.compile(rf"--name\s+{re.escape(x['name'])}(\s|$)")
            pid = next((p for p, c in procs if f"-m {x['module']}" in c
                        and named.search(c) and port.search(c)), None)
            if pid:
                x.update(state='running', pid=pid)
    return out


def mode_data(cfg: Config) -> dict:
    local = cfg.gui_host in ('localhost', '127.0.0.1', '::1')
    return {'mode': cfg.mode, 'variable': MODE_VAR,
            'variable_value': os.environ.get(MODE_VAR) or None,
            'windows': _is_windows(), 'error': cfg.mode_error or None,
            'note': cfg.mode_note or None,
            'not_enforced': cfg.ignored_in_open() if cfg.mode == 'open' else [],
            'open_bridges': cfg.open_bridges,
            'console': {'host': cfg.gui_host, 'port': cfg.gui_port, 'network': not local,
                        'address': None if local else f"http://{_primary_ip() or 'localhost'}:{cfg.gui_port}",
                        'password': bool(cfg.console_password) and cfg.mode == 'open',
                        'password_set': bool(cfg.console_password)}}


def status_data(cfg: Config) -> dict:
    router = next((a for a in cfg.agents.values() if a.is_router), None)
    log_file = None
    try:
        log_file = (cfg.log_dir / 'current').read_text(encoding='utf-8').strip() or None
    except OSError:
        pass
    return {**_release(),
            'folder': str(Path(__file__).resolve().parent),
            'log_file': log_file,
            'gui_port': cfg.gui_port,
            'gui_host': cfg.gui_host,
            'config': [str(p) for p in cfg.config_files],
            'node': node_name(cfg),
            'main': router_here(cfg),       # False: a node, on another machine's router
            'router': {'host': cfg.router, 'port': cfg.port, 'id': cfg.router_id,
                       'running': bool(router and router.status() == 'running')},
            'mode': mode_data(cfg),
            'agents': [_agent_data(a) for a in cfg.agents.values()],
            'groups': [_group_data(cfg, g) for g in _all_groups(cfg)],
            # the timer, type directory and console: started by the supervisor, with core
            'services': supervisor_services(cfg),
            # what each does, for those of other machines, whose reports leave it out
            'service_about': {SERVICE_NAMES[m]: d for m, d in SERVICE_DESCRIPTIONS.items()},
            'bridges': [{'name': b.name, 'router_b': _bridge_target(cfg, b)}
                        for b in cfg.agents.values() if b.module == 'umm.modules.bridge']}


def show_data(cfg: Config) -> dict:
    agents = []
    for a in cfg.agents.values():
        d = _agent_data(a, with_state=False)
        d.update(options=list(a.options), restart_delay=a.restart_delay,
                 startup_messages=list(a.startup_messages), python=a.python)
        agents.append(d)
    return {'config': [str(p) for p in cfg.config_files],
            'settings': {'router': cfg.router, 'port': cfg.port, 'node': node_name(cfg),
                         'router_id': cfg.router_id,
                         'gui_port': cfg.gui_port, 'gui_host': cfg.gui_host,
                         'auth_port': cfg.auth_port, 'log_dir': str(cfg.log_dir),
                         'pid_dir': str(cfg.pid_dir), 'python': cfg.python},
            'mode': mode_data(cfg),
            'agents': agents,
            'groups': [_group_data(cfg, g, with_state=False) for g in _all_groups(cfg)]}


def validate_data(cfg: Config) -> dict:
    issues = cfg.validate()
    errors = [i[7:].strip() for i in issues if i.startswith('ERROR')]
    warnings = [i[7:].strip() for i in issues if i.startswith('WARN')]
    notes = [i[7:].strip() for i in issues if i.startswith('NOTE')]
    return {'valid': not errors, 'errors': errors, 'warnings': warnings, 'notes': notes}


def _build_tools_missing(binary: str) -> Optional[str]:
    """The tools a compiled agent's binary is built with, when this machine
    lacks them (as setup's Compiled parts says), else None."""
    b = binary.replace('\\', '/')
    if b.startswith('umm-rust/'):
        return None if _which('cargo') else "Rust (cargo, from https://rustup.rs)"
    if b.startswith('umm-cobol/'):
        return None if (_which('cobc') and _which('cc', 'gcc', 'clang')) else "GnuCOBOL (cobc)"
    if b.startswith('umm-c/'):
        return None if (_which('make') and _which('cc', 'gcc', 'clang')) else "make and a C compiler"
    return None


def version_data(cfg: Config) -> dict:
    out = _release()
    out['agents'] = {}
    for agent in cfg.agents.values():
        if agent.status() != 'running' or agent.binary:
            continue
        try:
            r = subprocess.run([agent.python or cfg.python, '-m', agent.module, '--version'],
                               capture_output=True, text=True, timeout=5)
            out['agents'][agent.name] = (r.stdout.strip() or r.stderr.strip()) or None
        except Exception as exc:
            out['agents'][agent.name] = None
    return out


def print_json(data) -> None:
    print(json.dumps(data, indent=2, default=str))


# ── nodes: other machines on this router (umm.nodes) ─────────────────────────

NODE_WAIT = {'status': 5.0, 'start': 120.0, 'stop': 60.0, 'restart': 150.0}


def cmd_node(cfg: Config, node: str, command: str, target: Optional[str],
             as_json: bool = False) -> int:
    """runumm --node NAME status|start|stop|restart [target]: ask that node's
    supervisor, by message on the router, and print its answer."""
    from umm import nodes
    if command not in NODE_WAIT:
        err(f"--node is for status, start, stop and restart, not {command}")
        return 2
    if command in ('stop', 'restart') and not target:
        err(f"runumm --node {node} {command} NAME   (an agent or group on {node})")
        return 2
    try:
        got = nodes.ask(cfg.router, cfg.port, node, command, target or '',
                        timeout=NODE_WAIT[command])
    except Exception as exc:
        err(f"{exc}")
        return 1
    if got is None:
        err(f"No answer from node '{node}' on the router at {cfg.router}:{cfg.port} "
            f"('runumm nodes' lists the nodes that answer)")
        return 1
    if command == 'status':
        rep = got.get('report') or {}
        if as_json:
            print_json(rep)
        else:
            _print_node_report(rep)
        return 1 if rep.get('error') else 0
    code, text = got.get('code', 1), got.get('text', '')
    if as_json:
        print_json({'node': node, 'code': code, 'text': text})
    else:
        if text:
            print(text)
        if code == nodes.CODE_BUSY or code == nodes.CODE_REFUSED or code == nodes.CODE_TIMEOUT:
            err(f"{node}: {command} {target} not done")
    return 0 if code == 0 else 1


def _print_node_report(rep: dict) -> None:
    mode = (rep.get('mode') or '').capitalize()
    head(f"Node {rep.get('node')}  ({rep.get('host')}, {rep.get('version') or 'UMM'}"
         f"{', ' + mode if mode else ''})")
    print()
    if rep.get('error'):
        err(rep['error'])
        return
    for a in rep.get('agents', []):
        st = a.get('state') or '?'
        colour = {'running': GREEN, 'restarting': YELLOW, 'failed': RED}.get(st, '')
        pid = f"PID {a['pid']}" if st == 'running' and a.get('pid') else ''
        mt = f"mtype {a['mtype']}" if a.get('mtype') else ''
        groups = ' '.join(a.get('groups') or [])
        print(f"  {a.get('display_name') or a.get('name'):<22} {colour}{st:<10}{RESET} "
              f"{pid:<10} {mt:<11} {groups}")
        if a.get('why'):
            print(f"  {'':<22} {colour}{a['why']}{RESET}")
    print()


def cmd_nodes(cfg: Config, as_json: bool = False) -> int:
    """runumm nodes: the nodes that answer on this router."""
    from umm import nodes
    try:
        found = nodes.discover(cfg.router, cfg.port)
    except Exception as exc:
        err(f"{exc}")
        return 1
    if as_json:
        print_json(found)
        return 0
    head(f"Nodes on the router at {cfg.router}:{cfg.port}")
    print()
    if not found:
        info("No node answered: a node's supervisor answers (runumm start supervisor "
             "on that machine)")
        print()
        return 1
    for e in found:
        rep = e.get('report') or {}
        agents = rep.get('agents') or []
        running = [a for a in agents if a.get('state') == 'running']
        mode = (rep.get('mode') or '').capitalize()
        print(f"  {BOLD}{e['node']}{RESET}  {e.get('host') or ''}, UMM {e.get('release') or '?'}, "
              f"{mode}: {len(running)} of {len(agents)} agents running")
        for a in running:
            mt = f"mtype {a['mtype']}" if a.get('mtype') else ''
            print(f"      {a.get('display_name') or a.get('name'):<22} {mt}")
        print()
    names = [e['node'].lower() for e in found]
    for n in sorted(set(x for x in names if names.count(x) > 1)):
        warn(f"Two machines answer as node '{n}': set node = NAME in [settings] of "
             f"each one's umm.local.conf ('runumm set node=NAME')")
    _warn_releases(found)
    for mtype, who in nodes.shared_mtypes([e.get('report') for e in found]).items():
        listed = ', '.join(f"{agent} on {node}" for node, agent in who)
        warn(f"Different agents use mtype {mtype} ({listed}): each gets the messages "
             f"meant for the other.  Give one another mtype (type = in its section)")
    if found:
        print()
    return 0


def cmd_agents(cfg: Config) -> None:
    """Query the live router and supervisor for all running agents and plugins."""
    import json, threading

    head("UMM Live Agents")
    print()

    # Check router is reachable first
    router_agent = cfg.agents.get('router')
    if not router_agent or router_agent.status() != 'running':
        err("Router is not running — cannot query live agents")
        return

    try:
        from umm.agent import UMMAgent, UMMConnectionError
        from umm.core.tlv import decode_all, TLV_STRING, TLV_JSON
        from umm.core.messages import MType, UMMSubType
    except ImportError as e:
        err(f"Cannot import UMM: {e}")
        return

    router_data  = {}   # from ListAgents (1,111)
    sup_data     = {}   # from supervisor status (12,105)
    got_router   = threading.Event()
    got_sup      = threading.Event()

    def _on_list_agents(msg):
        try:
            tlvs = decode_all(msg.tdata.value) if msg.tdata and msg.tdata.value else []
            for t in tlvs:
                if t.type_id == TLV_STRING:
                    text = t.value.rstrip(b'\x00').decode('utf-8', errors='replace')
                    try:
                        router_data.update(json.loads(text))
                    except Exception:
                        pass
                    break
        finally:
            got_router.set()

    def _on_sup_status(msg):
        try:
            tlvs = decode_all(msg.tdata.value) if msg.tdata and msg.tdata.value else []
            for t in tlvs:
                if t.type_id == TLV_JSON or t.type_id == TLV_STRING:
                    text = t.value.rstrip(b'\x00').decode('utf-8', errors='replace')
                    try:
                        data = json.loads(text)
                        for a in data.get('agents', []):
                            sup_data[a['name']] = a
                    except Exception:
                        pass
                    break
        finally:
            got_sup.set()

    client = UMMAgent(
        host=cfg.router,
        port=cfg.port,
        process_name='ummctl-agents',
    )
    try:
        if not client.connect():
            err(f"Cannot connect to router at {cfg.router}:{cfg.port}")
            return

        # asked on the SERVICE channel (8), so the app bus stays quiet
        client.register(mtype=int(MType.UMM), subtype=int(UMMSubType.LIST_AGENTS_RESPONSE),
                        callback=_on_list_agents, dont_send_self=False, channel=8)
        client.register(mtype=12, subtype=105,
                        callback=_on_sup_status, dont_send_self=False, channel=8)

        client.send(mtype=int(MType.UMM), subtype=int(UMMSubType.LIST_AGENTS), channel=8)
        client.send(mtype=12, subtype=104, channel=8)   # supervisor ST_AGENT_STATUS

        got_router.wait(timeout=3.0)
        got_sup.wait(timeout=3.0)

    except Exception as e:
        err(f"Query failed: {e}")
        return
    finally:
        try:
            client.disconnect()
        except Exception:
            pass

    agents = router_data.get('agents', [])

    # Known plugin process names
    PLUGIN_NAMES = {'string-match', 'coord-match', 'StringMatch', 'CoordMatch',
                    'string_match', 'coord_match'}

    print(f"  Router: {GREEN}{cfg.router}:{cfg.port}{RESET}  "
          f"(ID {router_data.get('router_id','?')}  "
          f"name: {router_data.get('router_name','?')})")
    print()

    # Header
    from umm.core.permissions import who_text
    print(f"  {CYAN}{'Name':<22} {'mtype':>6}  {'attach':>7}  {'pid':>7}  "
          f"{'policy':<6}  {'restarts':>8}  {'kind':<10}  {'identity / tier'}{RESET}")
    print(f"  {'-'*22} {'-'*6}  {'-'*7}  {'-'*7}  {'-'*6}  {'-'*8}  {'-'*10}  {'-'*15}")

    for a in agents:
        name      = a.get('name', '?')
        mtype     = a.get('mtype', 0)
        attach_id = a.get('attach_id', '-')
        sup       = sup_data.get(name, {})
        pid       = sup.get('pid', '-')
        policy    = sup.get('policy', '-')
        restarts  = sup.get('restarts', '-')
        status    = sup.get('status', 'running')

        if name in PLUGIN_NAMES or 'match' in name.lower():
            kind = 'plugin'
        elif mtype == int(MType.UMM):
            kind = 'router'
        elif mtype == 12:
            kind = 'supervisor'
        elif sup:
            kind = 'supervised'
        else:
            kind = 'agent'

        col = GREEN if status == 'running' else RED
        print(f"  {col}{name:<22}{RESET} {mtype:>6}  {str(attach_id):>7}  "
              f"{str(pid):>7}  {str(policy):<6}  {str(restarts):>8}  {kind:<10}  "
              f"{who_text(a) or '-'}")

    if not agents:
        warn("No agents returned from router — is ListAgents supported?")

    if not got_router.is_set():
        warn("Router did not respond to ListAgents within 3s")
    if not got_sup.is_set():
        info("Supervisor did not respond (may not be running)")

    print()


def cmd_validate(cfg: Config) -> None:
    head("Validating configuration")
    print()

    issues = cfg.validate()
    errors   = [i for i in issues if i.startswith('ERROR')]
    warnings = [i for i in issues if i.startswith('WARN')]
    notes    = [i for i in issues if i.startswith('NOTE')]

    # Show all agents
    print(f"  {'Agent':<22} {'Module':<35} {'Groups':<15} {'After':<15} {'Type'}")
    print(f"  {'-'*22} {'-'*35} {'-'*15} {'-'*15} {'-'*10}")
    for agent in cfg.agents.values():
        groups  = ' '.join(agent.groups) or '-'
        mt      = str(agent.agent_type) if agent.agent_type else '-'
        manual  = '[manual]' if agent.is_manual else (agent.after or '-')
        print(f"  {agent.display_name:<22} {agent.module:<35} {groups:<15} {manual:<15} {mt}")
    print()

    for n in notes:
        info(n[7:].strip())
    if not errors and not warnings:
        ok("Configuration is valid")
    else:
        for w in warnings:
            warn(w[7:].strip())
        for e in errors:
            err(e[7:].strip())
        if errors:
            err(f"{len(errors)} error(s) found — fix before starting")
        else:
            ok(f"No errors ({len(warnings)} warning(s))")
    print()


# ── setup ─────────────────────────────────────────────────────────────────────
#
# Get a fresh copy ready: check Python, make the launchers executable, install
# the Python packages UMM uses and build the compiled parts whose tools are
# installed.  Nothing is installed or built without asking (or --yes).

UMM_ROOT = Path(__file__).resolve().parent

# import name, pip name, what it is for, installed by default
SETUP_PACKAGES = [
    ('websockets',      'websockets',             'the web console and browser pages', True),
    ('feedparser',      'feedparser',             'the RSS/Atom feed agent',           False),
    ('chess',           'python-chess',           'the chess demo',                    False),
    ('psycopg2',        'psycopg2-binary',        'the database agent with PostgreSQL', False),
    ('mysql.connector', 'mysql-connector-python', 'the database agent with MySQL',     False),
]


def _which(*names: str) -> Optional[str]:
    import shutil
    for n in names:
        found = shutil.which(n)
        if found:
            return found
    return None


def _ask(question: str, default: bool, yes: bool) -> bool:
    """Ask a yes/no question; --yes answers yes, and with no terminal the
    answer is no (nothing is installed by a script that cannot ask)."""
    if yes:
        print(f"  {question} yes (--yes)")
        return True
    if not sys.stdin.isatty():
        print(f"  {question} no (not asked: no terminal; use --yes)")
        return False
    hint = '[Y/n]' if default else '[y/N]'
    try:
        answer = input(f"  {question} {hint} ").strip().lower()
    except EOFError:
        return False
    return default if not answer else answer.startswith('y')


def _python_version(python: str) -> Optional[tuple]:
    try:
        out = subprocess.run([python, '-c', 'import sys; print(*sys.version_info[:3])'],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        return tuple(int(x) for x in out.stdout.decode().split()) or None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _has_module(python: str, module: str) -> bool:
    try:
        return subprocess.run([python, '-c', f'import {module}'], cwd=str(UMM_ROOT),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _project_venv_python(root: Path) -> str:
    """ROOT/.venv's Python, if there is one."""
    p = root / ('.venv/Scripts/python.exe' if sys.platform == 'win32' else '.venv/bin/python3')
    return str(p) if p.exists() else ''


def cmd_surveillance(cfg: Config, words: List[str], as_json: bool = False,
                     debug: bool = False) -> int:
    """runumm surveillance [start [AGENT ...] [without AGENT ...] | stop | status
    | choose AGENT ... | add DEVICE | remove CAMERA | record CAMERA HOW | forget CAMERA | other [ADDRESS | off] | encrypt [on | off] | autostart [on | off]
    | setup [check] | controls | watch | ask | resume | keep].
    start: UMM if it is not running, this machine's surveillance agents, the
    cameras turned on; then whether it is all working.  It stays on: UMM
    starts it again with everything else, until surveillance stop.
    choose: which agents this machine has, on or off.
    record: when a camera is recorded: itself (when something happens on it),
    with CAMERA (when something happens on that one), always or never; then
    after SECONDS, how long it goes on once it is quiet; watched, to have the Observer watch it all the same, and also CAMERA ...
    (or none), those recorded with it.
    add: another camera on this computer, by its name (a network camera's in
    cameras.local.conf, or a USB camera's); remove: one that was added.
    forget: a camera that is no longer there.  controls: a CameraControl for
    each camera that has none, and those there are are remembered.  watch: for the UMM
    Surveillance page, the report as a line of JSON again and again.
    other: a second surveillance computer, with cameras of its own, whose
    recordings are kept here too; set up the same on both.
    encrypt: whether recordings are encrypted from now on, once a password has
    been chosen in UMM Surveillance.
    ask: for that page, umm_dialog asks whether to turn it off, and the answer
    is a line of JSON.
    autostart: whether it starts when the computer does.  resume: what then
    runs, which leaves keep running in the background."""
    what = (words[0] if words else 'start').lower()
    if what == 'add' and not cfg.mode_error:
        return _surveillance_add(cfg, ' '.join(words[1:]).strip(), debug)
    rest = [w for w in words[1:] for w in w.replace(',', ' ').split()]
    if what == 'remove' and len(rest) == 1 and not cfg.mode_error:
        return _surveillance_remove(cfg, rest[0], debug)
    if what not in ('start', 'stop', 'status', 'choose', 'controls', 'watch', 'record', 'forget',
                    'autostart', 'resume', 'keep', 'setup', 'other', 'encrypt', 'ask') \
            or (rest and what not in ('start', 'choose', 'record', 'forget', 'autostart', 'keep', 'setup', 'other', 'encrypt')) \
            or (what in ('choose', 'record', 'forget') and not rest):
        err("runumm surveillance start [AGENT ...] [without AGENT ...], choose AGENT ..., "
            "add DEVICE, remove CAMERA, record CAMERA HOW, forget CAMERA, other ADDRESS or off, encrypt on or off, autostart on or off, stop, status or open")
        return 2
    if cfg.mode_error:
        err(cfg.mode_error)
        return 1
    if what == 'status':
        return _surveillance_report(cfg, as_json)
    if what == 'watch':
        return _surveillance_watch(cfg)
    if what == 'ask':
        return _surveillance_ask(cfg, debug)
    if what == 'autostart':
        return _surveillance_autostart(cfg, rest, as_json)
    if what == 'setup':
        return _surveillance_setup(cfg, rest, as_json)
    if what == 'other':
        return _surveillance_other(cfg, rest, debug)
    if what == 'encrypt':
        return _surveillance_encrypt(cfg, rest, debug)
    if what == 'keep':
        return _surveillance_keep(cfg, resume=rest == ['resume'])
    if what == 'resume':
        if cfg.surveillance_on:
            _keeper_start(cfg, resume=True)
            ok('Surveillance is starting, in the background')
        else:
            info('Surveillance is off, so nothing was started')
        return 0

    if what == 'record':
        return _surveillance_record(cfg, rest)
    if what == 'forget':
        if not all(w.isdigit() for w in rest):
            err("runumm surveillance forget CAMERA: its number")
            return 2
        return _know_cameras(cfg, sorted(set(cfg.cameras_expected) - {int(w) for w in rest}))
    if what == 'controls':
        rep = _surveillance_now(cfg)
        if _remember_cameras(cfg, rep):
            cfg = _read_again(cfg)
        if not _add_controls(cfg, rep, debug):
            ok("Every camera that can be recorded has a CameraControl")
        return 0
    if what == 'stop':
        if cfg.surveillance_on:
            _set_local_setting(cfg, 'on', 'no', SURVEILLANCE)
            cfg = _read_again(cfg)
        pm = ProcessManager(cfg, debug=debug)
        _reload_settings(cfg)                     # its cameras are not turned on again
        head("Stopping surveillance")
        print()
        _surveillance_stop(pm, cfg, [a for a in cfg.agents.values() if a.surveillance])
        print()
        ok("Surveillance is off on this machine. UMM is still running; "
           "'runumm surveillance' starts it again.")
        return 0

    text = local_text = ''
    local = _local_path(cfg)
    if local.exists():
        text = local_text = local.read_text(encoding='utf-8')
    if rest:                                      # which agents, from now on
        low = [w.lower() for w in rest]
        cut = low.index('without') if 'without' in low else len(rest)
        only, without = [w for w in rest[:cut] if w.lower() != 'all'], rest[cut + 1:]
        chosen, unknown = _surveillance_agents(cfg, only, without)
        if unknown or not chosen:
            err(f"No agent is called {', '.join(unknown)}" if unknown else "That leaves no agents")
            info(f"Surveillance's: {', '.join(a.name for a in cfg.get_group(SURVEILLANCE))}")
            return 2
        if what == 'choose':
            # said as what is left out where it can be, so that an agent a
            # later UMM adds is not
            usual, wanted = _surveillance_agents(cfg, [], [])[0], {a.name for a in chosen}
            if wanted <= {a.name for a in usual}:
                only, without = [], [a.name for a in usual if a.name not in wanted]
        text = _with_setting(text, 'agents', ' '.join(only) or None, SURVEILLANCE)
        text = _with_setting(text, 'without', ' '.join(without) or None, SURVEILLANCE)
    if what == 'choose':
        before = {a.name for a in cfg.agents.values() if a.surveillance}
        if text != local_text and _write_local_checked(cfg, text, "The agents surveillance has here"):
            return 1
        cfg = _read_again(cfg)
        now = {a.name for a in cfg.agents.values() if a.surveillance}
        if not cfg.surveillance_on:
            return 0
        pm = ProcessManager(cfg, debug=debug)
        _reload_settings(cfg)
        _surveillance_stop(pm, cfg, [cfg.agents[n] for n in before - now])
        if pm.check_router() and now - before:
            cmd_start(cfg, None, pm, missing=True, only=now - before)
        return 0
    text = _with_setting(text, 'on', 'yes', SURVEILLANCE)
    if text != local_text and _write_local_checked(cfg, text, "Surveillance is on"):
        return 1
    cfg = _read_again(cfg)
    pm = ProcessManager(cfg, debug=debug)
    ours = [a for a in cfg.agents.values() if a.surveillance]
    sup = cfg.agents.get('supervisor')
    if pm.check_router() and sup is not None and sup.status() == 'running':
        _reload_settings(cfg)                     # and a camera that runs is turned on
        cmd_start(cfg, None, pm, missing=True, only={a.name for a in ours})
    else:
        cmd_start(cfg, None, pm, ask_if_running=False)
    if not pm.check_router():
        err(f"No router answers at {cfg.router}:{cfg.port}, so surveillance has not started")
        return 1
    _keeper_start(cfg)
    return _surveillance_report(cfg, as_json, wait=40, controls=True)


def _other_cameras(cfg: Config, wait: float = 1.0) -> dict:
    """What a look at the other surveillance computer finds: {'cameras':
    their numbers there, 'name': its node, 'itself': it is this one}, or
    {'why': why it cannot be reached}."""
    from media.camera import surveillance as S
    from umm.agent import UMMAgent
    host, _, port = cfg.surveillance_other.partition(':')
    port = int(port or 5300)
    try:
        import socket
        socket.create_connection((host, port), timeout=2).close()
    except OSError as exc:
        return {'why': exc.strerror or str(exc) or 'no answer'}
    ids, agent = [], None
    for where in ((cfg.router, cfg.port), (host, port)):
        if where[0] == cfg.router and not _port_open(*where):
            ids.append(None)
            continue
        agent = UMMAgent(host=where[0], port=where[1], process_name='umm_ctl-surveillance')
        if not agent.connect():
            return {'why': 'its router refused the connection'}
        ids.append(agent.router_id)
        if len(ids) < 2:
            agent.disconnect()
    try:
        cams = S.cameras(agent, wait)
    finally:
        agent.disconnect()
    return {'cameras': sorted({c['number'] for c in cams if c.get('number') is not None}),
            'name': next((c['node'] for c in cams if c.get('node')), ''), 'itself': ids[0] == ids[1]}


def _surveillance_other(cfg: Config, words: List[str], debug: bool = False) -> int:
    """runumm surveillance other [ADDRESS | off]: a second computer, whose
    recordings this one keeps too."""
    if not words:
        info(f"The other surveillance computer: {cfg.surveillance_other or 'none'}")
        return 0
    new = '' if words[0].lower() in ('off', 'none') else words[0]
    if len(words) > 1 or (new and not _is_address(new)):
        err("runumm surveillance other ADDRESS (as 192.168.1.50, or with its port, :5300), or off")
        return 2
    if new and not router_here(cfg):
        err(f"This computer is joined to the one at {cfg.router}: set it up there")
        return 1
    look = None
    if new:
        import copy
        there = copy.copy(cfg)
        there.surveillance_other = new
        look = _other_cameras(there)
        if look.get('itself'):
            err(f"{new} is this computer: give the other one's address")
            return 1
    local = _local_path(cfg)
    text = local.read_text(encoding='utf-8') if local.exists() else ''
    if _write_local_checked(cfg, _with_setting(text, 'other', new or None, SURVEILLANCE),
                            f"The other surveillance computer: {new or 'none'}"):
        return 1
    before = cfg
    cfg = _read_again(cfg)
    if cfg.surveillance_on:
        pm = ProcessManager(before, debug=debug)
        ours = {OTHER, OTHER_DOWN}
        if before.surveillance_other and cfg.surveillance_other != before.surveillance_other:
            _surveillance_stop(pm, before, [before.agents[n] for n in ours if n in before.agents
                                            and (n == OTHER or not new)])
        _reload_settings(cfg)
        pm = ProcessManager(cfg, debug=debug)
        if new and pm.check_router():
            cmd_start(cfg, None, pm, missing=True, only=ours & {a.name for a in cfg.agents.values() if a.surveillance})
    if look is None:
        return 0
    if look.get('why'):
        warn(f"{new} does not answer yet: {look['why']}")
        if 'route' in look['why'].lower() and _lan_needs_terminal():
            info("macOS may only be keeping this app from it: the recordings come by way of Terminal, which can reach it")
    else:
        ok(f"It answers{', with ' + _cameras_said(look['cameras']) if look['cameras'] else ', with no camera on it yet'}")
    info("Do the same on that computer, with this one's address, for it to keep this one's recordings")
    return 0


def _surveillance_encrypt(cfg: Config, words: List[str], debug: bool = False) -> int:
    """runumm surveillance encrypt [on | off]: whether what is recorded from
    now on is encrypted.  The password is chosen in UMM Surveillance: it is
    never given to runumm."""
    from media.camera import locked
    try:
        doc = locked.load()
    except (OSError, ValueError) as exc:
        err(f"{locked.key_file()} cannot be read, so nothing is being recorded: {exc}")
        return 1
    if not words:
        info('Recordings are encrypted' if doc and doc['on'] else 'Recordings are not encrypted')
        return 0
    if len(words) > 1 or words[0].lower() not in ('on', 'off'):
        err("runumm surveillance encrypt on, or off")
        return 2
    want = words[0].lower() == 'on'
    if not router_here(cfg):
        err(f"This computer is joined to the one at {cfg.router}, which records: do this there")
        return 1
    if want and not doc:
        err("Choose a password first: in UMM Surveillance, under Encrypt the recordings")
        return 1
    if want and ENCRYPTION not in cfg.agents:
        err(f"umm.conf has no [agent.{ENCRYPTION}]")
        return 1
    pm = ProcessManager(cfg, debug=debug)
    if want:
        try:
            locked.aes(bytes(32), bytes(16))
        except OSError as exc:
            err(f"This computer cannot encrypt: {exc}")
            return 1
        # first the agent, so that nothing is lost in between
        if cfg.surveillance_on and pm.check_router() and cfg.agents[ENCRYPTION].status() != 'running':
            pm.start(cfg.agents[ENCRYPTION], wait=2.0)
    if doc:
        locked.turn(want)
    cfg = _read_again(cfg)
    _reload_settings(cfg)
    if not want and ENCRYPTION in cfg.agents and cfg.agents[ENCRYPTION].status() == 'running':
        time.sleep(3)                              # what it has is saved first
        pm.stop(cfg.agents[ENCRYPTION])
        cfg.agents[ENCRYPTION].forget_exit()
    ok('Recordings are encrypted from now on. Those made before stay as they are' if want else
       'Recordings are not encrypted from now on. Those that are stay so, and still need the password')
    return 0


def _encryption_report(cfg: Config) -> dict:
    """What the Surveillance page says about it; no part of the key."""
    from media.camera import locked
    w = locked.Watch()
    doc = w.look() or {}
    return {'on': w.on, 'chosen': bool(doc), 'open': cfg.mode == 'open', 'made': doc.get('made'), 'wrong': w.wrong,
            'here': router_here(cfg) and ENCRYPTION in cfg.agents
            and any(a.name == RECORDER and a.surveillance for a in cfg.agents.values())}


def _cameras_said(numbers) -> str:
    return f"camera{'s' if len(numbers) > 1 else ''} {', '.join(map(str, numbers))}"


_other_seen = {'at': 0.0, 'of': None, 'look': {}}


def _other_report(cfg: Config, rep: dict, link: Optional[dict]) -> None:
    """The other computer, in the report REP: 'other', and what is wrong."""
    rep['other'] = None
    if not cfg.surveillance_other or not router_here(cfg):
        return
    side = ((link or {}).get('sides') or {}).get('B') or {}
    there = {'address': cfg.surveillance_other, 'connected': bool(side.get('connected')),
             'since': (link or {}).get('down_since'), 'cameras': [], 'name': ''}
    rep['other'] = there
    if not cfg.surveillance_on or not rep.get('router'):
        return
    if link is None:
        rep['problems'].append('SurveillanceBridge does not answer: no recordings come from the other computer.')
    elif not there['connected']:
        since = time.strftime('%H:%M', time.localtime(there['since'])) if there['since'] else ''
        rep['problems'].append(f"The other computer ({there['address']}) {'has not answered since ' + since if since else 'does not answer'}"
                               + (f": {side['error']}" if side.get('error') else '')
                               + '. This one goes on by itself.')
    else:
        # its cameras: asked now and then, as numbers can be changed
        if _other_seen['of'] != there['address'] or time.monotonic() - _other_seen['at'] > 60:
            _other_seen.update(of=there['address'], look=_other_cameras(cfg), at=time.monotonic())
        there['cameras'] = _other_seen['look'].get('cameras', [])
        there['name'] = _other_seen['look'].get('name', '')
        both = sorted(set(there['cameras']) & {c['camera'] for c in rep['cameras']})
        if both:
            rep['problems'].append(f"The other computer has {_cameras_said(both)} too, so their recordings are mixed "
                                   'up: give each camera a number of its own, on its tab.')
    if rep['problems']:
        rep['ok'] = False


def _others_live(live: Optional[str]) -> list:
    """The other computer's cameras that the viewer at LIVE can show:
    [{'key', 'name', 'off'}].  Only the viewer knows, on a Mac: macOS may keep
    this program from the other computer."""
    import urllib.request
    try:
        ask = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with ask.open(live + 'status', timeout=1.0) as r:
            found = json.load(r)['cameras']
        return [{'key': c['key'], 'name': c['name'], 'off': bool(c.get('off'))}
                for c in found if str(c['key']).startswith('o')]
    except Exception:                         # it has just started, or is an older one
        return []


def _read_again(cfg: Config) -> Config:
    """The settings as they are now, umm.local.conf having changed."""
    new = parse_config(cfg.config_files[0], _local_path(cfg))
    export_mode(new)                              # the mode, this machine's name
    return new


def _surveillance_stop(pm: ProcessManager, cfg: Config, agents: list) -> None:
    # the cameras last: those that record finish what they are recording
    for a in sorted(cfg._order(agents), key=lambda a: (a.module == CAMERA_MODULE,
                                                       a.name == 'recording-files')):
        if a.status() == 'running' or a.launcher_pid():
            pm.stop(a)
        a.forget_exit()


CONTROL_FSM = 'camera_control.fsm'
_CONTROLS_CAMERA = re.compile(r'Char\[name\]\s*"camera"\s+Char\[value\]\s*"?(\d+)')


def _controls(cfg: Config) -> dict:
    """The CameraControls in the settings: camera number -> agent."""
    out = {}
    for a in cfg.agents.values():
        if any(CONTROL_FSM in o for o in a.options):
            said = _CONTROLS_CAMERA.findall(' '.join(a.startup_messages))
            out.setdefault(int(said[-1]) if said else 1, a)
    return out


def _add_controls(cfg: Config, rep: dict, debug: bool = False) -> List[int]:
    """A CameraControl of its own, in umm.local.conf and started, for each
    camera in the report REP that has none.  Only where surveillance is on
    with a CameraControl among its agents (the machine with the router), so
    two machines do not both add one.  The cameras' numbers."""
    if not cfg.surveillance_on or not any(a.surveillance for a in _controls(cfg).values()):
        return []
    have = _controls(cfg)
    need = sorted({c['camera'] for c in rep.get('cameras', []) if c.get('no_control')
                   and isinstance(c['camera'], int) and c['camera'] not in have})
    if not need:
        return []
    local = _local_path(cfg)
    text = local.read_text(encoding='utf-8') if local.exists() else ''
    used = {a.agent_type for a in cfg.agents.values()} | set(rep.get('mtypes') or [])
    names = []
    for n in need:
        name, k = f'camera-control-{n}', 2
        while name in cfg.agents:
            name, k = f'camera-control-{n}-{k}', k + 1
        mt = next(m for m in range(5516 + 10 * (n - 1) if 1 < n < 100 else 5526, 65535, 10) if m not in used)
        used.add(mt)
        names.append(name)
        text = text.rstrip() + f"""

# Records camera {n}: made by runumm surveillance.  Its tab changes how long
# it goes on and what starts it.
[agent.{name}]
description = Records camera {n} when the observer reports something
module    = umm.modules.fsm
group     = surveillance
after     = manual
name      = CameraControl-{name[len('camera-control-'):]}
type      = {mt}
options   = --config media/camera/{CONTROL_FSM}
restart   = always
restart_delay = 3

[startup.{name}]
{mt},105 Char[name] "camera" Char[value] "{n}"
"""
    chosen = re.search(r'(?ims)^\[surveillance\][^\[]*?^agents\s*[=:]\s*(.*?)$', text)
    if chosen and chosen.group(1).strip():
        text = _with_setting(text, 'agents', ' '.join([chosen.group(1).strip(), *names]), SURVEILLANCE)
    if _write_local_checked(cfg, text, f"A CameraControl for camera {' and '.join(map(str, need))}"):
        return []
    cfg = _read_again(cfg)
    _reload_settings(cfg)
    cmd_start(cfg, None, ProcessManager(cfg, debug=debug), missing=True, only=set(names))
    return need


def _first_camera(cfg: Config):
    """umm.conf's own camera agent, which is not one that surveillance add made."""
    return next((a for a in cfg.agents.values() if a.module == CAMERA_MODULE and not a.copy_of), None)


def _with_agent(text: str, cfg: Config, agent, wanted: bool) -> str:
    """TEXT (umm.local.conf) with AGENT one of surveillance's here, or not."""
    section = re.search(r'(?ims)^\[surveillance\][^\[]*', text)
    for key, there in (('agents', wanted), ('without', not wanted)):
        line = re.search(rf'(?im)^{key}\s*[=:][ \t]*(.*?)$', section.group(0)) if section else None
        words = line.group(1).replace(',', ' ').split() if line else []
        if key == 'agents' and not words:
            continue                          # the usual ones
        left = [w for w in words if w.lower() not in (agent.name.lower(), agent.display_name.lower())]
        text = _with_setting(text, key, ' '.join(left + [agent.name] * there) or None, SURVEILLANCE)
    return text


def _first_camera_back(cfg: Config, debug: bool = False) -> int:
    """runumm surveillance add default, when the first camera was removed."""
    base, local = _first_camera(cfg), _local_path(cfg)
    text = _with_agent(local.read_text(encoding='utf-8'), cfg, base, True)
    if _write_local_checked(cfg, text, "This computer's first camera is back, as it was set"):
        return 1
    cfg = _read_again(cfg)
    _reload_settings(cfg)
    cmd_start(cfg, None, ProcessManager(cfg, debug=debug), missing=True, only={base.name})
    end, it = time.time() + 20, None
    while time.time() < end:
        rep = _surveillance_now(cfg)
        it = next((c for c in rep['cameras'] if c.get('first')), None)
        if it and it['state'] == 'on':
            break
        time.sleep(1)
    else:
        warn('It is not on yet: ' + (' '.join(it['problems'][:1]) if it else 'it does not answer'))
    if _remember_cameras(cfg, rep):
        cfg = _read_again(cfg)
    _add_controls(cfg, rep, debug)
    return 0


def _surveillance_add(cfg: Config, device: str, debug: bool = False) -> int:
    """runumm surveillance add DEVICE: another camera on this computer, as
    an [agent.camera-N] of umm.local.conf with the next free number, its
    startup lines, and (where recordings are started) its CameraControl."""
    from media.camera import network
    base = next((a for a in cfg.agents.values() if a.module == CAMERA_MODULE and not a.copy_of), None)
    if base is None or not cfg.surveillance_on:
        err('Turn surveillance on first: runumm surveillance')
        return 1
    if device.lower() == 'default' and not base.surveillance:
        return _first_camera_back(cfg, debug)
    if not device or len(device) > 200 or re.search(r'[\x00-\x1f]', device) or ('"' in device and "'" in device):
        err("runumm surveillance add DEVICE: a network camera's name in cameras.local.conf, or a camera's name")
        return 2
    if '://' in device:                       # and maybe a password: not repeated
        err(f"Put a network camera's address in {network.CONF.name}, and give its name here")
        return 2
    rep = _surveillance_now(cfg)
    if not rep.get('router'):
        err(rep['problems'][0])
        return 1
    here = [c for c in rep['cameras'] if c['node'] in ('', rep['node']) and c['state'] != 'missing']
    same = next((c for c in here if c['device'].lower() == device.lower()), None)
    if same and device != 'test':
        err(f"{device} is camera {same['camera']} already")
        return 1
    found = network.find(device)
    used = {c['camera'] for c in rep['cameras']} | set(cfg.cameras_expected) \
        | set((rep.get('other') or {}).get('cameras', []))
    n = next(i for i in range(1, 10000) if i not in used and f'camera-{i}' not in cfg.agents)
    name = f'camera-{n}'
    device = found.name if found else device
    local = _local_path(cfg)
    text = local.read_text(encoding='utf-8') if local.exists() else ''
    q = "'" if '"' in device else '"'
    options = ' '.join(base.options)
    text = text.rstrip() + f"""

# Camera {n}, {device}: added by runumm surveillance add
# (runumm surveillance remove {n} takes it out again)
[agent.{name}]
description = Sends what camera {n} sees as messages, once told to start
module    = {CAMERA_MODULE}
group     = surveillance
after     = manual
name      = Camera-{n}
type      = {base.agent_type}
several   = yes
copy_of   = {base.name}
options   = {options}
restart   = on-failure
restart_delay = 5

[startup.{name}]
Camera,Settings Int[camera] {n} Char[device] {q}{device}{q} Int[width] 1280 Int[fps] 10 Char[codec] "h264" Bool[sound] {'true' if found or device == 'test' else 'false'}
"""
    chosen = re.search(r'(?ims)^\[surveillance\][^\[]*?^agents\s*[=:]\s*(.*?)$', text)
    if chosen and chosen.group(1).strip():
        text = _with_setting(text, 'agents', ' '.join([chosen.group(1).strip(), name]), SURVEILLANCE)
    if _write_local_checked(cfg, text, f"Camera {n} is {device}"):
        return 1
    cfg = _read_again(cfg)
    _reload_settings(cfg)
    cmd_start(cfg, None, ProcessManager(cfg, debug=debug), missing=True, only={name})
    end = time.time() + 20                    # once it is on, what records it
    while time.time() < end:
        rep = _surveillance_now(cfg)
        it = next((c for c in rep['cameras'] if c['camera'] == n), None)
        if it and it['state'] == 'on':
            break
        time.sleep(1)
    else:
        warn(f"Camera {n} is added, but is not on yet: " + (' '.join(it['problems'][:1]) if it else 'it does not answer'))
    if _remember_cameras(cfg, rep):
        cfg = _read_again(cfg)
    _add_controls(cfg, rep, debug)
    # the Observer may have been set to watch the other cameras only, or to
    # listen only, when this one sends no sound: it is watched for movement
    for _ in range(10):
        it = next((c for c in _surveillance_now(cfg)['cameras'] if c['camera'] == n), None)
        if it is None or it['mode']:
            break
        time.sleep(1)
    if it and it['mode'] == 'itself' and not set(it['for']) - (set() if it['sound'] else {'sound'}) and _starts_recordings(cfg):
        line = f'Observer,Watch Int[index] {n} Int[trigger] 40 Int[countdown] 2'
        text = _with_startup_lines(_local_path(cfg).read_text(encoding='utf-8'), 'observer', set(), [line],
                                   cfg.message_sections.get(('startup', 'observer'), ('', []))[1])
        if not _write_local_checked(cfg, text, f"What the Observer watches camera {n} for"):
            _reload_settings(cfg)
        if _to_agents(cfg, [line]):
            ok(f"The Observer watches camera {n} for movement")
    return 0


def _without_sections(text: str, names: set) -> str:
    """TEXT (a config file) without the sections in NAMES ('agent.camera-2'),
    and the comments directly above each."""
    out: List[str] = []
    skip = False
    for line in text.splitlines():
        st = line.strip()
        if st.startswith('['):
            skip = st.strip('[]').strip().lower() in names
            if skip:
                while out and out[-1].lstrip().startswith('#'):
                    out.pop()
                while out and not out[-1].strip():
                    out.pop()
                continue
            if out and out[-1].strip() and not out[-1].lstrip().startswith('#'):
                out.append('')
        elif skip and st.startswith('#'):
            skip = False                      # the next section's comment
            out.append('')
        if not skip:
            out.append(line)
    return '\n'.join(out).rstrip() + '\n'


def _surveillance_remove(cfg: Config, number: str, debug: bool = False) -> int:
    """runumm surveillance remove CAMERA: one that surveillance add added, or
    this computer's first ('first', or its number), and what records it.  Its
    recordings stay."""
    base = _first_camera(cfg)
    a = cfg.agents.get(f'camera-{number}') if number.isdigit() else base if number == 'first' else None
    rep = _surveillance_now(cfg)
    if a is None and any(c.get('first') and str(c['camera']) == number for c in rep['cameras']):
        a = base
    if a is None or a.module != CAMERA_MODULE or not a.surveillance:
        err(f"Camera {number} is not one of this computer's (runumm surveillance status)")
        return 1
    if a is base and not router_here(cfg):
        err("This camera is all that surveillance does on this computer: turn it off instead (runumm surveillance stop)")
        return 1
    n = int(number) if number.isdigit() else None
    it = next((c for c in rep['cameras'] if c['name'] == a.display_name and c['node'] in ('', rep['node'])), None)
    if it and isinstance(it['camera'], int):
        n = it['camera']                      # its number may have been changed since
    with_it = [c['camera'] for c in rep['cameras'] if c['mode'] == 'with' and c['with'] == n]
    if with_it:
        err(f"{_cameras_said(with_it)[0].upper()}{_cameras_said(with_it)[1:]} {'are' if len(with_it) > 1 else 'is'} recorded with camera {n}: "
            "change that first, under When to record")
        return 1
    control = _controls(cfg).get(n)
    if control is not None and not control.name.startswith('camera-control-'):
        control = None                        # umm.conf's own
    gone = [x for x in (a, control) if x is not None]
    _surveillance_stop(ProcessManager(cfg, debug=debug), cfg, gone)
    local = _local_path(cfg)
    text = local.read_text(encoding='utf-8')
    # the first one is umm.conf's: left out, and its settings kept for its return
    text = _without_sections(text, {f'{kind}.{x.name.lower()}' for x in gone if x is not base for kind in ('agent', 'startup')})
    if a is base:
        text = _with_agent(text, cfg, base, False)
    chosen = re.search(r'(?ims)^\[surveillance\][^\[]*?^agents\s*[=:]\s*(.*?)$', text)
    if chosen and chosen.group(1).strip():
        left = [w for w in chosen.group(1).replace(',', ' ').split() if w not in {x.name for x in gone}]
        text = _with_setting(text, 'agents', ' '.join(left) or None, SURVEILLANCE)
    if n in cfg.cameras_unwatched:
        text = _with_setting(text, 'unwatched', ' '.join(str(x) for x in cfg.cameras_unwatched if x != n) or None, SURVEILLANCE)
    if _write_local_checked(cfg, text, f"Camera {'' if n is None else f'{n} '}is removed; what it recorded is kept"):
        return 1
    if not [c for c in rep['cameras'] if c is not it and c['state'] != 'missing']:
        warn("That was the only camera: nothing is recorded here until you add one")
    cfg = _read_again(cfg)
    _reload_settings(cfg)
    return _know_cameras(cfg, sorted(set(cfg.cameras_expected) - {n})) if n in cfg.cameras_expected else 0


def _to_agents(cfg: Config, messages: List[str]) -> bool:
    """Send MESSAGES, typed as in umm.conf, to whoever takes them."""
    from umm.agent import UMMAgent
    from umm.tools.send import parse_message
    import contextlib, io
    if not messages or not _port_open(cfg.router, cfg.port):
        return False
    agent = UMMAgent(host=cfg.router, port=cfg.port, process_name='umm_ctl-surveillance')
    if not agent.connect():
        return False
    try:
        for m in messages:
            with contextlib.redirect_stdout(io.StringIO()):
                mtype, subtype, tlvs = parse_message(m)
            agent.send(mtype, subtype, tlvs)
        time.sleep(0.3)
    finally:
        agent.disconnect()
    return True


def _starts_recordings(cfg: Config) -> bool:
    """Whether this is the machine that starts the recordings, and has the
    Observer: the one where the cameras are set up and remembered."""
    return any(a.surveillance for a in _controls(cfg).values()) \
        and any(a.surveillance and a.module == OBSERVER_MODULE for a in cfg.agents.values())


def _know_cameras(cfg: Config, numbers: List[int]) -> int:
    """Remember that there should be these cameras, and tell the Observer,
    which says when one is not there."""
    local, before = _local_path(cfg), set(cfg.cameras_expected)
    text = local.read_text(encoding='utf-8') if local.exists() else ''
    text = _with_setting(text, 'cameras', ' '.join(map(str, numbers)) or None, SURVEILLANCE)
    if _write_local_checked(cfg, text, f"The cameras there should be: {', '.join(map(str, numbers)) or 'none'}"):
        return 1
    _reload_settings(cfg)
    _to_agents(cfg, [f'Observer,Expect Int[index] {n}' + ('' if n in numbers else ' Bool[on] false')
                     for n in sorted(before ^ set(numbers))])
    return 0


def _remember_cameras(cfg: Config, rep: dict) -> bool:
    """The cameras that are on in the report REP are ones there should be."""
    new = {c['camera'] for c in rep.get('cameras', []) if c.get('new')}
    return bool(new) and _know_cameras(cfg, sorted(new | set(cfg.cameras_expected))) == 0


def _surveillance_record(cfg: Config, words: List[str]) -> int:
    """runumm surveillance record CAMERA itself | with CAMERA | always | never
    [after SECONDS] [watched] [also CAMERA ... | also none]."""
    low = [w.lower() for w in words]
    also = None
    if 'also' in low:
        i = low.index('also')
        also, low = low[i + 1:], low[:i]
        also = [] if also == ['none'] else also or ['?']
    watch = low[-1:] == ['watched']
    low = low[:-1] if watch else low
    after = None                              # not said: as it is
    if 'after' in low:
        i = low.index('after')
        after, low = ' '.join(low[i + 1:]), low[:i]
    number, how = low[:1], low[1:2]
    with_ = low[2:]
    if not (number and number[0].isdigit() and how and how[0] in ('itself', 'with', 'always', 'never')
            and (len(with_) == 1 and with_[0].isdigit() if how == ['with'] else not with_)
            and (after is None or after.isdigit() and int(after) <= 86400 and how[0] in ('itself', 'with'))
            and (also is None or all(w.isdigit() for w in also))):
        err("runumm surveillance record CAMERA itself, with CAMERA, always or never "
            "[after SECONDS] [watched] [also CAMERA ... or none]")
        return 2
    n, how = int(number[0]), how[0]
    source = int(with_[0]) if with_ else None
    also = None if also is None else {int(w) for w in also}
    if not _starts_recordings(cfg):
        err("This computer does not start the recordings: do it on the main one, "
            "which has CameraControl and the Observer")
        return 1
    rep = _surveillance_now(cfg)
    cams = {c['camera']: c for c in rep['cameras']}
    by_type = {a.agent_type: a for a in cfg.agents.values() if a.agent_type}

    follows = {x: c['with'] for x, c in cams.items() if c['mode'] == 'with'}
    was = {x for x, y in follows.items() if y == n}
    followers = was if also is None else also
    changes = {n: (how, source)}
    changes.update({x: ('with', n) for x in followers - was})
    changes.update({x: ('itself', None) for x in was - followers})
    # what cannot be: only a camera that is itself watched can start others
    wrong = None
    lost = sorted(x for x in changes if x not in cams or not cams[x].get('control'))
    if lost:
        wrong = f"No CameraControl answers for camera {' or '.join(map(str, lost))}"
    elif source == n or n in followers:
        wrong = f"Camera {n} cannot be recorded with itself: say itself"
    elif source is not None and source not in cams:
        wrong = f"There is no camera {source}"
    elif source is not None and (source in follows or source in followers):
        wrong = f"Camera {source} is itself recorded with another: choose the one that is watched"
    elif source is not None and followers:
        many = len(followers) > 1
        wrong = (f"Camera{'s' * many} {' and '.join(map(str, sorted(followers)))} {'are' if many else 'is'} recorded with camera {n}, "
                 "so that one has to be watched itself")
    elif [x for x in followers if x in follows.values()]:
        x = next(x for x in followers if x in follows.values())
        wrong = f"Others are recorded with camera {x}, so it has to be watched itself"
    if wrong:
        err(wrong)
        return 1

    local = _local_path(cfg)
    text = local.read_text(encoding='utf-8') if local.exists() else ''
    messages, quoted = [], lambda k, v: f'Char[name] "{k}" Char[value] "{v}"'
    for x, (mode, src) in sorted(changes.items()):
        c = cams[x]
        a = by_type.get(c['control'])
        if a is None:
            err(f"Camera {x}'s CameraControl is not one of this computer's")
            return 1
        now = dict(c.get('settings') or {})
        new = {**now, 'with': str(src or '')}
        if mode in ('always', 'never'):
            new['cause'] = {'always': 'always', 'never': 'off'}[mode]
        elif now.get('cause') in ('always', 'off'):
            new['cause'] = 'both'
        if x == n and after is not None:
            new['after'] = str(int(after))
        if new != now:
            messages.append(f"{a.agent_type},105 " + ' '.join(quoted(k, new[k]) for k in new if new[k] != now.get(k)))
        drop, others = set(), []
        for _, line in cfg.message_sections.get(('startup', a.name.lower()), ('', []))[1]:
            (drop.add if re.match(rf'\s*(?:{a.agent_type}|{re.escape(a.display_name)}),(?:105|Set)\b', line)
             else others.append)(line)
        text = _with_startup_lines(text, a.name, drop,
                                   [f'{a.agent_type},105 {quoted(k, v)}' for k, v in new.items()], others)
    # the Observer need not look at one that is not to be watched
    out = set(cfg.cameras_unwatched)
    for x, (mode, _) in changes.items():
        starts_others = bool(followers) if x == n else False
        if mode == 'itself' or starts_others or (x == n and watch):
            out.discard(x)
        else:
            out.add(x)
    text = _with_setting(text, 'unwatched', ' '.join(map(str, sorted(out))) or None, SURVEILLANCE)
    said = {'itself': 'when something happens on it', 'with': f'when something happens on camera {source}',
            'always': 'always', 'never': 'never'}[how]
    if after is not None:
        said += f', and for {int(after)} seconds more'
    if _write_local_checked(cfg, text, f"Camera {n} is recorded {said}"
                            + (f"; camera{'s' * (len(followers) > 1)} {' and '.join(map(str, sorted(followers)))} with it" if followers else '')):
        return 1
    _reload_settings(cfg)
    messages += [f'Observer,Ignore Int[index] {x}' + ('' if x in out else ' Bool[on] false')
                 for x in sorted(set(cfg.cameras_unwatched) ^ out)]
    if messages and not _to_agents(cfg, messages):
        warn("UMM is not running: it is for its next start")
    return 0


def _web_page(cfg: Config, module: str, port: int) -> Optional[str]:
    """The address on this machine of the web page of a viewer that runs here."""
    for a in cfg.agents.values():
        if a.module == module and a.status() == 'running':
            o = list(a.options)
            for i, w in enumerate(o):
                if w == '--http' and i + 1 < len(o):
                    port = int(o[i + 1])
                elif w.startswith('--http='):
                    port = int(w[7:])
            return f'http://localhost:{port}/'
    return None


def _console_page(cfg: Config) -> Optional[str]:
    """The web console's address on this machine, if one answers here."""
    host = (cfg.gui_host or '').strip()
    if host in ('', 'all', '*', '0.0.0.0', '127.0.0.1', '::1', '::'):
        host = 'localhost'
    if not cfg.gui_port or not _port_open(host, cfg.gui_port):
        return None
    return f"http://{f'[{host}]' if ':' in host else host}:{cfg.gui_port}/"


def _cameras_to_add(cfg: Config, cams: list) -> list:
    """This computer's cameras that no camera agent has yet: [{'device',
    'network'}].  Which ones are plugged in, its camera agent says."""
    from media.camera import network
    here = [c for c in cams if c['node'] in ('', node_name(cfg)) and c['state'] != 'missing']
    used = {c['device'].lower() for c in here}
    base = _first_camera(cfg)
    usb = ['default'] if base is not None and not base.surveillance and not here else []
    for c in here:
        usb += [d for d in c['devices'] if d not in usb and not d.startswith('Capture screen')]
    if 'default' in used and len(usb) == 1:
        usb = []                              # that one is the default
    return [{'device': d, 'network': True} for d in (c.name for c in network.load()[0].values()) if d.lower() not in used] \
        + [{'device': d, 'network': False} for d in usb if d.lower() not in used]


def _surveillance_now(cfg: Config, agent=None) -> dict:
    """The report, asked once.  AGENT: one already connected."""
    from media.camera import surveillance as S
    from umm.agent import UMMAgent
    ours = [a for a in cfg.agents.values() if a.surveillance]
    group = {a.name for a in cfg.get_group(SURVEILLANCE)}
    every = [{'name': a.name, 'display_name': a.display_name, 'state': a.state()['state'],
              'mtype': a.agent_type,
              'description': a.description or '', 'chosen': a.surveillance}
             for a in cfg.agents.values() if a.surveillance or a.name in group]
    here = [{k: a[k] for k in ('name', 'display_name', 'state')} for a in every if a['chosen']]
    rep = {'ok': False, 'on': cfg.surveillance_on, 'cameras': [], 'recordings': None,
           'router': False,
           'problems': [f"UMM is not running: no router answers at {cfg.router}:{cfg.port}."]}
    own = None
    if agent is None and _port_open(cfg.router, cfg.port):
        own = agent = UMMAgent(host=cfg.router, port=cfg.port, process_name='umm_ctl-surveillance')
        if not own.connect():
            agent = None
    if agent is not None:
        try:
            names = S.running(agent)
            controls = {a.agent_type for a in _controls(cfg).values() if a.agent_type}
            controls |= {mt for n, mt in names if n.startswith('CameraControl') and mt}
            rep = S.report(S.ask(agent, controls or (S.MT_CONTROL,), there=[mt for _, mt in names]), cfg.surveillance_on,
                           any(n.startswith('CameraDatabase') for n, _ in names), cfg.cameras_expected,
                           router_here(cfg) and _encrypting(cfg))
            sets = cfg.surveillance_on and _starts_recordings(cfg)
            for c in rep['cameras']:                  # for its tab: several are the same program
                c['control_name'] = next((n for n, mt in names if mt and mt == c['control']), None)
                c['new'] = sets and c['state'] == 'on' and isinstance(c['camera'], int) \
                    and c['camera'] not in cfg.cameras_expected
            first = _first_camera(cfg)
            added = {a.display_name for a in cfg.agents.values() if a.module == CAMERA_MODULE and a.copy_of
                     and a.name.startswith('camera-')}
            for c in rep['cameras']:                  # those that surveillance remove takes out
                mine = c['name'] in added and c['node'] in ('', node_name(cfg))
                c['added'] = next((a.name[len('camera-'):] for a in cfg.agents.values()
                                   if mine and a.display_name == c['name']), None)
                c['first'] = bool(first and first.surveillance and c['name'] == first.display_name
                                  and c['state'] != 'missing' and c['node'] in ('', node_name(cfg)))
            rep['to_add'] = _cameras_to_add(cfg, rep['cameras']) if cfg.surveillance_on else []
            rep['router'] = bool(names)
            rep['no_camera'] = cfg.surveillance_on and not rep['cameras'] and not any(
                a.surveillance and a.module == CAMERA_MODULE for a in cfg.agents.values())
            if rep['no_camera']:              # its cameras were removed
                rep['problems'] = [p for p in rep['problems'] if not p.startswith('No camera answers')]
                if not cfg.surveillance_other:
                    rep['problems'].append('There is no camera: add one.')
                rep['ok'] = not rep['problems']
            _other_report(cfg, rep, S.bridge(agent, OTHER_LINK) if cfg.surveillance_other else None)
            rep['mtypes'] = sorted({mt for _, mt in names if mt})
        finally:
            if own is not None:
                own.disconnect()
    down = [a['name'] for a in here if a['state'] != 'running']
    rep.update(here=here, agents=every, node=node_name(cfg), router_here=router_here(cfg),
               sets_recording=_starts_recordings(cfg), console=_console_page(cfg),
               live=_web_page(cfg, 'media.camera.viewer', 8910),
               replay=_web_page(cfg, 'media.camera.recording_viewer', 8911))
    if rep.get('other') and rep['live']:
        rep['other']['watch'] = _others_live(rep['live'])
    from umm.tools import autostart
    note = _keeper_note(cfg)
    rep['autostart'] = autostart.state(UMM_ROOT)
    rep['encrypted'] = _encryption_report(cfg)
    rep['resuming'] = note.get('state') if note.get('state') in ('starting', 'waiting') \
        and time.time() - note['at'] < 150 else None
    if not cfg.surveillance_on and len(down) == len(ours) and not rep['cameras']:
        rep['problems'] = []                      # off, which is no fault
    if cfg.surveillance_on and down:
        rep['ok'] = False
        rep['problems'].append(f"Not running on this machine: {', '.join(down)}.")
    return rep


# ── staying on: awake, and back after a power cut ────────────────────────────

KEEPER = 'surveillance-keep'                  # its note, lock and log in .pids


def _keeper_note(cfg: Config) -> dict:
    """What the keeper last said: {'state': starting, waiting or on, 'at'}."""
    try:
        d = json.loads((cfg.pid_dir / f'{KEEPER}.json').read_text(encoding='utf-8'))
        return d if isinstance(d, dict) and isinstance(d.get('at'), (int, float)) else {}
    except (OSError, ValueError):
        return {}


def _keeper_say(cfg: Config, state: Optional[str]) -> None:
    path = cfg.pid_dir / f'{KEEPER}.json'
    try:
        if state is None:
            path.unlink()
            return
        part = path.with_suffix('.part')
        part.write_text(json.dumps({'state': state, 'at': time.time()}), encoding='utf-8')
        os.replace(str(part), str(path))
    except OSError:
        pass


def _keeper_lock(cfg: Config, wait: float = 45):
    """One keeper for each UMM folder: the lock, held while the file is open,
    or None.  One that is just ending is waited for."""
    f = open(cfg.pid_dir / f'{KEEPER}.lock', 'a+')
    until = time.monotonic() + wait
    while True:
        try:
            if sys.platform == 'win32':
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except OSError:
            if time.monotonic() >= until:
                f.close()
                return None
            time.sleep(1)


def _keeper_start(cfg: Config, resume: bool = False) -> None:
    """Leave the keeper running in the background, if surveillance is on."""
    if not cfg.surveillance_on or os.environ.get('UMM_KEEPER'):
        return                                    # or it is the keeper that starts UMM
    if not resume and not any(a.surveillance and a.status() == 'running' for a in cfg.agents.values()):
        return
    cfg.pid_dir.mkdir(parents=True, exist_ok=True)
    kw = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW} \
        if sys.platform == 'win32' else {'start_new_session': True}
    export_mode(cfg)
    with open(cfg.pid_dir / f'{KEEPER}.log', 'ab') as out:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--config',
                          str(cfg.config_files[0].resolve()), 'surveillance', 'keep']
                         + (['resume'] if resume else []), cwd=str(UMM_ROOT), stdin=subprocess.DEVNULL,
                         stdout=out, stderr=subprocess.STDOUT, **kw)


def _new_cameras(cfg: Config, seen: set, asked: set) -> set:
    """Cameras that are on and nothing here records yet, such as one on a
    computer that has just joined: each is set up once, as UMM Surveillance's
    window does, which may be closed.  SEEN: those of the last look, so that
    an open window is first.  Returns this look's."""
    if not _starts_recordings(cfg):
        return set()
    now = {c['camera'] for c in _surveillance_now(cfg).get('cameras', [])
           if c.get('state') == 'on' and (c.get('no_control') or c.get('new'))} - asked
    if now & seen:
        asked |= now
        subprocess.call([sys.executable, str(Path(__file__).resolve()), '--config',
                         str(cfg.config_files[0].resolve()), 'surveillance', 'controls'],
                        cwd=str(UMM_ROOT), stdin=subprocess.DEVNULL)
    return now


def _surveillance_keep(cfg: Config, resume: bool = False, every: float = 10) -> int:
    """In the background while surveillance is on and its agents run here: the
    computer is kept awake, and a new camera set up to be recorded.  RESUME: it has just started, so UMM is started
    first, once the main computer answers if this one joins another's."""
    from umm.tools import autostart
    say = lambda text: print(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {text}", flush=True)   # noqa: E731
    lock = _keeper_lock(cfg)
    if lock is None:
        return 0
    before, awake = _keeper_note(cfg), autostart.Awake()
    conf = str(cfg.config_files[0].resolve())
    ours = lambda: [a for a in cfg.agents.values() if a.surveillance]                       # noqa: E731
    # some disks (HFS+) keep the time to the second only
    stamp = lambda: [(p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else 0           # noqa: E731
                     for p in (cfg.config_files[0], _local_path(cfg), RECORDING_KEY)]
    try:
        held = awake.hold()
        say(f"keeping this computer awake ({', '.join(held)})" if held
            else 'this system has no way to be kept awake')
        if resume:
            env, tries = {**os.environ, 'UMM_KEEPER': '1'}, 0
            while cfg.surveillance_on:
                if router_here(cfg) or _port_open(cfg.router, cfg.port):
                    tries += 1
                    _keeper_say(cfg, 'starting')
                    say(f'starting surveillance (try {tries})')
                    subprocess.call([sys.executable, str(Path(__file__).resolve()), '--config', conf,
                                     'surveillance', 'start'], cwd=str(UMM_ROOT), env=env,
                                    stdin=subprocess.DEVNULL)
                    cfg = _read_again(cfg)
                    if any(a.status() == 'running' for a in ours()):
                        break
                else:
                    if not tries:
                        say(f'waiting for the main computer, {cfg.router}:{cfg.port}')
                    tries = tries or 1
                    _keeper_say(cfg, 'waiting')
                time.sleep(min(60, 5 * tries))
                cfg = _read_again(cfg)
            if cfg.surveillance_on and before and router_here(cfg):
                threading.Thread(target=_tell_back, args=(cfg, before['at'], say), daemon=True).start()
        else:
            try:
                autostart.keep_right(UMM_ROOT, conf, cfg.mode.upper())
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                say(f'starting by itself: {exc}')
        read, idle, said, looked, seen, asked = stamp(), 0, 0.0, time.monotonic(), set(), set()
        while cfg.surveillance_on and idle < 4:
            if time.monotonic() - said > 60 or not said:
                said = time.monotonic()
                _keeper_say(cfg, 'on')            # also when it was last on, after a power cut
            time.sleep(every)
            if stamp() != read:
                try:
                    read, cfg = stamp(), _read_again(cfg)
                except Exception as exc:          # half written
                    say(f'settings not read: {exc}')
                    read = None
            idle = 0 if any(a.status() == 'running' for a in ours()) else idle + 1
            if not idle and cfg.surveillance_on and time.monotonic() - looked > 30:
                try:
                    seen = _new_cameras(cfg, seen, asked)
                except Exception as exc:
                    say(f'looking for new cameras: {type(exc).__name__}: {exc}')
                looked = time.monotonic()
        say('surveillance is off' if not cfg.surveillance_on else 'UMM was stopped')
        _keeper_say(cfg, None)
        return 0
    finally:
        awake.release()
        lock.close()


def _tell_back(cfg: Config, off_since: float, say, waits=(0, 60, 120, 300, 600, 900, 1800)) -> None:
    """Surveillance is back after the computer went off: told as CameraDown is
    set to tell of a camera, if by message.  The internet may take longer to
    come back than UMM, so it is tried again for an hour."""
    from media.camera import surveillance as S
    from umm.agent import UMMAgent
    from umm.core.meta import CHAR_META_TO, CHAR_META_SUBJECT, CHAR_META_TEXT
    from media.camera.common import fields, CHAR
    down = next((a for a in cfg.agents.values() if any('camera_down.fsm' in o for o in a.options)), None)
    if down is None or not down.agent_type:
        return
    agent = UMMAgent(host=cfg.router, port=cfg.port, process_name='umm_ctl-surveillance')
    try:
        if not agent.connect():
            return
        doc = S.ask(agent, (down.agent_type,), there=[mt for _, mt in S.running(agent)]).get('controls', {}).get(str(down.agent_type)) or {}
        if S._setting(doc, 'tell') not in ('message', 'both'):
            return
        who, sent = S._setting(doc, 'who') or 'me', threading.Event()

        def result(msg):
            f = fields(msg)
            if f.get(('Char', CHAR_META_TO)) == who and any(v for (kind, _), v in f.items() if kind == 'Bool'):
                sent.set()
        agent.register(mtype=22, subtype=102, callback=result)
        when = lambda t: time.strftime('%H:%M' if time.time() - t < 72000 else '%H:%M on %d %B',  # noqa: E731
                                       time.localtime(t))
        back = when(time.time())
        for wait in waits:
            time.sleep(wait)
            agent.send(22, 101, [
                CHAR.make_tlv(who, meta=CHAR_META_TO),
                CHAR.make_tlv('Surveillance is on again', meta=CHAR_META_SUBJECT),
                CHAR.make_tlv(f'Surveillance on {node_name(cfg)} is on again, since {back}. '
                              f'It had stopped at about {when(off_since)}, when the computer went off or restarted.',
                              meta=CHAR_META_TEXT)])
            if sent.wait(45):
                say(f'told {who} that it is on again')
                return
        say(f'could not tell {who} that it is on again')
    except Exception as exc:
        say(f'telling that it is on again: {type(exc).__name__}: {exc}')
    finally:
        agent.disconnect()


def _video_missing(cfg: Config, window: bool = False) -> bool:
    """Linux: whether the app's own window is there, or wanted, and could
    not play the cameras' video, or nothing here could.  Not when the browser was chosen for good."""
    if not sys.platform.startswith('linux'):
        return False
    from umm.tools.needs import h264_works, has_window_video
    import umm_manager as mgr
    if has_window_video() or not mgr.has_display():
        return False
    if h264_works() is False:                     # Fedora: Firefox uses the same library
        return True
    if mgr.load_prefs().get('window_offer') == 'no':
        return False
    vpy = UMM_ROOT / '.venv' / 'bin' / 'python3'
    return window or mgr.has_webkit(str(vpy) if vpy.exists() else cfg.python)


def _surveillance_packages(cfg: Config, gaps: list, web: bool, window: bool) -> List[str]:
    """Linux: the system packages surveillance needs and this machine lacks,
    which only an administrator can install.  Those of the app's window are
    there only when it is asked for: the browser does as well."""
    if not sys.platform.startswith('linux'):
        return []
    from umm.tools.needs import installer, VIDEO_PACKAGES, WINDOW_PACKAGES
    inst = installer()
    if inst is None or not inst.sudo:
        return []
    vpy = UMM_ROOT / '.venv' / 'bin' / 'python3'
    venv_ok = vpy.exists() and _has_module(str(vpy), 'pip')
    camera = any(g.need.name == 'camera' for g in gaps) and not _whisper_venv_python().exists()
    pkgs: List[str] = []
    if (((web or window) and not venv_ok) or camera) and _needs_venv_support(cfg.python):
        pkgs += _venv_packages()
    for g in gaps:
        pkg = g.need.package_for(inst.name) if g.need.kind == 'program' else None
        if pkg and pkg not in pkgs:
            pkgs.append(pkg)
    if _video_missing(cfg, window):
        pkgs += [p for p in VIDEO_PACKAGES.get(inst.name, []) if p not in pkgs]
    if window:
        import umm_manager as mgr
        if mgr.has_display() and not mgr.has_webkit(str(vpy) if venv_ok else cfg.python):
            pkgs += [p for p in WINDOW_PACKAGES.get(inst.name, []) if p not in pkgs]
    return pkgs


WINDOW_VIDEO = "playing the cameras' video on this computer"


def _surveillance_setup(cfg: Config, words: List[str], as_json: bool = False) -> int:
    """runumm surveillance setup [check] [window]: installs what this
    machine's surveillance agents need and lack, without asking: for the
    switch in UMM Surveillance.  window: the app's own window too.  check:
    only says what is missing."""
    if set(words) - {'check', 'window'}:
        err('runumm surveillance setup, or setup check')
        return 2
    gaps = _find_gaps(cfg, [a for a in cfg.agents.values() if a.surveillance])
    web = not _has_module(cfg.python, 'websockets')
    pkgs = _surveillance_packages(cfg, gaps, web, 'window' in words)
    if 'check' in words:
        what = (['the web console and the camera viewer'] if web else []) \
            + [re.sub(r' \(runumm setup.*\)$', '', g.need.purpose) for g in gaps] \
            + ([WINDOW_VIDEO] if pkgs and _video_missing(cfg) else [])
        cmds, manual = _gap_commands(gaps, True)
        doc = {'missing': what, 'sudo': bool(pkgs) or any(c[:1] == ['sudo'] for c in cmds),
               'by_hand': [n.label for n in manual]}
        if as_json:
            print_json(doc)
        elif what:
            info(f"To be installed, for {', '.join(what)}: runumm surveillance setup")
        else:
            ok('Everything surveillance needs is installed')
        return 1 if what else 0
    me, bad = [sys.executable, str(Path(__file__).resolve()), '--config', str(cfg.config_files[0].resolve())], 0
    if pkgs:                                      # all of them at once: one password
        if not _system_install(pkgs, 'System packages are missing', sys.stdin.isatty()):
            return 1
        gaps = _find_gaps(cfg, [a for a in cfg.agents.values() if a.surveillance])
    if web:                                       # it may make the .venv, which is then used
        bad += subprocess.call([*me, 'setup', '--defaults'], cwd=str(UMM_ROOT), stdin=subprocess.DEVNULL) != 0
        cfg = _read_again(cfg)
        web = not _has_module(cfg.python, 'websockets')
        gaps = _find_gaps(cfg, [a for a in cfg.agents.values() if a.surveillance])
    if gaps and not _install_gaps(cfg, gaps, ask=False):
        bad += 1
        err('Not everything the cameras need could be installed')
    if web:
        err('The packages UMM needs could not be installed: the UMM Manager\'s Setup page says more')
        return 1
    if 'window' in words:                         # it works in the browser too, so it is no failure
        subprocess.call([sys.executable, str(UMM_ROOT / 'umm_manager.py'), '--install-window',
                         '--folder', str(UMM_ROOT)], stdin=subprocess.DEVNULL)
    if gaps and _find_gaps(_read_again(cfg), [a for a in cfg.agents.values() if a.surveillance]):
        return 1
    ok('Everything surveillance needs is installed')
    return 0


def _surveillance_autostart(cfg: Config, words: List[str], as_json: bool = False) -> int:
    """runumm surveillance autostart [on | off]: whether it starts when the
    computer does."""
    from umm.tools import autostart
    want = words[0].lower() if words else ''
    if len(words) > 1 or want not in ('', 'on', 'off'):
        err('runumm surveillance autostart, autostart on or autostart off')
        return 2
    try:
        if want == 'on':
            autostart.turn_on(UMM_ROOT, str(cfg.config_files[0].resolve()), cfg.mode.upper())
        elif want == 'off':
            if autostart.state(UMM_ROOT)['other']:
                info('It is another UMM folder that starts by itself: left as it is')
            else:
                autostart.turn_off()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        err(f'It cannot be made to start by itself: {exc}')
        return 1
    st = autostart.state(UMM_ROOT)
    if as_json:
        print_json(st)
        return 0
    if st['on']:
        ok('Surveillance starts by itself when this computer starts'
           + ('' if cfg.surveillance_on else ', once it is on: runumm surveillance'))
        for text in st['obstacles']:
            warn(text)
        if want == 'on':
            info('Restart the computer once while you are there, to see that it comes back')
    else:
        info('Surveillance does not start by itself'
             + (f": {st['other']} does" if st['other'] else ' when this computer starts')
             + ('' if want == 'off' else '. To have it do so: runumm surveillance autostart on'))
    return 0


TURN_OFF, LEAVE_ON = 'Turn it off', 'Leave it on'
DIALOG_WAIT = 8              # seconds for umm_dialog to start


def _surveillance_ask(cfg: Config, debug: bool = False, wait: int = 120) -> int:
    """Whether to turn surveillance off, asked in a window by umm_dialog,
    which is started if it is not running here.  The last line said is JSON:
    {"answer": "off" or "on"}, or {"answer": null, "why": ...} if it could not
    be asked.  Not answered within WAIT seconds, surveillance stays on."""
    import queue
    from media.camera import surveillance as S
    from umm.agent import UMMAgent
    from umm.core.messages import MType
    from umm.modules import dialog as D

    def said(answer, why='') -> int:
        print(json.dumps({'answer': answer, 'why': why}), flush=True)
        return 0
    box = next((a for a in cfg.agents.values() if a.module == 'umm.modules.dialog'), None)
    if box is None:
        return said(None, 'there is no umm_dialog here')
    if not router_here(cfg):              # its windows are on the main machine's screen
        return said(None, 'this machine uses the router on another')
    if not _port_open(cfg.router, cfg.port):
        return said(None, 'UMM is not running')
    mtype = box.agent_type or int(MType.DIALOG)
    if box.state()['state'] != 'running':
        cmd_start(cfg, box.name, ProcessManager(cfg, debug=debug))
    agent = UMMAgent(host=cfg.router, port=cfg.port, process_name='umm_ctl-surveillance')
    if not agent.connect():
        return said(None, 'the router did not answer')
    heard: queue.Queue = queue.Queue()

    def on_answer(msg) -> None:
        # an Answer does not say to which Alert: these buttons are only ours,
        # and one with no button says why there was no window
        button = why = ''
        for t in D.decode_all(msg.tdata.value) if msg.tdata and msg.tdata.value else []:
            if t.type_id == D.TLV_STRING and t.meta == D.CHAR_META_BUTTON:
                button = D._plain(t)
            elif t.type_id == D.TLV_STRING and t.meta == D.CHAR_META_TEXT:
                why = D._plain(t)
        if button in (TURN_OFF, LEAVE_ON) or not button:
            heard.put((button, why))
    try:
        until = time.time() + DIALOG_WAIT
        while mtype not in {mt for _, mt in S.running(agent, 0.5)}:
            if time.time() > until:
                return said(None, 'umm_dialog did not start')
        agent.register(mtype=mtype, subtype=D.ST_ANSWER, callback=on_answer)
        time.sleep(0.2)
        agent.send(mtype, D.ST_ALERT, [
            D._text('Turn surveillance off on this computer?\n\n'
                    'Its cameras stop, and nothing is recorded until you turn it on again.',
                    D.CHAR_META_TEXT),
            D._text('UMM Surveillance', D.CHAR_META_SUBJECT),
            D._text(LEAVE_ON, D.CHAR_META_BUTTON), D._text(TURN_OFF, D.CHAR_META_BUTTON),
            D._text('warning', D.CHAR_META_ICON), D._int(wait, D.INT_META_TIMEOUT)])
        try:
            button, why = heard.get(timeout=wait + 5)
        except queue.Empty:
            return said('on', 'not answered')
        if button:
            return said('off' if button == TURN_OFF else 'on')
        return said('on', why) if why in ('timed out', 'closed') else said(None, why)
    finally:
        agent.disconnect()


def _surveillance_watch(cfg: Config, every: float = 2.0) -> int:
    """The report as a line of JSON, again and again on one connection, until
    whoever started this goes (its end of standard input closes)."""
    from umm.agent import UMMAgent

    def gone():
        try:
            while sys.stdin.buffer.read(1):
                pass
        finally:
            os._exit(0)
    threading.Thread(target=gone, daemon=True).start()
    stamp = lambda: [p.stat().st_mtime_ns if p.exists() else 0             # noqa: E731
                     for p in (cfg.config_files[0], _local_path(cfg), RECORDING_KEY)]
    read, agent, failed = stamp(), None, 0
    while True:
        try:
            if stamp() != read:
                read = stamp()
                cfg = _read_again(cfg)
            if agent is None and _port_open(cfg.router, cfg.port):
                agent = UMMAgent(host=cfg.router, port=cfg.port, process_name='umm_ctl-surveillance')
                if not agent.connect():
                    agent = None
            rep = _surveillance_now(cfg, agent)
            if agent is not None and not rep['router']:
                agent.disconnect()                # it went: a new connection next time
                agent = None
            failed = 0
        except Exception as exc:                  # the router went, or umm.local.conf is half written
            if agent is not None:
                try:
                    agent.disconnect()
                except Exception:
                    pass
                agent = None
            failed += 1
            if failed == 1:
                continue                          # at once, with a new connection
            rep = {'error': f'{type(exc).__name__}: {exc}'}
        try:
            print(json.dumps(rep), flush=True)
        except OSError:
            return 0
        time.sleep(every)


def _surveillance_report(cfg: Config, as_json: bool = False, wait: float = 0,
                         controls: bool = False) -> int:
    """Print whether the cameras are watched and recorded; asked again for up
    to WAIT seconds while something is not right yet, or until nothing has
    changed for a while.  CONTROLS: a camera without a CameraControl gets
    one.  0 if all is well."""
    from media.camera import surveillance as S
    if wait and not as_json:
        info("Checking that it is all working (this can take half a minute)...")
    until, faults, since = time.monotonic() + wait, None, 0.0
    while True:
        rep = _surveillance_now(cfg)
        now, was = time.monotonic(), faults
        faults = [rep['problems'], [c['problems'] for c in rep['cameras']]]
        since = now if faults != was else since
        if controls and now - since > 3 and _add_controls(cfg, rep):
            cfg, controls, faults = _read_again(cfg), False, None
            until = max(until, now + 15)
            continue
        if not wait or rep['ok'] or now >= until or now - since > 12:
            break
        time.sleep(1.5)
    if wait and _remember_cameras(cfg, rep):
        cfg = _read_again(cfg)
    here = rep['here']
    if as_json:
        print_json(rep)
        return 0 if rep['ok'] else 1
    head("Surveillance")
    print()
    print(f"  {'On' if cfg.surveillance_on else 'Off'} on this machine"
          f" ({', '.join(a['name'] for a in here)})")
    print()
    for kind, text in S.lines(rep):
        {'ok': ok, 'bad': warn, 'info': info}[kind](text)
    print()
    if rep['ok']:
        ok("It is all working")
    elif rep['cameras'] or cfg.surveillance_on:
        warn("Something needs putting right: see above")
    else:
        info("Start it: runumm surveillance")
    return 0 if rep['ok'] else 1


def _set_local_python(cfg: Config, python: str, section: str = 'settings') -> Path:
    """Set python = ... under [section] (default [settings]) in the local
    overlay, keeping the rest of the file (comments included) as it is."""
    return _set_local_setting(cfg, 'python', python, section)


def _local_path(cfg: Config) -> Path:
    return cfg.config_files[1] if len(cfg.config_files) > 1 \
        else default_local_conf(cfg.config_files[0])


def _set_local_setting(cfg: Config, key: str, value: Optional[str],
                       section: str = 'settings') -> Path:
    """Set key = value under [section] in the local overlay (umm.local.conf),
    keeping the rest of the file (comments included) as it is; value None
    removes the line."""
    local = _local_path(cfg)
    text = local.read_text(encoding='utf-8') if local.exists() else ''
    local.write_text(_with_setting(text, key, value, section), encoding='utf-8')
    if os.name == 'posix':          # validate warns if others can change it
        os.chmod(local, local.stat().st_mode & ~0o022)
    return local


def _with_setting(text: str, key: str, value: Optional[str], section: str = 'settings') -> str:
    """TEXT (a config file) with key = value under [section]: the key's line
    replaced, or added at the end of the section, or the section added;
    value None removes the line.  Everything else is kept as it is."""
    lines = text.splitlines()
    new = None if value is None else f"{key} = {value}"
    out, in_section, done = [], False, False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith('['):
            if in_section and not done and new:
                gap = 0                       # before the blank lines that end the section
                while gap < len(out) and not out[len(out) - 1 - gap].strip():
                    gap += 1
                out.insert(len(out) - gap, new)
                done = True
            in_section = stripped.lower() == f'[{section.lower()}]'
        elif in_section and re.match(re.escape(key) + r'\s*[=:]', stripped):
            if not done and new:
                out.append(new)
            done = True
            continue
        out.append(line)
    if in_section and not done and new:
        out.append(new)
        done = True
    if not done and new:
        out += ([''] if out and out[-1].strip() else []) + [f'[{section}]', new]
    return '\n'.join(out) + '\n'


def _write_local_checked(cfg: Config, text: str, what: str) -> int:
    """Write TEXT as umm.local.conf only if runumm can read it and it brings
    no new errors (runumm validate); the old file is kept as .bak.  For
    runumm set and runumm copy (and so the UMM Manager's forms)."""
    local = _local_path(cfg)
    old = local.read_text(encoding='utf-8') if local.exists() else None
    if old == text:
        ok(f"{what}: {local.name} already says so (nothing changed)")
        return 0
    trial = local.with_name(local.name + '.new')
    trial.write_text(text, encoding='utf-8')
    try:
        try:
            after = parse_config(cfg.config_files[0], trial)
        except (configparser.Error, ValueError) as exc:
            err(f"Not saved: {local.name} would not read: "
                f"{config_error(exc) if isinstance(exc, configparser.Error) else exc}")
            return 1
        before = {i for i in cfg.validate() if i.startswith('ERROR')}
        new = [i for i in after.validate() if i.startswith('ERROR') and i not in before]
        if new:
            for e in new:
                err(e[7:].strip())
            err(f"Not saved: {what} would bring {'that error' if len(new) == 1 else 'those errors'}")
            return 1
        if old is not None:
            local.with_name(local.name + '.bak').write_text(old, encoding='utf-8')
        os.replace(str(trial), str(local))
        if os.name == 'posix':
            os.chmod(local, 0o644 if old is None else local.stat().st_mode & ~0o022)
    finally:
        if trial.exists():
            trial.unlink()
    ok(f"{what} ({local.name}{'; the old one is ' + local.name + '.bak' if old is not None else ''})")
    return 0


SET_KEY = re.compile(r'^(?:([A-Za-z0-9_][A-Za-z0-9_.-]*)\.)?([A-Za-z_][A-Za-z0-9_]*)$')


def cmd_set(cfg: Config, words: List[str]) -> int:
    """runumm set KEY=VALUE ...: settings in umm.local.conf.  KEY is a
    [settings] key, or SECTION.KEY (agent.bridge-pi.options); KEY= removes
    the line, so umm.conf's value applies again.  Saved only if runumm can
    read the result and it brings no new errors; the old file is kept."""
    if not words:
        err("runumm set KEY=VALUE ...   (KEY is a [settings] key or SECTION.KEY; KEY= removes it)")
        return 2
    local = _local_path(cfg)
    text = local.read_text(encoding='utf-8') if local.exists() else ''
    said = []
    for w in words:
        if '=' not in w:
            err(f"{w!r}: give KEY=VALUE (KEY= removes the line)")
            return 2
        key, value = w.split('=', 1)
        m = SET_KEY.match(key.strip())
        if not m or '\n' in value or '\r' in value:
            err(f"{key!r} is not a key runumm set can write")
            return 2
        section, name = (m.group(1) or 'settings'), m.group(2)
        if section.lower().startswith(('startup.', 'stop.')):
            err("Start-up and stop messages are lines, not keys: edit umm.local.conf for those")
            return 2
        value = value.strip()
        text = _with_setting(text, name, value or None, section)
        said.append(f"{section}.{name} = {value}" if value else f"{section}.{name} removed")
    r = _write_local_checked(cfg, text, '; '.join(said))
    router = next((a for a in cfg.agents.values() if a.is_router), None)
    if r == 0 and router and router.status() == 'running':
        info("UMM is running: what it reads at start takes effect at 'runumm restart'")
    return r


def _with_startup_lines(text: str, name: str, drop: set, new: List[str],
                        others: List[str]) -> str:
    """TEXT (a config file) with NEW in [startup.NAME]: they take the place
    of the lines in DROP; its other lines and comments stay.  Without that
    section one is added, with OTHERS (the lines of umm.conf's, which it
    replaces whole) and NEW."""
    head_ = ('startup', name.lower())
    lines = text.splitlines()
    if head_ not in _message_sections(text)[1]:
        return '\n'.join(lines + ([''] if lines and lines[-1].strip() else [])
                         + [f'[startup.{name}]'] + others + new) + '\n'
    out: List[str] = []
    inside = done = False
    end = 0                                  # just after the section's last line
    for line in lines:
        stripped = line.strip()
        m = _MSG_SECTION.match(stripped)
        if m or (stripped.startswith('[') and stripped.endswith(']') and not line[:1].isspace()):
            inside = bool(m) and (m.group(1), m.group(2).lower()) == head_
        elif inside and _strip_comment(stripped) in drop:
            if not done:
                out += new
                end, done = len(out), True
            continue
        out.append(line)
        if inside and stripped:
            end = len(out)
    if not done:
        out[end:end] = new
    return '\n'.join(out) + '\n'


def cmd_keep(cfg: Config, name: Optional[str], extra: List[str]) -> int:
    """runumm keep NAME [--instead N,N] MESSAGE ...: messages for agent NAME
    each time it starts, in its [startup.NAME] section of umm.local.conf.
    They replace the lines there that are the same messages (and the
    subtypes given with --instead); any others stay.  An agent's tab on the
    agents page does it through the supervisor when its settings change."""
    from umm.tools.send import parse_message
    import contextlib, io
    instead: set = set()
    words = list(extra)
    if '--instead' in words:
        at = words.index('--instead')
        try:
            instead = {int(n) for n in words[at + 1].split(',')}
        except (IndexError, ValueError):
            err("--instead takes subtype numbers: --instead 101,102")
            return 2
        del words[at:at + 2]
    if not name or not words:
        err("runumm keep NAME [--instead N,N] 'MESSAGE' ...")
        return 2
    agent = cfg.agents.get(name) or next(
        (a for a in cfg.agents.values() if a.display_name.lower() == name.lower()), None)
    if agent is None:
        err(f"{name!r} is not an agent here")
        return 1

    def number(line: str):
        with contextlib.redirect_stdout(io.StringIO()):
            return parse_message(line)[:2]
    numbers = set()
    for w in words:
        # one line of the file, which reads back as it was given
        if len(w.splitlines()) != 1 or '\0' in w or w != _strip_comment(w.strip()) \
                or w[:1] in ('[', ';', '#') or _strip_comment(w + ' #') != w:   # (an open quote)
            err(f"{w!r} is not one message")
            return 1
        try:
            numbers.add(number(w))
        except Exception as exc:
            err(f"{w!r}: {exc}")
            return 1
    if len({mt for mt, _ in numbers}) != 1:
        err("Give messages of one mtype, the agent's own")
        return 1
    mtype = next(iter(numbers))[0]
    if agent.agent_type and mtype != agent.agent_type:
        err(f"{agent.name}'s mtype is {agent.agent_type}, not {mtype}")
        return 1
    replaced = numbers | {(mtype, st) for st in instead}
    drop, others = set(), []
    for _, line in cfg.message_sections.get(('startup', agent.name.lower()), ('', []))[1]:
        try:
            same = number(line) in replaced
        except Exception:
            same = False                     # not understood: leave it
        if same:
            drop.add(line)
        else:
            others.append(line)
    local = _local_path(cfg)
    text = local.read_text(encoding='utf-8') if local.exists() else ''
    return _write_local_checked(cfg, _with_startup_lines(text, agent.name, drop, words, others),
                                f"Kept for {agent.display_name}'s next start")


COPY_NAME = re.compile(r'^[a-z][a-z0-9-]{0,40}$')


def _display_from(name: str) -> str:
    return ''.join(part[:1].upper() + part[1:] for part in re.split(r'[-_]', name) if part)


def cmd_copy(cfg: Config, source: Optional[str], extra: List[str]) -> int:
    """runumm copy SOURCE NAME MTYPE [--group G]: another copy of an agent
    (another timer, another umm_cmd), under its own name and mtype, as an
    [agent.NAME] section in umm.local.conf.  runumm copy --remove NAME
    removes a copy this made (only those: copy_of marks them)."""
    if '--remove' in extra or source == '--remove':
        name = source if source != '--remove' else (extra[0] if extra and extra[0] != '--remove' else None)
        a = cfg.agents.get(name or '')
        if a is None or not a.copy_of:
            err(f"{name!r} is not a copy made by runumm copy: nothing removed")
            return 1
        if a.status() == 'running':
            err(f"{name} is running: runumm stop {name} first")
            return 1
        local = _local_path(cfg)
        lines = local.read_text(encoding='utf-8').splitlines()
        out, skip = [], False
        for line in lines:
            st = line.strip()
            if st.startswith('['):
                skip = st.lower() == f'[agent.{name}]'
                if skip:
                    while out and (not out[-1].strip() or out[-1].lstrip().startswith('# A copy of')):
                        out.pop()
                    continue
            if not skip:
                out.append(line)
        return _write_local_checked(cfg, '\n'.join(out) + '\n', f"Removed the copy {name}")
    args = [w for w in extra if w != '--group']
    group = None
    if '--group' in extra:
        i = extra.index('--group')
        group = extra[i + 1] if i + 1 < len(extra) else None
        args = [w for j, w in enumerate(extra) if j not in (i, i + 1)]
    if source is None or len(args) != 2:
        err("runumm copy SOURCE NAME MTYPE [--group GROUP]   (runumm copy --remove NAME)")
        return 2
    name, mtype = args
    src = cfg.agents.get(source)
    services = supervisor_services(cfg, procs=[])
    if src is None:
        # one of the supervisor's services (the timer): another of its module
        sv = next((x for x in services if source in (x['name'], x['display_name'])), None)
        if sv is not None:
            import types
            src = types.SimpleNamespace(module=sv['module'], options=sv['options'], binary=False,
                                        foreground=False, start_from='',
                                        description=sv['description'], restart='on-failure',
                                        restart_delay=3.0, python=None, is_router=False)
            source = sv['name']
    if src is None:
        err(f"No agent named {source!r}")
        return 1
    if src.is_router or src.module in ('umm.modules.supervisor', 'umm.modules.bridge', CONSOLE):
        err(f"{source} is not one to copy: there is one of it")
        return 1
    if not COPY_NAME.match(name):
        err(f"{name!r}: a name of lower-case letters, digits and -, starting with a letter")
        return 1
    if name in cfg.agents or any(x['name'] == name for x in services):
        err(f"There is already an agent named {name}")
        return 1
    try:
        mt = int(mtype)
    except ValueError:
        err(f"{mtype!r} is not an mtype (a number)")
        return 1
    if not 100 <= mt <= 65535:
        err("Give an mtype from 100 to 65535 (2-99 are UMM's own services)")
        return 1
    used = {a.agent_type: a.name for a in cfg.agents.values() if a.agent_type is not None}
    if mt in used:
        err(f"mtype {mt} is {used[mt]}'s: choose another")
        return 1
    if group is not None and not re.match(r'^[A-Za-z0-9_-]+$', group):
        err(f"{group!r} is not a group name")
        return 1
    import shlex
    keys = [('module', src.module), ('name', _display_from(name)), ('type', str(mt)),
            ('after', 'manual'), ('copy_of', source)]
    if group:
        keys.append(('group', group))
    if src.options:
        keys.append(('options', ' '.join(shlex.quote(o) for o in src.options)))
    if src.binary:
        keys.append(('binary', 'true'))
    if src.foreground:
        keys.append(('foreground', 'true'))
    if src.start_from:
        keys.append(('start_from', src.start_from))
    if src.description:
        keys.append(('description', src.description))
    if src.restart != 'never':
        keys += [('restart', src.restart), ('restart_delay', f"{src.restart_delay:g}")]
    if src.python:
        keys.append(('python', src.python))
    local = _local_path(cfg)
    text = local.read_text(encoding='utf-8') if local.exists() else ''
    width = max(len(k) for k, _ in keys)
    block = [f"# A copy of {source}, made by runumm copy (runumm copy --remove {name} removes it)",
             f"[agent.{name}]"] + [f"{k:<{width}} = {v}" for k, v in keys]
    text = text.rstrip('\n') + ('\n\n' if text.strip() else '') + '\n'.join(block) + '\n'
    r = _write_local_checked(cfg, text, f"Added {name}, a copy of {source} with mtype {mt}")
    if r == 0:
        info(f"Start it with: runumm start {name}")
    return r


# ── runumm library: Agent Library entries ────────────────────────────────────

def _project_root(cfg: Config) -> Path:
    return cfg.config_files[0].resolve().parent


def _release_version() -> str:
    try:
        return (UMM_ROOT / 'VERSION').read_text(encoding='utf-8').strip()
    except OSError:
        return ''


def _entry_names_subtypes(folder: Path, mtype: int) -> List[int]:
    """The subtypes an entry's names.conf names for its mtype."""
    subs = []
    nc = folder / 'names.conf'
    if nc.is_file():
        section = 'names'
        for raw in nc.read_text(encoding='utf-8', errors='replace').splitlines():
            line = raw.split('#')[0].strip()
            if line.startswith('[') and line.endswith(']'):
                section = line[1:-1].strip().lower()
                continue
            parts = line.split()
            if section == 'names' and len(parts) == 3:
                try:
                    if int(parts[0]) == mtype:
                        subs.append(int(parts[1]))
                except ValueError:
                    pass
    return subs


def _library_report(cfg: Config, zip_path: Path, work: Path):
    """Unpack and check ZIP_PATH in WORK.  Returns (report dict, unpacked
    folder or None, EntrySections or None)."""
    from umm import library as L
    rep = {'zip': str(zip_path), 'ok': False, 'problems': [], 'warnings': [],
           'entry': None, 'agents': [], 'groups': [], 'startups': [], 'replaces': None,
           'mac_leftovers': 0, 'permissions': None}
    try:
        folder, rep['mac_leftovers'] = L.unpack(zip_path, work)
    except L.LibraryError as exc:
        rep['problems'] = exc.problems
        return rep, None, None
    return _library_report_folder(cfg, folder, rep)


def _library_report_folder(cfg: Config, folder: Path, rep: Optional[dict] = None,
                           local_ok: bool = False):
    """_library_report for an entry already in FOLDER (runumm wrap's, with
    local_ok for a wrapped library of one's own, mtype 10000-10999)."""
    from umm import library as L
    if rep is None:
        rep = {'zip': '', 'ok': False, 'problems': [], 'warnings': [], 'entry': None,
               'agents': [], 'groups': [], 'startups': [], 'replaces': None,
               'mac_leftovers': 0, 'permissions': None}
    try:
        e = L.read_entry(folder, local_ok=local_ok)
        es = L.entry_sections(folder, e)
    except L.LibraryError as exc:
        rep['problems'] = exc.problems
        return rep, None, None
    name, mt = e['name'], e['mtype']
    rep['entry'] = {k: e.get(k, '') for k in ('name', 'title', 'summary', 'version', 'author',
                                              'language', 'umm', 'mtype', 'needs', 'category')}
    rep['agents'] = [{'name': n, 'mtype': es.mtypes.get(n),
                      'display_name': k.get('name', n), 'after': k.get('after', '-')}
                     for n, k in es.agents.items()]
    rep['groups'] = es.groups
    rep['startups'] = [x.name for x in es.sections if x.kind == 'startup']
    root = _project_root(cfg)
    lib = L.library_dir(root)
    # already installed: this replaces it
    old = lib / name
    local = _local_path(cfg)
    text = local.read_text(encoding='utf-8') if local.exists() else ''
    if old.is_dir() or name in L.installed_blocks(text):
        try:
            rep['replaces'] = L.read_entry(old, local_ok=True).get('version', '?') \
                if old.is_dir() else '?'
        except L.LibraryError:
            rep['replaces'] = '?'
    # clashes with what is there
    for n, t in es.mtypes.items():
        a = cfg.agents.get(n)
        if a is not None and a.library != name:
            rep['problems'].append(f"there is already an agent named {n}")
        users = [x.name for x in cfg.agents.values() if x.agent_type == t and x.library != name]
        if users:
            rep['problems'].append(f"mtype {t} is already {', '.join(users)}'s")
    for d, other in L.installed_entries(root):
        if other['name'] != name and set(L.block_of(other)) & set(L.block_of(e)):
            rep['problems'].append(f"its mtypes {mt}-{mt + 9} are library/{d.name}'s")
    for g in es.groups:
        owners = [a.name for a in cfg.agents.values() if g in a.groups and a.library != name]
        if owners or (g in cfg.groups and not any(a.library == name for a in cfg.get_group(g))):
            rep['problems'].append(f"group {g} is already UMM's ({', '.join(owners) or 'its own section'})")
    # UMM release
    need, have = e.get('umm', ''), _release_version()
    if need and have and L.version_tuple(need) > L.version_tuple(have):
        rep['warnings'].append(f"it needs UMM {need} or later; this is {have}")
    # Restricted mode: would its messages be refused?
    perms = cfg.permissions
    if cfg.mode == 'restricted' and perms is not None and getattr(perms, 'active', False):
        subs = _entry_names_subtypes(folder, mt) or [0]
        tight = sorted({perms.required(t, st) for t in es.mtypes.values() for st in subs} - {'open'})
        if tight:
            rep['permissions'] = {'mtype': mt, 'needs': tight}
            rep['warnings'].append(
                f"in Restricted mode, [permissions] lets only {' or '.join(tight)} senders use "
                f"mtype {mt}; it attaches without an identity, so its messages would be refused. "
                f"[permissions] {mt} = open allows them")
    rep['ok'] = not rep['problems']
    return rep, folder, es


def _print_library_report(rep: dict) -> None:
    e = rep['entry']
    if e:
        head(f"{e['title']} {e['version']}" + (f"   by {e['author']}" if e.get('author') else ''))
        if e.get('summary'):
            print(f"  {e['summary']}")
        print(f"  {e.get('language') or '?'} - mtype {e['mtype']}"
              + (f" - needs UMM {e['umm']} or later" if e.get('umm') else ''))
        for a in rep['agents']:
            print(f"  Adds agent {a['name']} (mtype {a['mtype']}"
                  f"{', started by hand' if a['after'] == 'manual' else ''})")
        if rep['groups']:
            print(f"  Adds group{'s' if len(rep['groups']) > 1 else ''} {', '.join(rep['groups'])}")
        if rep['replaces']:
            print(f"  Replaces version {rep['replaces']}, which is installed")
        if rep['mac_leftovers']:
            print(f"  ({rep['mac_leftovers']} Mac Finder leftovers left out)")
    for w in rep['warnings']:
        warn(w)
    for p in rep['problems']:
        err(p)


def _stop_agents(cfg: Config, names: List[str]) -> None:
    running = [n for n in names if n in cfg.agents and cfg.agents[n].status() == 'running']
    if running:
        pm = ProcessManager(cfg)
        for n in running:
            cmd_stop(cfg, n, pm)


def _move_aside(folder: Path, version: str) -> Path:
    """FOLDER to library/.removed/NAME-VERSION (or -2, -3 ...)."""
    removed = folder.parent / '.removed'
    removed.mkdir(exist_ok=True)
    base = f"{folder.name}-{version or 'old'}"
    dest, n = removed / base, 2
    while dest.exists():
        dest, n = removed / f"{base}-{n}", n + 1
    shutil.move(str(folder), str(dest))
    return dest


def cmd_library(cfg: Config, sub: Optional[str], extra: List[str], as_json: bool) -> int:
    """runumm library add ZIP [--check] [--yes] [--open-permissions],
    library list, library remove NAME: Agent Library entries."""
    from umm import library as L
    import tempfile
    flags = {w for w in extra if w.startswith('--')}
    words = [w for w in extra if not w.startswith('--')]
    root = _project_root(cfg)
    lib = L.library_dir(root)
    local = _local_path(cfg)

    if sub == 'list':
        text = local.read_text(encoding='utf-8') if local.exists() else ''
        blocks = set(L.installed_blocks(text))
        rows = []
        for d, e in L.installed_entries(root):
            agents = [a for a in cfg.agents.values() if a.library == e['name']]
            rows.append({'name': e['name'], 'title': e.get('title', ''), 'version': e.get('version', ''),
                         'mtype': e['mtype'], 'added': e['name'] in blocks,
                         'agents': [{'name': a.name, 'state': a.state().get('state', '?')} for a in agents]})
        if as_json:
            print_json({'entries': rows})
            return 0
        if not rows:
            info(f"No library entries in {lib}. Add one with: runumm library add ZIP")
            return 0
        head("Agent Library entries")
        for r in rows:
            ag = ', '.join(f"{a['name']} ({a['state']})" for a in r['agents']) or \
                ('not added to umm.local.conf' if not r['added'] else 'no agents')
            print(f"  {r['name']:<16} {r['version']:<7} mtype {r['mtype']:<5} {ag}")
        return 0

    if sub == 'remove':
        if len(words) != 1:
            err("runumm library remove NAME")
            return 2
        name = words[0]
        text = local.read_text(encoding='utf-8') if local.exists() else ''
        new, found = L.without_block(text, name)
        folder = lib / name
        if not found and not folder.is_dir():
            err(f"{name!r} is not a library entry here (runumm library list)")
            return 1
        _stop_agents(cfg, [a.name for a in cfg.agents.values() if a.library == name])
        if found:
            r = _write_local_checked(cfg, new, f"Took {name}'s sections out")
            if r:
                return r
        if folder.is_dir():
            try:
                ver = L.read_entry(folder).get('version', '')
            except L.LibraryError:
                ver = ''
            dest = _move_aside(folder, ver)
            ok(f"Moved library/{name} to {dest.relative_to(root)} (delete it when you no longer want it)")
        return 0

    if sub != 'add':
        err("runumm library add ZIP | list | remove NAME")
        return 2
    if len(words) != 1:
        err("runumm library add ZIP [--check] [--yes]")
        return 2
    zip_path = Path(words[0]).expanduser()
    if not zip_path.is_file():
        err(f"No file {zip_path}")
        return 1
    work = Path(tempfile.mkdtemp(prefix='.umm-incoming-', dir=str(root)))
    try:
        rep, folder, es = _library_report(cfg, zip_path, work)
        if '--check' in flags:
            if as_json:
                rep['conf'] = L.conf_block(_entry_dict(rep), es) if es else ''
                print_json(rep)
            else:
                _print_library_report(rep)
            return 0 if rep['ok'] else 1
        _print_library_report(rep)
        if not rep['ok']:
            err("Not added")
            return 1
        yes = '--yes' in flags
        if not _ask("Add it? It runs code from its author: the library reviews entries, "
                    "but read it first if unsure.", True, yes):
            info("Not added")
            return 1
        return _library_install(cfg, rep, folder, es, flags, 'from the Agent Library')
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _library_install(cfg: Config, rep: dict, folder: Path, es, flags: set,
                     source: str, hint: bool = True) -> int:
    """Move the checked entry in FOLDER to library/NAME and add its sections
    to umm.local.conf (runumm library add and runumm wrap)."""
    from umm import library as L
    root = _project_root(cfg)
    lib = L.library_dir(root)
    local = _local_path(cfg)
    if True:
        e = _entry_dict(rep)
        name = e['name']
        text = local.read_text(encoding='utf-8') if local.exists() else ''
        text, _ = L.without_block(text, name)
        text = text.rstrip('\n') + ('\n\n' if text.strip() else '') + L.conf_block(e, es)
        if rep['permissions'] and ('--open-permissions' in flags or
                                   _ask(f"Let anyone send to mtype {e['mtype']} "
                                        f"([permissions] {e['mtype']} = open)?", False, False)):
            text = _with_setting(text, str(e['mtype']), 'open', 'permissions')
        _stop_agents(cfg, [a.name for a in cfg.agents.values() if a.library == name])
        lib.mkdir(exist_ok=True)
        dest, aside = lib / name, None
        if dest.exists():
            aside = _move_aside(dest, rep['replaces'] or '')
        shutil.move(str(folder), str(dest))
        r = _write_local_checked(cfg, text, f"Added {name} {e['version']} {source}")
        if r:
            shutil.rmtree(dest, ignore_errors=True)
            if aside is not None:
                shutil.move(str(aside), str(dest))
            err("Not added: library/ and umm.local.conf are as they were")
            return r
        if aside is not None:
            info(f"The old version is in {aside.relative_to(root)}")
        try:
            after = parse_config(cfg.config_files[0], local)
            gaps = _find_gaps(after, [a for a in after.agents.values() if a.library == name])
            if gaps:
                warn("It needs what this machine does not have:")
                _show_gaps(gaps)
                info(f"runumm needs {' '.join(a['name'] for a in rep['agents'])} --install installs it")
        except Exception:
            pass
        if hint:
            info(f"Start it with: runumm start {rep['agents'][0]['name']}")
        return 0


def cmd_wrap(cfg: Config, target: Optional[str], extra: List[str]) -> int:
    """runumm wrap [LIBRARY | FILE.py | FOLDER] [--functions A,B] [--name N]
    [--one-thread] [--start] [--yes]: make an agent of a Python library, or of
    a file or package of your own, and add it here (library/NAME and
    umm.local.conf), asking for what is not given."""
    import argparse
    import tempfile
    from umm import library as L
    from umm.tools import wrap as W
    ap = argparse.ArgumentParser(prog='runumm wrap', add_help=False)
    ap.add_argument('what', nargs='?', default=None)
    ap.add_argument('--functions', default='')
    ap.add_argument('--name', default='')
    ap.add_argument('--entry', default='')
    ap.add_argument('--one-thread', action='store_true')
    ap.add_argument('--start', action='store_true')
    ap.add_argument('--yes', action='store_true')
    ap.add_argument('--open-permissions', action='store_true')
    a, rest = ap.parse_known_args(([target] if target else []) + list(extra))
    if rest:
        err(f"runumm wrap: {' '.join(rest)}? (runumm help wrap)")
        return 2
    asking = sys.stdin.isatty() and not a.yes

    def ask(q: str, default: str = '') -> str:
        try:
            got = input(f"  {q}{f' [{default}]' if default else ''}: ").strip()
        except EOFError:
            got = ''
        return got or default

    what = a.what
    if not what:
        if not asking:
            err("runumm wrap LIBRARY | FILE.py | FOLDER   (what to make an agent of)")
            return 2
        head("Make an agent of a Python library")
        print("  A library as you would import it (math, textwrap, tkinter.messagebox),")
        print("  or a .py file or package folder of your own.")
        what = ask("What should it wrap?")
        if not what:
            info("Nothing made")
            return 1
    src = Path(what).expanduser()
    own = what.endswith('.py') or '/' in what or '\\' in what or src.is_dir()
    if own and not src.exists():
        err(f"No file or folder {src}")
        return 1
    root = _project_root(cfg)
    try:
        if own:
            modname, module = W.load_source(src)
            library = modname
        else:
            import importlib
            library = what
            try:
                module = importlib.import_module(what)
            except ImportError as exc:
                err(f"Cannot import {what}: {exc}")
                top = what.split('.')[0]
                info(f"If it is a package from PyPI, install it first:  "
                     f"{sys.executable} -m pip install {top}")
                return 1
        found = W.callables_of(module, [n.strip() for n in a.functions.split(',') if n.strip()]
                               or None)
    except SystemExit as exc:
        err(str(exc))
        return 1
    names = [n.strip() for n in a.functions.split(',') if n.strip()] or None
    if not names:
        if not found:
            err(f"{library} has no public functions of its own: name them with --functions "
                "(a class's as Class.method)")
            return 1
        head(f"{library}: {len(found)} function{'s' if len(found) != 1 else ''}")
        for n, obj in found:
            print(f"    {n:<24} {W.summary_of(obj)[:52]}")
        if asking:
            print()
            pick = ask(f"Wrap all {len(found)}? Press Return, or type the ones you want, "
                       "separated by commas")
            if pick:
                names = [n.strip() for n in pick.split(',') if n.strip()]
        if not names and len(found) > W.MAX_FUNCTIONS:
            err(f"{len(found)} functions is more than {W.MAX_FUNCTIONS}: choose some "
                "(--functions A,B,...)")
            return 1
    entry = a.entry or re.sub(r'[^a-z0-9_-]', '_', library.replace('.', '_').lower())
    name = a.name or W.message_name(library.split('.')[-1])
    if asking and not a.name:
        name = ask("Its name", name)
    if not re.match(r'^[A-Za-z][A-Za-z0-9_-]*$', name):
        err(f"{name!r}: a name is letters, digits, - and _, starting with a letter")
        return 1
    # made again: it keeps its mtype
    mtype = None
    old = L.library_dir(root) / entry / 'entry.conf'
    if old.is_file():
        m = re.search(r'^\s*mtype\s*=\s*(\d+)', old.read_text('utf-8', errors='replace'), re.M)
        if m and int(m.group(1)) in W.LOCAL_RANGE:
            mtype = int(m.group(1))
    work = Path(tempfile.mkdtemp(prefix='.umm-wrap-', dir=str(root)))
    try:
        try:
            folder = W.write_entry('' if own else library, mtype, work, entry, name, names,
                                   one_thread=a.one_thread, source=src if own else None)
        except SystemExit as exc:
            err(str(exc))
            return 1
        rep, folder, es = _library_report_folder(cfg, folder, local_ok=True)
        print()
        _print_library_report(rep)
        if not rep['ok']:
            err("Not added")
            return 1
        if not _ask("Add it?", True, a.yes):
            info("Not added")
            return 1
        flags = {'--open-permissions'} if a.open_permissions else set()
        r = _library_install(cfg, rep, folder, es, flags, '(made by runumm wrap)',
                             hint=False)
        if r:
            return r
        agent = rep['agents'][0]['name']
        info(f"Its messages: library/{entry}/README.md; in the console and the Manager, "
             f"its panel has a form for each")
        if a.start or _ask(f"Start {agent} now?", True, False):
            umm = Path(__file__).resolve()
            cmd = [sys.executable, str(umm), '--config', str(cfg.config_files[0]), 'start', agent]
            return subprocess.call(cmd)
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _u_programs(root: Path) -> List[str]:
    return sorted(p.stem for p in (root / 'examples' / 'u').glob('*.u'))


def cmd_print(args) -> int:
    """runumm print [FILE...]: umm.tools.print_file, on this UMM's router.
    Run here, not started: a FILE is named from the user's own folder."""
    # its words as typed: --printer's value must not be taken for a file
    words = sys.argv[sys.argv.index('print') + 1:]
    from umm.tools import print_file
    if '--help' in words or '-h' in words:
        return print_file.main(['--help'])
    cfg = load_config(args)
    return print_file.main(['--router', cfg.router, '--port', str(cfg.port), *words])


def cmd_manager(args, app: str = 'Manager') -> int:
    """runumm manager [OPTIONS]: the UMM Manager, by this system's launcher.
    With no options it opens and the terminal is free again; with options
    (the Manager's own) it runs here, so that what it prints is seen.
    APP 'Surveillance': runumm surveillance open, the same for that page."""
    words = sys.argv[sys.argv.index(args.command) + 1:]
    page, typed = [], 'manager'
    if app == 'Surveillance':
        words, page, typed = words[words.index('open') + 1:], ['--surveillance'], 'surveillance open'
    if '--config' not in words and args.config != 'umm.conf':
        words += ['--config', args.config]               # given before the command
    if os.name == 'nt':
        if words:
            return subprocess.call([sys.executable, str(UMM_ROOT / 'umm_manager.py'), *page, *words])
        return subprocess.call([str(UMM_ROOT / 'UMM Manager for Windows.cmd' if not page
                                     else UMM_ROOT / 'UMM Surveillance for Windows.cmd')])
    run = ['/bin/sh', str(UMM_ROOT / 'umm_manager' / 'umm-manager'), *page, *words]
    screen = os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')
    if words or sys.platform == 'darwin' or not screen:
        # on a Mac the script opens the app; with no screen, the Manager
        # prints its address, so it stays here
        sys.stdout.flush()
        os.execv(run[0], run)
    log = UMM_ROOT / '.pids' / 'manager.log'
    log.parent.mkdir(exist_ok=True)
    with open(os.open(str(log), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), 'ab') as out:
        p = subprocess.Popen(run, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                             start_new_session=True)
    try:
        rc = p.wait(2)                                   # it ends at once only if it failed,
    except subprocess.TimeoutExpired:                    # or another one is open already
        rc = 0
    if rc:
        err(f"UMM {app} did not open: see {log}, or run it here: ./runumm {typed} --terminal")
        return 1
    print(f"UMM {app} is open. (To run it in this terminal: ./runumm {typed} --terminal)")
    return 0


def cmd_u(cfg: Config, target: Optional[str], extra: List[str]) -> int:
    """runumm u PROGRAM... [--trace]: run programs in U, the language
    prototype, by sending them to its interpreter (the u group's U agent),
    starting the u group first if it is not running and the user agrees.
    A program is a file, or the name of one in a folder u.conf lists."""
    root = Path(__file__).resolve().parent
    client = root / 'examples' / 'u' / 'run.py'
    if not client.exists():
        err("examples/u/run.py is missing: U is not in this copy of UMM")
        return 2
    examples = ', '.join(_u_programs(root))
    if target in ('--halt', '--status') or '--halt' in extra or '--status' in extra:
        return _u_control(cfg, target, extra)
    programs = [target] + [x for x in extra if not x.startswith('-')] if target else []
    extra = [x for x in extra if x.startswith('-')]
    if not programs or programs[0].startswith('-'):
        err("Usage: runumm u PROGRAM... [--trace]   e.g. runumm u hello, or runumm u hello sums")
        info(f"The examples in examples/u: {examples}")
        return 2
    # a file given by its path here is sent as a full path
    programs = [str(Path(p).expanduser().resolve()) if Path(p).expanduser().is_file() else p
                for p in programs]
    yes = '--yes' in extra
    extra = [x for x in extra if x != '--yes']
    import threading
    u_agents = [a for a in cfg.agents.values() if 'u' in a.groups]
    # background agents (Arith, Text): the u group starts them
    stopped = [a for a in u_agents if not a.foreground and a.status() != 'running']
    if stopped:
        warn("U's agents are not running: " + ', '.join(a.display_name for a in stopped))
        if _ask("Start them now (runumm start u)?", True, yes):
            subprocess.call([sys.executable, str(Path(__file__).resolve()),
                             '--config', str(cfg.config_files[0]), 'start', 'u'],
                            stdout=subprocess.DEVNULL)
            time.sleep(2)                    # the agents attach to the router
    # terminal agents (Display): run here, for this program, unless one is
    # already running in a terminal of its own, so what it shows appears here
    here = []
    for a in u_agents:
        if a.foreground and a.status() != 'running' and a.module:
            script = root / (a.module.replace('.', '/') + '.py')
            p = subprocess.Popen([cfg.python, str(script), '--router', cfg.router,
                                  '--port', str(cfg.port), '--name', a.display_name,
                                  *(['--type', str(a.agent_type)] if a.agent_type else [])],
                                 cwd=str(root), stdout=subprocess.PIPE, text=True, bufsize=1)
            ready = threading.Event()

            def copy(p=p, ready=ready):
                for line in p.stdout:
                    if line.startswith('[') and line.rstrip().endswith('ready'):
                        ready.set()          # its own start-up line, not the program's
                        continue
                    print(line, end='', flush=True)
                ready.set()
            t = threading.Thread(target=copy, daemon=True)
            t.start()
            ready.wait(10)
            here.append((p, t))
    cmd = [cfg.python, str(client), *programs,
           '--router', cfg.router, '--port', str(cfg.port)] + extra
    try:
        return subprocess.call(cmd, cwd=str(root))
    except KeyboardInterrupt:
        return 130
    finally:
        time.sleep(0.3)                      # the last Show arrives
        for p, t in here:
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
            t.join(2)


def _u_control(cfg: Config, target: Optional[str], extra: List[str]) -> int:
    """runumm u --status, and runumm u --halt PROGRAM...: by message to U."""
    words = ([target] if target else []) + list(extra)
    root = Path(__file__).resolve().parent
    cmd = [cfg.python, str(root / 'examples' / 'u' / 'run.py'), *words,
           '--router', cfg.router, '--port', str(cfg.port)]
    return subprocess.call(cmd, cwd=str(root))


def _entry_dict(rep: dict) -> dict:
    e = dict(rep['entry'] or {})
    return e


def _system_install(pkgs: List[str], why: str, ask: bool) -> bool:
    """PKGS with the system's installer, in one command.  sudo asks for
    the password when someone is at the terminal (ask); without, the
    command is given, in the words the Manager looks for to offer Finish
    in a terminal."""
    from umm.tools.needs import installer, system_command
    inst = installer()
    cmd = system_command(pkgs, inst) if inst else None
    if cmd is None:
        err(f"{why}: install {' '.join(pkgs)} with your package manager, then run this again")
        return False
    if inst.sudo and not ask:
        err(f"{why}, and sudo needs a password: there is nobody to type it "
            f"here, so run this once in a terminal")
        info('  ' + ' '.join(cmd))
        return False
    info(' '.join(cmd))
    sys.stdout.flush()
    if subprocess.run(cmd).returncode != 0:
        err("The installer failed")
        return False
    return True


def _needs_venv_support(python: str) -> bool:
    """Linux: whether PYTHON lacks what a virtual environment with pip
    needs (ensurepip: Debian and Ubuntu leave it out until python3-venv)."""
    return sys.platform.startswith('linux') and not _has_module(python, 'ensurepip')


def _venv_packages() -> List[str]:
    from umm.tools.needs import installer, VENV_PACKAGES
    inst = installer()
    return VENV_PACKAGES.get(inst.name, []) if inst else ['python3-venv']


def _venv_support(python: str, ask: bool) -> bool:
    """Whether PYTHON can make a virtual environment with pip in it,
    installing the system's venv package when it cannot."""
    if not _needs_venv_support(python):
        return True
    return (_system_install(_venv_packages(), "Python's venv support is missing", ask)
            and _has_module(python, 'ensurepip'))


def _pip_install(cfg: Config, python: str, pkgs: List[str], yes: bool,
                 have: List[str]) -> str:
    """Install pkgs into python; returns the Python they ended up in ('' if
    they could not be installed).  have: packages python already has, which a
    new virtual environment needs too."""
    cmd = [python, '-m', 'pip', 'install', *pkgs]
    info(' '.join(cmd))
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    text = r.stdout.decode('utf-8', errors='replace')
    if r.returncode == 0:
        return python
    no_pip = 'No module named pip' in text
    if no_pip and not sys.platform.startswith('linux'):
        err(f"{python} has no pip")
        info(f"Install it with:  {python} -m ensurepip --upgrade")
        return ''
    if not no_pip and 'externally-managed-environment' not in text:
        print(text.rstrip()[-2000:])
        err("pip failed")
        return ''
    # This Python is managed by the system (Homebrew, Debian, ...), which
    # refuses pip, or (Linux) has none: Ubuntu would refuse it anyway.  A
    # virtual environment in the project is the usual answer.
    if no_pip:
        warn(f"{python} has no pip: UMM's packages go in a virtual environment")
    else:
        warn(f"{python} is managed by the system and will not take packages from pip")
    venv = UMM_ROOT / '.venv'
    vpy = venv / ('Scripts/python.exe' if sys.platform == 'win32' else 'bin/python3')
    fresh = not vpy.exists()
    # one left without pip (venv support was missing when it was made) is
    # made again over itself, now that it may be there
    if fresh or not _has_module(str(vpy), 'pip'):
        if fresh and not _ask(f"Make a virtual environment in {venv.name}/ for UMM?", True, yes):
            return ''
        if not _venv_support(python, sys.stdin.isatty()):
            return ''
        # --system-site-packages: packages installed by the system's package
        # manager (gpiozero on a Raspberry Pi, python3-chess, ...) stay usable
        r = subprocess.run([python, '-m', 'venv', '--system-site-packages', str(venv)])
        if r.returncode != 0 or not vpy.exists() or not _has_module(str(vpy), 'pip'):
            err("Could not make the virtual environment")
            # not left half made: runumm and the Manager would run with it
            if fresh:
                shutil.rmtree(venv, ignore_errors=True)
            if sys.platform.startswith('linux'):
                info("Install venv support with:  sudo apt-get install python3-venv"
                     "   then run Setup again")
            return ''
    r = subprocess.run([str(vpy), '-m', 'pip', 'install', *have, *pkgs])
    if r.returncode != 0:
        err("pip failed in the virtual environment")
        return ''
    rel = os.path.relpath(str(vpy), str(UMM_ROOT))
    local = _set_local_python(cfg, rel)
    ok(f"Agents will run with {rel} (python = {rel} in {local.name})")
    return str(vpy)


# faster-whisper (the radio transcriber) is large, and its packages are built
# for a range of Pythons that lags the newest; so it gets a Python of its own.
WHISPER_AGENT  = 'radio-transcriber'
MIC_AGENT      = 'radio-mic'           # uses the same Python (PyAV, numpy)
CAMERA_AGENT   = 'camera'              # and the camera (PyAV)
VIDEO_AGENT    = 'video'               # and the video agent (PyAV, numpy)
OBSERVER_AGENT = 'observer'            # and the cameras' observer (the same)
WHISPER_PYTHON = ((3, 9), (3, 14))          # versions with every package it needs


def _whisper_home() -> Path:
    """Where the Whisper environment lives: outside any one copy of UMM, so a
    new release finds it there (~/.umm/whisper; UMM_WHISPER_HOME to move it)."""
    return Path(os.environ.get('UMM_WHISPER_HOME') or Path.home() / '.umm' / 'whisper')


def _whisper_venv_python() -> Path:
    return _whisper_home() / ('Scripts/python.exe' if sys.platform == 'win32' else 'bin/python3')


def _whisper_python(cfg: Config) -> str:
    agent = cfg.agents.get(WHISPER_AGENT)
    return (agent.python if agent and agent.python else cfg.python)


WHISPER_DECLINED = 2      # _setup_whisper: the user said no (not a failure)


def _use_whisper(cfg: Config, vpy: Path) -> None:
    local = _set_local_python(cfg, str(vpy), section=f'agent.{WHISPER_AGENT}')
    ok(f"The transcriber will run with {vpy}")
    info(f"(python = ... under [agent.{WHISPER_AGENT}] in {local.name}; start it with "
         f"./runumm start {WHISPER_AGENT}, or ./runumm start radio)")


def _older_python_package(version) -> Optional[str]:
    """Linux: the package that adds Python VERSION (major, minor) beside the
    system's own, where the installer has one: Fedora and openSUSE carry
    the older ones; Debian and Ubuntu only when the archive does."""
    from umm.tools.needs import installer
    inst = installer()
    if inst is None:
        return None
    major, minor = version
    if inst.name == 'dnf':
        return f"python{major}.{minor}"
    if inst.name == 'zypper':
        return f"python{major}{minor}"
    if inst.name == 'apt':
        name = f"python{major}.{minor}-venv"
        try:
            r = subprocess.run(['apt-cache', 'show', name], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        return name if r.returncode == 0 else None
    return None


def _can_import(python: str, *modules: str) -> bool:
    """Really import them: one made for a newer system or processor is found,
    and fails only then."""
    try:
        # from UMM's folder: -c looks in the current one first, whatever is in it
        return subprocess.run([python, '-c', 'import ' + ', '.join(modules)], cwd=str(UMM_ROOT),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=120).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _setup_camera(cfg: Config, yes: bool, check: bool) -> int:
    """runumm setup camera (and setup all): PyAV and numpy, for the camera,
    observer, microphone and video agents, in the Python that Whisper uses
    too.  pip picks the newest that is ready-made for this system: on macOS
    10.13 that is PyAV 13.  0 done, 1 failed, WHISPER_DECLINED."""
    head("Cameras, microphones and video")
    agent = cfg.agents.get(CAMERA_AGENT)
    current = (agent.python if agent and agent.python else cfg.python) or sys.executable
    venv, vpy = _whisper_home(), _whisper_venv_python()
    for python in (current, str(vpy)):
        if (os.sep not in python or Path(python).exists()) and _can_import(python, 'av', 'numpy'):
            ok(f"PyAV and numpy are installed ({python})")
            return 0
    print("  PyAV and numpy are not installed: about 100 MB.")
    print(f"  They go in {venv}, outside the project, so new releases use them too.")
    if check:
        return 1
    if vpy.exists():
        path = str(vpy)
    else:
        # one Whisper can use as well, if there is one: it lags the newest
        lo, hi = WHISPER_PYTHON
        names = [current, sys.executable] + [f"python{hi[0]}.{m}" for m in range(hi[1], lo[1] - 1, -1)]
        if sys.platform == 'darwin':
            names += _apple_python()
        found = []
        for n in names:
            p = n if os.sep in n else _which(n)
            v = _python_version(p) if p else None
            if v and tuple(v[:2]) >= lo:
                found.append((p, tuple(v[:2])))
        path = next((p for p, v in found if v <= hi), found[0][0] if found else None)
        if path is None:
            err(f"They need Python {lo[0]}.{lo[1]} or newer: install one, then run this again")
            return 1
    if not _ask("Install PyAV and numpy there?", True, yes):
        return WHISPER_DECLINED
    if not _make_whisper_venv(path, venv, vpy):
        return 1
    # ready-made ones only: building PyAV needs FFmpeg and a compiler, and
    # pip would rather build the newest than take an older one that is ready
    r = subprocess.run([str(vpy), '-m', 'pip', 'install', '--only-binary=av,numpy', 'av', 'numpy'])
    if r.returncode != 0 or not _can_import(str(vpy), 'av', 'numpy'):
        v = '.'.join(map(str, (_python_version(str(vpy)) or ())[:2]))
        err(f"PyAV or numpy is not ready-made for Python {v} on this system")
        info(f"Try another Python (3.13 has them for macOS 10.13 and later): install it, "
             f"delete {venv}, then run this again")
        return 1
    ok(f"The camera, observer, microphone and video agents will run with {vpy}")
    return 0


def _apple_tools() -> bool:
    """macOS: whether Xcode or its command line tools are installed."""
    try:
        r = subprocess.run(['xcode-select', '-p'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and Path((r.stdout or b'').decode('utf-8', 'replace').strip() or '/nowhere').exists()


def _apple_python() -> List[str]:
    """The Python in Xcode or its command line tools, when one is installed:
    an old one from python.org may come before it on the PATH.  Asked for as
    /usr/bin/python3 it would offer to install them if they are not there."""
    try:
        r = subprocess.run(['xcode-select', '-p'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return []
    path = Path((r.stdout or b'').decode('utf-8', 'replace').strip() or '/nowhere') / 'usr/bin/python3'
    return [str(path)] if path.exists() else []


def _make_whisper_venv(path: str, venv: Path, vpy: Path) -> bool:
    """The virtual environment, if it is not there yet."""
    fresh = not vpy.exists()
    if fresh or not _has_module(str(vpy), 'pip'):
        if not _venv_support(path, sys.stdin.isatty()):
            return False
        venv.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run([path, '-m', 'venv', str(venv)])
        if r.returncode != 0 or not vpy.exists() or not _has_module(str(vpy), 'pip'):
            err("Could not make the virtual environment")
            if fresh:
                shutil.rmtree(venv, ignore_errors=True)
            if sys.platform.startswith('linux'):
                info("Install venv support with:  sudo apt-get install python3-venv")
            return False
    return True


def _setup_whisper(cfg: Config, yes: bool, check: bool) -> int:
    """runumm setup whisper (and setup all): faster-whisper for the radio
    transcriber, in a virtual environment of its own outside the project,
    shared by every copy of UMM, which the transcriber is told to use.
    0 done (or already there), 1 failed, WHISPER_DECLINED."""
    head("Whisper, for the radio transcriber")
    lo, hi = WHISPER_PYTHON
    span = f"{lo[0]}.{lo[1]} to {hi[0]}.{hi[1]}"
    current = _whisper_python(cfg)
    if _has_module(current, 'faster_whisper'):
        ok(f"faster-whisper is installed for the transcriber's Python ({current})")
        return 0
    venv, vpy = _whisper_home(), _whisper_venv_python()
    if vpy.exists() and _has_module(str(vpy), 'faster_whisper'):
        # set up already, by this copy or another: this copy need only use it
        print(f"  The Whisper environment is already set up, in {venv}.")
        if check:
            print("  (runumm setup whisper points this copy's transcriber at it)")
            return 1
        _use_whisper(cfg, vpy)
        return 0
    print(f"  faster-whisper is not installed for the transcriber's Python ({current}).")
    print(f"  It needs Python {span}, and is about 100 MB; its model (base.en, about")
    print(f"  150 MB) is downloaded the first time the transcriber starts.")
    print(f"  It goes in {venv}, outside the project, so new releases use it too.")
    if check:
        return 1
    there = _python_version(str(vpy)) if vpy.exists() else None     # setup camera made it
    if there and not lo <= tuple(there[:2]) <= hi:
        err(f"{venv} has Python {'.'.join(map(str, there))}, which faster-whisper is not made for: "
            f"delete it, install Python {hi[0]}.{hi[1]}, then run setup camera and this again")
        return 1
    # a Python it can be installed for: the transcriber's own, or one on the PATH
    names = [current, sys.executable] + [f"python{hi[0]}.{m}" for m in range(hi[1], lo[1] - 1, -1)]
    base = None
    for n in names:
        path = n if os.sep in n else _which(n)
        v = _python_version(path) if path else None
        if v and lo <= tuple(v[:2]) <= hi:
            base = (path, v)
            break
    pkg = None
    if base is None and sys.platform.startswith('linux'):
        # the system's Python is too new (Fedora 45 has 3.15 only): the
        # installer may carry an older one beside it
        pkg = _older_python_package(hi)
        if pkg and _ask(f"faster-whisper needs Python {span}. Install {pkg} beside the "
                        f"system's own Python?", True, yes):
            if not _system_install([pkg], f"faster-whisper needs Python {hi[0]}.{hi[1]}",
                                   sys.stdin.isatty()):
                return 1
            path = _which(f"python{hi[0]}.{hi[1]}")
            v = _python_version(path) if path else None
            if v and lo <= tuple(v[:2]) <= hi:
                base = (path, v)
    if base is None:
        err(f"No Python {span} found: faster-whisper cannot be installed for "
            f"{'.'.join(map(str, _python_version(current) or ()))} yet")
        if sys.platform == 'darwin':
            info(f"Install one with:  brew install python@{hi[0]}.{hi[1]}   then run this again")
        elif pkg:
            info(f"Install it with your package manager ({pkg}), then run this again")
        else:
            info(f"Install Python {hi[0]}.{hi[1]} (or any from {span}), then run this again")
        return 1
    path, v = base
    if not _ask(f"Make {venv} with Python {'.'.join(map(str, v))} and install "
                f"faster-whisper into it (about 100 MB)?", True, yes):
        return WHISPER_DECLINED
    if not _make_whisper_venv(path, venv, vpy):
        return 1
    r = subprocess.run([str(vpy), '-m', 'pip', 'install', 'faster-whisper'])
    if r.returncode != 0 or not _has_module(str(vpy), 'faster_whisper'):
        err("pip could not install faster-whisper")
        return 1
    _use_whisper(cfg, vpy)
    return 0


# ── what agents need: python packages, programs, Whisper ──────────────────────

def _agent_needs(agent: AgentDef) -> list:
    from umm.tools.needs import NEEDS, for_system
    return for_system(NEEDS.get(agent.module, []) + list(agent.needs))


def _find_gaps(cfg: Config, agents: List[AgentDef]) -> list:
    """What the agents need that this machine does not have: one Gap per
    need (and per Python, for packages), naming the agents."""
    from umm.tools.needs import Gap, have_program
    gaps: Dict[tuple, 'Gap'] = {}
    checked: Dict[tuple, bool] = {}
    for a in agents:
        for n in _agent_needs(a):
            if n.kind == 'python':
                python = a.python or cfg.python
                k = (n.key(), python)
                if k not in checked:
                    checked[k] = _has_module(python, n.name)
            elif n.kind == 'program':
                python, k = '', (n.key(), '')
                if k not in checked:
                    checked[k] = have_program(n)
            else:                                   # setup whisper
                python, k = '', (n.key(), '')
                if k not in checked:
                    checked[k] = _has_module(a.python or cfg.python, 'av') if n.name == 'camera' else \
                        _has_module(a.python or _whisper_python(cfg), 'faster_whisper')
            if not checked[k]:
                gaps.setdefault(k, Gap(n, python)).agents.append(a.name)
    return list(gaps.values())


def _gap_commands(gaps: list, ask: bool) -> tuple:
    """(the system installer's commands, the packages it cannot install)."""
    from umm.tools.needs import installer
    inst = installer()
    progs = [g.need for g in gaps if g.need.kind == 'program']
    if not progs:
        return [], []
    if inst is None:
        return [], progs
    pkgs, by_hand = [], []
    for n in progs:
        pkg = n.package_for(inst.name)
        if pkg is None:
            by_hand.append(n)
        elif pkg not in pkgs:
            pkgs.append(pkg)
    return inst.commands(pkgs, ask=ask), by_hand


def _show_gaps(gaps: list) -> None:
    for g in gaps:
        n = g.need
        what = {'python': 'Python package', 'program': 'program', 'setup': ''}[n.kind]
        where = f" for {g.python}" if n.kind == 'python' and g.python != sys.executable else ''
        print(f"  {YELLOW}{n.label:<18}{RESET} {what}{where}, for {n.purpose}"
              f"  ({', '.join(g.agents)})")


def _install_gaps(cfg: Config, gaps: list, ask: bool) -> bool:
    """Install what is missing.  ask: someone is at the terminal to type
    sudo's password; without, sudo must not ask (sudo -n).  True when
    everything is there afterwards."""
    from umm.tools.needs import by_hand as hand
    done = True
    # Python packages, into each Python that lacks them
    by_python: Dict[str, List[str]] = {}
    for g in gaps:
        if g.need.kind == 'python':
            by_python.setdefault(g.python, []).append(g.need.package)
    for python, pkgs in by_python.items():
        present = [pkg for module, pkg, _p, _d in SETUP_PACKAGES if _has_module(python, module)]
        if _pip_install(cfg, python, pkgs, True, present):
            ok(f"Installed {', '.join(pkgs)}")
        else:
            done = False
    # programs, with the system's installer
    cmds, manual = _gap_commands(gaps, ask)
    for cmd in cmds:
        info(' '.join(cmd))
        sys.stdout.flush()
        r = subprocess.run(cmd, stdin=None if ask else subprocess.DEVNULL)
        if r.returncode != 0:
            done = False
            if not ask and cmd[:2] == ['sudo', '-n']:
                err("sudo needs a password, and there is nobody to type it: run this once "
                    "on this machine, or let this user run the installer without one")
                info('  ' + ' '.join(c for c in cmd if c != '-n'))
            else:
                err("The installer failed")
    for n in manual:
        warn(hand(n))
        done = False
    # PyAV by setup camera, Whisper by setup whisper
    for name in sorted({g.need.name for g in gaps if g.need.kind == 'setup'}):
        if (_setup_camera if name == 'camera' else _setup_whisper)(cfg, True, False) != 0:
            done = False
        for g in gaps:                            # the ones about to start use it
            if g.need.name == name and _whisper_venv_python().exists():
                for a in g.agents:
                    cfg.agents[a].python = cfg.agents[a].python or str(_whisper_venv_python())
    return done


def _check_needs(cfg: Config, agents: List[AgentDef], target: Optional[str]) -> None:
    """Before start: say what the agents need that is missing, and install
    it as auto_install says (ask: when there is a terminal to ask in)."""
    gaps = _find_gaps(cfg, agents)
    if not gaps:
        return
    head("Missing")
    _show_gaps(gaps)
    again = f"runumm needs {target or ''} --install".replace('  ', ' ')
    tty = sys.stdin.isatty()
    if cfg.auto_install == 'no':
        info(f"Not installed (auto_install = no). {again} installs them.")
        return
    if cfg.auto_install == 'ask':
        if not tty:
            info(f"Not installed: nobody to ask. {again} installs them, or "
                 f"auto_install = yes in umm.local.conf installs them by itself.")
            return
        if not _ask("Install them now?", True, False):
            info(f"Starting without them. {again} installs them later.")
            return
    else:
        info("Installing them (auto_install = yes)")
    if _install_gaps(cfg, gaps, ask=tty):
        ok("Everything they need is installed")
    print()


def cmd_needs(cfg: Config, target: Optional[str], extra: List[str], as_json: bool) -> int:
    """runumm needs [TARGET] [--install] [--yes]: what the agents need,
    and what is missing.  0 nothing missing (or all installed), 1 missing."""
    agents = resolve_target(cfg, target)          # none: what start starts
    if not agents:
        return 2
    gaps = _find_gaps(cfg, agents)
    if as_json:
        cmds, manual = _gap_commands(gaps, True)
        print_json({'target': target, 'auto_install': cfg.auto_install,
                    'missing': [g.describe() for g in gaps],
                    'commands': [' '.join(c) for c in cmds],
                    'sudo': any(c[:1] == ['sudo'] for c in cmds),
                    'by_hand': [n.label for n in manual]})
        return 1 if gaps else 0
    head(f"What {target or 'the agents'} need{'s' if target and len(agents) == 1 else ''}")
    for a in agents:
        ns = _agent_needs(a)
        if ns:
            print(f"  {a.name:<22} " + ', '.join(n.label for n in ns))
    if not any(_agent_needs(a) for a in agents):
        print("  nothing beyond UMM itself")
    if not gaps:
        ok("Nothing missing")
        return 0
    head("Missing")
    _show_gaps(gaps)
    if '--install' not in extra:
        info(f"runumm needs {target or ''} --install installs them".replace('  ', ' '))
        return 1
    yes = '--yes' in extra or '-y' in extra
    if not _ask("Install them now?", True, yes):
        return 1
    return 0 if _install_gaps(cfg, gaps, ask=sys.stdin.isatty()) else 1


SYSTEM_WAITING = 'waiting'          # _setup_system: for sudo's password


def _setup_system(cfg: Config, python: str, programs: bool, window: bool,
                  check: bool, ask):
    """runumm setup on Linux: the system packages it is about to need, in
    one install, so sudo asks for the password once.  programs: the
    programs agents run go in too (setup all).  True when they are there,
    False on a problem, SYSTEM_WAITING when only sudo's password (a
    terminal) is missing."""
    from umm.tools.needs import installer, have_program, WINDOW_PACKAGES
    inst = installer()
    wanted: Dict[str, str] = {}          # package -> what for
    missing_py = [m for m, _p, _w, default in SETUP_PACKAGES if default and not _has_module(python, m)]
    vpy = UMM_ROOT / '.venv' / 'bin' / 'python3'
    venv_ok = vpy.exists() and _has_module(str(vpy), 'pip')
    if (missing_py or window) and not venv_ok and _needs_venv_support(python):
        for p in _venv_packages():
            wanted[p] = "Python's venv support (UMM's packages go in .venv)"
    if window:
        import umm_manager as mgr
        if not mgr.has_webkit(str(vpy) if venv_ok else python):
            for p in (WINDOW_PACKAGES.get(inst.name, []) if inst else ['python3-gi', 'WebKit2GTK 4.1']):
                wanted[p] = "the UMM Manager's own window (GTK's WebKit)"
    if programs and inst is not None:
        for a in cfg.agents.values():
            for n in _agent_needs(a):
                if n.kind == 'program' and not have_program(n):
                    pkg = n.package_for(inst.name)
                    if pkg:
                        wanted.setdefault(pkg, f"{n.purpose} ({a.name})")
    if not wanted:
        return True
    head("System packages")
    for pkg, why in wanted.items():
        print(f"  {pkg:<24} {YELLOW}{'missing':<14}{RESET}  for {why}")
    if check:
        return True
    pkgs = list(wanted)
    if not ask(f"Install {', '.join(pkgs)}? (sudo asks for your password)", True):
        return False
    from umm.tools.needs import installer as _inst
    if not sys.stdin.isatty() and getattr(_inst(), 'sudo', False):
        _system_install(pkgs, "System packages are missing", False)   # prints the command
        return SYSTEM_WAITING
    if not _system_install(pkgs, "System packages are missing", sys.stdin.isatty()):
        return False
    ok(f"Installed {', '.join(pkgs)}")
    return True


def cmd_setup(cfg: Config, target: Optional[str], extra: List[str]) -> int:
    yes   = '--yes' in extra or '-y' in extra
    check = '--check' in extra or target == 'check'
    # --defaults: answer each question with its default, as Enter would
    # (install what is missing, build what is not built, rebuild nothing):
    # for the UMM Manager, which has no terminal to ask in
    defaults = '--defaults' in extra and not yes
    if target in ('whisper', 'camera'):
        r = (_setup_whisper if target == 'whisper' else _setup_camera)(cfg, yes, '--check' in extra)
        return 0 if r == WHISPER_DECLINED else r
    every = target == 'all'
    if check:
        yes = False
    # setup all is asking for everything, so it does not ask again: it
    # installs what is missing and builds what is not built (an already-built
    # part is rebuilt only with --yes, or when plain setup asks)
    all_yes = yes or (every and not check)

    def ask(question: str, default: bool) -> bool:
        if every and not yes and not check:
            print(f"  {question} {'yes' if default else 'no'} (setup all)")
            return default
        if defaults and not check:
            print(f"  {question} {'yes' if default else 'no'} (the default)")
            return default
        return _ask(question, default, yes)
    problems = 0

    # 1  Python
    head("Python")
    v = sys.version_info
    print(f"  runumm runs with {sys.executable}  ({v.major}.{v.minor}.{v.micro})")
    if v < (3, 7):
        err("UMM needs Python 3.7 or later")
        problems += 1
    elif v < (3, 8):
        warn("Python 3.7 runs UMM, but the web console needs 3.8 or later")
    python = cfg.python
    if python != sys.executable:
        pv = _python_version(python)
        if pv is None:
            err(f"python = {python} in the configuration does not run")
            problems += 1
            python = sys.executable
        else:
            print(f"  agents run with   {python}  ({'.'.join(map(str, pv))}, the python setting)")
    else:
        print("  agents run with the same Python")

    # 2  Launchers
    if os.name == 'posix':
        head("Launchers")
        files = [UMM_ROOT / 'runumm', UMM_ROOT / 'umm_manager' / 'umm-manager',
                 UMM_ROOT / 'UMM Manager for Linux and Pi',
                 UMM_ROOT / 'UMM Manager for Mac.app' / 'Contents' / 'MacOS' / 'UMM Manager',
                 UMM_ROOT / 'UMM Player for Linux and Pi',
                 UMM_ROOT / 'UMM Player for Mac.app' / 'Contents' / 'MacOS' / 'UMM Player'] \
            + sorted((UMM_ROOT / 'bin').glob('*')) + sorted(UMM_ROOT.glob('umm-*/**/*.sh'))
        fixed = []
        for f in files:
            if not f.is_file() or '/target/' in str(f) or '/build/' in str(f):
                continue
            mode = f.stat().st_mode
            want = mode | ((mode & 0o444) >> 2)     # x wherever there is r
            if want != mode:
                if check:
                    fixed.append(f)
                    continue
                try:
                    f.chmod(want)
                    fixed.append(f)
                except OSError as exc:
                    err(f"{f.relative_to(UMM_ROOT)}: {exc}")
                    problems += 1
        names = ', '.join(str(f.relative_to(UMM_ROOT)) for f in fixed)
        if not fixed:
            ok("runumm and the scripts are executable")
        elif check:
            warn(f"Not executable: {names}")
        else:
            ok(f"Made executable: {names}")
        # macOS runs a downloaded app from a hidden copy (App Translocation),
        # where UMM Manager for Mac.app cannot find its folder, until the quarantine
        # mark the download left is cleared
        for app in sorted(UMM_ROOT.glob('UMM * for Mac.app')) if sys.platform == 'darwin' else ():
            marked = subprocess.run(['xattr', '-p', 'com.apple.quarantine', str(app)],
                                    capture_output=True).returncode == 0
            if not marked:
                ok(f"{app.name} is ready to open")
            elif check:
                warn(f"{app.name} still has the download's quarantine mark: runumm setup clears it")
            elif subprocess.run(['xattr', '-dr', 'com.apple.quarantine', str(app)],
                                capture_output=True).returncode == 0:
                ok(f"Cleared the download's quarantine mark from {app.name}")
            else:
                warn(f"Could not clear the quarantine mark from {app.name}")
        # and recordings (.ummv) open in UMM Player without it having been opened
        player, register = UMM_ROOT / 'UMM Player for Mac.app', Path(
            '/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister')
        if sys.platform == 'darwin' and not check and player.is_dir() and register.exists():
            subprocess.run([str(register), '-f', str(player)], capture_output=True)

    # 2b  System packages (Linux): all that needs sudo, so one password does
    # it: venv support where Python packages have to go into a .venv, the
    # Manager's window (--window), and the programs agents run (setup all)
    window = '--window' in extra
    waiting = False             # for sudo's password: the rest waits for it
    if sys.platform.startswith('linux'):
        r = _setup_system(cfg, python, every or all_yes, window, check, ask)
        if r == SYSTEM_WAITING:
            waiting = True
        elif not r:
            problems += 1

    # 3  Python packages
    head("Python packages")
    missing, present = [], []
    for module, pkg, purpose, default in SETUP_PACKAGES:
        have = _has_module(python, module)
        if have:
            present.append(pkg)
        state = 'installed' if have else ('missing' if default else 'not installed')
        colour = GREEN if have else (YELLOW if default else '')
        print(f"  {pkg:<24} {colour}{state:<14}{RESET}  for {purpose}")
        if not have and (default or every):
            missing.append(pkg)
    if missing and waiting:
        print("  (installed once the system packages above are in)")
    elif missing and not check:
        if ask(f"Install {', '.join(missing)}?", True):
            if _pip_install(cfg, python, missing, all_yes or defaults, present):
                ok(f"Installed {', '.join(missing)}")
            else:
                problems += 1
    if not every:
        print("  (runumm setup all installs the optional ones too)")
    if every:
        if _setup_camera(cfg, all_yes, check) == 1 and not check:
            problems += 1
        # Whisper is in setup all too: its own section, as it has its own Python
        if _setup_whisper(cfg, all_yes, check) == 1 and not check:
            problems += 1
    else:
        agent = cfg.agents.get(CAMERA_AGENT)
        camera = _has_module((agent.python if agent else None) or cfg.python, 'av')
        print(f"  {'av (PyAV)':<24} {GREEN if camera else ''}"
              f"{'installed' if camera else 'not installed':<14}{RESET}  for cameras, microphones and video"
              + ('' if camera else ': runumm setup all, or setup camera'))
        whisper = _has_module(_whisper_python(cfg), 'faster_whisper')
        print(f"  {'faster-whisper':<24} {GREEN if whisper else ''}"
              f"{'installed' if whisper else 'not installed':<14}{RESET}  for the radio transcriber"
              + ('' if whisper else ': runumm setup all, or setup whisper'))

    # 4  Programs the agents run (espeak-ng for the speaker on Linux, ...)
    head("Programs")
    from umm.tools.needs import have_program
    progs: Dict[tuple, list] = {}
    for a in cfg.agents.values():
        for n in _agent_needs(a):
            if n.kind == 'program':
                progs.setdefault(n.key(), [n, []])[1].append(a.name)
    if not progs:
        print("  none needed on this system")
    gaps = []
    for n, names in progs.values():
        have = have_program(n)
        print(f"  {n.label:<24} {GREEN if have else ''}{'installed' if have else 'not installed':<14}"
              f"{RESET}  for {n.purpose} ({', '.join(names)})")
        if not have:
            from umm.tools.needs import Gap
            gaps.append(Gap(n, '', names))
    if gaps and not check:
        if ask(f"Install {', '.join(g.need.label for g in gaps)}?", every):
            if not _install_gaps(cfg, gaps, ask=sys.stdin.isatty()):
                problems += 1
    if gaps and not every:
        print("  (runumm setup all installs them; runumm needs AGENT --install installs one agent's)")

    # 4b  The Manager's own window (--window): pywebview into .venv
    if window:
        head("The Manager's window")
        import umm_manager as mgr
        vpy = mgr.venv_python(UMM_ROOT)
        if vpy.exists() and mgr.window_ready(str(vpy)):
            ok("Installed: the Manager opens in its own window")
        elif waiting:
            print("  (installed once the system packages above are in)")
        elif check:
            print("  not installed: runumm setup --window installs it")
        elif mgr.install_window(UMM_ROOT, ask=sys.stdin.isatty()) != 0:
            problems += 1

    # 4c  Linux desktop: UMM Manager in the applications menu, as the
    # launcher script opens in a text editor from the Files app
    if sys.platform.startswith('linux'):
        import umm_manager as mgr
        if mgr.has_display():
            head("Applications menu")
            entry = mgr.desktop_entry_path()
            here = entry.exists() and str(UMM_ROOT) in entry.read_text(encoding='utf-8', errors='replace')
            if here:
                ok("UMM Manager is in the applications menu")
            elif check:
                print("  UMM Manager is not in the applications menu: runumm setup adds it")
            else:
                mgr.install_desktop(UMM_ROOT)

    # 5  Compiled parts
    head("Compiled parts")
    # without Apple's developer tools, /usr/bin/make and cc only offer to install them
    tools = sys.platform != 'darwin' or _apple_tools()
    cc = tools and _which('cc', 'gcc', 'clang')
    parts = [
        ('C router and library', ['make', '-C', 'umm-c'], UMM_ROOT,
         UMM_ROOT / 'umm-c' / 'build' / 'umm_router_bin',
         None if (_which('make') and cc) else "needs make and a C compiler"),
        ('Rust examples', ['cargo', 'build', '--release', '--examples'], UMM_ROOT / 'umm-rust',
         UMM_ROOT / 'umm-rust' / 'target' / 'release' / 'examples',
         None if _which('cargo') else "needs Rust (cargo): https://rustup.rs"),
        ('COBOL services', ['bash', 'umm-cobol/build.sh'], UMM_ROOT,
         UMM_ROOT / 'umm-cobol' / 'build' / 'decimal-service',
         None if (_which('cobc') and _which('bash') and cc) else "needs GnuCOBOL (cobc)"),
    ]
    for name, cmd, cwd, product, missing_tool in parts:
        built = product.exists() and (product.is_file() or any(product.iterdir()))
        state = 'built' if built else 'not built'
        if missing_tool:
            print(f"  {name:<24} {state}; skipped: {missing_tool}")
            continue
        print(f"  {name:<24} {state}")
        if check:
            continue
        if ask(f"{'Rebuild' if built else 'Build'} the {name}?", not built):
            r = subprocess.run(cmd, cwd=str(cwd))
            if r.returncode == 0:
                ok(f"Built the {name}")
            else:
                err(f"Building the {name} failed")
                problems += 1
    ruby = _which('ruby')
    print(f"  {'Ruby':<24} {'found' if ruby else 'not found'} (only for the Ruby pump agent)")

    # 6  Configuration
    head("Configuration")
    issues = cfg.validate()
    errors = [i for i in issues if i.startswith('ERROR')]
    if errors:
        for e in errors:
            err(e[7:].strip())
        problems += len(errors)
    else:
        nwarn = sum(1 for i in issues if i.startswith('WARN'))
        ok(f"No errors ({nwarn} warning(s); runumm validate shows them)" if nwarn else "No errors")
        for n in (i for i in issues if i.startswith('NOTE')):
            info(n[7:].strip())

    print()
    if waiting:
        warn("Not finished: the system packages need your password. Run this again in a "
             "terminal (in the Manager: Finish in a terminal), type it once, and the rest follows.")
        return 1
    if problems:
        err(f"{problems} problem(s) left")
        return 1
    ok("Check finished (nothing changed)" if check else "Ready: runumm start")
    return 0


def cmd_show(cfg: Config) -> None:
    head("UMM Configuration")
    print()
    print(f"  Config:    {_config_line(cfg)}")
    print(f"  Router:    {cfg.router}:{cfg.port}  (ID: {cfg.router_id})")
    print(f"  GUI port:  {cfg.gui_port}")
    print(f"  Log dir:   {cfg.log_dir}")
    print(f"  PID dir:   {cfg.pid_dir}")

    # Bridge config
    bridge_agents = [a for a in cfg.agents.values()
                     if a.module == 'umm.modules.bridge']
    if bridge_agents:
        print()
        print(f"  {CYAN}── Bridges ──{RESET}")
        for b in bridge_agents:
            # Derive env var name from agent name
            if b.name.startswith('bridge-'):
                env_key = 'UMM_BRIDGE_' + b.name[len('bridge-'):].upper().replace('-', '_')
            else:
                env_key = None
            env    = b.bridge_env
            rb_str  = _bridge_target(cfg, b) or f"{YELLOW}not set{RESET}"
            # Effective mtype_a / mtype_b — options win over env
            ma = str(env.get('mtype_a', '')) if env else ''
            mb = str(env.get('mtype_b', '')) if env else ''
            opts = b.options
            for i, o in enumerate(opts):
                if o == '--mtype-a' and i + 1 < len(opts): ma = opts[i + 1]
                if o == '--mtype-b' and i + 1 < len(opts): mb = opts[i + 1]
            mtype_str  = (f"  mtype_a={ma}" if ma else '') + (f"  mtype_b={mb}" if mb else '')
            if env:
                env_str = f"  {CYAN}(env: {env_key}){RESET}"
            elif _bridge_target(cfg, b):
                env_str = ''          # address from the config files
            elif env_key:
                env_str = f"  {YELLOW}(env: {env_key} not set){RESET}"
            else:
                env_str = ''
            print(f"    {b.display_name:<24} → {rb_str}{mtype_str}{env_str}")
    elif cfg.router_b:
        print(f"  Router B:  {cfg.router_b}:{cfg.port_b}  (no bridge agent configured)")

    print()
    print(f"  Groups: {', '.join(_all_groups(cfg)) or '(none)'}")
    print(f"  Agents: {len(cfg.agents)}")
    print()

    for agent in cfg.agents.values():
        st      = agent.status()
        st_col  = f"{GREEN}▶{RESET}" if st == 'running' else '○'
        mt      = f"  mtype={agent.agent_type}" if agent.agent_type else ''
        restart = f"  restart={agent.restart}" if agent.restart != 'never' else ''
        groups_str = f"  [{', '.join(agent.groups)}]" if agent.groups else ''
        after   = f"  after={agent.after}" if agent.after not in ('-', '') else ''
        manual  = f"  {YELLOW}[manual]{RESET}" if agent.is_manual else ''
        binary  = f"  {YELLOW}[binary]{RESET}" if agent.binary else ''
        is_rtr  = f"  {YELLOW}[router]{RESET}" if agent.is_router and agent.binary else ''
        print(f"  {st_col} {agent.display_name:<22} {agent.module}{mt}{restart}{groups_str}{after}{manual}{binary}{is_rtr}")
    print()


def _describe(cmd_line: str) -> str:
    """Short name for a UMM process: its module or script."""
    tokens = cmd_line.split()
    if '-m' in tokens and tokens.index('-m') + 1 < len(tokens):
        return tokens[tokens.index('-m') + 1]
    for tok in tokens:
        if tok.endswith('.py'):
            return Path(tok).name
    return tokens[-1] if tokens else '?'


def _report_others(cfg: Config, others: Optional[List[tuple]] = None,
                   only_port: bool = False) -> None:
    """Tell the user about UMM processes that belong to another system."""
    if others is None:
        _, others = _split_by_owner(cfg, _list_umm_processes())
    if only_port:
        others = [o for o in others if _router_port_of(o[1]) == cfg.port]
    if not others:
        return
    by_place: Dict[str, List[tuple]] = {}
    for pid, cmd_line, cwd in others:
        port = _router_port_of(cmd_line)
        place = (cwd or 'unknown folder') + (f', port {port}' if port else '')
        by_place.setdefault(place, []).append((pid, cmd_line))
    for place, procs in by_place.items():
        names = ', '.join(f"{_describe(c)} ({p})" for p, c in procs[:4])
        more = f' and {len(procs) - 4} more' if len(procs) > 4 else ''
        info(f"Another UMM system is running — {place}: {names}{more}")


def cmd_killall(cfg: Config, quiet: bool = False, everything: bool = False,
                report: bool = True) -> None:
    """Kill this installation's UMM processes, whatever the PID files say.

    Only processes started from this project folder for this configuration's
    router port are touched (see _split_by_owner); other copies of UMM on
    the machine are reported and left running.  `runumm killall all`
    (everything=True) restores the old behaviour of killing every UMM
    process on the machine.
    """
    if not quiet:
        head("Killing all UMM processes on this machine" if everything
             else "Killing this system's UMM processes")
        print()

    procs = _list_umm_processes()
    if everything:
        targets, others = [(p, c, None) for p, c in procs], []
    else:
        targets, others = _split_by_owner(cfg, procs)

    killed = []
    for pid, cmd_line, _ in targets:
        try:
            # Also stop the runumm launcher wrapper that tails its output
            ppid = _get_ppid(pid)
            if ppid and ppid > 1 and _is_launcher_process(ppid):
                try:
                    _proc_terminate(ppid)
                except Exception:
                    pass
            _proc_terminate(pid)
            killed.append((pid, _describe(cmd_line)))
        except (ProcessLookupError, PermissionError, OSError):
            pass

    if killed:
        for pid, name in killed:
            ok(f"Killed PID {pid}  ({name})")
        # Wait for all killed processes to actually exit (up to 5s),
        # then force-kill any that are still alive.
        deadline = time.time() + 5.0
        while time.time() < deadline:
            still_alive = [pid for pid, _ in killed if _proc_is_running(pid)]
            if not still_alive:
                break
            time.sleep(0.2)
        else:
            for pid, name in [(p, n) for p, n in killed if _proc_is_running(p)]:
                try:
                    _proc_kill(pid)
                    warn(f"Force-killed PID {pid} ({name})")
                except Exception:
                    pass
        time.sleep(0.3)  # brief pause for OS to release ports/resources
    elif not quiet:
        info("No UMM processes of this system found")

    if others and report:
        _report_others(cfg, others)
        if not quiet:
            info("Left running.  'runumm killall all' stops every UMM process "
                 "on the machine.")

    # Also clean up all PID files
    for pattern in ('*.pid', '*.pid.launcher'):
        for pid_file in cfg.pid_dir.glob(pattern):
            pid_file.unlink() if pid_file.exists() else None
    print()


def cmd_cleanstart(cfg: Config, target: Optional[str],
                   pm: ProcessManager,
                   extra_args: Optional[List[str]] = None) -> None:
    """Kill this system's stale UMM processes then start fresh."""
    cmd_killall(cfg)
    time.sleep(0.5)
    cmd_start(cfg, target, pm, extra_args=extra_args, ask_if_running=False)


def cmd_version(cfg: Config) -> None:
    """Show version of umm_ctl and each running agent."""
    head("UMM Version Information")
    print()

    # umm_ctl / core library version
    try:
        from umm.core.messages import UMM_VERSION_STR
        ok(f"Release:  {UMM_VERSION_STR}")
    except ImportError:
        warn("Core library version not available")

    print()
    info("Running agents:")

    # Query each running agent with --version
    for agent in cfg.agents.values():
        if agent.status() != 'running':
            continue
        cmd = [agent.python or cfg.python, '-m', agent.module, '--version']
        try:
            result = __import__('subprocess').run(
                cmd, capture_output=True, text=True, timeout=5)
            ver = result.stdout.strip() or result.stderr.strip()
            if ver:
                print(f"  {agent.display_name:<22} {ver}")
            else:
                print(f"  {agent.display_name:<22} (no version info)")
        except Exception as exc:
            print(f"  {agent.display_name:<22} (query failed: {exc})")

    print()

    # Show version in log
    log_link = cfg.log_dir / 'current'
    if log_link.exists():
        info(f"Current log: {log_link.read_text(encoding='utf-8').strip()}")
    print()


def cmd_logs(cfg: Config, target: Optional[str] = None) -> None:
    """Tail the current log, list all logs, or reset to a fresh log file.

    target=None or 'tail'  → tail -f the current log (default)
    target='list'          → list all log files in log_dir
    target='reset'         → start a new log file and print its path
    """
    log_dir  = cfg.log_dir
    link     = log_dir / 'current'

    if target == 'list':
        head("Log files")
        current = link.read_text(encoding='utf-8').strip() if link.exists() else ''
        logs = sorted(log_dir.glob('umm_*.log'))
        if not logs:
            info("No log files found")
            return
        for lf in logs:
            marker = '  ← current' if str(lf.resolve()) == current else ''
            size   = lf.stat().st_size
            lines  = sum(1 for _ in lf.open(encoding='utf-8', errors='replace'))
            print(f"  {lf.name}  ({lines} lines, {size} bytes){marker}")
        print()
        return

    if target == 'reset':
        log_dir.mkdir(parents=True, exist_ok=True)
        ts  = time.strftime('%Y%m%d_%H%M%S')
        log = (log_dir / f"umm_{ts}.log").resolve()
        log.touch()
        link.write_text(str(log), encoding='utf-8')
        ok(f"New log file: {log}")
        info("Agents already running will continue writing to their previous log path.")
        info("Restart agents to redirect their output to the new file.")
        return

    # Default: tail current log
    if not link.exists():
        err("No log file found — run 'start' first")
        return
    log = link.read_text(encoding='utf-8').strip()
    if not Path(log).exists():
        err(f"Log file listed in 'current' does not exist: {log}")
        err("Run 'logs reset' to create a fresh log file")
        return
    info(f"Tailing {log}  (Ctrl+C to stop)")
    import shutil
    if shutil.which('tail'):
        try:
            os.execvp('tail', ['tail', '-f', log])
        except Exception as exc:
            err(f"Could not tail log: {exc}")
            return
    try:                                      # Windows has no tail: follow it here
        follow_log(Path(log))
    except KeyboardInterrupt:
        pass


def follow_log(path: Path, lines: int = 10, poll: float = 0.5,
               out=None, stop=None) -> None:
    """Print the last *lines* lines of *path*, then each new line as it is
    written, as `tail -f` does.  *stop* (a callable) ends it, for tests."""
    out = out or sys.stdout
    with open(path, 'r', encoding='utf-8', errors='replace', newline='') as f:
        tail = f.readlines()[-lines:]
        out.write(''.join(l.rstrip('\r\n') + '\n' for l in tail))
        out.flush()
        part = ''
        while not (stop and stop()):
            chunk = f.readline()
            if not chunk:
                time.sleep(poll)
                continue
            part += chunk
            if part.endswith('\n'):
                out.write(part.rstrip('\r\n') + '\n')
                out.flush()
                part = ''


# ── main ──────────────────────────────────────────────────────────────────────

def _cmd_agent_help(args, p) -> None:
    """
    'umm_ctl.py help [agent|group]' — show an agent's own --help output, or
    that of each program in a group (one each, however many agents run it).

    If no agent is given, shows umm_ctl's own help.
    The agent name must match a key in umm.conf [agent.*].

    Also handles '--help' passed after a start command:
      umm_ctl.py start parser --help   →  parser --help
      umm_ctl.py help parser           →  parser --help
    """
    # Determine which agent name was requested
    # For 'help parser': command='help', target='parser'
    # For 'start parser --help': command='start', target='parser', help=True
    agent_name = args.target

    # 'start --help' with nothing after it: help for the start command
    if not agent_name and args.command not in (None, 'help'):
        _command_help(args.command, p, load_config(args))
        return

    if not agent_name:
        p.print_help()
        return

    # Load config to find the agent's module
    cfg = load_config(args)

    # 'help start': a command first; an agent or group of the same name (the
    # demos' 'setup' group) is named after it, with how to see its programs
    if agent_name in COMMANDS:
        _command_help(agent_name, p, cfg)
        members = cfg.get_group(agent_name)
        if agent_name in cfg.agents:
            info(f"'{agent_name}' is also an agent: 'runumm start {agent_name} -- --help' shows its options")
        elif members:
            names = ', '.join(a.name for a in members)
            info(f"'{agent_name}' is also a group: {names}  ('runumm help AGENT' shows each one's options)")
        return

    mgroup = _message_group(cfg, agent_name)
    if mgroup is not None:
        info(f"'{agent_name}' is a group of messages only: no agents, just these lines")
        _print_group_lines(mgroup)
        return

    BUILTIN_MODULES = {
        'router':     'umm.router',
        'parser':     'umm.modules.parser',
        'timer':      'umm.modules.timer',
        'supervisor': 'umm.modules.supervisor',
        'send':       'umm.tools.send',
        'bridge':     'umm.modules.bridge',
        'relay':      'umm.modules.relay',
    }

    # An agent, then a group (as 'start' accepts), then a built-in module
    agent_def = cfg.agents.get(agent_name)
    if agent_def is not None:
        targets = [(agent_name, agent_def.module, agent_def.binary)]
    elif cfg.get_group(agent_name):
        members = cfg.get_group(agent_name)
        targets, seen = [], set()
        for a in members:                       # one help per program, not per agent
            if a.module not in seen:
                seen.add(a.module)
                targets.append((a.name, a.module, a.binary))
        info(f"'{agent_name}' is a group: {', '.join(a.name for a in members)}")
    elif agent_name in BUILTIN_MODULES:
        targets = [(agent_name, BUILTIN_MODULES[agent_name], False)]
    else:
        names = list(dict.fromkeys(list(cfg.agents) + list(BUILTIN_MODULES)))
        err(f"Unknown agent, group or command '{agent_name}'.")
        info(f"Agents: {', '.join(names)}")
        info(f"Groups: {', '.join(_all_groups(cfg))}")
        info(f"Commands: {', '.join(COMMANDS)}  (runumm help COMMAND)")
        sys.exit(1)

    import subprocess as _sp
    root = Path(__file__).resolve().parent
    for name, module, binary in targets:
        if binary:
            exe = Path(module)
            cmd = [str(exe if exe.is_absolute() else root / exe), '--help']
        elif module == 'umm_gui.server':
            cmd = [cfg.python, str(root / 'umm_gui' / 'server.py'), '--help']
        else:
            cmd = [cfg.python, '-m', module, '--help']
        print()
        info(f"Showing help for '{name}' ({module}):")
        print(flush=True)              # before the agent's own output
        try:
            _sp.run(cmd, cwd=str(root))
        except OSError as exc:
            warn(f"Cannot run {cmd[0]}: {exc}")


COMMANDS = ['start', 'stop', 'restart', 'status', 'agents', 'validate', 'show', 'logs',
            'version', 'killall', 'cleanstart', 'identity', 'key', 'setup', 'help',
            'mode', 'console-password', 'set', 'keep', 'copy', 'nodes', 'needs', 'library', 'wrap', 'u',
            'print', 'manager', 'surveillance']


def _print_group_lines(gdef: 'GroupDef') -> None:
    """A group's start and stop messages, as runumm start/stop send them."""
    print()
    print("  On start:")
    for m in gdef.startup_messages:
        print(f"    {m.raw_line}")
    stop = gdef.stop_lines()
    print("  On stop:")
    for line in stop or ['(nothing)']:
        print(f"    {line}")
    print()


def _command_help(command: str, p, cfg: Config) -> None:
    """runumm help COMMAND: that command's lines from the main help, and for
    start, stop, restart and cleanstart what they can be given."""
    lines = (p.epilog or '').splitlines()
    block, inside = [], False
    for line in lines:
        words = line.split()
        if line.startswith('  ') and not line.startswith('    ') and words:
            inside = words[0] == command
        elif not line.strip():
            inside = False
        if inside:
            block.append(line)
    head(f"runumm {command}")
    if command in ('start', 'stop', 'restart', 'cleanstart'):
        print(f"  (This only explains '{command}'; it does not {command} anything.)")
    print()
    if block:
        print('\n'.join(block))
    else:
        print(f"  (no further details: see 'runumm help')")
    if command not in ('start', 'stop', 'restart', 'cleanstart'):
        print()
        return

    print()
    if command == 'start':
        print("  runumm start                  the whole system (asks first if it is running)")
        print("  runumm start GROUP            the group's agents, then its [startup.GROUP] messages")
        print("  runumm start AGENT [-- OPTS]  one agent; OPTS go to it (runumm help AGENT)")
    elif command == 'stop':
        print("  runumm stop                   everything this copy of UMM started")
        print("  runumm stop GROUP             the group's stop messages, then its agents")
        print("  runumm stop AGENT             one agent")
    import textwrap
    wrap = dict(break_on_hyphens=False, break_long_words=False)
    auto = [a.name for a in cfg.get_auto()]
    if command != 'stop':
        sup = any(a.module == 'umm.modules.supervisor' for a in cfg.get_auto())
        text = (', '.join(auto) or '(none)') + (
            ', and the agents in supervisor.conf' if sup else '')
        print()
        print(f"  {BOLD}Plain 'runumm {command}' starts:{RESET}")
        for line in textwrap.wrap(text, width=74, **wrap):
            print(f"    {line}")
    print()
    print(f"  {BOLD}Groups:{RESET}")
    groups = _all_groups(cfg)
    width = max((len(g) for g in groups), default=0) + 2
    for g in groups:
        members = [a.name for a in cfg.get_group(g)]
        gdef = cfg.groups.get(g)
        nstart = len(gdef.startup_messages) if gdef else 0
        nstop = len(gdef.stop_lines()) if gdef else 0
        if members:
            text = ', '.join(members)
            if nstart:
                text += f"; then {nstart} message{'s' if nstart != 1 else ''}"
        else:
            text = (f"messages only: {nstart} on start, {nstop} on stop"
                    f"  (runumm help {g})")
        wrapped = textwrap.wrap(text, width=max(30, 78 - width - 4), **wrap) or ['']
        print(f"    {g:<{width}}{wrapped[0]}")
        for more in wrapped[1:]:
            print(f"    {'':<{width}}{more}")
    others = [a.name for a in cfg.agents.values() if a.name not in auto]
    print()
    print(f"  {BOLD}Agents, by name:{RESET}")
    for line in textwrap.wrap(', '.join(others), width=74, **wrap):
        print(f"    {line}")
    print()


def _mode_lines(cfg: Config) -> List[str]:
    """What runumm status (and runumm mode) says about the mode."""
    if cfg.mode_error:
        return [f"Mode:     {RED}{cfg.mode_error}{RESET}"]
    note = [f"          {YELLOW}{cfg.mode_note}{RESET}"] if cfg.mode_note else []
    if cfg.mode == 'restricted':
        console = 'this machine only' if cfg.gui_host in ('localhost', '127.0.0.1', '::1') \
            else 'open to the network; remote consoles watch until they log in'
        return [f"Mode:     {GREEN}Restricted{RESET}   console: {console}"] + note
    out = []
    if cfg.gui_host in ('localhost', '127.0.0.1', '::1'):
        console = 'this machine only'
    else:
        ip = _primary_ip() or 'this machine'
        console = (f"http://{ip}:{cfg.gui_port}, open to the network "
                   + ('(password set)' if cfg.console_password else
                      f"{YELLOW}(no password: anyone on the network can use it){RESET}"))
    out.append(f"Mode:     {YELLOW}Open{RESET} ({MODE_VAR})   console: {console}")
    ignored = cfg.ignored_in_open()
    if ignored:
        out.append(f"          {', '.join(ignored)} present, not enforced: Open mode")
    return out


def cmd_mode(cfg: Config, target: Optional[str]) -> int:
    """runumm mode: show the mode and how to change it.

    The mode comes from the environment variable UMM_RESTRICTED_MODE (OPEN or
    RESTRICTED; not set or anything else is RESTRICTED), so only someone on
    this machine can change it: no message, and no file another agent could
    write.  Nothing else changes with it: Open ignores [permissions],
    identities and keys but leaves them where they are."""
    head("UMM mode")
    for line in _mode_lines(cfg):
        print(f"  {line}")
    print()
    if target is not None:
        want = target.strip().upper()
        if want not in ('OPEN', 'RESTRICTED'):
            err(f"runumm mode {target}: the modes are OPEN and RESTRICTED")
            return 2
        info(f"runumm does not change the mode itself: set the environment variable "
             f"and restart UMM")
    else:
        info("To change it, set the environment variable and restart UMM:")
        want = 'RESTRICTED' if cfg.mode == 'open' else 'OPEN'
    if _is_windows():
        print(f"    set {MODE_VAR}={want}        (this window only)")
        print(f"    setx {MODE_VAR} {want}       (kept, for windows opened later)")
    else:
        print(f"    export {MODE_VAR}={want}     (add it to ~/.zshrc or ~/.bashrc to keep it)")
    print("    runumm restart" if _is_windows() else "    ./runumm restart")
    print()
    return 0


def cmd_console_password(cfg: Config, target: Optional[str], extra: Optional[List[str]] = None) -> int:
    """runumm console-password [off]: set (asks twice) or remove the Open-mode
    console's password.  Kept in umm.local.conf as a scrypt hash."""
    if target is not None and target.strip().lower() in ('off', '--off', 'remove'):
        local = _set_local_setting(cfg, 'console_password', None)
        ok(f"Console password removed from {local.name}")
    elif target is not None:
        err("runumm console-password: no argument sets it (asks for it), 'off' removes it")
        return 2
    else:
        import getpass
        from umm.core.console_password import make_hash, MIN_LENGTH
        if extra and '--stdin' in extra:
            # the UMM Manager: one line on standard input, never an argument
            pw = again = sys.stdin.readline().rstrip('\r\n')
        elif not sys.stdin.isatty():
            err("runumm console-password asks for the password: run it in a terminal "
                "(or give it on standard input with --stdin)")
            return 1
        else:
            try:
                pw = getpass.getpass("Console password: ")
                again = getpass.getpass("Again: ")
            except (EOFError, KeyboardInterrupt):
                print()
                return 1
        if pw != again:
            err("The two passwords differ: nothing changed")
            return 1
        if len(pw) < MIN_LENGTH:
            err(f"Give at least {MIN_LENGTH} characters: nothing changed")
            return 1
        local = _set_local_setting(cfg, 'console_password', make_hash(pw))
        ok(f"Console password set (only its hash is kept, in {local.name})")
    if cfg.mode != 'open':
        info("It is used in Open mode only; Restricted mode uses the console login")
    router = next((a for a in cfg.agents.values() if a.is_router), None)
    if cfg.mode == 'open' and router and router.status() == 'running':
        info("The console reads it when it starts: 'runumm restart' (or restart the "
             "console) to use it now")
    return 0


def cmd_key(cfg: Config, sub: Optional[str], rest: List[str]) -> int:
    """runumm key new NAME [--force] | list | show NAME | remove NAME

    Sealing keys (security stage 4): 32 random bytes in keys/seal/NAME.key,
    this user only.  Give a copy to each agent that should read fields sealed
    with it (--key NAME); never part of a release."""
    from umm.core import seal as _s, private as _private
    root = cfg.config_files[0].parent if cfg.config_files else Path(__file__).resolve().parent
    kd = root / 'keys' / 'seal'

    if sub in (None, 'list'):
        keys = _s.list_keys(kd)
        if not keys:
            info("No sealing keys — make one with: runumm key new NAME")
            return 0
        head("Sealing keys")
        for name, key in keys.items():
            print(f"  {name:<24} {_s.fingerprint(key)}   keys/seal/{name}.key")
        info("Copies of one key show the same fingerprint")
        return 0

    import argparse as _ap
    p = _ap.ArgumentParser(prog=f'runumm key {sub}')
    p.add_argument('name')
    if sub == 'new':
        p.add_argument('--force', action='store_true', help='Replace an existing key')
    try:
        a = p.parse_args(rest)
    except SystemExit:
        return 2
    if not _s.valid_name(a.name):
        err(f"'{a.name}' is not a valid key name (letters, digits, . _ - ; up to 64)")
        return 2
    path = _s.key_path(a.name, kd)
    if sub == 'new':
        if path.exists() and not a.force:
            err(f"Key '{a.name}' already exists (use --force to replace it — anything "
                f"sealed with the old one can then no longer be read)")
            return 1
        key = _s.new_key()
        os.makedirs(root / 'keys', mode=0o700, exist_ok=True)
        _private.make_private(root / 'keys', directory=True)
        _s.write_key(path, key)
        ok(f"Sealing key '{a.name}' ({_s.fingerprint(key)}) in {path}")
        info("Copy it to keys/seal/ on each machine whose agents should read it, and "
             f"start them with --key {a.name}; keep it private")
        return 0
    if sub == 'show':
        try:
            print(f"{a.name}  {_s.fingerprint(_s.read_key(path))}  {path}")
        except (OSError, ValueError) as exc:
            err(str(exc))
            return 1
        return 0
    if sub == 'remove':
        if not path.exists():
            err(f"No key '{a.name}'")
            return 1
        path.unlink()
        ok(f"Key '{a.name}' removed (copies elsewhere still read what it sealed)")
        return 0
    err(f"Unknown: runumm key {sub} — use new, list, show or remove")
    return 2


def cmd_identity(cfg: Config, sub: Optional[str], rest: List[str]) -> int:
    """runumm identity new NAME [--tier privileged] | list | remove NAME | show NAME
                   | pending | approve NAME [--fingerprint F] [--tier T]
                   | deny NAME [--fingerprint F] | enroll [--for 2m | --close]

    Identities for authenticated attach (security stage 3).  "new" makes an
    Ed25519 key pair: the private key goes to keys/NAME.key (this user only),
    for the agent to use; the public key goes into identities.conf with its
    tier.  Both stay on this installation — they are not part of a release.
    """
    import argparse as _ap
    from umm.core import identity as _id, ed25519 as _ed, private as _private
    root = cfg.config_files[0].parent if cfg.config_files else Path(__file__).resolve().parent
    conf, keydir = root / 'identities.conf', root / 'keys'

    if sub in (None, 'list'):
        ids = _id.load_identities(conf)
        if not ids:
            info(f"No identities in {conf.name} — add one with: runumm identity new NAME")
            return 0
        head("Identities")
        for name, ident in sorted(ids.items()):
            keyfile = keydir / f'{name}.key'
            here = ("password" if ident.kind == 'password' else
                    f"{GREEN}key here{RESET}" if keyfile.exists() else "key elsewhere")
            print(f"  {name:<24} {ident.tier:<14} {_id.encode_key(ident.public)[:24]}…  {here}")
        return 0

    pend, window = _id.pending_path(conf), _id.window_path(conf)
    if sub == 'pending':
        reqs = _id.load_pending(pend)
        left = _id.window_left(window)
        if left:
            info(f"Enrollment window open for {int(left)}s more")
        if not reqs:
            info("No enrollment requests waiting")
            return 0
        head("Waiting for approval")
        for r in reqs:
            age = int(time.time() - r['first'])
            print(f"  {r['name']:<20} {r['fingerprint']}  {r['address']:<22} {r['link']:<12} "
                  f"{age // 60}m ago" + (f", asked {r['count']} times" if r['count'] > 1 else ''))
        info("Check the fingerprint against the device, then: runumm identity approve NAME")
        return 0
    if sub == 'enroll':
        q = _ap.ArgumentParser(prog='runumm identity enroll')
        q.add_argument('--for', dest='duration', default='2m',
                       help='How long to take requests: 90s, 2m, 1h (default 2m)')
        q.add_argument('--close', action='store_true', help='Close the window now')
        try:
            e = q.parse_args(rest)
        except SystemExit:
            return 2
        if e.close:
            _id.open_window(window, 0)
            ok("Enrollment window closed")
            return 0
        m = re.fullmatch(r'(\d+)\s*([smh]?)', e.duration.strip())
        if not m:
            err(f"--for {e.duration!r}: give a time such as 90s, 2m or 1h")
            return 2
        secs = int(m.group(1)) * {'': 1, 's': 1, 'm': 60, 'h': 3600}[m.group(2)]
        if not 0 < secs <= 24 * 3600:
            err("--for: between 1 second and 24 hours")
            return 2
        _id.open_window(window, secs)
        ok(f"Enrollment window open for {secs}s — devices may ask to join "
           "(umm_link --enroll window)")
        return 0

    p = _ap.ArgumentParser(prog=f'runumm identity {sub}')
    p.add_argument('name')
    if sub in ('approve', 'deny'):
        p.add_argument('--fingerprint', help='Which request, when a name has several')
    if sub == 'approve':
        p.add_argument('--tier', choices=_id.TIERS, default='authenticated')
    if sub == 'new':
        p.add_argument('--tier', choices=_id.TIERS, default='authenticated')
        p.add_argument('--force', action='store_true', help='Replace an existing identity')
        p.add_argument('--password', action='store_true',
                       help='A password identity: the key is derived from a password you '
                            'type (or one line on stdin); no key file')
    try:
        a = p.parse_args(rest)
    except SystemExit:
        return 2
    if not _id.valid_name(a.name):
        err(f"'{a.name}' is not a valid identity name (letters, digits, . _ - ; up to 64)")
        return 2

    if sub == 'new':
        ids = _id.load_identities(conf)
        if a.name in ids and not a.force:
            err(f"Identity '{a.name}' already exists (use --force to replace it)")
            return 1
        if a.password:
            from umm.cli import read_password
            try:
                _id.password_identity(conf, a.name, read_password(a.name, confirm=True),
                                      a.tier)
            except ValueError as exc:
                err(str(exc))
                return 2
            ok(f"Password identity '{a.name}' ({a.tier}) added to {conf.name}")
            info(f"{conf.name} is now readable by you only: with a password identity in it, "
                 "it could be used to guess passwords")
            return 0
        seed = _ed.new_seed()
        keyfile = keydir / f'{a.name}.key'
        os.makedirs(keydir, mode=0o700, exist_ok=True)
        _private.make_private(keydir, directory=True)
        _id.write_key(keyfile, seed)
        _id.add_identity(conf, _id.Identity(a.name, _ed.public_key(seed), a.tier))
        ok(f"Identity '{a.name}' ({a.tier}) added to {conf.name}")
        info(f"Private key: {keyfile}  — give it to the agent; keep it private")
        return 0
    if sub == 'remove':
        if not _id.remove_identity(conf, a.name):
            err(f"No identity '{a.name}' in {conf.name}")
            return 1
        ok(f"Identity '{a.name}' removed from {conf.name}"
           + (f" (its key file {keydir / (a.name + '.key')} is still there)"
              if (keydir / f'{a.name}.key').exists() else ''))
        return 0
    if sub == 'show':
        ident = _id.load_identities(conf).get(a.name)
        if not ident:
            err(f"No identity '{a.name}' in {conf.name}")
            return 1
        print(f"{ident.name}  {ident.tier}  {_id.encode_key(ident.public)}")
        return 0
    if sub == 'approve':
        try:
            ident = _id.approve(conf, a.name, a.fingerprint, a.tier)
        except ValueError as exc:
            err(str(exc))
            return 1
        ok(f"Identity '{a.name}' ({a.tier}, fingerprint {_id.fingerprint(ident.public)}) "
           f"added to {conf.name} — the device is admitted at its next attach")
        return 0
    if sub == 'deny':
        gone = _id.remove_pending(pend, a.name, a.fingerprint)
        if not gone:
            err(f"No pending request for '{a.name}'")
            return 1
        ok(f"Dropped {len(gone)} request(s) for '{a.name}'")
        return 0
    err(f"Unknown: runumm identity {sub} — use new, list, show, remove, pending, approve, "
        "deny or enroll")
    return 2


def _resolve_conf(name: str) -> Path:
    """A bare filename means the file next to umm_ctl.py, not in the
    current directory; anything with a directory part is taken as given."""
    p = Path(name)
    if not p.is_absolute() and not p.parent.parts:
        p = Path(__file__).resolve().parent / p
    return p


def load_config(args) -> Config:
    """The config file (--config), plus this machine's overlay: --local-conf
    FILE, else umm.local.conf beside the config file if it exists, unless
    --no-local-conf."""
    config_path = _resolve_conf(args.config)
    if not config_path.exists():
        err(f"Config file not found: {config_path}")
        info("Create a umm.conf file — see 'runumm --help'")
        sys.exit(1)

    local: Optional[Path] = None
    if getattr(args, 'no_local_conf', False):
        local = None
    elif getattr(args, 'local_conf', None):
        local = _resolve_conf(args.local_conf)
        if not local.exists():
            err(f"Local config file not found: {local}")
            sys.exit(1)
    else:
        candidate = default_local_conf(config_path)
        if candidate.exists():
            local = candidate
    try:
        return parse_config(config_path, local)
    except configparser.Error as exc:
        err(config_error(exc))
        sys.exit(1)
    except ValueError as exc:            # a value that cannot be used (auto_install = maybe)
        err(f"{local.name if local else config_path.name}: {exc}")
        sys.exit(1)


def config_error(exc: 'configparser.Error') -> str:
    """A configuration file mistake in one line, with where it is and what
    to do — not a Python traceback."""
    where = Path(getattr(exc, 'source', '') or '').name or 'the configuration'
    line = getattr(exc, 'lineno', None)
    at = f"{where}, line {line}" if line else where
    if isinstance(exc, configparser.DuplicateSectionError):
        return (f"{at}: [{exc.section}] appears twice in this file — put its keys in the "
                f"one [{exc.section}] section (umm.local.conf may repeat a section of "
                f"umm.conf, but not one of its own)")
    if isinstance(exc, configparser.DuplicateOptionError):
        return (f"{at}: '{exc.option}' is set twice in [{exc.section}] — keep one")
    if isinstance(exc, configparser.MissingSectionHeaderError):
        return f"{at}: settings before the first [section] heading"
    if isinstance(exc, configparser.ParsingError):
        bad = '; '.join(f"line {n}: {t.strip()}" for n, t in getattr(exc, 'errors', [])[:3])
        return f"{where}: lines that are not 'key = value': {bad}"
    return f"{where}: {exc}"


def _config_line(cfg: Config) -> str:
    """'umm.conf + umm.local.conf', for status and show."""
    return ' + '.join(f.name for f in cfg.config_files) or '(none)'


def _bridge_target(cfg: Config, agent: AgentDef) -> Optional[str]:
    """Where a bridge will connect: [settings] router_b, then its
    UMM_BRIDGE_<NAME> variable, then --router-b in its options (highest),
    as the launcher decides it."""
    host, port = cfg.router_b or None, cfg.port_b
    env = agent.bridge_env or {}
    host = env.get('router_b', host)
    port = env.get('port_b', port)
    opts = agent.options
    for i, o in enumerate(opts):
        if o == '--router-b' and i + 1 < len(opts):
            addr = opts[i + 1]
            if ':' in addr:
                h, _, p = addr.rpartition(':')
                host, port = h, int(p) if p.isdigit() else port
            else:
                host = addr
    return f"{host}:{port}" if host else None


def main() -> None:
    # Agents write into the log through a pipe, and a Windows Python writes a
    # pipe in the local code page, where print('->' as an arrow) fails: every
    # program runumm starts (the supervisor and its agents too) writes UTF-8,
    # as the log is read.  Other systems are UTF-8 already.
    os.environ.setdefault('PYTHONIOENCODING', 'utf-8')
    # Line by line even into a pipe (the UMM Manager's job output, a log), so
    # runumm's lines stay in order with those of the programs it runs (pip, apt)
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    p = argparse.ArgumentParser(
        description='UMM Service Manager',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        # Suppress built-in -h/--help so we can handle it ourselves and
        # avoid it shadowing agent --help flags passed via extra_args.
        add_help=False,
        epilog="""
Commands:
  setup [all|check]   Get this copy ready: check Python, make runumm executable,
                      install the Python packages (asks first; --yes answers
                      yes, --defaults takes each default), build the C, Rust and COBOL parts whose tools are
                      installed; all = the optional packages and Whisper too,
                      without asking; check = report only.  On Linux the
                      system packages it needs go in one install (one sudo);
                      --window adds the UMM Manager's own window
  setup camera        What cameras, microphones and video need (PyAV, numpy), in
                      a Python of its own; for an older Mac or PC too
  setup whisper       Whisper for the radio transcriber, in a Python of its own
                      (setup all installs it too)
  needs [target]      What the agents need (Python packages, programs such as
                      espeak-ng) and what is missing; --install installs it
                      (--yes without asking).  start checks too: auto_install
                      = ask, yes or no in [settings] says whether it installs
  start [target]      Start agents (target: group name, agent name, or 'all')
  stop  [target]      Stop agents
  restart [target]    Stop then start
  status [target]     Show agent status (includes router port, GUI port, bridges):
                      running, stopped, restarting, finished or failed, and why
                      (--json: the same as JSON; also for show, validate,
                      mode and version)
  validate            Check configuration for errors
  show                Display parsed configuration (includes bridge config and env var status)
  logs [list|reset]   Tail current log, list all logs, or reset to fresh file
  version             Show the UMM release and running agents' versions
  killall [all]       Kill this system's UMM processes (ignores PID files);
                      'all' kills every UMM process on the machine
  cleanstart [target] Kill this system's stale processes then start fresh
  identity ...        Identities: new NAME [--tier T] [--password], list, show,
                      remove, pending, approve, deny, enroll (Security Guide)
  key ...             Sealing keys: new NAME, list, show NAME, remove NAME
  mode                Show the mode and how to change it: the environment
                      variable UMM_RESTRICTED_MODE=OPEN or RESTRICTED (not
                      set = RESTRICTED), then runumm restart.  Open: no
                      permissions, identities or sealing, console open to
                      the network.  Restricted: as configured
  console-password [off]
                      Set (asks twice; --stdin reads it from standard input)
                      or remove the Open-mode console's password
  set KEY=VALUE ...   Settings in umm.local.conf: a [settings] key, or
                      SECTION.KEY (agent.bridge-pi.options); KEY= removes it.
                      Saved only if it reads and brings no new errors; the
                      old file is kept as umm.local.conf.bak
  keep NAME [--instead N,N] 'MESSAGE' ...
                      Send agent NAME these messages each time it starts: in
                      its [startup.NAME] section of umm.local.conf, in place
                      of the same messages there (--instead: and of these
                      subtypes).  The agents page keeps settings this way
  board [set|forget]  The UMM boards plugged in by USB (an ESP32 with relays:
                      examples/esp32) and whether each is connected.  set
                      saves on the board: --wifi NAME (asks for its password),
                      --name, --mtype, --umm HOST (default: this computer);
                      --port when several are plugged in
  copy SOURCE NAME MTYPE [--group G]
                      Another copy of an agent (a second timer, umm_cmd) under
                      its own name and mtype, in umm.local.conf; copy --remove
                      NAME removes one
  library add ZIP     Add an agent from the Agent Library (umm.braham.net/library/):
                      checks the zip, unpacks it into library/NAME and adds its
                      sections to umm.local.conf (--check: report only, with
                      --json for the UMM Manager; --yes: without asking).
                      library list; library remove NAME (stops it, takes its
                      sections out, moves its folder to library/.removed/)
  wrap [LIBRARY | FILE.py | FOLDER] [--functions A,B] [--name N] [--start]
                      Make an agent of a Python library (math, tkinter.messagebox)
                      or a .py file or package of your own: one message per
                      function, its mtype the next free block in 10000-10999.
                      Adds it as library add does; asks for what is not given
                      (--yes: without asking; --one-thread for libraries that
                      are not thread-safe)
  u PROGRAM... [--trace]
                      Run programs in U, the language prototype (examples/u):
                      runumm u hello runs examples/u/hello.u. Sends them to
                      U's interpreter, which queues them; offers to start the
                      u group first (--yes: without asking); --trace shows
                      every message, its channel and the reply. A program
                      that watches for messages runs until Ctrl-C (--leave:
                      it goes on); runumm u --status lists them, and
                      runumm u --halt PROGRAM ends one
  print [FILE...] [--printer NAME] [--on MACHINE]
                      Print a PDF, a JPEG or PNG picture or plain text on any
                      machine's printer, by message (its umm_printer must be
                      running: runumm start printer); a printer called PDF
                      saves a PDF file there. No FILE lists the printers.
                      Also --copies N, --sides one|long|short, --pages 1-3,
                      --paper A4, --title TEXT, --no-wait
  manager [OPTIONS]   Open the UMM Manager, on any system: the Mac app, or the
                      launcher for Windows or Linux.  With options it runs in
                      this terminal: --terminal, --browser, --no-browser
                      --port N (over SSH: prints its address)
  nodes               The machines (nodes) whose supervisors answer on this
                      router, with their agents running
  --node NAME status|start|stop|restart [target]
                      Do it on another machine on the same router, by message
                      to its supervisor: runumm --node pi start relays.  The
                      name must be an agent or group in that machine's own
                      umm.conf; foreground agents are started there
  surveillance [start [AGENT ...] [without AGENT ...] | stop | status | open]
                      Start UMM if need be, this machine's surveillance agents
                      and its cameras, and say whether it all works.  It stays
                      on, and starts with UMM, until surveillance stop.  Agents
                      named are the ones this machine has from then on ('all':
                      the usual ones).  status --json: the same as JSON.  open:
                      the UMM Surveillance window.  choose AGENT ...: which
                      agents, without turning it on.  controls: a CameraControl
                      for each camera that has none (start does this too).
                      autostart on (or off): it starts when the computer does.
                      setup: installs what these agents need
  help [name]         Show this help; help COMMAND explains a command (help start
                      lists the groups and agents it can start); help AGENT or
                      GROUP shows the --help of an agent or a group's programs

Setup targets (run once on a new installation before starting the demos):
  runumm start sorting-database-setup  # create sorting demo DB tables then exit
  runumm start tank-database-setup     # create tank demo DB tables then exit

Options:
  --config FILE       Config file (default: umm.conf)
  --debug             Pass --debug to every agent process (verbose logging)
  -h, --help          Show this help message and exit

Passing flags to agents:
  Any extra arguments after the agent name are passed directly to that agent.
  Flags that share a name with umm_ctl options (--debug, --config) must be
  placed AFTER the agent name.  Use -- to force everything after it to be
  treated as agent arguments:

    runumm start parser --mtype 100 --subtype 1
    runumm start parser -- --help      # show parser's own help
    runumm start supervisor -- --config supervisor.conf
    runumm start send --trusted --shutdown --delay 30 "Maintenance"

  Conflicts to be aware of:
    --config   umm_ctl reads this for its own config file; supervisor also has
               --config for supervisor.conf.  Place supervisor's --config
               after the agent name, or use the help command to check.
    --debug    umm_ctl passes this through to all agents automatically.
               Do not repeat it after the agent name.
    --version  Use the 'version' command for running agents, or
               'help <agent>' to see an agent's version flag.
    --help     Use 'help [agent]' or '-- --help' after the agent name.

Examples:
  runumm start              # start router + supervisor (which starts everything)
  runumm cleanstart         # kill stale processes then start fresh
  runumm killall            # kill this system's UMM processes
  runumm killall all        # kill every UMM process on the machine
  runumm start sorting-database-setup # create sorting demo DB tables (run once)
  runumm start tank-database-setup    # create tank demo DB tables (run once)
  runumm --debug start sorting # start sorting demo group with debug logging
  runumm start bridge                  # start all configured bridges
  runumm start bridge-link-to-store    # start one bridge by name
  runumm stop  sorting
  runumm status
  runumm show               # show config including bridge env var status
  runumm validate
  runumm logs               # tail current log
  runumm logs list          # list all log files
  runumm logs reset         # start a fresh log file
  runumm version
  runumm help               # this help
  runumm help parser        # show parser's --help output
  runumm help supervisor    # show supervisor's --help output
  runumm start parser -- --help        # same as above
  runumm start send --trusted --shutdown --delay 30 "Scheduled maintenance"

Running a second router on the same machine:
  runumm --config umm-plant-b.conf start
  (use a separate config file with different port, gui_port, router_id)

This machine's own settings (router_id, a bridge address, ...):
  put them in umm.local.conf beside umm.conf; every command reads it.
  Each key there replaces the same key in umm.conf; new sections are added.
  See umm.local.conf.example.  --local-conf FILE uses another overlay,
  --no-local-conf ignores it.
        """)
    p.add_argument('-h', '--help', action='store_true', default=False,
                   help='Show this help message and exit')
    p.add_argument('--config', default='umm.conf',
                   help='Config file (default: umm.conf)')
    p.add_argument('--local-conf', metavar='FILE', default=None,
                   help="This machine's settings, laid over the config file "
                        "(default: umm.local.conf beside it, if present)")
    p.add_argument('--no-local-conf', action='store_true',
                   help='Ignore any local overlay: use the config file alone')
    p.add_argument('--debug', action='store_true',
                   help='Pass --debug to every agent process (verbose output in logs)')
    p.add_argument('--node', metavar='NAME', default=None,
                   help="status, start, stop, restart: on that node (another machine on "
                        "the same router), by message to its supervisor")
    p.add_argument('--json', action='store_true',
                   help='status, show, validate, mode, version: print the information as '
                        'JSON (for the UMM Manager and scripts)')
    p.add_argument('--missing', action='store_true',
                   help='start: only the default agents that are not running, stopping '
                        'nothing')
    p.add_argument('--here', action='store_true',
                   help="start, restart: this machine only, without asking the other "
                        "machines on the router to start theirs")
    p.add_argument('command', nargs='?', default=None,
                   choices=['start','stop','restart','status','agents',
                            'validate','show','logs','version',
                            'killall','cleanstart','identity','key','setup','help',
                            'mode','console-password','set','keep','copy','nodes','needs',
                            'library','wrap','u','print','manager','umm-manager','surveillance','board'],
                   help='Command to run')
    p.add_argument('target', nargs='?', default=None,
                   help='Group name, agent name, "all", or subcommand (e.g. logs reset)')
    args, extra_args = p.parse_known_args()

    # --help with no command: show umm_ctl help
    if args.help and not args.command:
        p.print_help()
        return

    # No command at all
    if args.command is None:
        p.print_help()
        return

    if args.command == 'print':          # its own options and --help
        sys.exit(cmd_print(args))
    if args.command in ('manager', 'umm-manager'):       # the same
        sys.exit(cmd_manager(args))
    if args.command == 'surveillance' and args.target == 'open':
        sys.exit(cmd_manager(args, 'Surveillance'))
    if args.command == 'help' and args.target == 'umm-manager':
        args.target = 'manager'

    # 'help' command or --help after a command: show the agent's own --help
    if args.command == 'help' or args.help:
        _cmd_agent_help(args, p)
        return

    if extra_args and args.command not in ('start', 'cleanstart', 'identity', 'key', 'setup',
                                           'console-password', 'set', 'keep', 'copy', 'needs',
                                           'library', 'wrap', 'u', 'print', 'surveillance', 'board'):
        warn(f"Extra arguments {extra_args} are only used with 'start'/'cleanstart' — ignoring")

    cfg = load_config(args)
    if args.node:
        sys.exit(cmd_node(cfg, args.node, args.command, args.target, args.json))
    if args.command == 'nodes':
        sys.exit(cmd_nodes(cfg, args.json))
    if args.command in ('start', 'restart', 'cleanstart'):
        export_mode(cfg)

    if args.command == 'needs':
        sys.exit(cmd_needs(cfg, args.target, extra_args, args.json))
    if args.command == 'library':
        sys.exit(cmd_library(cfg, args.target, extra_args, args.json))
    if args.command == 'board':
        from umm.tools import board
        sys.exit(board.main(cfg, ([args.target] if args.target else []) + extra_args, args.json))
    if args.command == 'wrap':
        sys.exit(cmd_wrap(cfg, args.target, extra_args))
    if args.command == 'u':
        sys.exit(cmd_u(cfg, args.target, extra_args))
    if args.command == 'surveillance':
        sys.exit(cmd_surveillance(cfg, ([args.target] if args.target else []) + extra_args,
                                  args.json, args.debug))
    if args.json:
        data = {'status': status_data, 'show': show_data, 'validate': validate_data,
                'mode': mode_data, 'version': version_data}.get(args.command)
        if data is None:
            err("--json is for status, show, validate, mode, version, nodes and surveillance status")
            sys.exit(2)
        print_json(data(cfg))
        if args.command == 'validate' and validate_data(cfg)['errors']:
            sys.exit(1)
        return

    if args.command == 'identity':
        sys.exit(cmd_identity(cfg, args.target, extra_args))
    if args.command == 'key':
        sys.exit(cmd_key(cfg, args.target, extra_args))
    if args.command == 'setup':
        sys.exit(cmd_setup(cfg, args.target, extra_args))
    if args.command == 'mode':
        sys.exit(cmd_mode(cfg, args.target))
    if args.command == 'console-password':
        sys.exit(cmd_console_password(cfg, args.target, extra_args))
    if args.command == 'set':
        sys.exit(cmd_set(cfg, ([args.target] if args.target else []) + extra_args))
    if args.command == 'keep':
        sys.exit(cmd_keep(cfg, args.target, extra_args))
    if args.command == 'copy':
        sys.exit(cmd_copy(cfg, args.target, extra_args))

    if args.command == 'validate':
        cmd_validate(cfg)
        return
    if args.command == 'show':
        cmd_show(cfg)
        return
    if args.command == 'logs':
        cmd_logs(cfg, args.target)
        return
    if args.command == 'status':
        cmd_status(cfg, args.target)
        return
    if args.command == 'agents':
        cmd_agents(cfg)
        return
    if args.command == 'version':
        cmd_version(cfg)
        return

    pm = ProcessManager(cfg, debug=args.debug)

    if args.debug:
        info(f"Debug mode: --debug will be appended to all agent commands")

    if args.command == 'start':
        cmd_start(cfg, args.target, pm, extra_args=extra_args or None,
                  missing=args.missing, here=args.here)
    elif args.command == 'stop':
        cmd_stop(cfg, args.target, pm)
    elif args.command == 'restart':
        cmd_restart(cfg, args.target, pm, here=args.here)
    elif args.command == 'killall':
        cmd_killall(cfg, everything=(args.target == 'all'))
    elif args.command == 'cleanstart':
        cmd_cleanstart(cfg, args.target, pm, extra_args=extra_args or None)
    if args.command in ('start', 'restart', 'cleanstart'):
        _keeper_start(cfg)                       # awake, if surveillance started with it


if __name__ == '__main__':
    main()