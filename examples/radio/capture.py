"""
examples/radio/capture.py
=========================
Radio Capture Agent - listens to an internet radio station (or plays a file)
and publishes it as AudioChunk messages, a few seconds each.  What it listens
to is set by messages, so it can be changed while it runs: from the console's
agents page, the send tool, or a line in [startup.radio-capture] in umm.conf.

mtype = 5500  (Radio)

Receives:
    102  Listen         Int[index] station, Char[url] source,
                        [Int[duration-ms] chunk length, default 10000],
                        [Bool[loop] - play a file again when it ends]
    103  Stop           Int[index] station
    104  CaptureStatus  [Int[index] station] - the answer is CaptureState
    106  Search         [Char[text]] a station's name, [Char[country]] a country's
                        name or code (AU) - neither: the most listened-to stations;
                        the answer is SearchResults
Sends:
    101  AudioChunk     Int[index] station, Int[seq], UTime[start], Int[duration-ms],
                        Int[bitrate], Char[codec], Char[title], Raw[audio]
    105  CaptureState   Int[index] station, Char[state], Char[url], Char[title],
                        Char[station-name], Int[seq] last chunk, Int[duration-ms]
                        - on every change, and in answer to CaptureStatus
    107  SearchResults  JSON: the stations found that it can play

    python3 -m examples.radio.capture
    Send: Radio,Listen Int[index] 1 Char[url] "http://host/stream.mp3"
    Send: Radio,Listen Int[index] 2 Char[url] "http://other/stream.mp3"
    Send: Radio,Stop Int[index] 2

The source is an MP3 or AAC (ADTS) stream: an Icecast or Shoutcast URL, or a
.m3u or .pls playlist that points to one.  A local file, played at its own
speed, is taken only from the folder given with --files: Listen is a message
anyone may send, so the agent must not read whatever file it is told to.
HLS streams (.m3u8) are not handled.

Search looks stations up in the Radio Browser directory (radio-browser.info,
a free, community-run list of stations) by name, by country, or both, and
answers with the ones it can play, most listened-to first: MP3 or AAC, not
HLS, and working when the directory last checked.  With neither, it lists
the most listened-to stations of all.  The search goes to that service;
--directory names another server.

One agent captures any number of stations at once, each on a thread of its
own: Int[index] is the station number its chunks carry.  A Listen for a new
number starts another station beside the others, one for a number already
playing changes that station, and Stop ends one (or, without Int[index],
all of them).  CaptureStatus is answered with a CaptureState per station.

Each chunk is a whole number of the stream's own frames, cut where one frame
ends and the next begins, so the chunks played in order are the stream itself:
nothing is decoded or re-encoded.  UTime[start] is when the chunk's first
sound went out: the source's start time plus the length of everything before
it, so the times run on without gaps or drift.  A new Listen starts the
chunk numbers again from 1.
"""

from __future__ import annotations

import re
import signal
import sys
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

import json

from umm.agent import UMMAgent, reply_channel
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.capability import register_capability_handler
from umm.core.meta import INT_META_INDEX, CHAR_META_URL, CHAR_META_TEXT
from umm.types.builtin import BoolType, JsonType
from examples.radio.common import (MT_RADIO, AUDIO_CHUNK, LISTEN, STOP, CAPTURE_STATUS,
                                   CAPTURE_STATE, SEARCH, SEARCH_RESULTS, META_DURATION, META_LOOP, META_SEQ,
                                   META_STATE, META_TITLE, META_STATION_NAME, META_COUNTRY, INT, CHAR,
                                   FrameSplitter, chunk_tlvs, capability, fields)

USER_AGENT = 'UMM-radio-example/1.0'
DEFAULT_CHUNK = 10.0
DIRECTORY = 'https://all.api.radio-browser.info'
PLAYABLE = {'MP3', 'AAC', 'AAC+'}
BOOL, JSON = BoolType(), JsonType()


def search(directory: str, name: str = '', limit: int = 30, country: str = '') -> list:
    """Stations whose name contains *name*, in *country* (a name or a
    two-letter code), from a Radio Browser server: only those the capture
    agent can play, most listened-to first.  With neither, the most
    listened-to stations of all."""
    import urllib.parse
    q = {'limit': 200, 'hidebroken': 'true', 'order': 'clickcount', 'reverse': 'true'}
    if name:
        q['name'] = name
    country = country.strip()
    if len(country) == 2 and country.isalpha():
        q['countrycode'] = country.upper()
    elif country:
        q['country'] = country
    query = urllib.parse.urlencode(q)
    req = urllib.request.Request(f"{directory.rstrip('/')}/json/stations/search?{query}",
                                 headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as resp:
        found = json.loads(resp.read().decode('utf-8', 'replace'))
    out, seen = [], set()
    for s in found:
        url = (s.get('url_resolved') or s.get('url') or '').strip()
        codec = (s.get('codec') or '').upper()
        if (s.get('hls') or codec not in PLAYABLE or not url.startswith(('http://', 'https://'))
                or url.lower().split('?')[0].endswith('.m3u8') or url in seen):
            continue
        seen.add(url)
        out.append({'name': (s.get('name') or '').strip(), 'url': url, 'codec': codec,
                    'bitrate': s.get('bitrate') or 0, 'country': s.get('country') or '',
                    'countrycode': s.get('countrycode') or '',
                    'language': s.get('language') or '', 'homepage': s.get('homepage') or ''})
        if len(out) >= limit:
            break
    return out


class SourceError(Exception):
    """A source that cannot be played: say why, and do not retry."""


def resolve(url: str) -> str:
    """Follow a .m3u or .pls playlist to the stream it names."""
    low = url.lower().split('?')[0]
    if not (low.endswith('.m3u') or low.endswith('.pls') or low.endswith('.m3u8')):
        return url
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    text = urllib.request.urlopen(req, timeout=15).read(65536).decode('utf-8', 'replace')
    if '#EXT-X-' in text:
        raise SourceError('HLS (.m3u8) streams are not handled: use the station\'s '
                          'Icecast or Shoutcast URL')
    for line in text.splitlines():
        line = line.strip()
        if line.lower().startswith('file') and '=' in line:
            line = line.split('=', 1)[1].strip()
        if line.startswith('http'):
            return line
    raise SourceError(f'no stream URL in the playlist {url}')


class Session:
    """One Listen: a source, read on a thread of its own until it is stopped."""

    def __init__(self, cap: 'Capture', station: int, url: str, chunk: float, loop: bool) -> None:
        self.cap, self.station = cap, station
        self.url, self.chunk, self.loop = url, chunk, loop
        self.stopping = threading.Event()
        self.seq = 0
        self.title = ''
        self.name = ''
        self.t0 = None              # wall time of the source's first sound
        self.position = 0.0         # seconds of audio published so far
        self.is_file = not url.startswith(('http://', 'https://'))
        self.thread = threading.Thread(target=self.run, daemon=True)

    def say(self, text: str) -> None:
        print(f"[CAPTURE {self.station}] {text}", flush=True)

    # ── reading ───────────────────────────────────────────────────────────────

    def blocks(self):
        """Audio bytes from the source, with ICY metadata taken out."""
        if self.is_file:
            with open(self.cap.file_path(self.url), 'rb') as f:
                while not self.stopping.is_set():
                    block = f.read(16384)
                    if not block:
                        return
                    yield block
            return
        req = urllib.request.Request(resolve(self.url), headers={'User-Agent': USER_AGENT,
                                                                 'Icy-MetaData': '1'})
        resp = urllib.request.urlopen(req, timeout=20)
        try:
            metaint = int(resp.headers.get('icy-metaint') or 0)
            self.name = (resp.headers.get('icy-name') or '').strip()
            if self.name:
                self.say(f"station: {self.name}")
            self.cap.state(self, 'listening')
            while not self.stopping.is_set():
                block = resp.read(metaint or 16384)
                if not block:
                    return
                yield block
                if not metaint:
                    continue
                n = resp.read(1)
                if not n:
                    return
                meta = resp.read(n[0] * 16)
                m = re.search(rb"StreamTitle='(.*?)';", meta)
                if m:
                    title = m.group(1).decode('utf-8', 'replace').strip()
                    if title != self.title:
                        self.title = title
                        self.say(f"now playing: {title}")
                        self.cap.state(self, 'listening')
        finally:
            resp.close()

    # ── chunking ──────────────────────────────────────────────────────────────

    def publish(self, frames, duration: float, codec: str) -> None:
        audio = b''.join(frames)
        start = self.t0 + self.position
        self.position += duration
        if self.is_file:
            wait = start + duration - time.time()        # a file goes out at its own pace
            if wait > 0 and self.stopping.wait(wait):
                return
        if self.stopping.is_set():
            return
        self.seq += 1
        kbps = int(round(len(audio) * 8 / duration / 1000)) if duration else 0
        try:
            self.cap.agent.send(mtype=self.cap.mtype, subtype=AUDIO_CHUNK, tlvs=chunk_tlvs(
                self.station, self.seq, start, int(round(duration * 1000)),
                kbps, codec, self.title, audio))
        except Exception as exc:
            self.say(f"send failed: {exc}")
            return
        if not self.cap.quiet:
            self.say(f"chunk {self.seq}: {duration:.1f} s, {len(audio) // 1024} KB, "
                     f"{codec} {kbps} kbit/s")

    def run_once(self) -> None:
        splitter = FrameSplitter()
        frames, duration, codec = [], 0.0, None
        if self.is_file:
            self.cap.state(self, 'listening')
        for block in self.blocks():
            for frame, dur, kind in splitter.feed(block):
                if self.t0 is None:
                    self.t0 = time.time()
                if codec and kind != codec:                # the source changed format
                    self.publish(frames, duration, codec)
                    frames, duration = [], 0.0
                codec = kind
                frames.append(frame)
                duration += dur
                if duration >= self.chunk:
                    self.publish(frames, duration, codec)
                    frames, duration = [], 0.0
            if self.stopping.is_set():
                return
        if frames:
            self.publish(frames, duration, codec)
        if self.seq == 0 and not self.stopping.is_set():
            raise SourceError('no MP3 or AAC audio in it')

    def run(self) -> None:
        while not self.stopping.is_set():
            try:
                self.run_once()
            except SourceError as exc:
                self.say(f"cannot play {self.url}: {exc}")
                self.cap.state(self, f'failed: {exc}')
                return
            except Exception as exc:
                if self.stopping.is_set():
                    return
                self.say(f"source failed: {exc}")
                if self.is_file:
                    self.cap.state(self, f'failed: {exc}')
                    return
            if self.stopping.is_set():
                return
            if self.is_file and not self.loop:
                self.say(f"end of {self.url}")
                self.cap.state(self, 'ended')
                return
            if not self.is_file:
                self.cap.state(self, 'reconnecting')
                self.say("reconnecting in 5 s")
                if self.stopping.wait(5):
                    return
                # a gap in a live stream: start the clock again from now
                self.t0, self.position = None, 0.0


class Capture:
    """The agent: any number of stations, each with the source Listen gave it."""

    def __init__(self, agent: UMMAgent, mtype: int, files: Path = None,
                 quiet: bool = False, directory: str = DIRECTORY) -> None:
        self.agent, self.mtype = agent, mtype
        self.files, self.quiet, self.directory = files, quiet, directory
        self.sessions = {}            # station -> Session (None once stopped)
        self.states = {}              # station -> its last state
        self.lock = threading.Lock()

    def file_path(self, url: str) -> Path:
        """A local file Listen may play: only inside --files."""
        if self.files is None:
            raise SourceError('local files are not allowed: start the agent with --files '
                              'DIR to play files from that folder')
        path = (self.files / url.replace('file://', '', 1)).resolve()
        if self.files not in path.parents:
            raise SourceError(f'only files in {self.files} may be played')
        if not path.is_file():
            raise SourceError(f'no such file in {self.files}: {url}')
        return path

    def state(self, session, text: str) -> None:
        """Publish a station's CaptureState: from its current session only."""
        with self.lock:
            if self.sessions.get(session.station) is not session:
                return                       # an old session, already replaced
            self.states[session.station] = text
        self.send_state(session.station)

    def send_state(self, station: int) -> None:
        s = self.sessions.get(station)
        tlvs = [INT.make_tlv(station, meta=INT_META_INDEX),
                CHAR.make_tlv(self.states.get(station, 'stopped'), meta=META_STATE),
                CHAR.make_tlv(s.url if s else '', meta=CHAR_META_URL),
                CHAR.make_tlv(s.title if s else '', meta=META_TITLE),
                CHAR.make_tlv(s.name if s else '', meta=META_STATION_NAME),
                INT.make_tlv(s.seq if s else 0, meta=META_SEQ),
                INT.make_tlv(int((s.chunk if s else DEFAULT_CHUNK) * 1000), meta=META_DURATION)]
        try:
            self.agent.send(mtype=self.mtype, subtype=CAPTURE_STATE, tlvs=tlvs)
        except Exception as exc:
            print(f"[CAPTURE {station}] send failed: {exc}", flush=True)

    def listen(self, station: int, url: str, chunk: float = DEFAULT_CHUNK,
               loop: bool = False) -> None:
        self.stop(station, quiet=True)
        session = Session(self, station, url.strip(), max(1.0, min(chunk, 60.0)), loop)
        with self.lock:
            self.sessions[station] = session
            self.states[station] = 'connecting'
        print(f"[CAPTURE {station}] listening to {session.url}, "
              f"{session.chunk:g} s chunks", flush=True)
        self.send_state(station)
        session.thread.start()

    def stop(self, station: int = None, quiet: bool = False) -> None:
        """Stop one station, or (station None) every one."""
        with self.lock:
            which = list(self.sessions) if station is None else [station]
            old = []
            for st in which:
                if self.sessions.get(st) is not None:
                    old.append(self.sessions[st])
                    self.sessions[st] = None
                    self.states[st] = 'stopped'
        for session in old:
            session.stopping.set()
            if not quiet:
                print(f"[CAPTURE {session.station}] stopped", flush=True)
                self.send_state(session.station)

    def playing(self):
        return sorted(st for st, s in self.sessions.items() if s is not None)

    # ── messages ──────────────────────────────────────────────────────────────

    def on_listen(self, msg) -> None:
        f = fields(msg)
        url = f.get(('Char', CHAR_META_URL)) or ''
        station = f.get(('Int', INT_META_INDEX), 1)
        if not url.strip():
            print(f"[CAPTURE {station}] Listen needs Char[url]", flush=True)
            return
        chunk = f.get(('Int', META_DURATION))
        self.listen(station, url, chunk / 1000 if chunk else DEFAULT_CHUNK,
                    bool(f.get(('Bool', META_LOOP), False)))

    def on_stop(self, msg) -> None:
        self.stop(fields(msg).get(('Int', INT_META_INDEX)))

    def on_search(self, msg) -> None:
        f = fields(msg)
        name = (f.get(('Char', CHAR_META_TEXT)) or '').strip()
        country = (f.get(('Char', META_COUNTRY)) or '').strip()
        channel = reply_channel(msg, 1)
        threading.Thread(target=self.do_search, args=(name, channel, country), daemon=True).start()

    def do_search(self, name: str, channel: int, country: str = '') -> None:
        doc = {'query': name, 'country': country}
        try:
            doc['stations'] = search(self.directory, name, country=country)
        except Exception as exc:
            doc['error'] = f'the station directory did not answer: {exc}'
        print(f"[CAPTURE] search {name!r}{f' in {country}' if country else ''}: "
              f"{doc.get('error') or str(len(doc['stations'])) + ' found'}", flush=True)
        try:
            self.agent.send(mtype=self.mtype, subtype=SEARCH_RESULTS, channel=channel,
                            tlvs=[JSON.make_tlv(json.dumps(doc))])
        except Exception as exc:
            print(f"[CAPTURE] send failed: {exc}", flush=True)

    def on_status(self, msg) -> None:
        asked = fields(msg).get(('Int', INT_META_INDEX))
        stations = [asked] if asked is not None else sorted(self.states)
        for station in stations:
            self.send_state(station)
        if not stations:                 # nothing yet: say so, as station 0
            self.send_state(0)


def main() -> None:
    p = standard_parser('UMM Radio Capture Agent: an internet radio stream as messages',
                        default_type=MT_RADIO, default_name='RadioCapture')
    p.add_argument('--files', metavar='DIR',
                   help='a folder Listen may play local files from (default: none)')
    p.add_argument('--quiet', action='store_true', help='don\'t print each chunk')
    p.add_argument('--directory', default=DIRECTORY, metavar='URL',
                   help=f'the Radio Browser server Search asks (default {DIRECTORY})')
    args = parse_standard(p)
    files = Path(args.files).resolve() if args.files else None
    if files is not None and not files.is_dir():
        p.error(f'--files: no such folder: {args.files}')

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    cap = Capture(agent, args.type, files, args.quiet, args.directory)

    def stop(*_):
        cap.stop(None, quiet=True)
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, capability('capture', args.type, args.name))
    agent.register(mtype=args.type, subtype=LISTEN, callback=cap.on_listen)
    agent.register(mtype=args.type, subtype=STOP, callback=cap.on_stop)
    agent.register(mtype=args.type, subtype=CAPTURE_STATUS, callback=cap.on_status)
    agent.register(mtype=args.type, subtype=SEARCH, callback=cap.on_search)
    print(f"[CAPTURE] {args.name} (mtype {args.type}): ready, waiting for "
          f"Radio,Listen Int[index] N Char[url] ...", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass
    cap.stop(None, quiet=True)


if __name__ == '__main__':
    main()
