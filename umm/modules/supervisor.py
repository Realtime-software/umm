"""
umm.modules.supervisor
======================
UMM Supervisor — process management and liveness monitoring.

The supervisor is a UMM agent (mtype=12) that starts immediately after the
router.  It reads ``supervisor.conf``, starts all configured agents, monitors
their liveness, and restarts them according to their configured policy.

It replaces the watchdog module and takes over process management from
``umm_ctl``.  ``umm_ctl`` remains fully functional — implementations that
prefer manual control can continue to use it.

supervisor.conf format
----------------------
One directive per line.  Lines beginning with ``#`` are comments.
Blank lines are ignored.

Start directives::

    Start "python3 -m umm.modules.timer --name timer"  C
    Start "python3 -m umm.modules.typedir --name typedir"  E
    Start "python3 -m umm.demo.conveyor --name conveyor"  E  H 10
    Start "python3 -m umm.tools.send --file init.conf --router {router} --port {port}"

Flags (space-separated, after the quoted command):

    C            CRITICAL  — attach with PERM_KEEP_CONN; router stores
                             messages while agent is down; supervisor
                             restarts on detach.  Mutually exclusive with E.
    E            ESSENTIAL — router does not store messages; supervisor
                             restarts on detach.  Mutually exclusive with C.
    H <secs>     HEARTBEAT — supervisor pings every <secs> seconds;
                             agent must respond; combinable with C or E.
    O            ONESHOT   — runs once and exits (e.g. an init sender);
                             reported as idle (not crashed) when not running.

Restart policy
--------------
Exponential backoff: 2 s, 4 s, 8 s … capped at 60 s.
After ``max_restarts`` failed attempts (default 5): declare agent dead,
publish ``(12, -103)`` AgentFailed, stop retrying.
Before each restart: SIGKILL the old PID in case the process is hung.

Heartbeat
---------
Subtype ``ReservedSubType.HEARTBEAT = 5``.
Supervisor sends ``(agent_mtype, 5)`` with ``Int(seq)``.
Agent responds with the same subtype and same ``Int(seq)``.
Two consecutive missed responses → Shutdown + restart.

Web console
-----------
Started again if its process ends, without a flag (see _watch_console),
unless StopAgent stopped it.

Messages published by the supervisor
-------------------------------------
    (12, -101)  AgentStarted  Char(name) Int(pid)
    (12, -102)  AgentStopped  Char(name) Int(pid) Int(exit_code)
    (12, -103)  AgentFailed   Char(name) Int(attempt_count)  — give-up
    (12, -104)  AgentLost     Char[identifier](name) Char[text](why) — a watched agent stopped
                              answering, disconnected, or never connected
    (12, -105)  AgentBack     Char[identifier](name) — a watched agent is answering again

Messages accepted by the supervisor
-------------------------------------
    (12, 101)  StartAgent   Char(command) [Int(flags)]
                            — off unless --allow-start FILE lists the command
                              lines it may run (patterns as in cmd.allow)
    (12, 102)  StopAgent    Char(name)
    (12, 103)  RestartAgent Char(name)
    (12, 104)  AgentStatus  — answered with (12, 105) AgentStatusResponse JSON
    (12, 108)  Watch        Char(name) [Int(secs)] — watch an agent it does not
                            start (umm.modules.watch): heartbeat every secs (30)
    (12, 109)  Unwatch      Char(name)
    (12, 106)  Reload       [Char node] — answered with (12, 107) Reloaded; with
                            a node, only that node's supervisor answers
    (any, 4)   Shutdown     — stops all managed agents then exits

Nodes (umm.nodes): with ``--node NAME`` it also answers NodeStatus,
NodeStart, NodeStop and NodeRestart (12, 110-113) for that machine, by
running runumm, and publishes NodeHello and NodeChanged.  runumm passes
``--node`` (``node =`` in [settings], else the host name), and adds
``--node-only`` on a machine whose router is elsewhere: there the supervisor
starts only the web console from supervisor.conf (this machine's own window
on the router: the UMM Manager shows the agents' panels with it) and leaves
the timer and the rest, 101-107 and Shutdown to the main node's supervisor,
which shares mtype 12 on the same router.

Run standalone::

    python3 -m umm.modules.supervisor \\
        --router localhost --port 5300 \\
        --config supervisor.conf

Or programmatically::

    from umm.modules.supervisor import SupervisorModule
    sup = SupervisorModule(host='localhost', port=5300,
                           config='supervisor.conf')
    sup.run()
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import signal
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from enum import IntFlag
from pathlib import Path
from typing import Dict, List, Optional

from ..agent import UMMAgent, UMMConnectionError, reply_channel
from ..core.messages import (
    MType, UMMSubType, AttachFlag, ReservedSubType, HeartbeatSubType, Channel,
    UMM_VERSION_STR, DEFAULT_PORT,
)
from ..core.tlv import TLV, decode_all, TLV_INT, TLV_STRING, TLV_JSON
from ..core.meta import CHAR_META_IDENTIFIER, CHAR_META_TEXT
from ..mixins import DebugMixin, VersionMixin, ShutdownMixin
from ..capability import CapabilityMixin, make_capability, SubtypeSpec, TLVSpec

logger = logging.getLogger(__name__)

# ── constants ─────────────────────────────────────────────────────────────────

MT_SUPERVISOR = int(MType.SUPERVISOR)   # 12

ST_START_AGENT   = 101   # C→Sup: Char(command) [Int(flags)]
ST_STOP_AGENT    = 102   # C→Sup: Char(name)
ST_RESTART_AGENT = 103   # C→Sup: Char(name)
ST_AGENT_STATUS  = 104   # C→Sup: request status
ST_AGENT_STATUS_RESPONSE = 105  # Sup→C: JSON(agent_list) response to ST_AGENT_STATUS
ST_RELOAD        = 106   # C→Sup: read umm.conf and umm.local.conf again
ST_RELOADED      = 107   # Sup→C: Int(lines) Char(what changed) - answer to ST_RELOAD

ST_AGENT_STARTED = -101  # Sup→*: Char(name) Int(pid)
ST_AGENT_STOPPED = -102  # Sup→*: Char(name) Int(pid) Int(exit_code)
ST_AGENT_FAILED  = -103  # Sup→*: Char(name) Int(attempt_count)
ST_WATCH         = 108   # C→Sup: Char(name) [Int(secs)] — watch an agent it does not start
ST_UNWATCH       = 109   # C→Sup: Char(name)
ST_AGENT_LOST    = -104  # Sup→*: Char(name) Char(why)
ST_AGENT_BACK    = -105  # Sup→*: Char(name)

# Heartbeat uses channel=HEARTBEAT (5) with mtype=UMM, not negative mtype=-4
CH_HEARTBEAT     = int(Channel.HEARTBEAT)         # channel 5
MT_HEARTBEAT     = int(MType.UMM)                 # mtype 1 on channel 5
HB_PING          = int(HeartbeatSubType.PING)     #  1  supervisor → agent
HB_PONG          = int(HeartbeatSubType.PONG)     #  2  agent → supervisor

RESTART_BASE_DELAY = 2.0    # seconds — doubled on each attempt
RESTART_MAX_DELAY  = 60.0   # cap
DEFAULT_MAX_RESTARTS = 5
CONSOLE_LOOK = 2.0          # seconds between looks at whether the console runs
CONSOLE_STEADY = 300.0      # up this long, its earlier restarts are forgotten


# ── agent flags ───────────────────────────────────────────────────────────────

class AgentPolicy(IntFlag):
    NONE      = 0x00
    CRITICAL  = 0x01   # C — PERM_KEEP_CONN + restart on detach
    ESSENTIAL = 0x02   # E — restart on detach (no message storage)
    HEARTBEAT = 0x04   # H — active liveness via ping/pong
    ONESHOT   = 0x08   # O — runs once and exits; not-running is normal


# ── managed agent record ──────────────────────────────────────────────────────

@dataclass
class ManagedAgent:
    """Runtime state for one supervised agent."""
    name:            str              # display name (derived from command)
    command:         str              # full shell command to launch
    policy:          AgentPolicy      # C / E / H flags
    heartbeat_secs:  float            = 0.0    # 0 = no heartbeat
    mtype:           int              = 0      # detected from AGENT_ATTACHED
    pid:             int              = 0      # current OS pid (0 = not running)
    attach_id:       int              = 0      # router attach_id (0 = not attached)
    restart_count:   int              = 0
    last_attach:     float            = 0.0
    last_heartbeat_sent: float        = 0.0
    last_heartbeat_ack:  float        = 0.0
    heartbeat_seq:   int              = 0
    missed_heartbeats: int            = 0
    given_up:        bool             = False  # True after max restarts exhausted
    stopped:         bool             = False  # StopAgent asked for it: leave it so
    restarting:      bool             = False  # a restart is waiting its delay
    _lock:           threading.Lock   = field(default_factory=threading.Lock,
                                              repr=False)
    # The Popen object for the current process.  Polling it reaps the child
    # when it exits; without that a dead child stays a zombie and still
    # answers os.kill(pid, 0), so it would look alive forever.
    _proc:           Optional[subprocess.Popen] = field(default=None,
                                                         repr=False)

    @property
    def is_running(self) -> bool:
        return self.pid > 0 and self._pid_alive()

    @property
    def restart_policy(self) -> bool:
        return bool(self.policy & (AgentPolicy.CRITICAL | AgentPolicy.ESSENTIAL))

    @property
    def oneshot(self) -> bool:
        """True for run-once tools (e.g. send --file init.conf): they exit
        after doing their job, so 'not running' is normal, not a failure."""
        return bool(self.policy & AgentPolicy.ONESHOT)

    def _pid_alive(self) -> bool:
        if self.pid <= 0:
            return False
        proc = self._proc
        if proc is not None and proc.pid == self.pid:
            return proc.poll() is None
        if sys.platform == 'win32':
            # CRITICAL: do NOT use os.kill(pid, 0) on Windows.  signal 0 is
            # CTRL_C_EVENT there, so os.kill(pid, 0) calls
            # GenerateConsoleCtrlEvent(CTRL_C_EVENT, pid) — it sends a console
            # Ctrl-C to the process group rather than probing liveness, which
            # can take down the router and other agents sharing the console.
            # Query the process handle instead.
            import ctypes
            SYNCHRONIZE  = 0x00100000
            WAIT_TIMEOUT = 0x00000102   # still running (not signalled)
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(SYNCHRONIZE, False, self.pid)
            if not handle:
                return False            # no such process (or fully exited)
            try:
                return kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
            finally:
                kernel32.CloseHandle(handle)
        try:
            os.kill(self.pid, 0)
            return True
        except (ProcessLookupError, PermissionError):
            return False

    def restart_delay(self) -> float:
        """Exponential backoff capped at RESTART_MAX_DELAY."""
        delay = RESTART_BASE_DELAY * (2 ** (self.restart_count - 1))
        return min(delay, RESTART_MAX_DELAY)


# ── config parser ─────────────────────────────────────────────────────────────

def is_console(command: str) -> bool:
    """Whether a Start line's command is the web console."""
    return bool(re.search(r'\bumm_gui[/\\.]server\b', command))


def parse_supervisor_conf(path: str) -> List[ManagedAgent]:
    """
    Parse ``supervisor.conf`` and return a list of ManagedAgent records.

    Format::

        Start "command [args...]"  [C] [E] [H <secs>]
        # comment
    """
    agents: List[ManagedAgent] = []
    lineno = 0

    try:
        with open(path, encoding='utf-8') as fh:
            lines = fh.readlines()
    except FileNotFoundError:
        raise FileNotFoundError(f"supervisor.conf not found: {path}")

    for raw in lines:
        lineno += 1
        line = raw.strip()
        if not line or line.startswith('#'):
            continue

        parts = line.split(None, 1)
        keyword = parts[0].upper()

        if keyword != 'START':
            logger.warning("supervisor.conf line %d: unknown directive %r — ignored",
                           lineno, parts[0])
            continue

        if len(parts) < 2:
            logger.warning("supervisor.conf line %d: Start with no command — ignored",
                           lineno)
            continue

        rest = parts[1].strip()

        # Extract quoted command
        m = re.match(r'^"([^"]+)"\s*(.*)', rest)
        if not m:
            # Try single-quoted
            m = re.match(r"^'([^']+)'\s*(.*)", rest)
        if not m:
            logger.warning("supervisor.conf line %d: command must be quoted — ignored",
                           lineno)
            continue

        command   = m.group(1).strip()
        flags_str = m.group(2).strip().upper()

        # Derive a display name from the command (last non-flag token before --)
        name = _derive_name(command)

        # Parse flags
        policy         = AgentPolicy.NONE
        heartbeat_secs = 0.0
        flag_tokens    = flags_str.split()
        i = 0
        while i < len(flag_tokens):
            tok = flag_tokens[i]
            if tok == 'C':
                if policy & AgentPolicy.ESSENTIAL:
                    logger.warning("supervisor.conf line %d: C and E are mutually "
                                   "exclusive — E ignored", lineno)
                    policy &= ~AgentPolicy.ESSENTIAL
                policy |= AgentPolicy.CRITICAL
            elif tok == 'E':
                if policy & AgentPolicy.CRITICAL:
                    logger.warning("supervisor.conf line %d: C and E are mutually "
                                   "exclusive — E ignored", lineno)
                else:
                    policy |= AgentPolicy.ESSENTIAL
            elif tok == 'H':
                i += 1
                if i >= len(flag_tokens):
                    logger.warning("supervisor.conf line %d: H requires a value in "
                                   "seconds — ignored", lineno)
                else:
                    try:
                        heartbeat_secs = float(flag_tokens[i])
                        policy |= AgentPolicy.HEARTBEAT
                    except ValueError:
                        logger.warning("supervisor.conf line %d: H value %r is not "
                                       "a number — ignored", lineno, flag_tokens[i])
            elif tok == 'O':
                policy |= AgentPolicy.ONESHOT
            else:
                logger.warning("supervisor.conf line %d: unknown flag %r — ignored",
                               lineno, tok)
            i += 1

        agents.append(ManagedAgent(
            name           = name,
            command        = command,
            policy         = policy,
            heartbeat_secs = heartbeat_secs,
        ))
        logger.debug("supervisor.conf: loaded agent %r  policy=%s  hb=%.0fs",
                     name, policy, heartbeat_secs)

    return agents


def _derive_name(command: str) -> str:
    """Extract a short display name from a command string."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()

    # Look for --name arg
    for i, tok in enumerate(tokens):
        if tok == '--name' and i + 1 < len(tokens):
            return tokens[i + 1]
        if tok.startswith('--name='):
            return tok.split('=', 1)[1]

    # Fall back to last path component of first arg that looks like a module/script
    for tok in tokens:
        if tok.startswith('-'):
            continue
        # python3 -m umm.modules.timer  → "timer"
        # python3 umm_initiator.py      → "umm_initiator"
        name = tok.replace('-', '_').rstrip('.py')
        if '.' in name:
            name = name.rsplit('.', 1)[-1]
        if name and name not in ('python', 'python3', 'python3.11', 'python3.14',
                                 'm', 'c'):
            return name

    return command[:30]


def _argv(command: str) -> List[str]:
    """The words of a command, as Popen takes them.  A first word of `python`
    or `python3` means this supervisor's own Python (the one runumm chose), so
    the same supervisor.conf works everywhere: Windows has no python3 command,
    and its python may be only the Microsoft Store's install stub."""
    argv = shlex.split(command)
    if argv and argv[0] in ('python', 'python3'):
        argv[0] = sys.executable
    return argv


# ── supervisor module ─────────────────────────────────────────────────────────

class SupervisorModule(DebugMixin, VersionMixin, ShutdownMixin, CapabilityMixin):
    """
    UMM Supervisor agent.

    Reads ``supervisor.conf``, starts all configured agents, monitors
    liveness, and restarts failed agents according to their policy.

    Parameters
    ----------
    host, port   : router connection (default localhost:5300)
    config       : path to supervisor.conf
    max_restarts : give-up threshold per agent (default 5)
    name         : process name shown on the bus
    """

    AGENT_VERSION = "1.0.0"
    GROUP_VERSION = "1.0.0"
    BUILD         = "dev"

    from ..capability import SUPERVISOR_CAPABILITY as CAPABILITY

    def __init__(self,
                 host:         str   = 'localhost',
                 port:         int   = DEFAULT_PORT,
                 config:       str   = 'supervisor.conf',
                 max_restarts: int   = DEFAULT_MAX_RESTARTS,
                 name:         str   = 'Supervisor',
                 agent_type:   Optional[int] = None,
                 gui_port:     int   = 8765,
                 allow_start:  Optional[str] = None,
                 gui_host:     str   = 'localhost',
                 node:         Optional[str] = None,
                 node_only:    bool  = False) -> None:
        # One supervisor per process: --type moves this module's mtype.
        global MT_SUPERVISOR
        if agent_type is not None:
            MT_SUPERVISOR = agent_type
        self.host         = host
        self.port         = port
        self.config_path  = config
        self.max_restarts = max_restarts
        self.gui_port     = gui_port
        self.gui_host     = gui_host
        # StartAgent runs a command line sent by any agent, so it is off
        # unless an allow-file names the command lines it may run (the same
        # patterns as umm_cmd's cmd.allow).
        self._allow_start = None
        if allow_start:
            from .cmd import AllowList
            self._allow_start = AllowList.load(allow_start)

        # A node's supervisor outlives the main machine's router: when that
        # restarts, it attaches again and says hello, so the main node can
        # reach it (runumm start there asks every node to start its agents).
        self._client = UMMAgent(host=host, port=port,
                                process_name=name,
                                agent_mtype=MT_SUPERVISOR,
                                reconnect=node_only, reconnect_delay=2.0)

        # name → ManagedAgent
        self._agents: Dict[str, ManagedAgent] = {}
        # mtype → ManagedAgent  (populated when AGENT_ATTACHED arrives)
        self._by_mtype: Dict[int, ManagedAgent] = {}
        # attach_id → ManagedAgent
        self._by_attach: Dict[int, ManagedAgent] = {}

        self._running  = False
        self._hb_thread: Optional[threading.Thread] = None
        from .watch import Watcher
        self._watcher = Watcher()

        # Nodes: answer for this machine by name (umm.nodes).  node_only: a
        # machine whose router is elsewhere, with the main supervisor there.
        if node_only and not node:
            from ..nodes import default_node_name
            node = default_node_name()
        self.node      = node
        self.node_only = node_only
        self.process_name = name
        self._node_service = None

    # ── public API ────────────────────────────────────────────────────────────

    def run(self) -> None:
        """Load config, connect, start all agents, enter monitoring loop."""
        # Load config (a node-only supervisor starts only the web console: the
        # timer and the rest are the main node's)
        try:
            agent_list = parse_supervisor_conf(self.config_path)
            if self.node_only:
                agent_list = [a for a in agent_list if is_console(a.command)]
        except FileNotFoundError as exc:
            if self.node_only:
                agent_list = []
            else:
                print(f"\n  ERROR: {exc}")
                return
        except Exception as exc:
            print(f"\n  ERROR: Failed to parse {self.config_path}: {exc}")
            return

        for a in agent_list:
            self._agents[a.name] = a

        # Connect to router
        try:
            self._client.connect()
        except UMMConnectionError as exc:
            print(f"\n  ERROR: Supervisor could not connect to router: {exc}")
            return

        # Register standard handlers
        self.register_capability_handler(self._client, mtype_override=MT_SUPERVISOR)
        self.register_debug_handler(self._client, MT_SUPERVISOR,
                                    debug=getattr(self, '_debug_flag', False))
        self.register_version_handler(self._client, MT_SUPERVISOR)
        self._onattach = None
        if self.node:
            self._start_node_service()
        if self.node_only:
            self._client.register(MT_SUPERVISOR, ST_RELOAD, self._on_reload, channel=0)
            self._load_startup_messages()
            self._run_node_only()
            return
        self.register_shutdown_handler(self._client, MT_SUPERVISOR)

        # Register control message handlers
        self._client.register(MT_SUPERVISOR, ST_START_AGENT,
                              self._on_start_agent,
            channel=0)   # ALL — accept from any channel
        self._client.register(MT_SUPERVISOR, ST_STOP_AGENT,
                              self._on_stop_agent,
            channel=0)   # ALL — accept from any channel
        self._client.register(MT_SUPERVISOR, ST_RESTART_AGENT,
                              self._on_restart_agent,
            channel=0)   # ALL — accept from any channel
        self._client.register(MT_SUPERVISOR, ST_AGENT_STATUS,
                              self._on_status_request,
            channel=0)   # ALL — accept from any channel
        # watching agents it does not start; its own startup messages say
        # which, so these are taken from itself too
        self._client.register(MT_SUPERVISOR, ST_WATCH, self._on_watch,
                              channel=0, dont_send_self=False)
        self._client.register(MT_SUPERVISOR, ST_UNWATCH, self._on_unwatch,
                              channel=0, dont_send_self=False)
        self._client.register(int(MType.UMM), int(UMMSubType.LIST_AGENTS_RESPONSE),
                              self._on_agent_list, channel=int(Channel.SERVICE))

        # Subscribe to heartbeat pong responses on channel=HEARTBEAT
        # The subtype on the response tells us it's a pong;
        # attach_id in the message tells us which agent sent it.
        self._client.register(MT_HEARTBEAT, HB_PONG,
                              self._on_heartbeat_response,
                              channel=CH_HEARTBEAT,
                              dont_send_self=True)

        # Subscribe to lifecycle notifications
        self._client.register(int(MType.UMM), int(UMMSubType.AGENT_ATTACHED),
                              self._on_agent_attached,
                              dont_send_self=True)
        self._client.register(int(MType.UMM), int(UMMSubType.AGENT_DETACHED),
                              self._on_agent_detached,
                              dont_send_self=True)

        self._client.register(MT_SUPERVISOR, ST_RELOAD, self._on_reload, channel=0)

        # Each agent's startup messages, every time it attaches.  The
        # supervisor's own AgentAttached handler passes attaches on (one
        # subscription rather than two copies of each), and it subscribes to
        # AgentReattached for them.
        self._load_startup_messages()

        logger.info("Supervisor connected — starting %d agents from %s",
                    len(self._agents), self.config_path)
        print(f"[Supervisor] Starting {len(self._agents)} agents from "
              f"{self.config_path}")

        # Start all configured agents
        self._running = True
        for agent in list(self._agents.values()):
            self._launch(agent)

        # Start heartbeat thread
        self._hb_thread = threading.Thread(
            target=self._heartbeat_loop,
            name='supervisor-heartbeat',
            daemon=True,
        )
        self._hb_thread.start()
        self._start_console_watch()

        # Enter UMM event loop (blocks until disconnect or shutdown)
        try:
            self._client.run()
        except KeyboardInterrupt:
            pass
        finally:
            # Reached on a shutdown message, Ctrl-C, SIGTERM (see _main) or a
            # lost router connection.  The agents are our children, so take
            # them with us rather than leave them running with no supervisor.
            self._running = False
            if self._node_service:
                self._node_service.stop()
            self._stop_all()
            try:
                self._client.disconnect()
            except Exception:
                pass

    # ── startup messages ──────────────────────────────────────────────────────

    def _load_startup_messages(self) -> None:
        if getattr(self, '_startup_messages', None):
            from .onattach import load
            try:
                self._new_onattach(load(self._startup_messages))
                self._onattach.start(listen=self.node_only)
            except OSError as exc:
                logger.error("Startup messages not read: %s", exc)

    def _new_onattach(self, messages) -> None:
        """The main supervisor's AgentAttached handler passes attaches on
        (one subscription rather than two copies of each), and it subscribes
        to AgentReattached for them; a node-only one has OnAttach listen for
        both itself.  With nodes, OnAttach asks the node service whether an
        attach is ours: the same name may run on another machine."""
        from .onattach import OnAttach
        self._onattach = OnAttach(self._client, messages, node=self.node or '')
        if self._node_service:
            self._onattach.accept = self._node_service.accept
        if not self.node_only:
            self._client.register(int(MType.UMM), int(UMMSubType.AGENT_REATTACHED),
                                  self._onattach.attached, dont_send_self=True)

    # ── nodes ─────────────────────────────────────────────────────────────────

    def _conf_files(self):
        """The umm.conf and umm.local.conf runumm started us with."""
        conf = Path(getattr(self, '_umm_conf', None) or
                    Path(self.config_path).resolve().parent / 'umm.conf')
        local = getattr(self, '_local_conf', None)
        return conf, (Path(local) if local else None)

    def _start_node_service(self) -> None:
        from ..nodes import NodeService
        conf, local = self._conf_files()
        self._node_service = NodeService(self._client, self.node, conf, local,
                                         reply_channel=reply_channel)
        self._node_service.own_name = self.process_name
        self._node_service.node_only = self.node_only
        self._node_service.also_here = lambda n: any(
            a.is_running for a in self._agents.values() if a.name.lower() == n.lower())
        self._node_service.kept = self._kept
        self._node_service.start()
        # (from a thread: on_reconnect runs on the client's own event loop)
        self._client.on_reconnect = lambda: threading.Thread(
            target=self._node_service.hello, daemon=True).start()
        logger.info("Answering for node %r", self.node)
        print(f"[Supervisor] Node {self.node}" + (" (node only)" if self.node_only else ''))

    def _run_node_only(self) -> None:
        """A machine whose router is elsewhere: answer the node messages
        until the connection ends or we are stopped.  This machine's agents
        were started by runumm and stay up if we stop; the web console is
        ours, and goes with us."""
        self._running = True
        for agent in list(self._agents.values()):
            self._launch(agent)
        self._start_console_watch()
        try:
            self._client.run()
        except KeyboardInterrupt:
            pass
        finally:
            self._running = False
            if self._node_service:
                self._node_service.stop()
            self._stop_all()
            try:
                self._client.disconnect()
            except Exception:
                pass

    # ── agent lifecycle ───────────────────────────────────────────────────────

    def _launch(self, agent: ManagedAgent, is_restart: bool = False) -> None:
        """Start an agent process."""
        # Substitute {router}, {port}, {gui_port} and {gui_host} placeholders
        command = (agent.command
                   .replace('{router}',   self.host)
                   .replace('{port}',     str(self.port))
                   .replace('{gui_port}', str(self.gui_port))
                   .replace('{gui_host}', self.gui_host))

        # Inject --permanent for CRITICAL agents if not already present
        if (agent.policy & AgentPolicy.CRITICAL and
                '--permanent' not in command):
            command = command + ' --permanent'

        label = "Restarting" if is_restart else "Starting"
        logger.info("%s: %s  command=%r", label, agent.name, command)
        print(f"[Supervisor] {label}: {agent.name}")

        # Working directory = directory containing supervisor.conf so that
        # relative paths in the config (e.g. "umm_gui/server.py") resolve
        # correctly regardless of where the supervisor itself was launched from.
        work_dir = str(Path(self.config_path).parent.resolve())

        # Log output to a per-agent file in the working directory
        log_path = Path(work_dir) / 'logs' / f'{agent.name}.log'
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_fh = open(log_path, 'a', encoding='utf-8', errors='replace')

        # Detach the managed agent from the console so a Ctrl-C in some other
        # window (e.g. a foreground parser sharing the console) is not
        # delivered to it.  start_new_session (setsid) does this on POSIX; its
        # Windows equivalent is CREATE_NEW_PROCESS_GROUP, which start_new_session
        # silently does NOT provide (it is a no-op on Windows).
        popen_kw = {}
        if sys.platform == 'win32':
            popen_kw['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kw['start_new_session'] = True

        try:
            proc = subprocess.Popen(
                _argv(command),
                stdout=log_fh,
                stderr=log_fh,
                cwd=work_dir,
                **popen_kw,
            )
            with agent._lock:
                agent.stopped       = False
                agent.pid           = proc.pid
                agent._proc         = proc
                agent.last_attach   = time.time()
                agent.missed_heartbeats = 0

            logger.info("Started %s  pid=%d", agent.name, proc.pid)

            self._publish(ST_AGENT_STARTED,
                          _str_tlv(agent.name),
                          _int_tlv(proc.pid))
        except Exception as exc:
            logger.error("Failed to start %s: %s", agent.name, exc)
            if agent.restart_policy:
                self._schedule_restart(agent)

    def _kill(self, agent: ManagedAgent) -> None:
        """SIGKILL a potentially hung process."""
        pid = agent.pid
        if pid <= 0:
            return
        try:
            if sys.platform == 'win32':
                # signal.SIGKILL does not exist on Windows; os.kill with
                # SIGTERM maps to TerminateProcess, a forceful kill.  (Avoid
                # signal 0/1 here — those are console Ctrl-C/Ctrl-Break events.)
                os.kill(pid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGKILL)
            logger.info("Force-killed %s pid=%d", agent.name, pid)
        except ProcessLookupError:
            pass   # already gone
        except Exception as exc:
            logger.warning("Could not kill %s pid=%d: %s", agent.name, pid, exc)
        with agent._lock:
            agent.pid = 0

    def _schedule_restart(self, agent: ManagedAgent) -> None:
        """Schedule a restart with exponential backoff in a daemon thread."""
        if agent.given_up:
            return

        with agent._lock:
            agent.restart_count += 1
            count = agent.restart_count

        if count > self.max_restarts:
            # CRITICAL agents never give up — they keep restarting indefinitely
            # (delay capped at RESTART_MAX_DELAY). Only ESSENTIAL and unmonitored
            # agents are subject to the give-up limit.
            if agent.policy & AgentPolicy.CRITICAL:
                logger.warning("CRITICAL agent %s has restarted %d times — "
                               "continuing to restart (C agents never give up)",
                               agent.name, count)
                # Reset count so delay doesn't grow beyond max
                with agent._lock:
                    agent.restart_count = self.max_restarts
            else:
                agent.given_up = True
                logger.error("GIVE UP: %s failed to restart after %d attempts",
                             agent.name, self.max_restarts)
                print(f"[Supervisor] GIVE UP: {agent.name} — "
                      f"exceeded {self.max_restarts} restart attempts")
                self._publish(ST_AGENT_FAILED,
                              _str_tlv(agent.name),
                              _int_tlv(count))
                return

        delay = agent.restart_delay()
        agent.restarting = True
        logger.info("Will restart %s in %.0fs (attempt %d/%d)",
                    agent.name, delay, count, self.max_restarts)

        def _do_restart():
            time.sleep(delay)
            try:
                if not self._running:
                    return
                self._kill(agent)   # ensure old process is dead
                self._launch(agent, is_restart=True)
            finally:
                agent.restarting = False

        t = threading.Thread(target=_do_restart,
                             name=f'sup-restart-{agent.name}',
                             daemon=True)
        t.start()

    def _stop_agent_by_name(self, name: str) -> bool:
        """Send Shutdown to an agent, then SIGKILL if it doesn't die."""
        agent = self._agents.get(name)
        if not agent:
            return False

        # Send graceful Shutdown message
        if agent.mtype > 0:
            try:
                self._client.send(agent.mtype,
                                  int(ReservedSubType.SHUTDOWN))
            except Exception:
                pass

        # Give it 3 seconds then SIGKILL: that process only, as a restart may
        # have put a new one in its place by then
        pid = agent.pid

        def _enforce():
            time.sleep(3.0)
            if agent.pid == pid and agent.is_running:
                self._kill(agent)

        threading.Thread(target=_enforce, daemon=True).start()
        return True

    def _stop_all(self, grace: float = 1.5, timeout: float = 3.0) -> None:
        """Stop every managed agent before the supervisor exits.

        Synchronous, so it finishes before the process does: agents that
        announced an mtype are first asked to shut down over the bus; after
        `grace` seconds anything still running is terminated, and after a
        further `timeout` seconds killed.  Agents with no mtype (the web
        console, match plugins) go straight to termination.
        """
        running = [a for a in self._agents.values() if a.is_running]
        if not running:
            return
        logger.info("Supervisor stopping %d managed agents", len(running))

        asked = False
        for agent in running:
            if agent.mtype > 0:
                try:
                    self._client.send(agent.mtype, int(ReservedSubType.SHUTDOWN))
                    asked = True
                except Exception:
                    pass
        if asked:
            self._wait_exit(running, grace)

        for agent in running:
            if agent.is_running:
                self._terminate(agent)
        self._wait_exit(running, timeout)

        for agent in running:
            if agent.is_running:
                self._kill(agent)

    @staticmethod
    def _wait_exit(agents: List[ManagedAgent], timeout: float) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline and any(a.is_running for a in agents):
            time.sleep(0.1)

    def _terminate(self, agent: ManagedAgent) -> None:
        """Ask a child process to exit (SIGTERM / TerminateProcess)."""
        try:
            if agent._proc is not None and agent._proc.pid == agent.pid:
                agent._proc.terminate()
            else:
                os.kill(agent.pid, signal.SIGTERM)
        except (ProcessLookupError, OSError):
            pass

    # ── the web console ───────────────────────────────────────────────────────

    def _watch_console(self) -> None:
        """Background thread: start the web console again if its process ends.
        The flags cannot do it: each of its pages is an agent of its own, so a
        page that closes looks like a detach."""
        while self._running:
            time.sleep(CONSOLE_LOOK)
            for agent in list(self._agents.values()):
                if self._running and is_console(agent.command):
                    self._look_at_console(agent, time.time())

    def _look_at_console(self, agent: ManagedAgent, now: float) -> None:
        if agent.pid <= 0 or agent.stopped or agent.restarting or agent.given_up:
            return
        if agent.is_running:
            if agent.restart_count and now - agent.last_attach > CONSOLE_STEADY:
                agent.restart_count = 0
            return
        code = agent._proc.returncode if agent._proc is not None else None
        why = ('' if code is None else f', ended by signal {-code}' if code < 0
               else f', exit code {code}')
        logger.warning("The web console stopped (pid %d%s)", agent.pid, why)
        print(f"[Supervisor] The web console stopped (pid {agent.pid}{why}): starting it again",
              flush=True)
        self._publish(ST_AGENT_STOPPED, _str_tlv(agent.name), _int_tlv(agent.pid),
                      _int_tlv(code or 0))
        with agent._lock:
            agent.pid = 0
        self._schedule_restart(agent)

    def _start_console_watch(self) -> None:
        threading.Thread(target=self._watch_console, name='supervisor-console',
                         daemon=True).start()

    # ── heartbeat ─────────────────────────────────────────────────────────────

    def _heartbeat_loop(self) -> None:
        """Background thread: send heartbeats and detect missed responses."""
        while self._running:
            time.sleep(1.0)
            now = time.time()
            for agent in list(self._agents.values()):
                if not (agent.policy & AgentPolicy.HEARTBEAT):
                    continue
                if agent.mtype <= 0 or agent.attach_id == 0:
                    continue   # not yet attached
                if agent.given_up:
                    continue

                interval = agent.heartbeat_secs
                # Time to send a new heartbeat?
                if now - agent.last_heartbeat_sent >= interval:
                    with agent._lock:
                        agent.heartbeat_seq  = (agent.heartbeat_seq + 1) & 0x7FFFFFFF
                        seq                  = agent.heartbeat_seq
                        agent.last_heartbeat_sent = now

                    try:
                        # Ping on channel=HEARTBEAT with mtype=UMM, subtype=HB_PING
                        self._client.send(MT_HEARTBEAT, HB_PING,
                                          tlvs=[_int_tlv(seq)],
                                          channel=CH_HEARTBEAT)
                        logger.debug("Heartbeat ping → %s seq=%d", agent.name, seq)
                    except Exception as exc:
                        logger.warning("Heartbeat send failed for %s: %s",
                                       agent.name, exc)

                # Check for missed response (waited > 2× interval)
                if (agent.last_heartbeat_sent > 0 and
                        agent.last_heartbeat_ack < agent.last_heartbeat_sent and
                        now - agent.last_heartbeat_sent > interval * 2):
                    with agent._lock:
                        agent.missed_heartbeats += 1
                        missed = agent.missed_heartbeats
                        # Reset so we don't count this miss again
                        agent.last_heartbeat_sent = now

                    logger.warning("Missed heartbeat from %s (miss #%d)",
                                   agent.name, missed)

                    if missed >= 2:
                        logger.error("Two missed heartbeats from %s — restarting",
                                     agent.name)
                        agent.missed_heartbeats = 0
                        self._stop_agent_by_name(agent.name)
                        if agent.restart_policy:
                            self._schedule_restart(agent)

            # the agents it watches but does not start
            ping, events = self._watcher.tick(now)
            if ping:
                try:
                    self._client.send(MT_HEARTBEAT, HB_PING, tlvs=[_int_tlv(0)],
                                      channel=CH_HEARTBEAT)
                except Exception as exc:
                    logger.warning("Heartbeat send failed for the watched agents: %s", exc)
            self._tell(events)

    # ── watching agents it does not start (umm.modules.watch) ────────────────

    def _tell(self, events) -> None:
        for kind, name, why in events:
            if kind == 'lost':
                logger.warning("Watched agent %s lost: %s", name, why)
                # named fields, so a relay rule can put either into a
                # message: {Char[identifier]} and {Char[text]}
                self._publish(ST_AGENT_LOST, _str_tlv(name, CHAR_META_IDENTIFIER),
                              _str_tlv(why, CHAR_META_TEXT))
            else:
                logger.info("Watched agent %s is back", name)
                self._publish(ST_AGENT_BACK, _str_tlv(name, CHAR_META_IDENTIFIER))

    def _on_watch(self, msg) -> None:
        """Watch: Char(name) [Int(secs)]."""
        name = _first_string(msg)
        if not name:
            return
        secs = None
        try:
            for tlv in decode_all(msg.tdata.value or b''):
                if tlv.type_id == TLV_INT and len(tlv.value) == 4:
                    secs = struct.unpack('!i', tlv.value)[0]
                    break
        except Exception:
            pass
        w = self._watcher.watch(name, secs, time.time())
        logger.info("Watching %s: heartbeat every %.0f s", w.name, w.secs)
        # it may be connected already: the router's list says
        try:
            self._client.send(int(MType.UMM), int(UMMSubType.LIST_AGENTS),
                              channel=int(Channel.SERVICE))
        except Exception as exc:
            logger.debug("ListAgents not sent: %s", exc)

    def _on_unwatch(self, msg) -> None:
        name = _first_string(msg)
        if name and self._watcher.unwatch(name):
            logger.info("No longer watching %s", name)

    def _on_agent_list(self, msg) -> None:
        if msg.origin.id != 0 or not self._watcher.names():
            return
        try:
            doc = json.loads(decode_all(msg.tdata.value)[0].value.rstrip(b'\x00'))
        except Exception:
            return
        now = time.time()
        for a in doc.get('agents', []):
            if a.get('online', True) and a.get('attach_id'):
                self._tell(self._watcher.attached(a.get('name', ''), int(a['attach_id']), now))

    def _on_heartbeat_response(self, msg) -> None:
        """Handle heartbeat response from any agent."""
        # the sender is the message's origin (its attach_id is the receiver's)
        self._tell(self._watcher.pong(msg.origin.id, time.time()))
        agent = self._by_attach.get(msg.origin.id)
        if not agent:
            return
        now = time.time()
        with agent._lock:
            agent.last_heartbeat_ack  = now
            agent.missed_heartbeats   = 0
        logger.debug("Heartbeat ack from %s", agent.name)

    # ── lifecycle handlers ────────────────────────────────────────────────────

    def _on_agent_attached(self, msg) -> None:
        """Router notified us an agent joined the bus."""
        if getattr(self, '_onattach', None):
            self._onattach.attached(msg)          # its startup messages
        mtype, attach_id, proc_name = _parse_lifecycle(msg)
        self._tell(self._watcher.attached(proc_name, attach_id, time.time()))
        if mtype <= 0:
            return

        # Find a managed agent matching by name or mtype
        agent = self._find_agent(mtype, proc_name)
        if not agent:
            return

        with agent._lock:
            agent.mtype       = mtype
            agent.attach_id   = attach_id
            agent.last_attach = time.time()
            agent.restart_count = 0   # successful attach resets backoff
            agent.missed_heartbeats = 0
            agent.given_up    = False  # can try again if it crashes later

        self._by_mtype[mtype]     = agent
        self._by_attach[attach_id] = agent

        logger.info("Agent attached: %s  mtype=%d  attach_id=%d",
                    agent.name, mtype, attach_id)

    def _on_agent_detached(self, msg) -> None:
        """Router notified us an agent left the bus."""
        mtype, attach_id, proc_name = _parse_lifecycle(msg)
        self._tell(self._watcher.detached(attach_id, time.time()))
        if mtype <= 0:
            return

        agent = self._by_mtype.get(mtype) or self._by_attach.get(attach_id)
        if not agent:
            return

        with agent._lock:
            agent.attach_id = 0

        self._by_mtype.pop(mtype, None)
        self._by_attach.pop(attach_id, None)

        elapsed = time.time() - agent.last_attach
        logger.info("Agent detached: %s  mtype=%d  (was up %.0fs)",
                    agent.name, mtype, elapsed)

        exit_code = 0   # not available from detach message; 0 = clean
        self._publish(ST_AGENT_STOPPED,
                      _str_tlv(agent.name),
                      _int_tlv(agent.pid),
                      _int_tlv(exit_code))

        if agent.restart_policy and not agent.given_up:
            self._schedule_restart(agent)

    # ── control message handlers ──────────────────────────────────────────────

    def _on_start_agent(self, msg) -> None:
        """Dynamic StartAgent message: Char(command) [Int(flags)]."""
        command, flags_int = _parse_start_msg(msg)
        if not command:
            logger.warning("StartAgent: empty command — ignored")
            return
        if self._allow_start is None:
            logger.warning("StartAgent REFUSED %r: StartAgent is off — start the "
                           "supervisor with --allow-start FILE to enable it", command)
            return
        if not self._allow_start.permits(command):
            logger.warning("StartAgent REFUSED %r: not in the allow-file", command)
            return

        policy = AgentPolicy(flags_int & 0x07)
        name   = _derive_name(command)

        if name in self._agents:
            logger.warning("StartAgent: %r already managed — ignored", name)
            return

        agent = ManagedAgent(name=name, command=command, policy=policy)
        self._agents[name] = agent
        self._launch(agent)

    def _on_stop_agent(self, msg) -> None:
        """StopAgent message: Char(name)."""
        name = _first_string(msg)
        if not name:
            return
        if name in self._agents:
            self._agents[name].stopped = True
        if not self._stop_agent_by_name(name):
            logger.warning("StopAgent: %r not found", name)

    def _on_restart_agent(self, msg) -> None:
        """RestartAgent message: Char(name)."""
        name = _first_string(msg)
        if not name:
            return
        agent = self._agents.get(name)
        if not agent:
            logger.warning("RestartAgent: %r not found", name)
            return
        agent.given_up = False
        agent.restart_count = 0         # asked for: not one of its failures
        self._stop_agent_by_name(name)
        self._schedule_restart(agent)

    # ── settings read again ──────────────────────────────────────────────────

    def _settings_lines(self) -> Dict[str, List[str]]:
        """Each agent's startup_msg lines, from umm.conf and umm.local.conf
        as they are now (the files runumm started the supervisor with)."""
        conf = Path(getattr(self, '_umm_conf', None) or
                    Path(self.config_path).resolve().parent / 'umm.conf')
        root = str(conf.resolve().parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        import umm_ctl
        local = getattr(self, '_local_conf', None)
        local = Path(local) if local else umm_ctl.default_local_conf(conf)
        cfg = umm_ctl.parse_config(conf, local if local.exists() else None)
        return {a.display_name: a.lines_to_send for a in cfg.agents.values()
                if a.startup_messages}

    def _kept(self, name: str) -> None:
        """An agent's startup lines were changed by NodeKeep: have them ready
        for its next start.  It has the settings now, so they are not sent."""
        lines = self._settings_lines().get(name, [])
        if self._onattach is not None:
            self._onattach.set_agent(name, lines)
            self._onattach.start(listen=self.node_only)
            logger.info("Startup messages for %s changed: %d", name, len(lines))
        else:
            self._reload(1)

    def _on_reload(self, msg) -> None:
        # Reload may name a node (runumm sends its own): then only that
        # node's supervisor reads its settings again.  With no node it is for
        # the main supervisor, as before nodes.
        node = _first_string(msg)
        if node:
            from ..nodes import same_node
            if not (self.node and same_node(node, self.node)):
                return
        elif self.node_only:
            return
        threading.Thread(target=self._reload, args=(reply_channel(msg, 1),),
                         daemon=True, name='reload').start()

    def _reload(self, channel: int) -> None:
        from .onattach import OnAttach
        try:
            lines = self._settings_lines()
        except Exception as exc:
            logger.warning("Settings not read again: %s", exc)
            self._send_reloaded(channel, 0, f"settings not read: {exc}")
            return
        total = sum(len(v) for v in lines.values())
        if self._onattach is None:
            self._new_onattach({})
        added = self._onattach.replace(lines)
        self._onattach.start(listen=self.node_only)
        sent = self._onattach.send_now(added)
        n_added = sum(len(v) for v in added.values())
        what = (f"{total} startup message(s) for {len(lines)} agent(s); "
                f"{n_added} new" + (f", sent now to {', '.join(sent)}" if sent else ''))
        logger.info("Settings read again: %s", what)
        self._send_reloaded(channel, total, what)

    def _send_reloaded(self, channel: int, total: int, what: str) -> None:
        try:
            self._client.send(MT_SUPERVISOR, ST_RELOADED,
                              [TLV(type_id=TLV_INT, value=struct.pack('!i', total)),
                               TLV(type_id=TLV_STRING, value=what.encode() + b'\x00')],
                              channel=channel)
        except Exception as exc:
            logger.warning("SettingsReloaded not sent: %s", exc)

    def _on_status_request(self, msg) -> None:
        """Log status of all managed agents and send a structured JSON response."""
        import json
        logger.info("=== Supervisor status ===")
        agent_list = []
        for a in self._agents.values():
            status = ("running"  if a.is_running else
                      "given_up" if a.given_up   else
                      # One-shot tool (e.g. send --file init.conf): it runs
                      # once and exits, so "not running" is normal, not a crash.
                      "idle"     if a.oneshot    else
                      "stopped")
            policy_str = (
                "C" if a.policy & AgentPolicy.CRITICAL  else
                "E" if a.policy & AgentPolicy.ESSENTIAL else
                "-"
            ) + ("H" if a.policy & AgentPolicy.HEARTBEAT else "")
            logger.info("  %-20s  mtype=%-5d  pid=%-6d  restarts=%-3d  %s",
                        a.name, a.mtype, a.pid, a.restart_count, status)
            agent_list.append({
                "name":          a.name,
                "status":        status,
                "pid":           a.pid,
                "mtype":         a.mtype,
                "policy":        policy_str,
                "restarts":      a.restart_count,
                "given_up":      a.given_up,
            })

        payload = json.dumps({"agents": agent_list}).encode() + b'\x00'
        # Fire-and-forget: this runs inside a callback on the agent's event
        # loop thread, so blocking send() would deadlock (same pattern as
        # database RecordSaved). Schedule the send without waiting.
        try:
            loop = self._client._loop
            if loop and loop.is_running():
                loop.call_soon_threadsafe(
                    lambda: loop.create_task(
                        self._client._async_send(
                            MT_SUPERVISOR,
                            ST_AGENT_STATUS_RESPONSE,
                            [TLV(type_id=TLV_JSON, value=payload)],
                            0,
                            channel=reply_channel(msg, 1),   # 8 if asked on 8
                        )
                    )
                )
        except Exception as exc:
            logger.warning("Status response send failed: %s", exc)

    # ── ShutdownMixin override ─────────────────────────────────────────────────

    def _on_shutdown_request(self) -> None:
        """Override: stop all agents before exiting."""
        logger.info("Supervisor shutdown requested — stopping all agents")
        print("[Supervisor] Shutdown — stopping all agents")
        self._running = False
        self._stop_all()
        super()._on_shutdown_request()

    # ── helpers ───────────────────────────────────────────────────────────────

    def _find_agent(self, mtype: int,
                    proc_name: str) -> Optional[ManagedAgent]:
        """Find a managed agent by mtype or process name."""
        # Already known by mtype
        a = self._by_mtype.get(mtype)
        if a:
            return a
        # Match by process name (--name arg extracted from command)
        if proc_name:
            for a in self._agents.values():
                if a.name == proc_name:
                    return a
        return None

    def _publish(self, subtype: int, *tlvs: TLV) -> None:
        """Publish a supervisor lifecycle message."""
        try:
            self._client.send(MT_SUPERVISOR, subtype, tlvs=list(tlvs))
        except Exception as exc:
            logger.warning("Supervisor publish failed (subtype=%d): %s",
                           subtype, exc)


# ── TLV helpers ───────────────────────────────────────────────────────────────

def _int_tlv(value: int) -> TLV:
    return TLV(type_id=TLV_INT, value=struct.pack('!i', value))


def _str_tlv(text: str, meta: int = 0) -> TLV:
    return TLV(type_id=TLV_STRING, meta=meta, value=text.encode() + b'\x00')


def _first_string(msg) -> str:
    """Extract the first TLV_STRING from a message."""
    if not msg.tdata.value:
        return ''
    try:
        for tlv in decode_all(msg.tdata.value):
            if tlv.type_id == TLV_STRING:
                return tlv.value.rstrip(b'\x00').decode('utf-8', errors='replace')
    except Exception:
        pass
    return ''


def _parse_start_msg(msg) -> tuple[str, int]:
    """Extract (command, flags_int) from a StartAgent message."""
    command = ''
    flags   = 0
    if not msg.tdata.value:
        return command, flags
    try:
        for tlv in decode_all(msg.tdata.value):
            if tlv.type_id == TLV_STRING and not command:
                command = tlv.value.rstrip(b'\x00').decode('utf-8',
                                                            errors='replace')
            elif tlv.type_id == TLV_INT:
                flags = struct.unpack('!i', tlv.value)[0]
    except Exception:
        pass
    return command, flags


def _parse_lifecycle(msg) -> tuple[int, int, str]:
    """Extract (mtype, attach_id, process_name) from a lifecycle message."""
    mtype = 0; attach_id = 0; name = ''
    if not msg.tdata.value:
        return mtype, attach_id, name
    try:
        int_count = 0
        for tlv in decode_all(msg.tdata.value):
            if tlv.type_id == 12 and len(tlv.value) >= 8:
                # AttachId: router(4) + id(4)
                attach_id = struct.unpack_from('!I', tlv.value, 4)[0]
            elif tlv.type_id == TLV_INT and len(tlv.value) == 4:
                val = struct.unpack('!i', tlv.value)[0]
                if int_count == 0:
                    mtype = val
                int_count += 1
            elif tlv.type_id == TLV_STRING:
                name = tlv.value.rstrip(b'\x00').decode('utf-8', errors='replace')
    except Exception:
        pass
    return mtype, attach_id, name


# ── CLI ───────────────────────────────────────────────────────────────────────

def _main() -> None:
    import argparse
    logging.basicConfig(
        level  = logging.WARNING,
        format = '%(asctime)s %(levelname)-7s [%(name)s] %(message)s',
    )
    from umm.cli import standard_parser, parse_standard, apply_permanent
    p = standard_parser('UMM Supervisor', default_type=MT_SUPERVISOR,
                        default_name='Supervisor')
    p.add_argument('--config',       default='supervisor.conf',
                   help='Path to supervisor.conf (default: supervisor.conf)')
    p.add_argument('--max-restarts', type=int, default=DEFAULT_MAX_RESTARTS,
                   dest='max_restarts',
                   help=f'Max restart attempts per agent '
                        f'(default: {DEFAULT_MAX_RESTARTS})')
    p.add_argument('--gui-port', type=int, default=8765, dest='gui_port',
                   help='Value for {gui_port} in supervisor.conf (default: 8765)')
    p.add_argument('--gui-host', default='localhost', dest='gui_host',
                   help='Value for {gui_host} in supervisor.conf (default: localhost)')
    p.add_argument('--startup-messages', metavar='FILE', dest='startup_messages',
                   help='Messages to send each agent every time it attaches (runumm '
                        'compiles them from startup_msg lines in agent sections)')
    p.add_argument('--umm-conf', metavar='FILE', dest='umm_conf',
                   help='The umm.conf to read again on ReloadSettings (12,106); '
                        'default umm.conf beside supervisor.conf')
    p.add_argument('--local-conf', metavar='FILE', dest='local_conf',
                   help='Its local overlay (default: umm.local.conf beside it)')
    p.add_argument('--allow-start', metavar='FILE', dest='allow_start',
                   help='Enable StartAgent (12,101) for command lines matching the '
                        'patterns in FILE (as in cmd.allow). Without it StartAgent '
                        'is refused: any agent could otherwise run any program.')
    p.add_argument('--node', metavar='NAME',
                   help="Answer the node messages (12,110-113) for this machine, as "
                        "NAME (runumm passes it: node = in [settings], else the host name)")
    p.add_argument('--node-only', action='store_true', dest='node_only',
                   help="This machine's router is elsewhere: start nothing from "
                        "supervisor.conf, only answer for the node (runumm adds it)")
    args = parse_standard(p)

    if args.version:
        print(UMM_VERSION_STR)
        return

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    sup = SupervisorModule(
        host         = args.host,
        port         = args.port,
        config       = args.config,
        max_restarts = args.max_restarts,
        name         = args.name,
        agent_type   = args.type,
        gui_port     = args.gui_port,
        allow_start  = args.allow_start,
        gui_host     = args.gui_host,
        node         = args.node,
        node_only    = args.node_only,
    )
    apply_permanent(sup._client, args)
    sup._debug_flag = args.debug
    sup._startup_messages = args.startup_messages
    sup._umm_conf = args.umm_conf
    sup._local_conf = args.local_conf

    # runumm stops agents with SIGTERM.  By default that ends the process on
    # the spot, skipping run()'s clean-up and leaving the managed agents
    # orphaned; raising SystemExit instead unwinds through it.  (On Windows
    # TerminateProcess cannot be caught, so there runumm stops the children
    # itself as well.)
    if hasattr(signal, 'SIGTERM') and sys.platform != 'win32':
        signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))

    try:
        sup.run()
    except KeyboardInterrupt:
        print('\nSupervisor stopped.')


if __name__ == '__main__':
    _main()
