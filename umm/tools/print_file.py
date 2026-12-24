"""
umm.tools.print_file
====================
Print a file on any machine's printer, by message: what runumm print runs.
umm_printer must be running on the machine with the printer.

    runumm print                              which printers are there?
    runumm print report.pdf                   if there is only one to choose
    runumm print report.pdf --printer HP_8740
    runumm print report.pdf --on pi           pi's default printer
    runumm print notes.txt --on pi --printer PDF     saved as a PDF there

A PDF, a JPEG or PNG picture, or plain text.  --printer takes part of a
name, if only one printer has it.  It waits until the job is done; with
--no-wait, until the printer has the whole document.

From a program:

    from umm.tools.print_file import Sender
    Sender(agent).send(data, title='Report', host='pi', printer='PDF')
"""

from __future__ import annotations

import json
import queue
import random
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from ..agent import UMMAgent, UMMConnectionError
from ..cli import standard_parser, parse_standard, apply_permanent
from ..core import pdf
from ..core.messages import MType
from ..core.meta import (CHAR_META_HOSTNAME, CHAR_META_PAGES, CHAR_META_PAPER,
                         CHAR_META_PRINTER, CHAR_META_SIDES, CHAR_META_STATUS,
                         CHAR_META_SUBJECT, CHAR_META_TEXT, INT_META_COPIES,
                         INT_META_COUNT, INT_META_INDEX, INT_META_SIZE)
from ..core.tlv import TLV, TLV_JSON, TLV_RAW, decode_all
from ..modules.printer import (OVER, PIECE, SIDES, ST_CANCEL, ST_JOB_STATE, ST_NEED, ST_PIECE,
                               ST_PRINT, ST_PRINTERS, ST_PRINTER_LIST, Fields, _int, _text)


class PrintError(Exception):
    """Why a document was not printed."""


class Sender:
    """Finds the printers and sends documents to them, with an agent that is
    connected and running (agent.run() in a thread)."""

    def __init__(self, agent: UMMAgent, mtype: int = int(MType.PRINTER)) -> None:
        self.agent, self.mtype = agent, mtype
        self._lists: 'queue.Queue' = queue.Queue()
        self._news: 'queue.Queue' = queue.Queue()
        for st, cb in ((ST_PRINTER_LIST, self._on_list), (ST_NEED, self._on_news),
                       (ST_JOB_STATE, self._on_news)):
            agent.register(mtype=mtype, subtype=st, callback=cb)

    def _on_list(self, msg) -> None:
        f = Fields(msg)
        for t in decode_all(msg.tdata.value):
            if t.type_id == TLV_JSON:
                try:
                    doc = json.loads(t.value.rstrip(b'\x00').decode('utf-8'))
                except ValueError:
                    return
                self._lists.put((f.job, f.text(CHAR_META_HOSTNAME), doc))

    def _on_news(self, msg) -> None:
        self._news.put((msg.subtype, Fields(msg)))

    def machines(self, wait: float = 6.0, more: float = 2.5, host: str = '') -> List[Tuple[str, dict]]:
        """[(machine, {printers, jobs, note})] of every umm_printer that
        answers: up to `wait` seconds for the first, then `more` for others
        (one with no printer set up can take a second or two); no longer than
        it takes `host` to answer, if one is named."""
        request = random.randint(1, 2 ** 31 - 1)
        self.agent.send(self.mtype, ST_PRINTERS, [_int(request)])
        found, end = {}, time.monotonic() + wait
        while time.monotonic() < end:
            try:
                rid, name, doc = self._lists.get(timeout=max(0.01, end - time.monotonic()))
            except queue.Empty:
                break
            if rid == request:
                if not found:
                    end = min(end, time.monotonic() + more)
                found[name] = doc
                if name.lower() == host.lower():
                    break
        return sorted(found.items())

    def choose(self, host: str = '', printer: str = '') -> Tuple[str, str]:
        """The one printer that is meant, as (machine, printer)."""
        there = self.machines(host=host)
        if not there:
            raise PrintError('no printer agent answered: is umm_printer running on the machine '
                             'with the printer? (runumm start printer)')
        if host:
            there = [(h, d) for h, d in there if h.lower() == host.lower()]
            if not there:
                raise PrintError(f'no printer agent answered on {host}')
        every = [(h, p) for h, d in there for p in d.get('printers', [])]
        if printer:
            want = printer.lower()
            hits = [x for x in every if x[1]['name'].lower() == want] \
                or [x for x in every if want in x[1]['name'].lower()]
        else:
            hits = [x for x in every if x[1].get('default')] if len(there) == 1 else every
        if len(hits) == 1:
            return hits[0][0], hits[0][1]['name']
        if not hits:
            raise PrintError(f'no printer {printer}' if printer else
                             'no default printer: name one with --printer')
        raise PrintError('which printer? ' + ', '.join(f"{p['name']} on {h}" for h, p in hits)
                         + ' (--printer NAME --on MACHINE)')

    def send(self, data: bytes, title: str = '', host: str = '', printer: str = '',
             copies: int = 1, sides: str = '', pages: str = '', paper: str = '',
             wait: bool = True, on_state: Optional[Callable[[str, str], None]] = None,
             on_sent: Optional[Callable[[int, int], None]] = None,
             answer_within: float = 15.0) -> Tuple[str, str]:
        """Print a document; returns its last (state, text).  PrintError if it
        was refused or failed."""
        if not pdf.kind_of(data):
            raise PrintError(pdf.NOT_PRINTABLE)
        if not host or not printer:
            host, printer = self.choose(host, printer)
        job = random.randint(1, 2 ** 31 - 1)
        count = (len(data) + PIECE - 1) // PIECE
        fields = [_int(job), _text(host, CHAR_META_HOSTNAME), _text(printer, CHAR_META_PRINTER),
                  _int(copies, INT_META_COPIES), _int(len(data), INT_META_SIZE),
                  _int(count, INT_META_COUNT)]
        for text, meta in ((title, CHAR_META_SUBJECT), (sides, CHAR_META_SIDES),
                           (pages, CHAR_META_PAGES), (paper, CHAR_META_PAPER)):
            if text:
                fields.append(_text(text, meta))
        self.agent.send(self.mtype, ST_PRINT, fields)
        state, why, sent, heard = '', '', 0, time.monotonic()
        try:
            while True:
                try:
                    subtype, f = self._news.get(timeout=1)
                except queue.Empty:
                    silent = time.monotonic() - heard
                    if (not state and silent > answer_within) or \
                            (state == 'receiving' and silent > 60):
                        raise PrintError(f'{host} stopped answering' if state
                                         else f'the printer agent on {host} did not answer')
                    continue
                if f.job != job:
                    continue
                heard = time.monotonic()
                if subtype == ST_NEED:
                    first = f.int(INT_META_INDEX)
                    last = min(count, first + max(0, f.int(INT_META_COUNT)))
                    for n in range(max(0, first), last):
                        self.agent.send(self.mtype, ST_PIECE, [
                            _text(host, CHAR_META_HOSTNAME), _int(job), _int(n, INT_META_INDEX),
                            TLV(type_id=TLV_RAW, value=data[n * PIECE:(n + 1) * PIECE])])
                    sent = max(sent, last)
                    if on_sent:
                        on_sent(sent, count)
                    continue
                state, why = f.text(CHAR_META_STATUS), f.text(CHAR_META_TEXT)
                if on_state:
                    on_state(state, why)
                if state == 'failed':
                    raise PrintError(why or 'it failed')
                if state in OVER or (not wait and state in ('waiting', 'printing')):
                    return state, why
        except KeyboardInterrupt:
            self.agent.send(self.mtype, ST_CANCEL, [_int(job), _text(host, CHAR_META_HOSTNAME)])
            time.sleep(0.3)
            raise


def show_printers(there: List[Tuple[str, dict]]) -> None:
    for host, doc in there:
        print(f'{host}:')
        for p in doc.get('printers', []):
            print(f"  {p['name']:<32} {p['state']}{' (default)' if p.get('default') else ''}"
                  + (f"  {p['why']}" if p.get('why') else ''))
        if doc.get('note'):
            print(f"  {doc['note']}")
        for j in doc.get('jobs', []):
            if j['state'] not in OVER:
                print(f"    job {j['job']}: {j['title']}, {j['state']} on {j['printer']}")


def main(argv=None) -> int:
    p = standard_parser("Print a file on any machine's printer (runumm print)",
                        default_type=None, default_name='Print')
    p.add_argument('files', nargs='*', metavar='FILE', help='PDF, JPEG, PNG or text files; '
                   'none lists the printers')
    p.add_argument('--printer', default='', metavar='NAME', help='the printer, or part of its name')
    p.add_argument('--on', default='', metavar='MACHINE', help='the machine it is on')
    p.add_argument('--copies', type=int, default=1, metavar='N')
    p.add_argument('--sides', default='', choices=['', *SIDES], metavar='one|long|short',
                   help='one side, or both turned on the long or short edge')
    p.add_argument('--pages', default='', metavar='1-3,5', help='only these pages')
    p.add_argument('--paper', default='', metavar='A4')
    p.add_argument('--title', default='', help="the job's title (default: the file's name)")
    p.add_argument('--no-wait', action='store_true',
                   help='return once the printer has the document')
    args = parse_standard(p, argv)
    files = []
    for name in args.files:
        path = Path(name).expanduser()
        try:
            files.append((path, path.read_bytes()))
        except OSError as exc:
            print(f'print: {name}: {exc.strerror or exc}', file=sys.stderr)
            return 2
    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name)
    apply_permanent(agent, args)
    try:
        agent.connect()
    except UMMConnectionError as exc:
        print(f'print: {exc} (is UMM running?)', file=sys.stderr)
        return 1
    sender = Sender(agent)
    threading.Thread(target=agent.run, daemon=True).start()
    time.sleep(0.3)                     # its subscriptions reach the router
    try:
        if not files:
            there = sender.machines()
            if not there:
                print('No printer agent answered. Start one on the machine with the printer: '
                      'runumm start printer', file=sys.stderr)
                return 1
            show_printers(there)
            return 0
        host, printer = sender.choose(args.on, args.printer)
        bad = 0
        for path, data in files:
            print(f'{path.name}: to {printer} on {host}', flush=True)
            try:
                sender.send(data, args.title or path.name, host, printer, args.copies, args.sides,
                            args.pages, args.paper, not args.no_wait,
                            lambda s, w: print(f'  {s}' + (f': {w}' if w else ''), flush=True))
            except PrintError as exc:
                print(f'print: {path.name}: {exc}', file=sys.stderr)
                bad += 1
        return 1 if bad else 0
    except PrintError as exc:
        print(f'print: {exc}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('\nprint: cancelled', file=sys.stderr)
        return 130
    finally:
        try:
            agent.disconnect()
        except Exception:
            pass


if __name__ == '__main__':
    sys.exit(main())
