"""
umm.modules.notify
==================
umm_notify - sends UMM messages on to people: as an email, a phone
notification (ntfy), a text message or a phone call (Twilio).

mtype = 22  (Notify)

Receives:
    101  Notify        Char[to] who (a name, or several: "phil, anna"),
                       [Char[subject]], [Char[text]],
                       [Char[via] - only these ways: "email, ntfy, sms, call"]
    103  Status        -            - the answer is StatusReply
Sends:
    102  NotifyResult  Char[to], Char[via], Bool sent, Char[text] what happened
    104  StatusReply   JSON: who can be notified, and how; what was sent lately

    runumm start notify
    Send: Notify,Notify Char[to] "phil" Char[subject] "Hello" Char[text] "From UMM"

Without Char[text], the message's other fields are the text, so a relay rule
can turn any message into a notification with no code:

    Relay,RelayRequest Msg{Clip,ClipMatch} Msg{Notify,Notify Char[to] "phil"
                                               Char[subject] "Heard on the radio"}

Who can be notified, and how to reach them, is NOT set by message.  It is in
a file on this machine (notify.local.conf, or --config FILE), with the mail
password and the service keys: a message anyone may send must not be able to
add an address, or any agent on the bus could use your mail account to write
to strangers.  A Notify can only reach a name listed there.

    [email]                       # your own mail account, over SMTP
    smtp     = smtp.gmail.com:587
    user     = you@gmail.com
    password = the app password
    from     = UMM <you@gmail.com>

    [ntfy]                        # phone notifications: https://ntfy.sh
    server   = https://ntfy.sh    # (the default)
    token    =                    # only for a protected topic

    [twilio]                      # texts and calls: https://www.twilio.com
    account  = AC...
    token    = ...
    from     = +441234567890

    [recipient.phil]
    email    = phil@example.com
    ntfy     = umm-phil-k3x9      # a topic only you know: ntfy topics are public
    phone    = +447700900123
    via      = email, ntfy        # the ways a Notify uses unless it says (call only if listed)
    per_hour = 10                 # at most this many a hour (default 10)

Each recipient gets at most per_hour notifications an hour, however many
Notify messages arrive, so a chatty rule cannot send a hundred texts.
"""

from __future__ import annotations

import base64
import collections
import configparser
import json
import os
import signal
import smtplib
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from typing import Dict, List, Optional

from ..agent import UMMAgent, reply_channel
from ..capability import make_capability, SubtypeSpec, TLVSpec, register_capability_handler
from ..cli import standard_parser, parse_standard, apply_permanent
from ..core.messages import MType
from ..core.meta import CHAR_META_TO, CHAR_META_SUBJECT, CHAR_META_TEXT, CHAR_META_VIA, meta_registry
from ..core.registry import registry
from ..core.tlv import decode_all, TLV, TLV_STRING
from ..types.builtin import StringType, BoolType, JsonType

ST_NOTIFY, ST_RESULT, ST_STATUS, ST_STATUS_REPLY = 101, 102, 103, 104
CHANNELS = ('email', 'ntfy', 'sms', 'call')
ADDRESS = {'email': 'email', 'ntfy': 'ntfy', 'sms': 'phone', 'call': 'phone'}
SMS_MAX, CALL_MAX = 1500, 900          # characters: a long text, about a minute spoken
UMM_ROOT = Path(__file__).resolve().parents[2]

CHAR, BOOL, JSONT = StringType(), BoolType(), JsonType()


def capability(mtype: int, name: str):
    T = TLVSpec
    return make_capability(
        what='Notify', instance=name, mtype=mtype,
        description='Sends messages on to people: email, phone notifications (ntfy), '
                    'texts and calls (Twilio). Only the names in its settings file can be '
                    'notified, each at most a set number of times an hour.',
        subtypes=[
            SubtypeSpec(ST_NOTIFY, 'Notify', 'Tell someone. Without Char[text], the '
                        'message\'s other fields are the text.', 'in', input_tlvs=[
                            T(8, 'Char', 'Who: a name from the settings file, or several '
                                         'with commas.', meta=CHAR_META_TO),
                            T(8, 'Char', 'Subject (email) or title (notification).',
                              meta=CHAR_META_SUBJECT, required=False),
                            T(8, 'Char', 'What to say.', meta=CHAR_META_TEXT, required=False),
                            T(8, 'Char', 'Only these ways, with commas (default: the '
                                         'recipient\'s own).', meta=CHAR_META_VIA,
                              required=False, choices=['email', 'ntfy', 'sms', 'call',
                                                       'email, ntfy'])],
                        response_subtype=ST_RESULT),
            SubtypeSpec(ST_RESULT, 'NotifyResult', 'One delivery: who, how, whether it '
                        'went, and what happened.', 'out', responds_to=ST_NOTIFY,
                        output_tlvs=[T(8, 'Char', 'Who.', meta=CHAR_META_TO),
                                     T(8, 'Char', 'How.', meta=CHAR_META_VIA),
                                     T(7, 'Bool', 'Sent.'),
                                     T(8, 'Char', 'What happened.', meta=CHAR_META_TEXT)]),
            SubtypeSpec(ST_STATUS, 'Status', 'Ask who can be notified, and how.', 'in',
                        response_subtype=ST_STATUS_REPLY),
            SubtypeSpec(ST_STATUS_REPLY, 'StatusReply', 'JSON: the recipients (names and '
                        'ways, not addresses), the services set up, and recent results.',
                        'out', responds_to=ST_STATUS,
                        output_tlvs=[T(18, 'JSON', 'Status.')]),
        ],
        gui_panel='notify')


# ── settings ──────────────────────────────────────────────────────────────────

class Settings:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.cp = configparser.ConfigParser(interpolation=None)
        self.problems: List[str] = []
        if path.exists():
            self.cp.read(path, encoding='utf-8')
            from ..core.private import others_can, fix_hint
            try:
                readable = (path.stat().st_mode & 0o077 if os.name == 'posix'
                            else others_can(path))
            except OSError:
                readable = False
            if readable:
                self.problems.append(f"{path.name} can be read by other users: it holds "
                                     f"passwords, so run  {fix_hint(path)}")
        else:
            self.problems.append(f"no settings file {path}: copy notify.conf.example to it, "
                                 f"or open {path.name} on the UMM Manager's Files page")
        self.recipients: Dict[str, dict] = {}
        for sec in self.cp.sections():
            if sec.lower().startswith('recipient.'):
                name = sec.split('.', 1)[1].strip().lower()
                s = self.cp[sec]
                r = {k: s.get(k, '').strip() for k in ('email', 'ntfy', 'phone')}
                has = [c for c in CHANNELS if r[ADDRESS[c]] and self.service(c)]
                via = [v.strip().lower() for v in s.get('via', '').split(',') if v.strip()]
                r['via'] = [v for v in via if v in has] if via else [c for c in has if c != 'call']
                r['can'] = has
                try:
                    r['per_hour'] = max(1, int(s.get('per_hour', '10')))
                except ValueError:
                    r['per_hour'] = 10
                self.recipients[name] = r

    def section(self, name: str):
        return self.cp[name] if self.cp.has_section(name) else None

    def service(self, channel: str) -> bool:
        """Whether this channel's service is set up."""
        if channel == 'email':
            e = self.section('email')
            return bool(e and e.get('smtp') and e.get('from', e.get('user')))
        if channel == 'ntfy':
            return True                          # ntfy.sh needs no account
        t = self.section('twilio')
        return bool(t and t.get('account') and t.get('token') and t.get('from'))


# ── delivery ──────────────────────────────────────────────────────────────────

def _login(s, cfg) -> None:
    """Sign in to the mail server, if a user is set; a refused sign-in says
    what usually causes it."""
    if not cfg.get('user'):
        return
    try:
        s.login(cfg['user'], cfg.get('password', ''))
    except smtplib.SMTPAuthenticationError as exc:
        raise RuntimeError(f"the mail server refused the sign-in as {cfg['user']} ({exc.smtp_code}): "
                           "use an app password, not your normal one (UMM Manager Guide, 4.4, "
                           "Email and app passwords)") from None


def send_email(cfg, to: str, subject: str, text: str) -> str:
    host, _, port = cfg['smtp'].partition(':')
    port = int(port or 587)
    msg = EmailMessage()
    msg['From'] = cfg.get('from', cfg.get('user'))
    msg['To'] = to
    msg['Subject'] = subject
    msg.set_content(text)
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=20, context=ssl.create_default_context()) as s:
            _login(s, cfg)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=20) as s:
            if cfg.get('starttls', 'yes').lower() not in ('no', 'false', '0'):
                s.starttls(context=ssl.create_default_context())
            _login(s, cfg)
            s.send_message(msg)
    return f"emailed {to}"


def _post(url: str, data: bytes, headers: dict) -> int:
    req = urllib.request.Request(url, data=data, headers=headers, method='POST')
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status


def send_ntfy(cfg, topic: str, subject: str, text: str) -> str:
    server = (cfg.get('server') if cfg else None) or 'https://ntfy.sh'
    headers = {'Title': subject.encode('ascii', 'replace').decode(),
               'User-Agent': 'UMM-notify/1.0'}
    if cfg and cfg.get('token'):
        headers['Authorization'] = f"Bearer {cfg['token']}"
    _post(f"{server.rstrip('/')}/{urllib.parse.quote(topic)}", text.encode('utf-8'), headers)
    return f"notified topic {topic}"


def _twilio(cfg, what: str, fields: dict) -> None:
    api = cfg.get('api', 'https://api.twilio.com').rstrip('/')
    auth = base64.b64encode(f"{cfg['account']}:{cfg['token']}".encode()).decode()
    _post(f"{api}/2010-04-01/Accounts/{cfg['account']}/{what}.json",
          urllib.parse.urlencode(fields).encode(),
          {'Authorization': f'Basic {auth}',
           'Content-Type': 'application/x-www-form-urlencoded', 'User-Agent': 'UMM-notify/1.0'})


def send_sms(cfg, phone: str, subject: str, text: str) -> str:
    body = (f"{subject}: {text}" if subject else text)[:SMS_MAX]
    _twilio(cfg, 'Messages', {'To': phone, 'From': cfg['from'], 'Body': body})
    return f"texted {phone}"


def send_call(cfg, phone: str, subject: str, text: str) -> str:
    from xml.sax.saxutils import escape
    words = escape((f"{subject}. {text}" if subject else text)[:CALL_MAX])
    _twilio(cfg, 'Calls', {'To': phone, 'From': cfg['from'],
                           'Twiml': f'<Response><Say>{words}</Say></Response>'})
    return f"rang {phone}"


SENDERS = {'email': send_email, 'ntfy': send_ntfy, 'sms': send_sms, 'call': send_call}
SERVICE = {'email': 'email', 'ntfy': 'ntfy', 'sms': 'twilio', 'call': 'twilio'}


# ── the agent ─────────────────────────────────────────────────────────────────

def describe(tlvs) -> str:
    """A message's fields as words, for a Notify with no Char[text]."""
    parts = []
    for t in tlvs:
        if t.type_id == TLV_STRING and t.meta in (CHAR_META_TO, CHAR_META_SUBJECT, CHAR_META_VIA):
            continue
        h = registry.get_by_id(t.type_id)
        if h is None or h.TYPE_NAME in ('Raw', 'Msg'):
            continue
        try:
            value = h.unpack(t.value)
        except Exception:
            continue
        name = meta_registry.name(t.type_id, t.meta) if t.meta else None
        text = value if isinstance(value, str) else h.to_text(value)
        parts.append(f"{name}: {text}" if name else str(text))
    return '\n'.join(parts) or '(no details)'


class Notifier:
    def __init__(self, agent: UMMAgent, mtype: int, settings: Settings) -> None:
        self.agent, self.mtype, self.settings = agent, mtype, settings
        self.sent: Dict[str, collections.deque] = collections.defaultdict(collections.deque)
        self.recent = collections.deque(maxlen=20)
        self.lock = threading.Lock()

    def result(self, to: str, via: str, ok: bool, text: str, channel: int = 1) -> None:
        print(f"[NOTIFY] {to} by {via}: {'sent' if ok else 'not sent'} - {text}", flush=True)
        self.recent.append({'time': time.strftime('%H:%M:%S'), 'to': to, 'via': via,
                            'sent': ok, 'what': text})
        try:
            self.agent.send(mtype=self.mtype, subtype=ST_RESULT, channel=channel, tlvs=[
                CHAR.make_tlv(to, meta=CHAR_META_TO), CHAR.make_tlv(via, meta=CHAR_META_VIA),
                BOOL.make_tlv(ok), CHAR.make_tlv(text, meta=CHAR_META_TEXT)])
        except Exception as exc:
            print(f"[NOTIFY] send failed: {exc}", flush=True)

    def allowed(self, name: str, per_hour: int) -> bool:
        now = time.time()
        with self.lock:
            q = self.sent[name]
            while q and now - q[0] > 3600:
                q.popleft()
            if len(q) >= per_hour:
                return False
            q.append(now)
            return True

    def on_notify(self, msg) -> None:
        tlvs = decode_all(msg.tdata.value) if msg.tdata.value else []
        field = {}
        for t in tlvs:
            if t.type_id == TLV_STRING and t.meta and t.meta not in field:
                field[t.meta] = CHAR.unpack(t.value)
        names = [n.strip().lower() for n in field.get(CHAR_META_TO, '').split(',') if n.strip()]
        subject = field.get(CHAR_META_SUBJECT, '').strip() or 'UMM'
        text = field.get(CHAR_META_TEXT, '').strip() or describe(tlvs)
        only = [v.strip().lower() for v in field.get(CHAR_META_VIA, '').split(',') if v.strip()]
        channel = reply_channel(msg, 1)
        if not names:
            self.result('', '', False, 'Notify needs Char[to]: who to tell', channel)
            return
        for name in names:
            threading.Thread(target=self.deliver, args=(name, subject, text, only, channel),
                             daemon=True).start()

    def deliver(self, name: str, subject: str, text: str, only: List[str], channel: int) -> None:
        r = self.settings.recipients.get(name)
        if r is None:
            self.result(name, '', False, f"no recipient called {name} in "
                                         f"{self.settings.path.name}", channel)
            return
        ways = [v for v in only if v in r['can']] if only else r['via']
        if not ways:
            want = ', '.join(only) if only else 'any way'
            self.result(name, ','.join(only), False,
                        f"{name} cannot be reached by {want}: give an address (and set up "
                        f"its service) in {self.settings.path.name}", channel)
            return
        if not self.allowed(name, r['per_hour']):
            self.result(name, ','.join(ways), False,
                        f"not sent: {name} has had {r['per_hour']} this hour (per_hour)", channel)
            return
        for via in ways:
            try:
                done = SENDERS[via](self.settings.section(SERVICE[via]), r[ADDRESS[via]],
                                    subject, text)
                self.result(name, via, True, done, channel)
            except Exception as exc:
                self.result(name, via, False, f"failed: {exc}", channel)

    def on_status(self, msg) -> None:
        doc = {'settings': str(self.settings.path),
               'problems': self.settings.problems,
               'services': {c: self.settings.service(c) for c in CHANNELS},
               'recipients': {n: {'via': r['via'], 'can': r['can'], 'per_hour': r['per_hour'],
                                  'this_hour': len(self.sent.get(n, ()))}
                              for n, r in sorted(self.settings.recipients.items())},
               'recent': list(self.recent)}
        self.agent.send(mtype=self.mtype, subtype=ST_STATUS_REPLY, channel=reply_channel(msg, 1),
                        tlvs=[JSONT.make_tlv(json.dumps(doc))])


def main(argv=None) -> None:
    p = standard_parser('umm_notify: UMM messages on to people as email, phone '
                        'notifications, texts and calls',
                        default_type=int(MType.NOTIFY), default_name='umm_notify')
    p.add_argument('--config', metavar='FILE', default=str(UMM_ROOT / 'notify.local.conf'),
                   help='the settings file: recipients, mail account, service keys '
                        '(default notify.local.conf)')
    args = parse_standard(p, argv)
    from umm.tools.certs import use_certificates
    use_certificates()
    settings = Settings(Path(args.config))
    for problem in settings.problems:
        print(f"[NOTIFY] {problem}", flush=True)

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    notifier = Notifier(agent, args.type, settings)

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, capability(args.type, args.name))
    agent.register(mtype=args.type, subtype=ST_NOTIFY, callback=notifier.on_notify)
    agent.register(mtype=args.type, subtype=ST_STATUS, callback=notifier.on_status)
    names = ', '.join(f"{n} ({', '.join(r['via']) or 'no way set up'})"
                      for n, r in sorted(settings.recipients.items())) or 'nobody yet'
    print(f"[NOTIFY] {args.name} (mtype {args.type}): ready; can notify {names}", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
