"""
umm_printer (umm/modules/printer.py), runumm print (umm/tools/print_file.py)
and the PDFs it makes (umm/core/pdf.py).  Nothing here reaches a real
printer: lp, lpstat and cancel are stand-ins in a folder of the test's own.

    python3 -m unittest tests.test_printer -v
"""

import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from umm.agent import UMMAgent                                    # noqa: E402
from umm.core import pdf                                          # noqa: E402
from umm.core.meta import (CHAR_META_HOSTNAME, CHAR_META_PRINTER, CHAR_META_STATUS,  # noqa: E402
                           CHAR_META_SUBJECT, CHAR_META_TEXT, INT_META_COPIES, INT_META_COUNT,
                           INT_META_INDEX, INT_META_SIZE)
from umm.core.tlv import TLV, TLV_RAW                             # noqa: E402
from umm.modules import printer                                   # noqa: E402
from umm.modules.printer import Fields, Printer, _int, _text      # noqa: E402
from umm.tools.print_file import PrintError, Sender               # noqa: E402

LP = r'''#!/bin/sh
# the last word is the file: keep it, and what lp was asked
for f; do :; done
cp "$f" "$FAKE/printed"; printf '%s\n' "$@" > "$FAKE/asked"
[ -e "$FAKE/refuse" ] && { echo "lp: Error - no such thing" >&2; exit 1; }
echo waiting > "$FAKE/state"; echo "request id is Office-7 (1 file(s))"
'''
LPSTAT = r'''#!/bin/sh
s=$(cat "$FAKE/state" 2>/dev/null)
[ -e "$FAKE/slow" ] && sleep 1.1
case "$*" in
  -p) if [ -e "$FAKE/stopped" ]; then
        printf 'printer Office disabled since Mon Dec 21 -\n\tOut of paper\n'
      else echo "printer Office is idle.  enabled since Mon Dec 21"; fi
      echo "printer Labels is idle.  enabled since Mon Dec 21" ;;
  -d) echo "system default destination: Office" ;;
  "-W not-completed -o") [ "$s" = waiting ] && echo "Office-7 pi 1024 Mon Dec 21" ;;
  "-l -W completed -o") [ -n "$s" ] && [ "$s" != waiting ] && \
      printf 'Office-7 pi 1024 Mon Dec 21\n\tStatus: %s\n\tAlerts: %s\n\tqueued for Office\n' \
        "$(cat "$FAKE/status" 2>/dev/null)" "$s" ;;
esac
exit 0
'''
CANCEL = '#!/bin/sh\necho job-canceled-by-user > "$FAKE/state"; echo "$1" > "$FAKE/cancelled"\n'


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def listening(port):
    with socket.socket() as s:
        return s.connect_ex(('127.0.0.1', port)) == 0


def until(what, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if what():
            return True
        time.sleep(0.05)
    return False


def png(w=3, h=2, colour=2, n=3):
    def chunk(tag, body):
        return struct.pack('!I', len(body)) + tag + body + struct.pack('!I', zlib.crc32(tag + body))
    rows = b''.join(b'\x00' + bytes([200, 100, 50, 128][:n]) * w for _ in range(h))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!IIBBBBB', w, h, 8, colour, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows)) + chunk(b'IEND', b''))


class PdfTest(unittest.TestCase):
    def test_kinds(self):
        for data, kind in ((b'%PDF-1.7\n', 'pdf'), (b'\xff\xd8\xff\xe0', 'jpeg'), (png(), 'png'),
                           ('caf\u00e9\n'.encode(), 'text'), (b'PK\x03\x04\x00', ''),
                           (b'%!PS-Adobe-3.0', ''), (b'\xff\x00', '')):
            self.assertEqual(pdf.kind_of(data), kind, data)

    def check(self, data):
        """The table at the end points at every object."""
        self.assertTrue(data.startswith(b'%PDF-1.4') and data.endswith(b'%%EOF\n'))
        at = int(data.rsplit(b'startxref\n', 1)[1].split()[0])
        lines = data[at:].split(b'\n')
        self.assertEqual(lines[0], b'xref')
        for n in range(1, int(lines[1].split()[1])):
            self.assertTrue(data[int(lines[2 + n].split()[0]):].startswith(b'%d 0 obj' % n))

    def test_text(self):
        data = pdf.as_pdf(('Total (net) \\ 5\n' + 'x' * 200 + '\n' + 'line\n' * 100
                           + '\fNew page').encode())
        self.check(data)
        self.assertIn(b"(Total \\(net\\) \\\\ 5) '", data)
        self.assertIn(b'/Count 3', data)             # 103 lines, then the form feed

    def test_pictures(self):
        self.check(pdf.as_pdf(png()))
        clear = pdf.as_pdf(png(colour=6, n=4))       # half clear, on white
        self.check(clear)
        self.assertIn(b'/Colors 3', clear)
        jpeg = (b'\xff\xd8\xff\xe0\x00\x04ab\xff\xc0\x00\x11\x08\x00\x20\x00\x40\x03'
                + b'\x00' * 9 + b'\xff\xd9')
        made = pdf.as_pdf(jpeg)
        self.check(made)
        self.assertIn(b'/Width 64 /Height 32', made)

    def test_what_cannot_be(self):
        for data in (b'PK\x03\x04\x00', b'\xff\xd8\xff', b'\x89PNG\r\n\x1a\n'):
            with self.assertRaises(ValueError):
                pdf.as_pdf(data)


class NameTest(unittest.TestCase):
    def test_file_names(self):
        for title, name in (('Report.pdf', 'Report'), ('../../etc/passwd', '-..-etc-passwd'),
                            ('a:b*c', 'a-b-c'), ('...', 'document'), ('con', '_con')):
            self.assertEqual(printer.file_name(title), name)


class FakeAgent:
    def __init__(self):
        self.sent = []

    def send(self, mtype, subtype, tlvs, channel=1):
        self.sent.append((subtype, Fields(Msg(*tlvs)), channel))

    def states(self):
        return [f.text(CHAR_META_STATUS) for st, f, _ in self.sent if st == printer.ST_JOB_STATE]


class Msg:
    def __init__(self, *tlvs, channel=1):
        self.tdata = TLV(type_id=0, value=b''.join(t.encode() for t in tlvs))
        self.channel = channel


class NoPrinters:
    missing = staticmethod(lambda: '')
    printers = staticmethod(lambda: [])


class ReceiveTest(unittest.TestCase):
    """The agent's side, message by message, with only its PDF printer."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.agent = FakeAgent()
        self.p = Printer(self.agent, 27, 'pi', self.dir, system=NoPrinters())

    def ask(self, *more, host='pi', job=5, size=40, count=20):
        self.p.on_print(Msg(_int(job), _text(host, CHAR_META_HOSTNAME), _int(size, INT_META_SIZE),
                            _int(count, INT_META_COUNT), *more))

    def piece(self, n, data=b'ab', host='pi', job=5):
        self.p.on_piece(Msg(_text(host, CHAR_META_HOSTNAME), _int(job), _int(n, INT_META_INDEX),
                            TLV(type_id=TLV_RAW, value=data)))

    def needs(self):
        return [(f.int(INT_META_INDEX), f.int(INT_META_COUNT))
                for st, f, _ in self.agent.sent if st == printer.ST_NEED]

    def why(self):
        return self.agent.sent[-1][1].text(CHAR_META_TEXT)

    def test_a_document_in_two_batches_out_of_order(self):
        self.ask(_text('My notes', CHAR_META_SUBJECT))
        self.assertTrue(until(lambda: self.needs() == [(0, 16)]))
        for n in reversed(range(16)):
            self.piece(n)
        self.piece(3)                                     # twice: no harm
        self.assertEqual(self.needs(), [(0, 16), (16, 4)])
        for n in range(16, 20):
            self.piece(n)
        self.assertTrue(until(lambda: self.agent.states()[-1:] == ['done']))
        saved = (self.dir / 'My notes.pdf').read_bytes()
        self.assertIn(b"(" + b'ab' * 20 + b") '", saved)

    def test_a_lost_piece_is_asked_for_again(self):
        self.ask()
        self.assertTrue(until(self.needs))
        for n in range(16):
            if n != 7:
                self.piece(n)
        job = self.p.jobs[5]
        self.p.tick()
        self.assertEqual(len(self.needs()), 1)            # not yet
        job.heard = job.asked_at = time.monotonic() - printer.ASK_AGAIN - 1
        self.p.tick()
        self.assertEqual(self.needs()[-1], (7, 13))
        job.heard = time.monotonic() - printer.GIVE_UP - 1
        self.p.tick()
        self.assertEqual(self.agent.states()[-1], 'failed')
        self.assertIn('15 of 20', self.why())

    def test_refused(self):
        for more, words in (
                ((_text('Office', CHAR_META_PRINTER),), 'no printer Office'),
                ((_int(0, INT_META_COPIES),), 'copies'),
                ((_text('all', printer.CHAR_META_SIDES),), 'sides'),
                ((_text('1; rm', printer.CHAR_META_PAGES),), 'pages'),
                ((_text('-o x', printer.CHAR_META_PAPER),), 'paper')):
            self.agent.sent.clear()
            self.p.jobs.clear()
            self.ask(*more)
            self.assertTrue(until(lambda: self.agent.states() == ['failed']), words)
            self.assertIn(words, self.why())
        self.agent.sent.clear()
        self.ask(job=6, size=51 * 1024 * 1024)
        self.assertTrue(until(self.agent.states))
        self.assertIn('too large', self.why())

    def test_more_than_it_said(self):
        self.ask(size=10, count=5)
        self.assertTrue(until(self.needs))
        self.piece(0, b'x' * 11)
        self.assertEqual(self.agent.states()[-1], 'failed')

    def test_only_its_own_machine(self):
        self.ask(host='mac')
        time.sleep(0.2)
        self.assertEqual(self.agent.sent, [])
        self.p.on_print(Msg(_text('hello', CHAR_META_TEXT)))   # which machine?
        self.assertTrue(until(self.agent.states))
        self.assertIn('say which machine', self.why())

    def test_words_and_never_over_a_file(self):
        for job in (1, 2):
            self.p.on_print(Msg(_int(job), _text('PI', CHAR_META_HOSTNAME),
                                _text('Tank', CHAR_META_SUBJECT), _text('75%', CHAR_META_TEXT)))
            self.assertTrue(until(lambda: self.agent.states().count('done') == job))
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ['Tank 2.pdf', 'Tank.pdf'])

    def test_the_same_print_twice_is_one_job(self):
        words = (_int(9), _text('pi', CHAR_META_HOSTNAME), _text('once', CHAR_META_TEXT))
        self.p.on_print(Msg(*words))
        self.assertTrue(until(lambda: self.agent.states() == ['done']))
        self.p.on_print(Msg(*words))
        self.assertTrue(until(lambda: self.agent.states() == ['done', 'done']))
        self.assertEqual(len(list(self.dir.iterdir())), 1)

    def test_capability(self):
        cap = json.loads(printer.capability(27, 'umm_printer').to_json())
        self.assertEqual(cap['what'], 'Printer')


@unittest.skipIf(os.name == 'nt', 'the stand-in printer is a shell script')
class PrintTest(unittest.TestCase):
    """A router, umm_printer as a program with a stand-in lp, and a sender."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = cls.dir = Path(cls.tmp.name)
        (d / 'bin').mkdir()
        for name, text in (('lp', LP), ('lpstat', LPSTAT), ('cancel', CANCEL)):
            (d / 'bin' / name).write_text(text)
            (d / 'bin' / name).chmod(0o755)
        cls.port = free_port()
        cls.env = dict(os.environ, PATH=f"{d / 'bin'}{os.pathsep}{os.environ['PATH']}",
                       FAKE=str(d), UMM_NODE='desk', PYTHONPATH=str(ROOT), UMM_ROUTER='')
        cls.procs = [subprocess.Popen([sys.executable, '-m', *cmd], cwd=ROOT, env=cls.env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                     for cmd in (['umm.router', '--port', str(cls.port)],)]
        assert until(lambda: listening(cls.port))
        cls.procs.append(subprocess.Popen(
            [sys.executable, '-m', 'umm.modules.printer', '--port', str(cls.port),
             '--pdf-folder', str(d / 'saved')], cwd=ROOT, env=cls.env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        cls.agent = UMMAgent(host='127.0.0.1', port=cls.port, process_name='Tester')
        cls.agent.connect()
        cls.sender = Sender(cls.agent)
        threading.Thread(target=cls.agent.run, daemon=True).start()
        assert until(lambda: cls.sender.machines(0.5))

    @classmethod
    def tearDownClass(cls):
        cls.agent.disconnect()
        for p in reversed(cls.procs):
            p.terminate()
            p.wait(10)
        cls.tmp.cleanup()

    def setUp(self):
        for name in ('slow', 'status', 'state', 'stopped', 'refuse', 'printed', 'asked', 'cancelled'):
            if (self.dir / name).exists():
                (self.dir / name).unlink()

    def finish(self, alerts='job-completed-successfully'):
        def when():
            until(lambda: (self.dir / 'state').exists())
            time.sleep(0.3)
            (self.dir / 'state').write_text(alerts)
        threading.Thread(target=when, daemon=True).start()

    def test_the_printers(self):
        (host, doc), = self.sender.machines()
        self.assertEqual(host, 'desk')
        self.assertEqual([(p['name'], p['default']) for p in doc['printers']],
                         [('Office', True), ('Labels', False), ('PDF', False)])
        self.assertEqual(self.sender.choose(), ('desk', 'Office'))
        self.assertEqual(self.sender.choose(printer='lab'), ('desk', 'Labels'))
        with self.assertRaises(PrintError):
            self.sender.choose(host='nowhere')

    def test_a_slow_machine_is_waited_for(self):
        (self.dir / 'slow').touch()          # as lpstat is with no printer set up
        self.assertEqual([h for h, _ in self.sender.machines()], ['desk'])
        self.assertEqual(self.sender.choose('desk', 'Office'), ('desk', 'Office'))

    def test_a_document_on_paper(self):
        data = b'%PDF-1.4\n' + os.urandom(1_500_000)       # 63 pieces
        said = []
        self.finish()
        end = self.sender.send(data, 'Big one', 'desk', 'Office', copies=2, sides='long',
                               pages='1-3', paper='A4', on_state=lambda s, w: said.append(s))
        self.assertEqual(end[0], 'done')
        self.assertEqual(said[0], 'receiving')
        self.assertEqual((self.dir / 'printed').read_bytes(), data)
        asked = (self.dir / 'asked').read_text().split('\n')
        for a, b in (('-d', 'Office'), ('-n', '2'), ('-t', 'Big one'), ('-P', '1-3'),
                     ('-o', 'sides=two-sided-long-edge')):
            self.assertEqual(asked[asked.index(a) + 1], b)
        self.assertFalse(Path(asked[-2]).exists())        # its own copy is gone

    def test_lp_refuses_or_the_job_fails(self):
        (self.dir / 'refuse').touch()
        with self.assertRaisesRegex(PrintError, 'no such thing'):
            self.sender.send(b'hello', 'x', 'desk', 'Office')
        (self.dir / 'refuse').unlink()
        self.finish('job-aborted-by-system')
        with self.assertRaises(PrintError):
            self.sender.send(b'hello', 'x', 'desk', 'Office')

    def test_what_macos_says_of_a_finished_job(self):
        self.finish('processing-to-stop-point')          # printed, all the same
        self.assertEqual(self.sender.send(b'hello', 'x', 'desk', 'Office')[0], 'done')
        (self.dir / 'state').unlink()
        (self.dir / 'status').write_text('Unable to add document to print job.')
        self.finish('processing-to-stop-point')
        with self.assertRaisesRegex(PrintError, 'Unable to add document'):
            self.sender.send(b'hello', 'x', 'desk', 'Office')

    def test_cancelled_from_elsewhere_while_the_printer_is_stopped(self):
        (self.dir / 'stopped').touch()
        why = []

        def on_state(state, text):
            why.append(text)
            if 'Out of paper' in text:
                job = max((j for _h, d in self.sender.machines(host='desk') for j in d['jobs']),
                          key=lambda j: j['at'], default=None)
                if job:
                    self.agent.send(27, printer.ST_CANCEL, [_int(job['job'])])
        end = self.sender.send(b'hello', 'x', 'desk', 'Office', on_state=on_state)
        self.assertEqual(end[0], 'cancelled')
        self.assertTrue(until(lambda: (self.dir / 'cancelled').exists()))

    def runumm(self, *words):
        return subprocess.run(
            [sys.executable, str(ROOT / 'umm_ctl.py'), '--config', str(self.conf), *words],
            cwd=self.dir, env=self.env, capture_output=True, text=True, timeout=60)

    def test_runumm_print(self):
        self.conf = self.dir / 'umm.conf'
        self.conf.write_text(f'[settings]\nport = {self.port}\nlog_dir = {self.dir}/l\n'
                             f'pid_dir = {self.dir}/p\n')
        r = self.runumm('print')
        self.assertIn('Office', r.stdout, r.stderr)
        (self.dir / 'note one.txt').write_text('Hello')
        r = self.runumm('print', '--printer', 'PDF', '--on', 'desk', 'note one.txt')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.dir / 'saved' / 'note one.pdf').exists())
        r = self.runumm('print', 'missing.pdf')
        self.assertEqual(r.returncode, 2)
        (self.dir / 'x.docx').write_bytes(b'PK\x03\x04\x00\x00')
        r = self.runumm('print', 'x.docx', '--printer', 'PDF')
        self.assertEqual(r.returncode, 1)
        self.assertIn('save it as a PDF first', r.stderr)
        self.assertIn('--copies', self.runumm('print', '--help').stdout)


if __name__ == '__main__':
    unittest.main()
