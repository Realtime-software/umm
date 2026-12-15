"""
tests/test_notify.py - umm_notify: UMM messages on to people

Nothing here reaches a real service: a small SMTP server and a small web
server stand in for the mail account, ntfy and Twilio, and record what they
are sent.

    python3 -m unittest tests.test_notify -v
"""

from __future__ import annotations

import json
import os
import socket
import socketserver
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from umm.core.meta import CHAR_META_TO, CHAR_META_SUBJECT, CHAR_META_TEXT, CHAR_META_VIA  # noqa: E402
from umm.core.tlv import decode_all  # noqa: E402
from umm.modules import notify  # noqa: E402
from umm.types.builtin import StringType, IntType  # noqa: E402

CHAR, INT = StringType(), IntType()


# ── stand-ins for the services ────────────────────────────────────────────────

class SMTPHandler(socketserver.StreamRequestHandler):
    def handle(self):
        def say(line):
            self.wfile.write((line + '\r\n').encode())
        say('220 fake ESMTP')
        data, reading = [], False
        for raw in self.rfile:
            line = raw.decode().rstrip('\r\n')
            if reading:
                if line == '.':
                    reading = False
                    self.server.mails.append('\n'.join(data))
                    data = []
                    say('250 queued')
                else:
                    data.append(line)
                continue
            cmd = line.split(' ')[0].upper()
            if cmd in ('EHLO', 'HELO'):
                say('250 fake')
            elif cmd == 'DATA':
                reading = True
                say('354 go on')
            elif cmd == 'QUIT':
                say('221 bye')
                return
            else:
                say('250 ok')


class RefusedSignInTest(unittest.TestCase):
    """A refused mail sign-in says what usually causes it, and where to read more."""

    def test_says_use_an_app_password(self):
        import smtplib

        class Server:
            def login(self, user, password):
                raise smtplib.SMTPAuthenticationError(535, b'5.7.8 Username and Password not accepted')
        with self.assertRaises(RuntimeError) as cm:
            notify._login(Server(), {'user': 'you@gmail.com', 'password': 'my-own'})
        self.assertIn('refused the sign-in as you@gmail.com (535)', str(cm.exception))
        self.assertIn('app password', str(cm.exception))
        self.assertIn('Manager Guide, 4.4', str(cm.exception))
        notify._login(Server(), {})          # no user: no sign-in at all


class WebHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get('Content-Length', 0))).decode()
        self.server.posts.append({'path': self.path, 'headers': dict(self.headers), 'body': body})
        self.send_response(201)
        self.end_headers()


class FakeAgent:
    def __init__(self):
        self.sent = []

    def send(self, mtype, subtype, tlvs=None, channel=1, **kw):
        fields = {}
        for t in tlvs or []:
            fields.setdefault((t.type_id, t.meta), t.value)
        self.sent.append((subtype, fields))


def message(**fields):
    metas = {'to': CHAR_META_TO, 'subject': CHAR_META_SUBJECT, 'text': CHAR_META_TEXT,
             'via': CHAR_META_VIA}
    tlvs = [CHAR.make_tlv(v, meta=metas[k]) for k, v in fields.items() if k in metas]
    tlvs += fields.get('extra', [])
    return SimpleNamespace(tdata=SimpleNamespace(value=b''.join(t.encode() for t in tlvs)),
                           channel=1, flags=0)


class NotifyTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.smtp = socketserver.ThreadingTCPServer(('127.0.0.1', 0), SMTPHandler)
        cls.smtp.mails = []
        cls.web = ThreadingHTTPServer(('127.0.0.1', 0), WebHandler)
        cls.web.posts = []
        for s in (cls.smtp, cls.web):
            threading.Thread(target=s.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for s in (cls.smtp, cls.web):
            s.shutdown()
            s.server_close()

    def setUp(self):
        self.smtp.mails.clear()
        self.web.posts.clear()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        web = f"http://127.0.0.1:{self.web.server_address[1]}"
        self.conf = Path(tmp.name) / 'notify.local.conf'
        self.conf.write_text(f"""
[email]
smtp     = 127.0.0.1:{self.smtp.server_address[1]}
starttls = no
from     = UMM <umm@example.com>

[ntfy]
server   = {web}

[twilio]
account  = AC123
token    = secret
from     = +441110000000
api      = {web}

[recipient.phil]
email    = phil@example.com
ntfy     = umm-phil-topic
phone    = +447700900123
via      = email, ntfy
per_hour = 2

[recipient.anna]
email    = anna@example.com
""", encoding='utf-8')
        os.chmod(self.conf, 0o600)
        self.agent = FakeAgent()
        self.n = notify.Notifier(self.agent, 22, notify.Settings(self.conf))

    def results(self, count, seconds=5):
        end = time.time() + seconds
        while time.time() < end:
            got = [f for st, f in self.agent.sent if st == notify.ST_RESULT]
            if len(got) >= count:
                return [(f[(8, CHAR_META_TO)].rstrip(b'\0').decode(),
                         f[(8, CHAR_META_VIA)].rstrip(b'\0').decode(),
                         f[(7, 0)] != b'\0\0\0\0',
                         f[(8, CHAR_META_TEXT)].rstrip(b'\0').decode()) for f in got]
            time.sleep(0.05)
        self.fail(f'{count} results expected: {self.agent.sent}')

    def test_settings(self):
        s = notify.Settings(self.conf)
        self.assertEqual(s.recipients['phil']['via'], ['email', 'ntfy'])
        self.assertEqual(s.recipients['phil']['can'], ['email', 'ntfy', 'sms', 'call'])
        self.assertEqual(s.recipients['anna']['via'], ['email'])     # no call unless listed
        self.assertEqual(s.problems, [])
        if sys.platform == 'win32':          # let the Users group read it
            import subprocess
            subprocess.run(['icacls', str(self.conf), '/grant', '*S-1-5-32-545:(R)'],
                           capture_output=True, check=True)
            self.assertIn('icacls', notify.Settings(self.conf).problems[0])
        else:
            os.chmod(self.conf, 0o644)
            self.assertIn('chmod 600', notify.Settings(self.conf).problems[0])

    def test_email_and_ntfy_by_the_usual_ways(self):
        self.n.on_notify(message(to='phil', subject='Radio', text='Australia was mentioned'))
        res = sorted(self.results(2))
        self.assertEqual([(r[1], r[2]) for r in res], [('email', True), ('ntfy', True)])
        self.assertIn('Subject: Radio', self.smtp.mails[0])
        self.assertIn('To: phil@example.com', self.smtp.mails[0])
        self.assertIn('Australia was mentioned', self.smtp.mails[0])
        (post,) = self.web.posts
        self.assertEqual(post['path'], '/umm-phil-topic')
        self.assertEqual(post['headers']['Title'], 'Radio')
        self.assertEqual(post['body'], 'Australia was mentioned')

    def test_text_and_call_through_twilio(self):
        self.n.on_notify(message(to='phil', text='Checkmate', via='sms, call'))
        self.results(2)
        by = {p['path'].rsplit('/', 1)[1]: urllib.parse.parse_qs(p['body']) for p in self.web.posts}
        self.assertEqual(by['Messages.json']['To'], ['+447700900123'])
        self.assertEqual(by['Messages.json']['Body'], ['UMM: Checkmate'])
        self.assertIn('<Say>UMM. Checkmate</Say>', by['Calls.json']['Twiml'][0])
        self.assertTrue(all(p['headers']['Authorization'].startswith('Basic ')
                            for p in self.web.posts))

    def test_only_listed_names(self):
        self.n.on_notify(message(to='stranger@evil.example', text='hi'))
        ((to, via, sent, what),) = self.results(1)
        self.assertFalse(sent)
        self.assertIn('no recipient called', what)
        self.assertEqual(self.smtp.mails, [])

    def test_a_way_they_have_no_address_for(self):
        self.n.on_notify(message(to='anna', text='hi', via='sms'))
        ((_, _, sent, what),) = self.results(1)
        self.assertFalse(sent)
        self.assertIn('cannot be reached by sms', what)

    def test_at_most_per_hour(self):
        for _ in range(3):
            self.n.on_notify(message(to='phil', text='again', via='ntfy'))
            time.sleep(0.2)
        res = self.results(3)
        self.assertEqual([r[2] for r in res].count(True), 2)
        self.assertTrue(any('this hour' in r[3] for r in res if not r[2]))
        self.assertEqual(len(self.web.posts), 2)

    def test_without_text_the_other_fields_are_the_text(self):
        extra = [INT.make_tlv(7, meta=4), CHAR.make_tlv('Australia', meta=1107)]
        self.n.on_notify(message(to='anna', subject='Clip', extra=extra))
        self.results(1)
        self.assertIn('index: 7', self.smtp.mails[0])
        self.assertIn('Australia', self.smtp.mails[0])

    def test_status_shows_names_not_addresses(self):
        self.n.on_status(SimpleNamespace(channel=1, flags=0))
        (st, f), = [x for x in self.agent.sent if x[0] == notify.ST_STATUS_REPLY]
        doc = json.loads(f[(18, 0)].rstrip(b'\0'))
        self.assertEqual(sorted(doc['recipients']), ['anna', 'phil'])
        self.assertNotIn('example.com', json.dumps(doc['recipients']))
        self.assertTrue(doc['services']['sms'])


if __name__ == '__main__':
    unittest.main()
