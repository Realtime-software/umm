"""
umm.modules.cmd — umm_cmd
=========================
Run command lines received as UMM messages, and report what happened.

A command runs through a shell, so it can be a pipeline — and its output is
returned by piping it into umm_ms::

    Run:  "df -h | umm_ms"
    Run:  "tail -f /var/log/syslog | umm_ms --type 9301"
    Run:  "systemctl restart pump-controller"

Messages (mtype 17 by default; ``--type`` moves it):

    101 Run      in   [Int request_id] · Char command · [Int timeout seconds]
                      (no request_id: umm_cmd makes one up, sent back in Started)
    102 Started  out  Int request_id · MsgRef · Int pid · Char from
    103 Exit     out  Int request_id · MsgRef · Int exit_code · Char stderr_tail · Char from
    104 Error    out  Int request_id · MsgRef · Char reason · Char from
    105 Kill     in   Int request_id
    106 Allowed  in   Int request_id
    107 AllowedList out  Int request_id · MsgRef · JSON {from, name, node, mtype,
                                                         any, patterns}

``from`` is NAME@NODE: this agent's name and its machine's node name
(``UMM_NODE``, which runumm sets, else the host name), so a sender can tell
apart the answers of several umm_cmd agents on one mtype.  umm_cmd passes
it to the command as ``UMM_CMD_FROM``, and umm_ms adds it to its Line and
End.  Allowed returns the allow-file's patterns (or ``any``), so a console
can offer the commands that will run.

``request_id`` is chosen by the sender; ``MsgRef`` names the Run message
(sender's router, attach id, message id), so replies can be matched even if
two senders pick the same request id.  ``exit_code`` is negative when the
command was ended by a signal (Kill, timeout).  ``stderr_tail`` is the last
2 KB the command wrote to standard error.  Standard output is not returned
unless the command pipes it into umm_ms — which finds the router, and tags
its messages with the request id, through ``UMM_ROUTER`` and
``UMM_REQUEST_ID`` set by umm_cmd.

Several umm_cmd agents on one mtype all run every command — a broadcast to
those nodes.  Give a node its own mtype with ``--type`` to address it alone.

Safety
------
UMM has no authentication: anything that can reach the router can send a
Run.  umm_cmd therefore will not start without an explicit choice:

    --allow-any          run whatever arrives
    --allow-file FILE    run only command lines matching FILE

An allow-file has one pattern per line (``#`` comments).  A pattern matches
a whole command line (a trailing `` *`` also allows nothing after it);
``*`` matches any text *except* shell syntax —
``; & | $ ` < > ( ) { } \\ ' "`` and newlines — so a wildcard cannot be used
to chain on another command.  Shell syntax written in the pattern itself is
fine::

    df -h | umm_ms
    systemctl status *
    tail -n * /var/log/syslog | umm_ms *

umm_cmd refuses to run as root unless ``--allow-root`` is given, applies a
timeout (``--timeout``, default 600 s; a Run may set its own), and logs every
command with its sender.

Across a bridge
---------------
umm_cmd also takes Run and Kill on channel 7, where a bridge publishes the
messages it forwards from another router (with that router's RouterId
after the fields).  So to run commands here from another router, have the bridge
forward them (ForwardRequests for 9300,101 and 9300,105).  Replies and umm_ms
output are published on this router; forward them back the same way.
"""

from __future__ import annotations

import json
import argparse
import logging
import os
import random
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from typing import Dict, List, Optional, Tuple

from ..agent import UMMAgent, UMMConnectionError, reply_channel
from ..capability import (make_capability, register_capability_handler,
                          SubtypeSpec, TLVSpec)
from ..cli import standard_parser, parse_standard, apply_permanent
from ..core.messages import Channel, MType, UMMMsg, UMMSubType
from ..core.tlv import TLV, TLV_INT, TLV_STRING, TLV_ATTID, decode_all, split_source_router
from ..mixins import HeartbeatMixin, ShutdownMixin, VersionMixin

logger = logging.getLogger(__name__)

ST_RUN, ST_STARTED, ST_EXIT, ST_ERROR, ST_KILL = 101, 102, 103, 104, 105
ST_ALLOWED, ST_ALLOWED_LIST = 106, 107
TLV_MSGREF = 16
TLV_JSON = 18

STDERR_TAIL = 2048
KILL_GRACE  = 3.0        # seconds between SIGTERM and SIGKILL
BIN_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', '..', 'bin'))
WINDOWS = os.name == 'nt'

# What a '*' in an allow-file pattern may match: anything but shell syntax.
_WILD = r"[^;&|$`<>(){}\\'\"\n\r]*"


class AllowList:
    """Command-line patterns from an allow-file."""

    def __init__(self, patterns: List[str]) -> None:
        self.patterns = patterns
        self._res = [self._compile(p) for p in patterns]

    @staticmethod
    def _compile(pattern: str):
        # A trailing " *" means "optionally followed by arguments", so
        # "df -h | umm_ms *" also permits plain "df -h | umm_ms".
        tail = ''
        if pattern.endswith(' *'):
            pattern, tail = pattern[:-2], '(?: ' + _WILD + ')?'
        body = _WILD.join(re.escape(part) for part in pattern.split('*'))
        return re.compile(body + tail)

    @classmethod
    def load(cls, path: str) -> 'AllowList':
        with open(path, encoding='utf-8') as f:
            pats = [ln.strip() for ln in f
                    if ln.strip() and not ln.lstrip().startswith('#')]
        return cls(pats)

    def permits(self, command: str) -> bool:
        return any(r.fullmatch(command) for r in self._res)


def node_name() -> str:
    """This machine's node name: UMM_NODE (set by runumm), else the host name."""
    node = os.environ.get('UMM_NODE', '').strip()
    if node:
        return node
    from ..nodes import default_node_name
    return default_node_name()


def capability(mtype: int, name: str):
    rid = TLVSpec(TLV_INT, 'request_id', 'Chosen by the sender; returned in every reply.')
    ref = TLVSpec(TLV_MSGREF, 'run', 'The Run message: router, attach id, message id.')
    frm = TLVSpec(TLV_STRING, 'from', "NAME@NODE: which umm_cmd answered.", required=False)
    return make_capability(
        what='CommandRunner', instance=name, mtype=mtype,
        description='Runs command lines through a shell and reports start, exit and '
                    'errors. Pipe output into umm_ms to receive it as messages.',
        subtypes=[
            SubtypeSpec(ST_RUN, 'Run', 'Run a command line (a shell pipeline).', 'in',
                        input_tlvs=[TLVSpec(TLV_INT, 'request_id',
                                            'Chosen by the sender; returned in every reply. '
                                            'None: umm_cmd makes one up.', required=False),
                                    TLVSpec(TLV_STRING, 'command', 'The command line.'),
                                    TLVSpec(TLV_INT, 'timeout', 'Seconds; 0 = none.',
                                            required=False)],
                        response_subtype=ST_STARTED),
            SubtypeSpec(ST_STARTED, 'Started', 'The command has started.', 'out',
                        output_tlvs=[rid, ref, TLVSpec(TLV_INT, 'pid', 'Process id.'), frm],
                        responds_to=ST_RUN),
            SubtypeSpec(ST_EXIT, 'Exit', 'The command has finished.', 'out',
                        output_tlvs=[rid, ref,
                                     TLVSpec(TLV_INT, 'exit_code', 'Negative if ended by a signal.'),
                                     TLVSpec(TLV_STRING, 'stderr_tail', 'Last 2 KB of standard error.'),
                                     frm]),
            SubtypeSpec(ST_ERROR, 'Error', 'The command was refused, could not start, '
                                           'or timed out.', 'out',
                        output_tlvs=[rid, ref, TLVSpec(TLV_STRING, 'reason', 'Why.'), frm]),
            SubtypeSpec(ST_KILL, 'Kill', 'Stop a running command (the whole pipeline).', 'in',
                        input_tlvs=[rid]),
            SubtypeSpec(ST_ALLOWED, 'Allowed', 'Which command lines it runs.', 'in',
                        input_tlvs=[rid], response_subtype=ST_ALLOWED_LIST),
            SubtypeSpec(ST_ALLOWED_LIST, 'AllowedList', 'The allow-file patterns, or any.',
                        'out', responds_to=ST_ALLOWED,
                        output_tlvs=[rid, ref, TLVSpec(TLV_JSON, 'allowed',
                                     '{from, name, node, mtype, any, patterns}')]),
        ],
        author='Philip Braham',
    )


def _int(v: int) -> TLV:
    return TLV(type_id=TLV_INT, value=struct.pack('!i', v))


def _text(s: str) -> TLV:
    return TLV(type_id=TLV_STRING, value=s.encode('utf-8', 'replace') + b'\x00')


class _Running:
    def __init__(self, proc: subprocess.Popen, rid: int, ref: bytes, channel: int = 1) -> None:
        self.proc = proc
        self.rid = rid
        self.ref = ref
        self.channel = channel        # where to report: 8 if the Run came on 8
        self.stderr = deque()
        self.stderr_len = 0


class CommandAgent(VersionMixin, ShutdownMixin, HeartbeatMixin):

    def __init__(self, args) -> None:
        self.args = args
        self.mtype = args.type
        self.allow: Optional[AllowList] = (AllowList.load(args.allow_file)
                                           if args.allow_file else None)
        self.shell = self._pick_shell(args.shell)
        self.agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                              agent_mtype=self.mtype, reconnect=True)
        apply_permanent(self.agent, args)
        self.running: Dict[Tuple[int, int, int], _Running] = {}
        self.lock = threading.Lock()
        self.names: Dict[int, str] = {}
        self.node = node_name()
        self.source = f"{args.name}@{self.node}"     # the 'from' of every reply

    @staticmethod
    def _pick_shell(choice: Optional[str]) -> List[str]:
        if choice:
            name = os.path.basename(choice).lower()
            if name.startswith(('powershell', 'pwsh')):
                return [choice, '-NoProfile', '-NonInteractive', '-Command']
            if name in ('cmd', 'cmd.exe'):
                return [choice, '/d', '/c']
            return [choice, '-c']
        if WINDOWS:
            # PowerShell: pipes work as in a Unix shell, and | umm_ms finds
            # bin\umm_ms.cmd.  pwsh (PowerShell 7) if installed, else the
            # Windows PowerShell every Windows has.
            ps = shutil.which('pwsh') or shutil.which('powershell') or 'powershell'
            return [ps, '-NoProfile', '-NonInteractive', '-Command']
        bash = shutil.which('bash')
        # pipefail: a pipeline fails if any part fails, not just its last
        # command — otherwise "false | umm_ms" would report success.
        return [bash, '-o', 'pipefail', '-c'] if bash else ['/bin/sh', '-c']

    # ── start-up ──────────────────────────────────────────────────────────────

    def start(self) -> None:
        a = self.agent
        a.connect()
        a.register_request(self.mtype, ST_RUN, self._on_run)      # app bus and SERVICE
        a.register_request(self.mtype, ST_KILL, self._on_kill)
        a.register_request(self.mtype, ST_ALLOWED, self._on_allowed)
        # what a bridge forwards here from another router arrives on channel 7
        for st, cb in ((ST_RUN, self._on_run), (ST_KILL, self._on_kill)):
            a.register(self.mtype, st, cb, channel=int(Channel.BRIDGE))
        if self.args.from_router:
            logger.warning("--from-router is no longer needed and is ignored: umm_cmd takes "
                           "Run and Kill on channel 7 from any bridge that forwards them "
                           "(ForwardRequests to the bridge)")
        # sender names for the log
        a.register(int(MType.UMM), int(UMMSubType.LIST_AGENTS_RESPONSE), self._on_agents,
                   channel=int(Channel.SERVICE))
        a.register(int(MType.UMM), int(UMMSubType.AGENT_ATTACHED), self._on_attached)
        a.send(int(MType.UMM), int(UMMSubType.LIST_AGENTS), channel=int(Channel.SERVICE))

        register_capability_handler(a, capability(self.mtype, self.args.name))
        self.register_version_handler(a, self.mtype)
        self.register_shutdown_handler(a, self.mtype)
        self.register_heartbeat_handler(a, self.mtype)
        mode = 'any command' if self.allow is None else f'{len(self.allow.patterns)} allowed pattern(s)'
        logger.info("umm_cmd ready on mtype %d — %s, shell %s", self.mtype, mode, self.shell[0])

    def _on_agents(self, msg: UMMMsg) -> None:
        try:
            for t in decode_all(msg.tdata.value):
                if t.type_id == TLV_STRING:
                    for ag in json.loads(t.value.rstrip(b'\x00')).get('agents', []):
                        self.names[int(ag['attach_id'])] = ag.get('name', '')
        except Exception:
            pass

    def _on_attached(self, msg: UMMMsg) -> None:
        aid, name = None, ''
        for t in decode_all(msg.tdata.value):
            if t.type_id == TLV_ATTID and len(t.value) >= 8:
                aid = struct.unpack('!II', t.value[:8])[1]
            elif t.type_id == TLV_STRING:
                name = t.value.rstrip(b'\x00').decode('utf-8', 'replace')
        if aid is not None:
            self.names[aid] = name

    # ── requests ──────────────────────────────────────────────────────────────

    @staticmethod
    def _payload(msg: UMMMsg):
        """(fields, source router) — a bridged copy carries a source-router."""
        tlvs = decode_all(msg.tdata.value) if msg.tdata.value else []
        tlvs, src = split_source_router(tlvs)
        via = '%d.%d' % src if src else None
        out = []
        for t in tlvs:
            if t.type_id == TLV_INT and len(t.value) >= 4:
                out.append(struct.unpack('!i', t.value[:4])[0])
            elif t.type_id == TLV_STRING:
                out.append(t.value.rstrip(b'\x00').decode('utf-8', 'replace'))
        return out, via

    def _sender(self, msg: UMMMsg, via: Optional[str]) -> str:
        name = self.names.get(msg.origin.id, '?')
        who = f"attach {msg.origin.id} ({name})"
        return f"{who} via bridge from router {via}" if via else who

    def _reply(self, subtype: int, rid: int, ref: bytes, *rest: TLV, channel: int = 1) -> None:
        self.agent.send(self.mtype, subtype,
                        [_int(rid), TLV(type_id=TLV_MSGREF, value=ref)] + list(rest)
                        + [_text(self.source)],
                        channel=channel)

    def allowed(self) -> dict:
        return {'from': self.source, 'name': self.args.name, 'node': self.node,
                'mtype': self.mtype, 'any': self.allow is None,
                'patterns': [] if self.allow is None else list(self.allow.patterns)}

    def _on_allowed(self, msg: UMMMsg) -> None:
        fields, _ = self._payload(msg)
        rid = fields[0] if fields and isinstance(fields[0], int) else 0
        ref = struct.pack('!III', msg.origin.router, msg.origin.id, msg.msg_id)
        body = json.dumps(self.allowed()).encode('utf-8') + b'\x00'
        self.agent.send(self.mtype, ST_ALLOWED_LIST,
                        [_int(rid), TLV(type_id=TLV_MSGREF, value=ref),
                         TLV(type_id=TLV_JSON, value=body)],
                        channel=reply_channel(msg, 1))

    def _on_run(self, msg: UMMMsg) -> None:
        fields, via = self._payload(msg)
        ref = struct.pack('!III', msg.origin.router, msg.origin.id, msg.msg_id)
        ch = reply_channel(msg, 1)          # every reply to this Run goes here
        if fields and isinstance(fields[0], str):
            # no request id: make one up, sent back in Started and every reply
            fields = [self._new_id(msg)] + list(fields)
        if len(fields) < 2 or not isinstance(fields[0], int) or not isinstance(fields[1], str):
            self._reply(ST_ERROR, fields[0] if fields and isinstance(fields[0], int) else 0,
                        ref, _text('malformed Run: expected [Int request_id], Char command'),
                        channel=ch)
            return
        rid, command = fields[0], fields[1]
        timeout = fields[2] if len(fields) > 2 and isinstance(fields[2], int) else self.args.timeout
        sender = self._sender(msg, via)

        if self.allow is not None and not self.allow.permits(command):
            logger.warning("REFUSED request %d from %s: %r", rid, sender, command)
            self._reply(ST_ERROR, rid, ref, _text('command not allowed by the allow-file'),
                        channel=ch)
            return
        with self.lock:
            if len(self.running) >= self.args.max_running:
                self._reply(ST_ERROR, rid, ref,
                            _text(f'busy: {self.args.max_running} commands already running'),
                            channel=ch)
                return

        env = dict(os.environ,
                   UMM_ROUTER=f'{self.args.host}:{self.args.port}',
                   UMM_REQUEST_ID=str(rid),
                   UMM_REPLY_CHANNEL=str(ch),     # umm_ms publishes the output here
                   UMM_CMD_TYPE=str(self.mtype),  # umm_ms will not take this mtype
                   UMM_CMD_FROM=self.source,      # umm_ms adds it to its Line and End
                   UMM_PYTHON=sys.executable,
                   PATH=BIN_DIR + os.pathsep + os.environ.get('PATH', ''))
        try:
            # its own process group (Windows) or session, so Kill can end
            # the whole pipeline
            group = (dict(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP
                          | subprocess.CREATE_NO_WINDOW) if WINDOWS
                     else dict(start_new_session=True))
            proc = subprocess.Popen(self.shell + [command], env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, **group)
        except OSError as exc:
            self._reply(ST_ERROR, rid, ref, _text(f'could not start: {exc}'), channel=ch)
            return

        logger.info("RUN request %d from %s (pid %d): %r", rid, sender, proc.pid, command)
        run = _Running(proc, rid, ref, ch)
        key = (msg.origin.router, msg.origin.id, rid)
        with self.lock:
            self.running[key] = run
        self._reply(ST_STARTED, rid, ref, _int(proc.pid), channel=ch)
        threading.Thread(target=self._read_stderr, args=(run,), daemon=True).start()
        threading.Thread(target=self._wait, args=(key, run, timeout), daemon=True).start()

    def _new_id(self, msg: UMMMsg) -> int:
        """A request id this sender has no command running under."""
        with self.lock:
            while True:
                rid = random.randint(1, 2 ** 31 - 1)
                if (msg.origin.router, msg.origin.id, rid) not in self.running:
                    return rid

    def _on_kill(self, msg: UMMMsg) -> None:
        fields, via = self._payload(msg)
        if not fields or not isinstance(fields[0], int):
            return
        with self.lock:
            run = self.running.get((msg.origin.router, msg.origin.id, fields[0]))
        if run is not None:
            logger.info("KILL request %d from %s", run.rid, self._sender(msg, via))
            threading.Thread(target=self._stop, args=(run,), daemon=True).start()

    # ── running ───────────────────────────────────────────────────────────────

    @staticmethod
    def _read_stderr(run: _Running) -> None:
        for chunk in iter(lambda: run.proc.stderr.read(1024), b''):
            run.stderr.append(chunk)
            run.stderr_len += len(chunk)
            while run.stderr_len - len(run.stderr[0]) >= STDERR_TAIL:
                run.stderr_len -= len(run.stderr.popleft())

    @staticmethod
    def _stop(run: _Running) -> None:
        """End the whole pipeline: SIGTERM to its process group, then SIGKILL.
        On Windows, taskkill ends the shell and every process it started."""
        if WINDOWS:
            subprocess.run(['taskkill', '/T', '/F', '/PID', str(run.proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                run.proc.wait(KILL_GRACE)
            except subprocess.TimeoutExpired:
                pass
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(run.proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                return
            try:
                run.proc.wait(KILL_GRACE)
                return
            except subprocess.TimeoutExpired:
                continue

    def _wait(self, key, run: _Running, timeout: int) -> None:
        try:
            run.proc.wait(timeout if timeout and timeout > 0 else None)
        except subprocess.TimeoutExpired:
            logger.warning("Request %d timed out after %ds — stopping it", run.rid, timeout)
            self._reply(ST_ERROR, run.rid, run.ref, _text(f'timed out after {timeout}s'),
                        channel=run.channel)
            self._stop(run)
            run.proc.wait()
        time.sleep(0.05)                                 # let the stderr reader finish
        tail = b''.join(run.stderr)[-STDERR_TAIL:].decode('utf-8', 'replace')
        with self.lock:
            self.running.pop(key, None)
        logger.info("EXIT request %d: %d", run.rid, run.proc.returncode)
        try:
            self._reply(ST_EXIT, run.rid, run.ref, _int(run.proc.returncode), _text(tail),
                        channel=run.channel)
        except Exception as exc:
            logger.warning("Could not report exit of request %d: %s", run.rid, exc)

    def _on_shutdown_request(self) -> None:
        with self.lock:
            runs = list(self.running.values())
        for run in runs:
            self._stop(run)
        super()._on_shutdown_request()

    def run(self) -> None:
        self.agent.run()


def _router_id(text: str) -> Tuple[int, int]:
    site, _, node = text.partition('.')
    return int(site), int(node)


class _AllowAny(argparse.Action):
    """--allow-any: replaces any --allow-file given before it."""
    def __init__(self, option_strings, dest, **kw):
        super().__init__(option_strings, dest, nargs=0, **kw)

    def __call__(self, parser, ns, values, option_string=None):
        ns.allow_any, ns.allow_file = True, None


class _AllowFile(argparse.Action):
    """--allow-file FILE: replaces any --allow-any or --allow-file before it."""
    def __call__(self, parser, ns, values, option_string=None):
        ns.allow_any, ns.allow_file = False, values


def main(argv=None) -> int:
    p = standard_parser('Run command lines received as UMM messages (umm_cmd).',
                        default_type=int(MType.CMD), default_name='umm_cmd')
    safety = p.add_argument_group('safety (--allow-any or --allow-file is required; '
                                  'the last one given wins)')
    safety.add_argument('--allow-any', action=_AllowAny, default=False,
                        help='Run any command line that arrives')
    safety.add_argument('--allow-file', action=_AllowFile, metavar='FILE', default=None,
                        help='Run only command lines matching the patterns in FILE')
    safety.add_argument('--allow-root', action='store_true',
                        help='Allow running as root')
    p.add_argument('--timeout', type=int, default=600, metavar='SECONDS',
                   help='Default time limit per command; 0 = none (default: 600)')
    p.add_argument('--shell', metavar='PATH',
                   help='Shell to run commands with (default: bash -o pipefail, else '
                        '/bin/sh; on Windows, PowerShell)')
    p.add_argument('--max-running', type=int, default=16, metavar='N',
                   help='Most commands running at once (default: 16)')
    p.add_argument('--from-router', type=_router_id, metavar='SITE.NODE',
                   help=argparse.SUPPRESS)        # no longer used; still accepted
    args = parse_standard(p, argv)
    logger.setLevel(logging.INFO)            # every command is logged

    if not args.allow_any and not args.allow_file:
        print("umm_cmd: say what may run: --allow-any, or --allow-file FILE "
              "(see --help)", file=sys.stderr)
        return 2
    if args.allow_any:
        logger.warning("--allow-any: any command line that arrives will be run")
    if hasattr(os, 'geteuid') and os.geteuid() == 0 and not args.allow_root:
        print("umm_cmd: refusing to run as root (use --allow-root to override)",
              file=sys.stderr)
        return 2
    try:
        agent = CommandAgent(args)
    except OSError as exc:
        print(f"umm_cmd: cannot read allow-file: {exc}", file=sys.stderr)
        return 2
    try:
        agent.start()
    except UMMConnectionError as exc:
        print(f"umm_cmd: {exc}", file=sys.stderr)
        return 1
    try:
        agent.run()
    except KeyboardInterrupt:
        pass
    return 0


def _main() -> None:
    sys.exit(main())


if __name__ == '__main__':
    _main()
