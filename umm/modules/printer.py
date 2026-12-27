"""
umm.modules.printer
===================
umm_printer - prints documents sent to it as messages, on the printers of
the machine it runs on.  Any agent, on any machine that shares the router (or
a bridge), can print there: runumm print, the agent's tab on the console's
Agents page, or a message.

mtype = 27  (Printer)

Receives:
    101  Printers     [Int request]: which printers are there?
    103  Print        Int job (a number of your own; none is fine with text),
                      Char[hostname] the machine, Char[printer] (none: its
                      default), [Char[subject] a title], [Int[copies]],
                      [Char[sides] one, long or short], [Char[pages] "1-3,5"],
                      [Char[paper] "A4"], and either
                        Char[text] the words to print, or
                        Int[size] bytes and Int[count] pieces, to follow
    105  Piece        Char[hostname], Int job, Int[index] from 0, Raw bytes
    107  Cancel       Int job, [Char[hostname]]
Sends:
    102  PrinterList  Int request, Char[hostname], JSON {printers, jobs}
    104  Need         Int job, Char[hostname], Int[index] the first piece it
                      wants now, Int[count] how many
    106  JobState     Int job, Char[hostname], Char[printer], Char[status]
                      receiving, waiting, printing, done, failed or
                      cancelled, Char[text] more about it

The printer asks for the pieces (Need), so a document never arrives faster
than it is taken, a lost piece is asked for again, and nobody sends one to a
printer that is not there.  A Piece starts with Char[hostname] and each agent
subscribes to its own, so the router gives the document to that machine only
(and to whatever listens to everything, such as the parser).

It prints PDF, JPEG and PNG pictures, and plain text.  On macOS, Linux and
the Raspberry Pi it prints with the system's own printing (CUPS: lp, lpstat,
cancel).  Every machine, Windows too, also has a printer called PDF, which
saves the document as a PDF file in ~/umm/Printed.

    runumm start printer
    runumm print report.pdf --on pi
    Send: Printer,Print Char[hostname] "pi" Char[printer] "PDF" Char[text] "Hello"
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..agent import UMMAgent, UMMConnectionError
from ..capability import make_capability, SubtypeSpec, TLVSpec, register_capability_handler
from ..cli import standard_parser, parse_standard, apply_permanent
from ..core import pdf
from ..core.messages import MType, UMMMsg
from ..core.meta import (CHAR_META_HOSTNAME, CHAR_META_PAGES, CHAR_META_PAPER,
                         CHAR_META_PRINTER, CHAR_META_SIDES, CHAR_META_STATUS,
                         CHAR_META_SUBJECT, CHAR_META_TEXT, INT_META_COPIES,
                         INT_META_COUNT, INT_META_INDEX, INT_META_SIZE)
from ..core.tlv import TLV, TLV_INT, TLV_JSON, TLV_RAW, TLV_STRING, decode_all

ST_PRINTERS, ST_PRINTER_LIST = 101, 102
ST_PRINT, ST_NEED, ST_PIECE = 103, 104, 105
ST_JOB_STATE, ST_CANCEL = 106, 107

PIECE = 24_000          # bytes in a Piece: within an older C router's 32 KB message
WINDOW = 16             # pieces asked for at a time
ASK_AGAIN = 5.0         # seconds with no piece before it asks again
GIVE_UP = 60.0          # seconds with no piece before the job fails
KEEP_JOBS = 30          # finished jobs remembered
MAX_JOBS = 20           # jobs arriving or printing at once
MAX_COPIES = 99
PDF_PRINTER = 'PDF'
SIDES = {'one': 'one-sided', 'long': 'two-sided-long-edge', 'short': 'two-sided-short-edge'}
OVER = ('done', 'failed', 'cancelled')
WINDOWS = os.name == 'nt'


def machine_name() -> str:
    """This machine's node name: UMM_NODE (set by runumm), else the host name."""
    node = os.environ.get('UMM_NODE', '').strip()
    if node:
        return node
    from ..nodes import default_node_name
    return default_node_name()


# -- the system's printing (CUPS) ---------------------------------------------

class Cups:
    """macOS, Linux and the Raspberry Pi: lp, lpstat and cancel."""

    def _run(self, *cmd: str, timeout: float = 15) -> Tuple[int, str, str]:
        env = dict(os.environ, LC_ALL='C', LANG='C')
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, errors='replace',
                               timeout=timeout, env=env, stdin=subprocess.DEVNULL)
            return r.returncode, r.stdout, r.stderr.strip()
        except FileNotFoundError:
            return 127, '', f'{cmd[0]} is not installed'
        except (OSError, subprocess.SubprocessError) as exc:
            return 1, '', str(exc)

    def missing(self) -> str:
        if WINDOWS:
            return 'printing on paper from Windows is not possible yet: only PDF'
        if not (shutil.which('lp') and shutil.which('lpstat')):
            return "this machine's printing system is not installed (sudo apt install cups)"
        return ''

    def printers(self) -> List[dict]:
        if self.missing():
            return []
        # together: each can take a second while it looks for network printers
        with ThreadPoolExecutor(3) as pool:
            stats, accepts, default = [r[1] for r in pool.map(
                lambda a: self._run('lpstat', a), ('-p', '-a', '-d'))]
        found = {}
        name = ''
        for line in stats.splitlines():
            m = re.match(r'printer (\S+) (.*)', line)
            if m:
                name, rest = m.groups()
                state = ('stopped' if rest.startswith('disabled') else
                         'printing' if rest.startswith('now printing') else 'ready')
                found[name] = {'name': name, 'state': state, 'why': ''}
            elif name and line[:1].isspace() and not found[name]['why']:
                found[name]['why'] = line.strip()
        for line in accepts.splitlines():
            m = re.match(r'(\S+) not accepting', line)
            if m and m.group(1) in found:
                found[m.group(1)].update(state='stopped', why='not accepting jobs')
        m = re.search(r'destination: (\S+)', default)
        default = m.group(1) if m else (next(iter(found)) if len(found) == 1 else '')
        for p in found.values():
            p['default'] = p['name'] == default
        return list(found.values())

    def submit(self, printer: str, path: str, title: str, copies: int, sides: str,
               pages: str, paper: str) -> str:
        """The system's id for the job; RuntimeError says why not."""
        cmd = ['lp', '-d', printer, '-n', str(copies), '-t', title]
        if sides:
            cmd += ['-o', f'sides={SIDES[sides]}']
        if pages:
            cmd += ['-P', pages]
        if paper:
            cmd += ['-o', f'media={paper}']
        code, out, why = self._run(*cmd, path, timeout=120)
        m = re.search(r'request id is (\S+)', out)
        if code or not m:
            raise RuntimeError(why or out.strip() or 'lp refused it')
        return m.group(1)

    def state(self, system_id: str) -> Tuple[str, str]:
        """(waiting, printing, done, failed or cancelled, more about it)."""
        code, out, why = self._run('lpstat', '-W', 'not-completed', '-o')
        if code:
            return 'waiting', why          # cannot tell just now: ask again later
        if any(line.split()[:1] == [system_id] for line in out.splitlines()):
            printer = system_id.rsplit('-', 1)[0]
            p = next((p for p in self.printers() if p['name'] == printer), None)
            if p and p['state'] == 'stopped':
                return 'waiting', 'the printer is stopped' + (f": {p['why']}" if p['why'] else '')
            return ('printing', p['why']) if p and p['state'] == 'printing' else ('waiting', '')
        _c, out, _e = self._run('lpstat', '-l', '-W', 'completed', '-o')
        about, mine = '', False
        for line in out.splitlines():
            if line[:1].isspace():
                about += line + '\n' if mine else ''
            else:
                mine = line.split()[:1] == [system_id]
        alerts = (re.search(r'Alerts:[ \t]*(.*)', about) or ['', ''])[1]
        status = (re.search(r'Status:[ \t]*(.*)', about) or ['', ''])[1].strip()
        if 'cancel' in alerts:
            return 'cancelled', status or 'cancelled at the printing machine'
        # macOS leaves processing-to-stop-point on jobs that printed too: it is a
        # failure only with a message to say what went wrong
        if 'abort' in alerts or ('processing-to-stop' in alerts and status):
            return 'failed', status or 'the printing system stopped it'
        return 'done', ''

    def cancel(self, system_id: str) -> None:
        self._run('cancel', system_id)


# -- fields -------------------------------------------------------------------

def _int(v: int, meta: int = 0) -> TLV:
    return TLV(type_id=TLV_INT, value=struct.pack('!i', int(v)), meta=meta)


def _text(s: str, meta: int) -> TLV:
    return TLV(type_id=TLV_STRING, value=s.encode('utf-8', 'replace') + b'\x00', meta=meta)


class Fields:
    """A message's fields: f.job, f.text(meta), f.int(meta), f.raw."""

    def __init__(self, msg: UMMMsg) -> None:
        self.job, self.raw = 0, b''
        self._t: Dict[Tuple[int, int], object] = {}
        for t in (decode_all(msg.tdata.value) if msg.tdata.value else []):
            if t.type_id == TLV_INT and len(t.value) >= 4:
                v = struct.unpack('!i', t.value[:4])[0]
                if not t.meta:
                    self.job = self.job or v
                else:
                    self._t.setdefault((TLV_INT, t.meta), v)
            elif t.type_id == TLV_STRING:
                self._t.setdefault((TLV_STRING, t.meta),
                                   t.value.rstrip(b'\x00').decode('utf-8', 'replace'))
            elif t.type_id == TLV_RAW:
                self.raw = bytes(t.value)

    def text(self, meta: int) -> str:
        return str(self._t.get((TLV_STRING, meta), ''))

    def has(self, meta: int) -> bool:
        return (TLV_STRING, meta) in self._t

    def int(self, meta: int, default: int = 0) -> int:
        return int(self._t.get((TLV_INT, meta), default))    # type: ignore[call-overload]


def title_of(text: str) -> str:
    """A title safe to hand on: one line, not too long."""
    return re.sub(r'\s+', ' ', re.sub(r'[\x00-\x1f\x7f]', ' ', text)).strip()[:120] or 'UMM document'


def file_name(title: str) -> str:
    """A title as a file name (no folders, nothing a system refuses)."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '-', title).strip(' .')
    name = re.sub(r'\.(pdf|txt|jpe?g|png)$', '', name, flags=re.I).strip(' .')[:80] or 'document'
    if re.fullmatch(r'(con|prn|aux|nul|com\d|lpt\d)', name.split('.')[0], re.I):
        name = '_' + name
    return name


# -- the jobs -----------------------------------------------------------------

class Job:
    def __init__(self, num: int, printer: str, title: str, copies: int, sides: str,
                 pages: str, paper: str, size: int, count: int, channel: int) -> None:
        self.num, self.printer, self.title = num, printer, title
        self.copies, self.sides, self.pages, self.paper = copies, sides, pages, paper
        self.size, self.count, self.channel = size, count, channel
        self.pieces: Dict[int, bytes] = {}
        self.got = 0                        # bytes so far
        self.asked = 0                      # pieces asked for so far
        self.heard = time.monotonic()       # the last piece
        self.asked_at = self.heard
        self.state, self.why, self.system_id = '', '', ''
        self.at = time.time()

    def info(self) -> dict:
        return {'job': self.num, 'printer': self.printer, 'title': self.title,
                'copies': self.copies, 'state': self.state, 'why': self.why,
                'size': self.size, 'have': len(self.pieces) if self.state == 'receiving' else self.count,
                'count': self.count, 'at': int(self.at)}


class Printer:
    def __init__(self, agent: UMMAgent, mtype: int, host: str, folder: Optional[Path],
                 only: Optional[List[str]] = None, max_mb: int = 50, system=None) -> None:
        self.agent, self.mtype, self.host = agent, mtype, host
        self.folder, self.only, self.max_bytes = folder, only or [], max_mb * 1024 * 1024
        self.system = system or Cups()
        self.poll = 2.0                     # seconds between looks at a printing job
        self.jobs: Dict[int, Job] = {}
        self._lock = threading.RLock()

    # what there is

    def printers(self) -> List[dict]:
        found = [p for p in self.system.printers()
                 if not self.only or p['name'].lower() in [o.lower() for o in self.only]]
        if self.folder:
            found.append({'name': PDF_PRINTER, 'state': 'ready', 'default': not found,
                          'why': f'saves a PDF file in {self.folder}'})
        return found

    def _send(self, subtype: int, tlvs: List[TLV], channel: int) -> None:
        self.agent.send(self.mtype, subtype, tlvs, channel=channel)

    def _say(self, job: Job, state: str, why: str = '') -> None:
        with self._lock:
            if job.state in OVER or (job.state, job.why) == (state, why):
                return
            job.state, job.why = state, why
            if state in OVER:
                job.pieces = {}
        self._tell(job)

    def _tell(self, job: Job) -> None:
        self._send(ST_JOB_STATE, [_int(job.num), _text(self.host, CHAR_META_HOSTNAME),
                                  _text(job.printer, CHAR_META_PRINTER),
                                  _text(job.state, CHAR_META_STATUS),
                                  _text(job.why, CHAR_META_TEXT)], job.channel)

    def _mine(self, f: Fields) -> bool:
        return f.text(CHAR_META_HOSTNAME).strip().lower() == self.host.lower()

    # messages

    def on_printers(self, msg: UMMMsg) -> None:
        f, ch = Fields(msg), getattr(msg, 'channel', 1) or 1
        threading.Thread(target=self._list, args=(f.job, ch), daemon=True).start()

    def _list(self, request: int, ch: int) -> None:
        doc = {'printers': self.printers(), 'note': self.system.missing()}
        with self._lock:
            jobs = sorted(self.jobs.values(), key=lambda j: -j.at)
            doc['jobs'] = [j.info() for j in jobs]
        self._send(ST_PRINTER_LIST, [
            _int(request), _text(self.host, CHAR_META_HOSTNAME),
            TLV(type_id=TLV_JSON, value=json.dumps(doc).encode('utf-8') + b'\x00')], ch)

    def on_print(self, msg: UMMMsg) -> None:
        f, ch = Fields(msg), getattr(msg, 'channel', 1) or 1
        # one that names no machine gets an answer, so nobody waits for nothing
        if f.has(CHAR_META_HOSTNAME) and not self._mine(f):
            return
        threading.Thread(target=self._print, args=(f, ch), daemon=True).start()

    def _print(self, f: Fields, ch: int) -> None:
        words = f.text(CHAR_META_TEXT)
        num = f.job or (random.randint(1, 2 ** 31 - 1) if words else 0)
        with self._lock:
            old = self.jobs.get(num)
        if old and old.state:               # the same Print again (over two bridges, say)
            self._tell(old)
            return
        job = Job(num, f.text(CHAR_META_PRINTER).strip(), title_of(f.text(CHAR_META_SUBJECT)),
                  f.int(INT_META_COPIES, 1), f.text(CHAR_META_SIDES).strip().lower(),
                  f.text(CHAR_META_PAGES).replace(' ', ''), f.text(CHAR_META_PAPER).strip(),
                  f.int(INT_META_SIZE), f.int(INT_META_COUNT), ch)
        why = self._refuse(job, f, words)
        if why:
            self._say(job, 'failed', why)
            self._remember(job)
            return
        with self._lock:
            if num in self.jobs:
                return
            if sum(j.state not in OVER for j in self.jobs.values()) >= MAX_JOBS:
                why = f'{MAX_JOBS} jobs are under way here already: try again later'
            else:
                self.jobs[num] = job
        if why:
            self._say(job, 'failed', why)
            return
        if words:
            data = words.encode('utf-8')
            job.size, job.count, job.pieces = len(data), 1, {0: data}
            self._do(job)
        else:
            self._say(job, 'receiving')
            self._ask(job)

    def _refuse(self, job: Job, f: Fields, words: str) -> str:
        if not f.has(CHAR_META_HOSTNAME):
            return f'say which machine: Char[hostname] "{self.host}" for this one'
        if not job.num:
            return 'a document needs a job number: an Int of your own, first'
        there = self.printers()
        if job.printer:
            hit = next((p for p in there if p['name'].lower() == job.printer.lower()), None)
        else:
            hit = next((p for p in there if p['default']), None)
        if not hit:
            names = ', '.join(p['name'] for p in there) or 'none'
            what = f'no printer {job.printer} here' if job.printer else \
                'no default printer here: name one with Char[printer]'
            return f'{what} (there are: {names})'
        job.printer = hit['name']
        if not 1 <= job.copies <= MAX_COPIES:
            return f'copies must be 1 to {MAX_COPIES}'
        if job.sides and job.sides not in SIDES:
            return 'sides must be one, long or short'
        if job.pages and not re.fullmatch(r'\d{1,5}(-\d{1,5})?(,\d{1,5}(-\d{1,5})?)*', job.pages):
            return 'pages must be like 1-3,5'
        if job.pages and job.printer == PDF_PRINTER:
            return 'the PDF printer saves every page: leave out pages'
        if job.paper and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,40}', job.paper):
            return 'paper must be a name such as A4 or Letter'
        if words:
            return ''
        if not 0 < job.size <= self.max_bytes:
            return ('the document is empty' if job.size == 0 else
                    f'the document is too large: {self.max_bytes // (1024 * 1024)} MB at most')
        if not 0 < job.count <= job.size:
            return 'Int[count] must say how many pieces follow'
        return ''

    def on_piece(self, msg: UMMMsg) -> None:
        f = Fields(msg)
        if not self._mine(f):
            return
        with self._lock:
            job, n = self.jobs.get(f.job), f.int(INT_META_INDEX, -1)
            if not job or job.state != 'receiving' or not 0 <= n < job.count or not f.raw:
                return
            job.heard = time.monotonic()
            if n in job.pieces:
                return
            job.pieces[n] = f.raw
            job.got += len(f.raw)
            too_much = job.got > job.size
            whole = len(job.pieces) == job.count
            batch = not whole and all(i in job.pieces for i in range(job.asked))
        if too_much:
            self._say(job, 'failed', 'more arrived than Int[size] said')
        elif whole:
            threading.Thread(target=self._do, args=(job,), daemon=True).start()
        elif batch:
            self._ask(job)

    def _ask(self, job: Job) -> None:
        """Ask for the next pieces: from the first it lacks."""
        with self._lock:
            first = next((i for i in range(job.count) if i not in job.pieces), None)
            if first is None or job.state != 'receiving':
                return
            n = min(WINDOW, job.count - first)
            job.asked, job.asked_at = first + n, time.monotonic()
        self._send(ST_NEED, [_int(job.num), _text(self.host, CHAR_META_HOSTNAME),
                             _int(first, INT_META_INDEX), _int(n, INT_META_COUNT)], job.channel)

    def tick(self) -> None:
        """Every second: ask again for what has not come, and give up in time."""
        now = time.monotonic()
        with self._lock:
            waiting = [j for j in self.jobs.values() if j.state == 'receiving']
        for job in waiting:
            if now - job.heard > GIVE_UP:
                self._say(job, 'failed', f'only {len(job.pieces)} of {job.count} pieces arrived')
            elif now - max(job.heard, job.asked_at) > ASK_AGAIN:
                self._ask(job)

    def on_cancel(self, msg: UMMMsg) -> None:
        f = Fields(msg)
        if f.has(CHAR_META_HOSTNAME) and not self._mine(f):
            return
        with self._lock:
            job = self.jobs.get(f.job)
        if job and job.state not in OVER:
            system_id = job.system_id
            self._say(job, 'cancelled')
            if system_id:
                threading.Thread(target=self.system.cancel, args=(system_id,), daemon=True).start()

    # printing

    def _do(self, job: Job) -> None:
        with self._lock:
            data = b''.join(job.pieces[i] for i in range(job.count))
        try:
            if len(data) != job.size:
                raise RuntimeError(f'{len(data)} bytes arrived, not the {job.size} it said')
            if not pdf.kind_of(data):
                raise RuntimeError(pdf.NOT_PRINTABLE)
            if job.printer == PDF_PRINTER and self.folder:
                self._save(job, data)
            else:
                self._paper(job, data)
        except (RuntimeError, ValueError, OSError) as exc:
            self._say(job, 'failed', str(exc))
        except Exception as exc:                  # say so, never go quiet
            self._say(job, 'failed', f'{type(exc).__name__}: {exc}')
        self._remember(job)

    def _save(self, job: Job, data: bytes) -> None:
        page = pdf.LETTER if job.paper.lower().endswith('letter') else pdf.A4
        data = pdf.as_pdf(data, page)
        self.folder.mkdir(parents=True, exist_ok=True)
        name, n = file_name(job.title), 1
        while True:
            path = self.folder / (f'{name}.pdf' if n == 1 else f'{name} {n}.pdf')
            try:
                with open(path, 'xb') as f:       # never over a file that is there
                    f.write(data)
                break
            except FileExistsError:
                n += 1
        self._say(job, 'done', f'saved as {path}')

    def _paper(self, job: Job, data: bytes) -> None:
        # a folder only this user can read, gone once the system has its copy
        with tempfile.TemporaryDirectory(prefix='umm-print-') as d:
            path = os.path.join(d, 'document' + pdf.KINDS[pdf.kind_of(data)])
            with open(path, 'wb') as f:
                f.write(data)
            if job.state in OVER:                 # cancelled meanwhile
                return
            job.system_id = self.system.submit(job.printer, path, job.title, job.copies,
                                               job.sides, job.pages, job.paper)
        if job.state in OVER:
            self.system.cancel(job.system_id)
            return
        self._say(job, 'waiting')
        while job.state not in OVER:
            state, why = self.system.state(job.system_id)
            self._say(job, state, why)
            if state in OVER:
                break
            time.sleep(self.poll)

    def _remember(self, job: Job) -> None:
        with self._lock:
            if job.num:
                self.jobs.setdefault(job.num, job)
            over = sorted((j for j in self.jobs.values() if j.state in OVER), key=lambda j: j.at)
            for j in over[:-KEEP_JOBS]:
                del self.jobs[j.num]


# -- capability ---------------------------------------------------------------

def capability(mtype: int, name: str):
    T = TLVSpec
    job = T(2, 'Int', "The job's number.")
    host = T(8, 'Char', 'The machine whose printer it is.', meta=CHAR_META_HOSTNAME)
    return make_capability(
        what='Printer', instance=name, mtype=mtype,
        description="Prints documents sent as messages on this machine's printers, or saves "
                    'them as PDF files.',
        subtypes=[
            SubtypeSpec(ST_PRINTERS, 'Printers', 'Which printers are there?', 'in',
                        input_tlvs=[T(2, 'Int', 'A request id, sent back in the answer.',
                                      required=False)], response_subtype=ST_PRINTER_LIST),
            SubtypeSpec(ST_PRINTER_LIST, 'PrinterList', "A machine's printers and its jobs.",
                        'out', responds_to=ST_PRINTERS, output_tlvs=[
                            T(2, 'Int', 'The request id.'), host,
                            T(18, 'JSON', 'Its printers and jobs.')]),
            SubtypeSpec(ST_PRINT, 'Print', 'Print some text, or a document whose pieces follow.',
                        'in', input_tlvs=[
                T(2, 'Int', 'A job number of your own (none is fine with text).', required=False),
                host,
                T(8, 'Char', "Which printer (none: the machine's default).",
                  meta=CHAR_META_PRINTER, required=False),
                T(8, 'Char', 'A title.', meta=CHAR_META_SUBJECT, required=False),
                T(8, 'Char', 'The words to print, if it is not a document.',
                  meta=CHAR_META_TEXT, required=False),
                T(2, 'Int', 'How many copies.', meta=INT_META_COPIES, required=False,
                  minimum=1, maximum=MAX_COPIES),
                T(8, 'Char', 'One side of the paper, or both, turned on the long or short edge.',
                  meta=CHAR_META_SIDES, required=False, choices=list(SIDES)),
                T(8, 'Char', 'Only these pages, such as 1-3,5.', meta=CHAR_META_PAGES,
                  required=False),
                T(8, 'Char', 'The paper, such as A4.', meta=CHAR_META_PAPER, required=False),
                T(2, 'Int', "A document's size in bytes.", meta=INT_META_SIZE, required=False),
                T(2, 'Int', 'How many pieces it comes in.', meta=INT_META_COUNT, required=False)],
                        response_subtype=ST_JOB_STATE),
            SubtypeSpec(ST_NEED, 'Need', 'Asks for the next pieces of a document.', 'out',
                        output_tlvs=[job, host,
                                     T(2, 'Int', 'The first piece.', meta=INT_META_INDEX),
                                     T(2, 'Int', 'How many.', meta=INT_META_COUNT)]),
            SubtypeSpec(ST_PIECE, 'Piece', 'A piece of a document.', 'in',
                        input_tlvs=[host, job, T(2, 'Int', 'Which, from 0.', meta=INT_META_INDEX),
                                    T(1, 'Raw', f'Its bytes: {PIECE} at most, to pass the C router.')]),
            SubtypeSpec(ST_JOB_STATE, 'JobState', 'How a job is going, each time it changes.',
                        'out', output_tlvs=[
                job, host, T(8, 'Char', 'The printer.', meta=CHAR_META_PRINTER),
                T(8, 'Char', 'receiving, waiting, printing, done, failed or cancelled.',
                  meta=CHAR_META_STATUS),
                T(8, 'Char', 'More about it: why it failed, where a PDF was saved.',
                  meta=CHAR_META_TEXT)]),
            SubtypeSpec(ST_CANCEL, 'Cancel', 'Stop a job.', 'in',
                        input_tlvs=[job, T(8, 'Char', 'The machine whose printer it is.',
                                           meta=CHAR_META_HOSTNAME, required=False)]),
        ])


def main(argv=None) -> None:
    p = standard_parser("umm_printer: prints documents sent as messages on this machine's "
                        'printers, or saves them as PDF files',
                        default_type=int(MType.PRINTER), default_name='umm_printer')
    # what no message can change: which printers, how much, and where files go
    p.add_argument('--only', action='append', default=[], metavar='PRINTER',
                   help='offer only this printer (may be given again); PDF is separate')
    p.add_argument('--max-mb', type=int, default=50, metavar='MB',
                   help='the largest document it takes (default 50)')
    p.add_argument('--pdf-folder', default='~/umm/Printed', metavar='DIR',
                   help='where the PDF printer saves files (default ~/umm/Printed)')
    p.add_argument('--no-pdf', action='store_true', help='offer no PDF printer')
    args = parse_standard(p, argv)
    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type, reconnect=True)
    apply_permanent(agent, args)
    folder = None if args.no_pdf else Path(args.pdf_folder).expanduser()
    printer = Printer(agent, args.type, machine_name(), folder, args.only, args.max_mb)

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    try:
        agent.connect()
    except UMMConnectionError as exc:
        print(f'umm_printer: {exc}', file=sys.stderr)
        sys.exit(1)
    for st, cb in ((ST_PRINTERS, printer.on_printers), (ST_PRINT, printer.on_print),
                   (ST_CANCEL, printer.on_cancel)):
        agent.register(mtype=args.type, subtype=st, callback=cb)
    # only this machine's pieces: another's document never comes here
    agent.register(mtype=args.type, subtype=ST_PIECE, callback=printer.on_piece,
                   match_tlvs=[_text(printer.host, CHAR_META_HOSTNAME)])
    register_capability_handler(agent, capability(args.type, args.name))
    names = ', '.join(x['name'] for x in printer.printers()) or 'no printers'
    note = printer.system.missing()
    print(f'[PRINTER] {args.name} (mtype {args.type}) on {printer.host}: {names}'
          + (f' ({note})' if note else ''), flush=True)

    def ticks() -> None:
        while True:
            time.sleep(1)
            try:
                printer.tick()
            except Exception as exc:
                print(f'[PRINTER] {exc}', flush=True)
    threading.Thread(target=ticks, daemon=True).start()
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
