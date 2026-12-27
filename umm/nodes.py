"""
umm.nodes - one UMM over several machines (nodes)
=================================================
Most systems are one router with agents on several machines.  Each machine
is a *node* with a name (``node = pi`` in its umm.local.conf, else the host
name).  Its supervisor answers for it by name on mtype 12 (the Nodes design,
UMM/design/UMM_Nodes_Design.md):

    (12, 110)  NodeStatus   [Char node] Int request      (no node: every node)
    (12, 111)  NodeStart    Char node  Char name  Int request
    (12, 112)  NodeStop     as NodeStart
    (12, 113)  NodeRestart  as NodeStart
    (12, 114)  NodeReport   Char node  Int request  JSON (its agents' states)
    (12, 115)  NodeResult   Char node  Int request  Int code  Char text
    (12, 116)  NodeKeep     Char node  Char name  Char line ...
                            Int request  Int subtype ...
    (12,-112)  NodeChanged  Char node  Char name  Char state  Char why
                            Char display_name
    (12,-113)  NodeHello    Char node  Char release  Char host

NodeStart names an agent or group in *that node's* configuration: the node
decides what the name means, so a sender cannot make it run anything else.
The node does it by running runumm (umm_ctl.py), the one place that knows
how to start an agent, one order at a time.

NodeKeep gives an agent the messages it is to be sent each time it starts:
the node writes them in [startup.NAME] of its umm.local.conf (runumm keep), in
place of the same messages there and of the subtypes named.  With no node, any
node running an agent that attached under that name does it; others say nothing.

``NodeService`` is the supervisor's side; ``ask`` and ``discover`` are
runumm's (``runumm --node pi status``, ``runumm nodes``).
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .core.tlv import TLV, decode_all, TLV_INT, TLV_STRING, TLV_JSON

logger = logging.getLogger(__name__)

MT_NODES = 12
# Node requests and their answers go on the SERVICE channel (8), which has the
# app bus's meanings, so polling the nodes stays off channel 1
SVC = 8

ST_NODE_STATUS  = 110
ST_NODE_START   = 111
ST_NODE_STOP    = 112
ST_NODE_RESTART = 113
ST_NODE_REPORT  = 114      # replies are positive, as UMM's others are
ST_NODE_RESULT  = 115
ST_NODE_KEEP    = 116      # replied to with a NodeResult
# Before 1.3.9 the replies were -110 and -111.  runumm and the Manager still
# listen for those, so a machine that has not been updated is still seen.
ST_OLD_NODE_REPORT = -110
ST_OLD_NODE_RESULT = -111
ST_NODE_CHANGED = -112
ST_NODE_HELLO   = -113

ACTIONS = {ST_NODE_START: 'start', ST_NODE_STOP: 'stop', ST_NODE_RESTART: 'restart'}
SUBTYPE_OF = {v: k for k, v in ACTIONS.items()}

# NodeResult codes besides runumm's own exit code
CODE_REFUSED = -1     # not a name it knows, a foreground agent, itself ...
CODE_BUSY    = -2     # another order is still running on that node
CODE_TIMEOUT = -3     # runumm did not finish in time

KEEP_LINES, KEEP_CHARS = 100, 2000     # the most a NodeKeep may leave
KEEP_WAIT = 20.0                       # s to wait for another order to finish

NODE_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$')
AGENT_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$')

RESULT_LINES = 20       # NodeResult carries the last lines of runumm's output
RESULT_CHARS = 1500
WATCH_EVERY  = 2.0      # seconds between looks for NodeChanged
RUN_TIMEOUT  = 300


def default_node_name() -> str:
    """The host name, lower case, up to the first dot.  On macOS, the Local
    Host Name (System Settings, Sharing): the host name there changes with
    the network ("Mac" on one, "Mac-mini" on another), and a node whose name
    changes looks like a new machine, with the old one gone quiet."""
    name = ''
    if sys.platform == 'darwin':
        try:
            name = subprocess.run(['scutil', '--get', 'LocalHostName'], capture_output=True,
                                  text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            name = ''
    name = (name or socket.gethostname()).split('.')[0].strip().lower()
    return name or 'node'


def this_machine_names() -> set:
    """What this machine may be called in a node's host field, lower case and
    up to the first dot: its host name now, and on macOS its Local Host Name
    (the host name changes with the network)."""
    names = {socket.gethostname().split('.')[0].strip().lower(), default_node_name()}
    return {n for n in names if n}


def same_node(a: str, b: str) -> bool:
    return a.strip().lower() == b.strip().lower()


# -- TLVs ----------------------------------------------------------------------

def s(text: str) -> TLV:
    return TLV(type_id=TLV_STRING, value=text.encode('utf-8') + b'\x00')


def i(value: int) -> TLV:
    return TLV(type_id=TLV_INT, value=struct.pack('!i', value))


def j(data) -> TLV:
    return TLV(type_id=TLV_JSON, value=json.dumps(data, default=str).encode('utf-8') + b'\x00')


def fields(msg) -> Tuple[List[str], List[int], List[object]]:
    """(strings, ints, json values) of a message, in order."""
    strs: List[str] = []
    ints: List[int] = []
    objs: List[object] = []
    raw = msg.tdata.value if msg.tdata else b''
    if not raw:
        return strs, ints, objs
    try:
        for t in decode_all(raw):
            if t.type_id == TLV_STRING:
                strs.append(t.value.rstrip(b'\x00').decode('utf-8', errors='replace'))
            elif t.type_id == TLV_INT and len(t.value) == 4:
                ints.append(struct.unpack('!i', t.value)[0])
            elif t.type_id == TLV_JSON:
                try:
                    objs.append(json.loads(t.value.rstrip(b'\x00').decode('utf-8')))
                except ValueError:
                    pass
    except Exception:
        pass
    return strs, ints, objs


def new_request() -> int:
    return random.randint(1, 2**31 - 1)


# -- the supervisor's side -----------------------------------------------------

class NodeService:
    """Answers the node messages for one node.

    *client* is the supervisor's UMMAgent; *conf* and *local* are the
    umm.conf and umm.local.conf runumm started it with.  Status is read in
    this process with runumm's own code (umm_ctl.status_data, from the pid
    files); start, stop and restart run runumm as a child process.
    """

    def __init__(self, client, node: str, conf: Path, local: Optional[Path] = None,
                 reply_channel: Optional[Callable] = None,
                 python: Optional[str] = None) -> None:
        self.client = client
        self.node = node
        self.conf = Path(conf).resolve()
        self.local = Path(local).resolve() if local else None
        self.python = python or sys.executable
        self._reply_channel = reply_channel or (lambda msg, default: default)
        self._busy = threading.Lock()
        self._running = False
        self._cfg = None
        self._cfg_stamp = None
        # called with an agent's display name when its startup lines change
        self.kept: Optional[Callable[[str], None]] = None
        self._ctl_mod = None
        self.own_name: Optional[str] = None     # this supervisor's agent name
        # main or node-only: a node-only supervisor sends startup messages
        # only to its own agents; the main one, to any but another node's
        self.node_only = False
        # the supervisor's own agents (supervisor.conf): name -> running here
        self.also_here: Optional[Callable[[str], bool]] = None
        # the other nodes that have said hello (lower case)
        self._others: set = set()
        self._others_lock = threading.Lock()

    # runumm's code, from the folder umm.conf is in
    def _ctl(self):
        if self._ctl_mod is None:
            root = str(self.conf.parent)
            if root not in sys.path:
                sys.path.insert(0, root)
            import umm_ctl
            self._ctl_mod = umm_ctl
        return self._ctl_mod

    def _local_path(self) -> Optional[Path]:
        if self.local:
            return self.local
        cand = self._ctl().default_local_conf(self.conf)
        return cand if cand.exists() else None

    def config(self):
        """runumm's parsed configuration, read again when a file changes."""
        local = self._local_path()
        stamp = []
        for p in (self.conf, local):
            try:
                stamp.append(p.stat().st_mtime if p else None)
            except OSError:
                stamp.append(None)
        stamp = (str(local), tuple(stamp))
        if self._cfg is None or stamp != self._cfg_stamp:
            self._cfg = self._ctl().parse_config(self.conf, local)
            self._cfg_stamp = stamp
        return self._cfg

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        c = self.client
        c.register(MT_NODES, ST_NODE_STATUS, self._on_status, channel=0)
        for sub in ACTIONS:
            c.register(MT_NODES, sub, self._on_action, channel=0)
        c.register(MT_NODES, ST_NODE_KEEP, self._on_keep, channel=0)
        # what runs on the other nodes, for startup messages
        c.register(MT_NODES, ST_NODE_HELLO, self._on_hello, channel=0)   # SERVICE, or APP from older nodes
        self._running = True
        self.hello()
        self._send(ST_NODE_STATUS, [i(0)])          # every node: say hello
        threading.Thread(target=self._watch, name='node-watch', daemon=True).start()

    def stop(self) -> None:
        self._running = False

    def _send(self, subtype: int, tlvs: List[TLV], channel: int = SVC) -> None:
        try:
            self.client.send(MT_NODES, subtype, tlvs, channel=channel)
        except Exception as exc:
            logger.warning("Node message %d not sent: %s", subtype, exc)

    def hello(self, channel: int = SVC) -> None:
        release = ''
        try:
            from .core.messages import UMM_RELEASE
            release = UMM_RELEASE
        except ImportError:
            pass
        self._send(ST_NODE_HELLO, [s(self.node), s(release), s(socket.gethostname())], channel)

    # -- status ----------------------------------------------------------------

    def report(self) -> dict:
        ctl = self._ctl()
        cfg = self.config()
        data = ctl.status_data(cfg)
        keep = ('name', 'display_name', 'groups', 'mtype', 'manual', 'foreground',
                'supervisor', 'router', 'state', 'pid', 'since', 'exit')
        elsewhere = not ctl.router_here(cfg)
        # Only the descriptions this machine alone has: the reader has the
        # supplied ones, and the report must fit a C router's 32 KB message (1.8.1 and before).
        own = ctl.own_descriptions(cfg)
        agents = []
        for a in data.get('agents', []):
            d = {k: a.get(k) for k in keep}
            d['why'] = ctl._exit_text(a.get('exit'))
            if a.get('several'):
                d['several'] = True
            if own.get('agent.' + a['name']):
                d['description'] = own['agent.' + a['name']]
            if a.get('router') and elsewhere and d['state'] != 'running':
                d['state'] = 'elsewhere'        # this node uses the main node's router
                d['why'] = f"this node uses the router at {cfg.router}:{cfg.port}"
            agents.append(d)
        # what the supervisor itself starts (timer, type directory, console)
        services = [{**{k: a.get(k) for k in ('name', 'display_name', 'groups', 'mtype', 'state',
                                               'pid')},
                     'service': True} for a in data.get('services', [])]
        agents += services
        core = [a['name'] for a in services]
        return {'node': self.node, 'host': socket.gethostname(),
                'release': data.get('release'), 'version': data.get('version'),
                'folder': data.get('folder'), 'mode': (data.get('mode') or {}).get('mode'),
                'agents': agents,
                'groups': [{'name': g['name'],
                            'agents': g['agents'] + (core if g['name'] == 'core' else []),
                            'startup_messages': g.get('startup_messages', 0),
                            'stop_messages': g.get('stop_messages', 0),
                            **({'on': g['on']} if 'on' in g else {}),
                            **({'description': own['group.' + g['name']]}
                               if own.get('group.' + g['name']) else {})}
                           for g in data.get('groups', [])]}

    def _on_status(self, msg) -> None:
        strs, ints, _ = fields(msg)
        node = strs[0] if strs else ''
        if node and not same_node(node, self.node):
            return
        req = ints[0] if ints else 0
        ch = self._reply_channel(msg, 1)
        threading.Thread(target=self._status, args=(node, req, ch),
                         name='node-status', daemon=True).start()

    def _status(self, node: str, req: int, ch: int) -> None:
        try:
            data = self.report()
        except Exception as exc:
            data = {'node': self.node, 'error': f"status not read: {exc}", 'agents': []}
        if not node:
            self.hello(ch)
        self._send(ST_NODE_REPORT, [s(self.node), i(req), j(data)], ch)

    # -- start, stop, restart --------------------------------------------------

    def _on_action(self, msg) -> None:
        action = ACTIONS.get(msg.subtype)
        strs, ints, _ = fields(msg)
        if action is None or len(strs) < 2:
            return
        node, name = strs[0], strs[1].strip()
        if not same_node(node, self.node):
            return                       # for another node (a name is required)
        req = ints[0] if ints else 0
        ch = self._reply_channel(msg, 1)
        if not self._busy.acquire(blocking=False):
            self._result(req, CODE_BUSY, f"{self.node} is busy with another order; try again", ch)
            return
        threading.Thread(target=self._act, args=(action, name, req, ch),
                         name=f'node-{action}', daemon=True).start()

    def refusal(self, action: str, name: str) -> Optional[str]:
        """Why *action* of *name* is refused here, or None.  NodeStart with
        no name starts this node's default agents that are not running
        (runumm start --missing), stopping nothing."""
        if name == '' and action == 'start':
            return None
        if not AGENT_NAME.match(name) or name.lower() == 'all':
            return f"{name!r} is not an agent or group name"
        cfg = self.config()
        agents = list(cfg.agents.values())
        # as runumm reads a target: the section name, or the display name in any case
        hit = [a for a in agents if a.name == name] or \
              [a for a in agents if a.display_name.lower() == name.lower()]
        if hit:
            targets = hit[:1]
        elif name in self._ctl()._all_groups(cfg):
            targets = list(cfg.get_group(name))
        else:
            return f"no agent or group {name!r} on {self.node}"
        if action in ('start', 'restart'):
            fg = [a.display_name for a in targets if a.foreground]
            if fg:
                return (f"{', '.join(fg)} runs in a terminal on {self.node}: start "
                        f"it there")
        if action in ('stop', 'restart'):
            me = [a.display_name for a in targets
                  if a.module == 'umm.modules.supervisor'
                  or (self.own_name and self.own_name in (a.name, a.display_name))]
            if me:
                return (f"{name} would stop this node's supervisor, which takes the "
                        f"orders: use runumm on {self.node}")
        if any(a.is_router for a in targets):
            return f"the router is not started or stopped by message"
        return None

    def _act(self, action: str, name: str, req: int, ch: int) -> None:
        try:
            why = self.refusal(action, name)
            if why:
                self._result(req, CODE_REFUSED, why, ch)
                return
            code, text = self.run_runumm(['start', '--missing'] if action == 'start' and not name
                                         else [action, name])
            self._result(req, code, text, ch)
        except Exception as exc:
            self._result(req, CODE_REFUSED, f"{action} {name}: {exc}", ch)
        finally:
            self._busy.release()

    # -- keep: an agent's settings, for its next start -------------------------

    def _on_keep(self, msg) -> None:
        strs, ints, _ = fields(msg)
        if len(strs) < 3 or not ints:
            return
        node, name = strs[0], strs[1].split('@')[0].strip()    # NAME@identity
        if node and not same_node(node, self.node):
            return
        threading.Thread(target=self._keep, name='node-keep', daemon=True,
                         args=(node, name, strs[2:], ints[0], ints[1:],
                               self._reply_channel(msg, 1))).start()

    def keep_refusal(self, lines: List[str]) -> Optional[str]:
        """Why these lines are not kept for a sender, or None.  The
        supervisor will send them as itself, so nobody may leave it a message
        that [permissions] guards more closely than NodeKeep, nor one for
        UMM's own services (mtypes below 100)."""
        from .tools.send import _setup_names, parse_message
        if len(lines) > KEEP_LINES or any(len(l) > KEEP_CHARS for l in lines):
            return "too much to keep"
        cfg = self.config()
        _setup_names()
        for line in lines:
            try:
                mt, st = parse_message(line)[:2]
            except Exception as exc:
                return f"{line!r}: {exc}"
            if mt < 100:
                return f"mtype {mt} is one of UMM's own services"
            perms = cfg.permissions
            if cfg.mode == 'restricted' and perms is not None:
                from .core.permissions import RANK
                if RANK[perms.required(mt, st)] > RANK[perms.required(MT_NODES, ST_NODE_KEEP)]:
                    return (f"[permissions] guards {mt},{st} more closely than "
                            f"{MT_NODES},{ST_NODE_KEEP}")
        return None

    def _keep(self, node: str, name: str, lines: List[str], req: int,
              subtypes: List[int], ch: int) -> None:
        try:
            agent = next((a for a in self.config().agents.values()
                          if name.lower() in (a.name.lower(), a.display_name.lower())), None)
            if not node and (agent is None or not self.runs_here(name)):
                return                       # another node's
            why = (f"{name!r} is not an agent on {self.node}" if agent is None
                   else self.keep_refusal(lines))
            if why:
                self._result(req, CODE_REFUSED, why, ch)
                return
            if not self._busy.acquire(timeout=KEEP_WAIT):
                self._result(req, CODE_BUSY, f"{self.node} is busy with another order; try again", ch)
                return
            try:
                code, text = self.run_runumm(
                    ['keep', agent.name]
                    + (['--instead', ','.join(map(str, subtypes))] if subtypes else []) + lines)
                if code == 0 and self.kept:
                    self.kept(agent.display_name)
            finally:
                self._busy.release()
            self._result(req, code, text, ch)
        except Exception as exc:
            logger.warning("Settings for %s not kept: %s", name, exc)
            self._result(req, CODE_REFUSED, f"keep {name}: {exc}", ch)

    def run_runumm(self, args: List[str], timeout: float = RUN_TIMEOUT) -> Tuple[int, str]:
        ctl = Path(self._ctl().__file__).resolve()
        cmd = [self.python, str(ctl), '--config', str(self.conf)]
        local = self._local_path()
        if local:
            cmd += ['--local-conf', str(local)]
        cmd += args
        env = dict(os.environ, NO_COLOR='1')
        try:
            r = subprocess.run(cmd, cwd=str(ctl.parent), env=env,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return CODE_TIMEOUT, f"runumm {' '.join(args)} did not finish in {int(timeout)} s"
        return r.returncode, tail(r.stdout)

    def _result(self, req: int, code: int, text: str, ch: int) -> None:
        self._send(ST_NODE_RESULT, [s(self.node), i(req), i(code), s(text)], ch)

    # -- NodeChanged -----------------------------------------------------------

    def states(self) -> Dict[str, Tuple[str, str, str]]:
        """name -> (state, why, display name) of this node's agents."""
        ctl = self._ctl()
        out = {}
        for a in self.config().agents.values():
            if a.is_router:
                continue
            st = a.state()
            out[a.name] = (st['state'], ctl._exit_text(st.get('exit')), a.display_name)
        return out

    def _watch(self) -> None:
        last: Optional[Dict[str, Tuple[str, str, str]]] = None
        while self._running:
            try:
                now = self.states()
            except Exception as exc:
                logger.debug("Node states not read: %s", exc)
                now = None
            if now is not None:
                for name, (state, why, display) in now.items():
                    # the first look announces what is running already
                    before = last.get(name, (None,))[0] if last is not None else 'stopped'
                    if before != state:
                        # an event to act on, not housekeeping: the app bus
                        self._send(ST_NODE_CHANGED,
                                   [s(self.node), s(name), s(state), s(why), s(display)], 1)
                last = now
            time.sleep(WATCH_EVERY)

    # -- startup messages: is an attach ours? ----------------------------------

    def runs_here(self, name: str) -> bool:
        """Whether an agent called *name* (a display name, as startup
        messages are kept) is running on this machine."""
        low = name.lower()
        for a in self.config().agents.values():
            if low in (a.name.lower(), a.display_name.lower()) and a.status() == 'running':
                return True
        return bool(self.also_here and self.also_here(name))

    def _others_known(self) -> bool:
        with self._others_lock:
            return bool(self._others)

    def accept(self, name: str, proc: str) -> bool:
        """OnAttach.accept: send *name*'s startup messages to this attach?

        Each supervisor looks after its own node: it sends the lines for an
        agent running on its own machine.  The lines are published to the
        agent's mtype, so an agent of the same name on another node, with
        its own mtype, does not get them.  The main supervisor, when no
        other node has answered, also sends to an agent started by hand,
        as before nodes."""
        if self.runs_here(name):
            return True
        if not self.node_only and not self._others_known():
            return True
        time.sleep(1.0)                      # its pid file may lag the attach
        return self.runs_here(name)

    def _on_hello(self, msg) -> None:
        strs, _, _ = fields(msg)
        if strs and not same_node(strs[0], self.node):
            with self._others_lock:
                self._others.add(strs[0].lower())


def tail(text: str, lines: int = RESULT_LINES, chars: int = RESULT_CHARS) -> str:
    keep = [l.rstrip() for l in (text or '').splitlines() if l.strip()][-lines:]
    out = '\n'.join(keep)
    return out[-chars:]


# -- runumm's side -------------------------------------------------------------

def _client(host: str, port: int, name: str):
    from .agent import UMMAgent
    c = UMMAgent(host=host, port=port, process_name=name)
    if not c.connect():
        raise ConnectionError(f"cannot connect to the router at {host}:{port}")
    return c


def router_agents(c, timeout: float = 3.0) -> List[dict]:
    """The router's list of attached agents (name, mtype ...), on client *c*."""
    from .core.messages import MType, UMMSubType
    got: dict = {}
    done = threading.Event()

    def on_list(msg):
        strs, _, objs = fields(msg)
        for text in strs:
            try:
                got.update(json.loads(text))
                break
            except ValueError:
                pass
        if not got and objs and isinstance(objs[0], dict):
            got.update(objs[0])
        done.set()

    c.register(int(MType.UMM), int(UMMSubType.LIST_AGENTS_RESPONSE), on_list,
               dont_send_self=False, channel=SVC)
    time.sleep(0.1)
    c.send(int(MType.UMM), int(UMMSubType.LIST_AGENTS), channel=SVC)
    done.wait(timeout)
    return got.get('agents', [])


def fill_mtypes(report: dict, attached: List[dict]) -> None:
    """Give each running agent in *report* its mtype: the one its node's
    configuration declares (type =), else the router's, when the agents
    attached under that name all have the same one."""
    for a in report.get('agents', []) or []:
        if a.get('state') != 'running' or a.get('mtype'):
            continue
        name = (a.get('display_name') or a.get('name') or '')
        seen = {x.get('mtype') for x in attached if x.get('name') == name and x.get('mtype')}
        if len(seen) == 1:
            a['mtype'] = seen.pop()


def shared_mtypes(reports: List[dict]) -> Dict[int, List[Tuple[str, str]]]:
    """mtype -> [(node, agent)] for each mtype that different agents on more
    than one node have: each gets the messages meant for the other.  The same
    agent (by its name in the configuration) on several machines is not one:
    a viewer, a printer or a speaker on each is started there on purpose.
    Nor are those that expect it (several = yes: cameras, whatever their names).
    The supervisors (mtype 12 on every node) are left out too."""
    by: Dict[int, List[tuple]] = {}
    for rep in reports:
        for a in (rep or {}).get('agents', []) or []:
            if a.get('state') == 'running' and a.get('mtype') and not a.get('supervisor'):
                by.setdefault(int(a['mtype']), []).append(
                    (rep.get('node', '?'), a.get('display_name') or a.get('name'), a.get('name'),
                     bool(a.get('several'))))
    return {m: [(node, shown) for node, shown, *_ in v] for m, v in sorted(by.items())
            if any(x[0] != y[0] and x[2] != y[2] and not (x[3] and y[3]) for x in v for y in v)}


def ask(host: str, port: int, node: str, action: str, name: str = '',
        timeout: float = 5.0) -> Optional[dict]:
    """Send one order to *node* and wait for its answer.

    action 'status' answers {'report': {...}}; start, stop and restart
    answer {'code': int, 'text': str}.  None if the node did not answer."""
    req = new_request()
    got: dict = {}
    done = threading.Event()

    def on_report(msg):
        strs, ints, objs = fields(msg)
        if ints and ints[0] == req and strs and same_node(strs[0], node):
            got['report'] = objs[0] if objs else {}
            done.set()

    def on_result(msg):
        strs, ints, _ = fields(msg)
        if len(ints) >= 2 and ints[0] == req and strs and same_node(strs[0], node):
            got['code'] = ints[1]
            got['text'] = strs[1] if len(strs) > 1 else ''
            done.set()

    c = _client(host, port, f'runumm-node-{action}')
    try:
        if action == 'status':
            for sub in (ST_NODE_REPORT, ST_OLD_NODE_REPORT):
                c.register(MT_NODES, sub, on_report, dont_send_self=False, channel=SVC)
            time.sleep(0.2)
            c.send(MT_NODES, ST_NODE_STATUS, [s(node), i(req)], channel=SVC)
            if done.wait(timeout) and isinstance(got.get('report'), dict):
                fill_mtypes(got['report'], router_agents(c))
        else:
            for sub in (ST_NODE_RESULT, ST_OLD_NODE_RESULT):
                c.register(MT_NODES, sub, on_result, dont_send_self=False, channel=SVC)
            time.sleep(0.2)
            c.send(MT_NODES, SUBTYPE_OF[action], [s(node), s(name), i(req)], channel=SVC)
        done.wait(timeout)
    finally:
        try:
            c.disconnect()
        except Exception:
            pass
    return got or None


def other_releases(found: List[dict], mine: str) -> List[Tuple[str, str]]:
    """(node, release) for each node on another UMM release than *mine*."""
    return [(e['node'], e.get('release') or '?') for e in found
            if (e.get('release') or '') != (mine or '')]


def start_nodes(host: str, port: int, me: str, wait: float = 4.0,
                timeout: float = 150.0) -> List[dict]:
    """Ask every other node that answers to start its default agents
    (NodeStart with no name), all at once; their answers, in name order:
    {'node', 'host', 'release', 'code', 'text'} (code None: no answer)."""
    found = [e for e in discover(host, port, wait=wait)
             if not same_node(e['node'], me)]
    out: List[dict] = []
    lock = threading.Lock()

    def one(e):
        try:
            got = ask(host, port, e['node'], 'start', '', timeout=timeout)
        except Exception as exc:
            got = {'code': None, 'text': str(exc)}
        with lock:
            out.append({'node': e['node'], 'host': e.get('host', ''),
                        'release': e.get('release', ''),
                        'code': (got or {}).get('code'), 'text': (got or {}).get('text', '')})
    threads = [threading.Thread(target=one, args=(e,), daemon=True) for e in found]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout + 5)
    return sorted(out, key=lambda r: r['node'])


def discover(host: str, port: int, wait: float = 2.5) -> List[dict]:
    """Every node that answers a NodeStatus with no node: a list of
    {'node', 'host', 'release', 'report'} in the order they answered."""
    req = new_request()
    nodes: Dict[Tuple[str, str], dict] = {}
    lock = threading.Lock()

    def entry(node: str, host_name: str) -> dict:
        # NodeHello and NodeReport both name the host: two machines that
        # answer with one node name show as two entries
        key = (node.lower(), host_name)
        with lock:
            if key not in nodes:
                nodes[key] = {'node': node, 'host': host_name, 'release': '', 'report': None}
            return nodes[key]

    def on_hello(msg):
        strs, _, _ = fields(msg)
        if strs:
            e = entry(strs[0], strs[2] if len(strs) > 2 else '')
            e['release'] = strs[1] if len(strs) > 1 else ''

    def on_report(msg):
        strs, ints, objs = fields(msg)
        if strs and ints and ints[0] == req:
            rep = objs[0] if objs else {}
            e = entry(strs[0], (rep or {}).get('host', '') if isinstance(rep, dict) else '')
            e['report'] = rep

    c = _client(host, port, 'runumm-nodes')
    try:
        c.register(MT_NODES, ST_NODE_HELLO, on_hello, dont_send_self=False, channel=SVC)
        for sub in (ST_NODE_REPORT, ST_OLD_NODE_REPORT):
            c.register(MT_NODES, sub, on_report, dont_send_self=False, channel=SVC)
        time.sleep(0.2)
        c.send(MT_NODES, ST_NODE_STATUS, [i(req)], channel=SVC)
        time.sleep(wait)
        attached = router_agents(c)
        for e in nodes.values():
            if isinstance(e.get('report'), dict):
                fill_mtypes(e['report'], attached)
    finally:
        try:
            c.disconnect()
        except Exception:
            pass
    return list(nodes.values())
