"""
umm.modules.cmd_console — umm_cmd_console
=========================================
Run commands on the umm_cmd agents of any machine on the router, and keep
what comes back, for the console's Agents page (its CmdConsole tab).

It finds the umm_cmd agents (a capability query to every agent, then
Allowed, on channel 8, SERVICE, to each umm_cmd mtype), sends Run with a request id of its own and
``| umm_ms`` added to the command, and gathers the replies by request id:
Started, Exit and Error from umm_cmd (mtype 17, or the agent's own), and
the Line and End that umm_ms publishes (mtype 16).  Each reply says which
umm_cmd it came from (``from`` = NAME@NODE), so a command sent to an mtype
that several machines share (a broadcast) shows one block per machine.

It keeps the latest requests and their output while no page is open, and
saves a request's output to a file on request.

Messages (mtype 23 by default; ``--type`` moves it):

    101 Run        in   Int[mtype] the umm_cmd mtype · Char[command] · [Int timeout]
    102 RunResult  out  Int[index] request (0: not sent) · Char[text]
    103 Kill       in   Int[index] request
    104 List       in   (nothing)
    105 Requests   out  JSON {commanders, requests, folder, within}
    106 Changed    out  JSON one request, as it changes
    107 Look       in   (nothing): find the umm_cmd agents again, then Requests
    108 Settings   in   Char[filename] the folder for saved output
    109 Done       out  Bool ok · Char[text]   (Settings, Save, Forget)
    110 Save       in   Int[index] request · [Bool together]
    111 Forget     in   Int[index] request (0: every finished one)

The command is sent as typed, with `` | umm_ms`` added unless it already
names umm_ms.  umm_cmd runs only what its allow-file permits; the patterns
come back with each umm_cmd's AllowedList, for the panel to offer.

Saved output goes in the folder set by Settings (default ``~/umm/Commands``),
which must be inside ``--within`` (default the home folder): a setting on
the command line, in umm.local.conf.  One file per machine, or one for the
whole request (``Bool together``).

Anyone who may send this console a Run may run what the umm_cmd agents
allow: in Restricted mode give ``23,101`` the same permission as ``17,101``.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import signal
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

from ..agent import UMMAgent, UMMConnectionError
from ..capability import (make_capability, register_capability_handler,
                          SubtypeSpec, TLVSpec, ST_CAPABILITY_QUERY, ST_CAPABILITY_RESPONSE)
from ..cli import standard_parser, parse_standard, apply_permanent
from ..core.messages import Channel, MType, UMMMsg, UMMSubType
from ..core.meta import (CHAR_META_COMMAND, CHAR_META_FILENAME, CHAR_META_TEXT,
                         INT_META_INDEX, INT_META_MTYPE)
from ..core.tlv import (TLV, TLV_ATTID, TLV_BOOL, TLV_INT, TLV_STRING, decode_all,
                        split_source_router)

logger = logging.getLogger(__name__)

MT_CMD_CONSOLE = 23
(ST_RUN, ST_RUN_RESULT, ST_KILL, ST_LIST, ST_REQUESTS, ST_CHANGED, ST_LOOK,
 ST_SETTINGS, ST_DONE, ST_SAVE, ST_FORGET) = range(101, 112)

# umm_cmd (on its mtype) and umm_ms (16)
CMD_RUN, CMD_STARTED, CMD_EXIT, CMD_ERROR, CMD_KILL, CMD_ALLOWED, CMD_ALLOWED_LIST = range(101, 108)
MS_LINE, MS_END = 101, 102
TLV_JSON = 18

KEEP_REQUESTS = 50          # requests kept; the oldest finished ones go first
KEEP_LINES = 5000           # lines kept per machine and request
LOOK_WAIT = 1.5             # seconds to gather capability answers
# Agents that come and go and are never a umm_cmd: a command's umm_ms, and
# runumm's own short connections (runumm nodes, status and the like)
PASSING = ('umm_ms', 'runumm-', 'ummctl-', 'umm_ctl-')
CHANGED_EVERY = 0.25        # at most four Changed a second per request
NO_ANSWER = 5.0             # seconds before a request with no answer says so


def _int(v: int, meta: int = 0) -> TLV:
    return TLV(type_id=TLV_INT, value=struct.pack('!i', v), meta=meta)


def _text(s: str, meta: int = 0) -> TLV:
    return TLV(type_id=TLV_STRING, value=s.encode('utf-8', 'replace') + b'\x00', meta=meta)


def _bool(v: bool) -> TLV:
    return TLV(type_id=TLV_BOOL, value=struct.pack('!I', 1 if v else 0))


def _json(d) -> TLV:
    return TLV(type_id=TLV_JSON, value=json.dumps(d).encode('utf-8') + b'\x00')


def payload(msg: UMMMsg):
    """(ints, strings, bools, json texts) in order, a bridged copy's
    source-router left out."""
    tlvs = decode_all(msg.tdata.value) if msg.tdata and msg.tdata.value else []
    tlvs, _ = split_source_router(tlvs)
    ints: List[int] = []
    strs: List[str] = []
    bools: List[bool] = []
    objs: List[str] = []
    for t in tlvs:
        if t.type_id == TLV_INT and len(t.value) >= 4:
            ints.append(struct.unpack('!i', t.value[:4])[0])
        elif t.type_id == TLV_STRING:
            strs.append(t.value.rstrip(b'\x00').decode('utf-8', 'replace'))
        elif t.type_id == TLV_BOOL and t.value:
            bools.append(any(b != 0 for b in t.value))
        elif t.type_id == TLV_JSON:
            objs.append(t.value.rstrip(b'\x00').decode('utf-8', 'replace'))
    return ints, strs, bools, objs


def with_umm_ms(command: str) -> str:
    """The command as sent: '| umm_ms' added unless it already names umm_ms."""
    command = command.strip()
    return command if re.search(r'\bumm_ms\b', command) else command + ' | umm_ms'


def capability(mtype: int, name: str):
    req = TLVSpec(TLV_INT, 'request', "The console's number for a request.", meta=INT_META_INDEX)
    return make_capability(
        what='CommandConsole', instance=name, mtype=mtype,
        description="Runs commands on any machine's umm_cmd and keeps what comes back.",
        subtypes=[
            SubtypeSpec(ST_RUN, 'Run', "Run a command on the umm_cmd agents of an mtype "
                        "('| umm_ms' is added).", 'in',
                        input_tlvs=[TLVSpec(TLV_INT, 'mtype', "The umm_cmd's mtype (17).",
                                            meta=INT_META_MTYPE),
                                    TLVSpec(TLV_STRING, 'command', 'The command line.',
                                            meta=CHAR_META_COMMAND),
                                    TLVSpec(TLV_INT, 'timeout', 'Seconds; 0 = none.',
                                            required=False)],
                        response_subtype=ST_RUN_RESULT),
            SubtypeSpec(ST_RUN_RESULT, 'RunResult', 'The request number, or 0 and why not.',
                        'out', responds_to=ST_RUN,
                        output_tlvs=[req, TLVSpec(TLV_STRING, 'text', 'What happened.',
                                                  meta=CHAR_META_TEXT)]),
            SubtypeSpec(ST_KILL, 'Kill', 'Stop a request still running, on every machine.',
                        'in', input_tlvs=[req]),
            SubtypeSpec(ST_LIST, 'List', 'Ask for the umm_cmd agents and the requests.', 'in',
                        response_subtype=ST_REQUESTS),
            SubtypeSpec(ST_REQUESTS, 'Requests', 'The umm_cmd agents and the requests.', 'out',
                        responds_to=ST_LIST,
                        output_tlvs=[TLVSpec(TLV_JSON, 'requests',
                                             '{commanders, requests, folder, within}')]),
            SubtypeSpec(ST_CHANGED, 'Changed', 'One request, as it changes.', 'out',
                        output_tlvs=[TLVSpec(TLV_JSON, 'request', 'The request.')]),
            SubtypeSpec(ST_LOOK, 'Look', 'Find the umm_cmd agents again.', 'in',
                        response_subtype=ST_REQUESTS),
            SubtypeSpec(ST_SETTINGS, 'Settings', 'The folder for saved output.', 'in',
                        input_tlvs=[TLVSpec(TLV_STRING, 'folder', 'Inside --within; ~ is the '
                                            'home folder.', meta=CHAR_META_FILENAME)],
                        response_subtype=ST_DONE),
            SubtypeSpec(ST_DONE, 'Done', 'Whether Settings, Save or Forget worked.', 'out',
                        output_tlvs=[TLVSpec(TLV_BOOL, 'ok', 'It worked.'),
                                     TLVSpec(TLV_STRING, 'text', 'What happened.',
                                             meta=CHAR_META_TEXT)]),
            SubtypeSpec(ST_SAVE, 'Save', "Save a request's output in the folder.", 'in',
                        input_tlvs=[req, TLVSpec(TLV_BOOL, 'together',
                                                 'One file, not one per machine.',
                                                 required=False)],
                        response_subtype=ST_DONE),
            SubtypeSpec(ST_FORGET, 'Forget', 'Drop a request (0: every finished one).', 'in',
                        input_tlvs=[req], response_subtype=ST_DONE),
        ],
        author='Philip Braham',
    )


class Console:
    """The requests and the umm_cmd agents, kept while no page is open."""

    def __init__(self, agent: UMMAgent, mtype: int, within: Path,
                 folder: Optional[Path] = None) -> None:
        self.agent = agent
        self.mtype = mtype
        self.within = within
        self.folder = folder or (Path.home() / 'umm' / 'Commands')
        self.lock = threading.RLock()
        self.commanders: Dict[str, dict] = {}       # from -> AllowedList, attach id
        self.cmd_mtypes: set = set()                # umm_cmd mtypes subscribed to
        self.requests: Dict[int, dict] = {}         # console number -> request
        self.by_rid: Dict[int, int] = {}            # umm_cmd request id -> number
        self.counter = 0
        self._changed_at: Dict[int, float] = {}
        self._pending: set = set()
        self._looking = False
        self._found: set = set()

    # ── the umm_cmd agents ───────────────────────────────────────────────────

    def start(self) -> None:
        a = self.agent
        for st, cb in ((ST_RUN, self.on_run), (ST_KILL, self.on_kill),
                       (ST_LIST, self.on_list), (ST_LOOK, self.on_look),
                       (ST_SETTINGS, self.on_settings), (ST_SAVE, self.on_save),
                       (ST_FORGET, self.on_forget)):
            a.register(self.mtype, st, cb)
        a.register(int(MType.MS), MS_LINE, self.on_line)
        a.register(int(MType.MS), MS_END, self.on_end)
        a.register(int(MType.UMM), ST_CAPABILITY_RESPONSE, self.on_capability,
                   channel=int(Channel.META), dont_send_self=False)
        a.register(int(MType.UMM), int(UMMSubType.AGENT_ATTACHED), self.on_attached)
        a.register(int(MType.UMM), int(UMMSubType.AGENT_DETACHED), self.on_detached)
        self.watch_cmd(int(MType.CMD))
        self.look()

    def watch_cmd(self, mtype: int) -> None:
        """Hear the replies of the umm_cmd agents on this mtype."""
        with self.lock:
            if mtype in self.cmd_mtypes:
                return
            self.cmd_mtypes.add(mtype)
        a = self.agent
        a.register(mtype, CMD_STARTED, self.on_started)
        a.register(mtype, CMD_EXIT, self.on_exit)
        a.register(mtype, CMD_ERROR, self.on_error)
        # asked on SERVICE (housekeeping, hidden in the console's log), so
        # answered there; an older umm_cmd answers on the app bus
        for ch in (int(Channel.SERVICE), int(Channel.APP)):
            a.register(mtype, CMD_ALLOWED_LIST, self.on_allowed_list, channel=ch)

    def look(self) -> None:
        """Ask every agent what it is (a capability query with no mtype);
        each umm_cmd mtype found is then asked Allowed."""
        with self.lock:
            if self._looking:
                return
            self._looking, self._found = True, set()
        self.agent.send(int(MType.UMM), ST_CAPABILITY_QUERY, [])

        def done():
            time.sleep(LOOK_WAIT)
            with self.lock:
                self._looking = False
                found = set(self._found) | {int(MType.CMD)}
                for f, c in list(self.commanders.items()):
                    if c['mtype'] not in found:
                        del self.commanders[f]       # no umm_cmd answers on that mtype now
            for m in sorted(found):
                self.watch_cmd(m)
                self.ask_allowed(m)
            time.sleep(1.0)
            self.publish_all()
        threading.Thread(target=done, daemon=True).start()

    def ask_allowed(self, mtype: int) -> None:
        self.agent.send(mtype, CMD_ALLOWED, [_int(0)], channel=int(Channel.SERVICE))

    def on_capability(self, msg: UMMMsg) -> None:
        if not self._looking:
            return
        _, strs, _, _ = payload(msg)
        for text in strs:
            try:
                cap = json.loads(text)
            except ValueError:
                continue
            if cap.get('what') == 'CommandRunner' and isinstance(cap.get('mtype'), int):
                with self.lock:
                    self._found.add(cap['mtype'])

    def on_allowed_list(self, msg: UMMMsg) -> None:
        _, _, _, objs = payload(msg)
        if not objs:
            return
        try:
            d = json.loads(objs[0])
        except ValueError:
            return
        d['attach'] = msg.origin.id
        with self.lock:
            new = d.get('from') not in self.commanders
            self.commanders[d.get('from') or f"attach {msg.origin.id}"] = d
        if new:
            self.publish_all()

    def on_attached(self, msg: UMMMsg) -> None:
        # a umm_cmd restarting on a known mtype: ask again shortly (not for
        # each umm_ms that a command starts, nor for runumm's own short
        # visits, such as the Manager's runumm nodes every few seconds)
        _, strs, _, _ = payload(msg)
        if any(s.startswith(PASSING) for s in strs):
            return

        def later():
            time.sleep(1.0)
            with self.lock:
                mtypes = sorted(self.cmd_mtypes)
            for m in mtypes:
                self.ask_allowed(m)
        threading.Thread(target=later, daemon=True).start()

    def on_detached(self, msg: UMMMsg) -> None:
        aid = None
        for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
            if t.type_id == TLV_ATTID and len(t.value) >= 8:
                aid = struct.unpack('!II', t.value[:8])[1]
        if aid is None:
            return
        with self.lock:
            gone = [f for f, c in self.commanders.items() if c.get('attach') == aid]
            for f in gone:
                del self.commanders[f]
        if gone:
            self.publish_all()

    # ── requests ─────────────────────────────────────────────────────────────

    def reply(self, subtype: int, tlvs: List[TLV]) -> None:
        self.agent.send(self.mtype, subtype, tlvs)

    def run(self, mtype: int, command: str, timeout: Optional[int] = None) -> int:
        """Send a command; returns the console's number for it."""
        line = with_umm_ms(command)
        with self.lock:
            self.counter += 1
            number = self.counter
            rid = random.randint(1, 2**31 - 1)
            while rid in self.by_rid:
                rid = random.randint(1, 2**31 - 1)
            self.by_rid[rid] = number
            self.requests[number] = {
                'id': number, 'rid': rid, 'command': command.strip(), 'sent': line,
                'mtype': mtype, 'time': time.time(), 'sources': {}, 'note': ''}
            self._trim()
        self.watch_cmd(mtype)
        tlvs = [_int(rid), _text(line)]
        if timeout is not None:
            tlvs.append(_int(timeout))
        self.agent.send(mtype, CMD_RUN, tlvs)
        logger.info("request %d: %r to mtype %d", number, line, mtype)

        def check():
            time.sleep(NO_ANSWER)
            with self.lock:
                r = self.requests.get(number)
                if r is not None and not r['sources']:
                    r['note'] = (f'no umm_cmd answered on mtype {mtype} in {NO_ANSWER:.0f} s: '
                                 f'is one running there (Look again), and may this console '
                                 f'send it Run?')
            self.changed(number, now=True)
        threading.Thread(target=check, daemon=True).start()
        self.changed(number, now=True)
        return number

    def _trim(self) -> None:
        if len(self.requests) <= KEEP_REQUESTS:
            return
        for n in sorted(self.requests):
            if len(self.requests) <= KEEP_REQUESTS:
                break
            if not self.running(self.requests[n]):
                self.forget(n)

    @staticmethod
    def running(r: dict) -> bool:
        return any(s['state'] == 'running' for s in r['sources'].values())

    def forget(self, number: int) -> None:
        r = self.requests.pop(number, None)
        if r is not None:
            self.by_rid.pop(r['rid'], None)

    def source(self, msg: UMMMsg, ints: List[int], strs: List[str], after: int) -> Optional[dict]:
        """The request and its block for the machine a reply came from; strs[after:]
        holds the reply's 'from', if it has one."""
        if not ints:
            return None
        with self.lock:
            number = self.by_rid.get(ints[0])
            r = self.requests.get(number) if number else None
            if r is None:
                return None
            name = strs[after] if len(strs) > after else f"attach {msg.origin.id}"
            s = r['sources'].get(name)
            if s is None:
                s = r['sources'][name] = {'from': name, 'state': 'running', 'pid': None,
                                          'exit': None, 'error': '', 'stderr': '',
                                          'lines': [], 'count': 0, 'dropped': 0,
                                          'ended': False}
                r['note'] = ''
            return s

    def on_started(self, msg: UMMMsg) -> None:
        ints, strs, _, _ = payload(msg)
        s = self.source(msg, ints, strs, 0)
        if s is not None:
            with self.lock:
                s['pid'] = ints[1] if len(ints) > 1 else None
            self.changed(self.by_rid.get(ints[0]))

    def on_exit(self, msg: UMMMsg) -> None:
        ints, strs, _, _ = payload(msg)
        s = self.source(msg, ints, strs, 1)
        if s is not None:
            with self.lock:
                s['exit'] = ints[1] if len(ints) > 1 else None
                s['stderr'] = strs[0] if strs else ''
                s['state'] = 'done'
            self.changed(self.by_rid.get(ints[0]), now=True)

    def on_error(self, msg: UMMMsg) -> None:
        ints, strs, _, _ = payload(msg)
        s = self.source(msg, ints, strs, 1)
        if s is not None:
            with self.lock:
                s['error'] = strs[0] if strs else 'error'
                # a timeout is followed by Exit; a refusal is the end
                if not s['error'].startswith('timed out'):
                    s['state'] = 'error'
            self.changed(self.by_rid.get(ints[0]), now=True)

    def on_line(self, msg: UMMMsg) -> None:
        ints, strs, _, _ = payload(msg)
        s = self.source(msg, ints, strs, 1)
        if s is None:
            return
        with self.lock:
            s['lines'].append(strs[0] if strs else '')
            s['count'] += 1
            if len(s['lines']) > KEEP_LINES:
                drop = len(s['lines']) - KEEP_LINES
                del s['lines'][:drop]
                s['dropped'] += drop
        self.changed(self.by_rid.get(ints[0]))

    def on_end(self, msg: UMMMsg) -> None:
        ints, strs, _, _ = payload(msg)
        s = self.source(msg, ints, strs, 0)
        if s is not None:
            with self.lock:
                s['ended'] = True
            self.changed(self.by_rid.get(ints[0]))

    # ── telling the page ─────────────────────────────────────────────────────

    def view(self, r: dict) -> dict:
        out = {k: v for k, v in r.items() if k != 'sources'}
        out['running'] = self.running(r)
        out['sources'] = [dict(s, lines=list(s['lines'])) for _, s in sorted(r['sources'].items())]
        return out

    def changed(self, number: Optional[int], now: bool = False) -> None:
        """Publish Changed for a request: at once, or at most CHANGED_EVERY."""
        if not number:
            return
        with self.lock:
            last = self._changed_at.get(number, 0.0)
            wait = 0.0 if now else max(0.0, last + CHANGED_EVERY - time.time())
            if wait > 0:
                if number not in self._pending:
                    self._pending.add(number)
                    threading.Timer(wait, self._changed_later, args=(number,)).start()
                return
            self._changed_at[number] = time.time()
            r = self.requests.get(number)
            body = self.view(r) if r else None
        if body is not None:
            self.reply(ST_CHANGED, [_json(body)])

    def _changed_later(self, number: int) -> None:
        with self.lock:
            self._pending.discard(number)
        self.changed(number, now=True)

    def state(self) -> dict:
        with self.lock:
            return {'commanders': sorted(({k: v for k, v in c.items() if k != 'attach'}
                                          for c in self.commanders.values()),
                                         key=lambda c: (c.get('mtype', 0), c.get('from', ''))),
                    'requests': [self.view(self.requests[n]) for n in sorted(self.requests)],
                    'folder': str(self.folder), 'within': str(self.within)}

    def publish_all(self) -> None:
        self.reply(ST_REQUESTS, [_json(self.state())])

    def done(self, ok: bool, text: str) -> None:
        self.reply(ST_DONE, [_bool(ok), _text(text, CHAR_META_TEXT)])

    # ── handlers ─────────────────────────────────────────────────────────────

    def on_run(self, msg: UMMMsg) -> None:
        ints, strs, _, _ = payload(msg)
        if not ints or not strs or not strs[0].strip():
            self.reply(ST_RUN_RESULT, [_int(0, INT_META_INDEX),
                                       _text('Run needs Int[mtype] and Char[command]',
                                             CHAR_META_TEXT)])
            return
        mtype = ints[0]
        if mtype in (self.mtype, int(MType.MS)) or mtype < 1:
            self.reply(ST_RUN_RESULT, [_int(0, INT_META_INDEX),
                                       _text(f'{mtype} is not a umm_cmd mtype', CHAR_META_TEXT)])
            return
        number = self.run(mtype, strs[0], ints[1] if len(ints) > 1 else None)
        self.reply(ST_RUN_RESULT, [_int(number, INT_META_INDEX),
                                   _text(f'request {number} sent to mtype {mtype}',
                                         CHAR_META_TEXT)])

    def on_kill(self, msg: UMMMsg) -> None:
        ints, _, _, _ = payload(msg)
        with self.lock:
            r = self.requests.get(ints[0]) if ints else None
            if r is None:
                return
            rid, mtype = r['rid'], r['mtype']
        self.agent.send(mtype, CMD_KILL, [_int(rid)])

    def on_list(self, msg: UMMMsg) -> None:
        self.publish_all()

    def on_look(self, msg: UMMMsg) -> None:
        self.look()

    def set_folder(self, text: str) -> str:
        """Where saved output goes, from the next save on; it must be inside
        --within.  Returns what is wrong, or ''."""
        text = text.strip()
        if not text:
            return 'Settings needs a folder'
        p = Path(os.path.expanduser(text))
        if not p.is_absolute():
            p = Path.home() / p
        p = p.resolve()
        if p != self.within and self.within not in p.parents:
            return (f'{text} is not inside {self.within}: the console may only save inside '
                    f'that (--within on its command line, in umm.local.conf)')
        self.folder = p
        return ''

    def on_settings(self, msg: UMMMsg) -> None:
        _, strs, _, _ = payload(msg)
        why = self.set_folder(strs[0] if strs else '')
        self.done(not why, why or f'saving in {self.folder}')
        if not why:
            self.publish_all()

    def save(self, number: int, together: bool) -> List[Path]:
        with self.lock:
            r = self.requests.get(number)
            if r is None:
                raise ValueError(f'no request {number}')
            r = self.view(r)
        if self.folder != self.within and self.within not in self.folder.parents:
            raise ValueError(f'{self.folder} is not inside {self.within}')
        self.folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime('%Y-%m-%d_%H.%M.%S', time.localtime(r['time']))
        word = re.sub(r'[^A-Za-z0-9._-]+', '-', r['command'])[:40].strip('-') or 'command'

        def block(s: dict) -> List[str]:
            head = [f"# {s['from']}: " + (f"exit {s['exit']}" if s['exit'] is not None
                                           else s['error'] or s['state'])]
            if s['dropped']:
                head.append(f"# ({s['dropped']} earlier lines not kept)")
            out = head + s['lines']
            if s['stderr'].strip():
                out += ['# standard error (the end):'] + s['stderr'].rstrip().splitlines()
            return out

        top = [f"# {r['sent']}", f"# mtype {r['mtype']}, "
               + time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(r['time']))]
        files: List[Path] = []
        if together or not r['sources']:
            lines = list(top)
            for s in r['sources']:
                lines += [''] + block(s)
            files.append(self._write(f"{stamp}-{word}.txt", lines))
        else:
            for s in r['sources']:
                who = re.sub(r'[^A-Za-z0-9._@-]+', '-', s['from'])
                files.append(self._write(f"{stamp}-{word}-{who}.txt", top + [''] + block(s)))
        return files

    def _write(self, name: str, lines: List[str]) -> Path:
        path = self.folder / name
        n = 1
        while path.exists():
            path = self.folder / f"{Path(name).stem}_{n}.txt"
            n += 1
        path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        return path

    def on_save(self, msg: UMMMsg) -> None:
        ints, _, bools, _ = payload(msg)
        try:
            files = self.save(ints[0] if ints else 0, bool(bools and bools[0]))
        except (OSError, ValueError) as exc:
            self.done(False, f'not saved: {exc}')
            return
        self.done(True, 'saved ' + ', '.join(str(f) for f in files))

    def on_forget(self, msg: UMMMsg) -> None:
        ints, _, _, _ = payload(msg)
        number = ints[0] if ints else 0
        with self.lock:
            if number:
                if number not in self.requests:
                    self.done(False, f'no request {number}')
                    return
                self.forget(number)
            else:
                for n in [n for n, r in self.requests.items() if not self.running(r)]:
                    self.forget(n)
        self.done(True, 'forgotten')
        self.publish_all()


def main(argv=None) -> int:
    p = standard_parser("umm_cmd_console: run commands on any machine's umm_cmd and keep "
                        "what comes back", default_type=MT_CMD_CONSOLE,
                        default_name='umm_cmd_console')
    p.add_argument('--within', metavar='DIR', default=str(Path.home()),
                   help='Saved output may only go inside this folder (default: the home '
                        'folder); the folder itself is set by message (Settings)')
    args = parse_standard(p, argv)
    logger.setLevel(logging.INFO)
    within = Path(os.path.expanduser(args.within)).resolve()
    if not within.is_dir():
        p.error(f'--within: no such folder: {args.within}')

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type, reconnect=True)
    apply_permanent(agent, args)
    console = Console(agent, args.type, within)

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    try:
        agent.connect()
    except UMMConnectionError as exc:
        print(f"umm_cmd_console: {exc}", file=sys.stderr)
        return 1
    register_capability_handler(agent, capability(args.type, args.name))
    console.start()
    logger.info("umm_cmd_console ready on mtype %d; saving in %s", args.type, console.folder)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass
    return 0


def _main() -> None:
    sys.exit(main())


if __name__ == '__main__':
    _main()
