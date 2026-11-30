"""
examples/radio/capture.py
=========================
Radio Capture Agent - listens to an internet radio station (or plays a file)
and publishes it as AudioChunk messages, a few seconds each.

mtype = 5500  (Radio)

Sends:
    101  AudioChunk  Int[index] station, Int[seq], UTime[start], Int[duration-ms],
                     Int[bitrate], Char[codec], Char[title], Raw[audio]

    python3 -m examples.radio.capture --station 1 --source http://host/stream.mp3
    python3 -m examples.radio.capture --station 2 --source talk.aac --loop

The source is an MP3 or AAC (ADTS) stream: an Icecast or Shoutcast URL, a .m3u
or .pls playlist that points to one, or a local file, which is played at its
own speed.  HLS streams (.m3u8) are not handled by this prototype.

Each chunk is a whole number of the stream's own frames, cut where one frame
ends and the next begins, so the chunks played in order are the stream itself:
nothing is decoded or re-encoded.  UTime[start] is when the chunk's first
sound went out: the capture's start time plus the length of everything before
it, so the times run on without gaps or drift.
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

from umm.agent import UMMAgent
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.capability import register_capability_handler
from examples.radio.common import MT_RADIO, AUDIO_CHUNK, FrameSplitter, chunk_tlvs, capability

USER_AGENT = 'UMM-radio-example/1.0'


def resolve(url: str) -> str:
    """Follow a .m3u or .pls playlist to the stream it names."""
    low = url.lower().split('?')[0]
    if not (low.endswith('.m3u') or low.endswith('.pls') or low.endswith('.m3u8')):
        return url
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    text = urllib.request.urlopen(req, timeout=15).read(65536).decode('utf-8', 'replace')
    if '#EXT-X-' in text:
        raise SystemExit('HLS (.m3u8) streams are not handled by this prototype: '
                         'use the station\'s Icecast or Shoutcast URL')
    for line in text.splitlines():
        line = line.strip()
        if line.lower().startswith('file') and '=' in line:
            line = line.split('=', 1)[1].strip()
        if line.startswith('http'):
            return line
    raise SystemExit(f'no stream URL in the playlist {url}')


class Capture:
    def __init__(self, agent: UMMAgent, args) -> None:
        self.agent, self.args = agent, args
        self.seq = 0
        self.title = ''
        self.t0 = None              # wall time of the stream's first sound
        self.position = 0.0         # seconds of audio published so far
        self.stopping = threading.Event()

    # ── reading ───────────────────────────────────────────────────────────────

    def stream_blocks(self):
        """Audio bytes from the source, with ICY metadata taken out."""
        src = self.args.source
        if not src.startswith(('http://', 'https://')):
            with open(src, 'rb') as f:
                while not self.stopping.is_set():
                    block = f.read(16384)
                    if not block:
                        return
                    yield block
            return
        url = resolve(src)
        req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT,
                                                   'Icy-MetaData': '1'})
        resp = urllib.request.urlopen(req, timeout=20)
        metaint = int(resp.headers.get('icy-metaint') or 0)
        name = resp.headers.get('icy-name')
        if name:
            print(f"[CAPTURE {self.args.station}] station: {name}", flush=True)
        while not self.stopping.is_set():
            if not metaint:
                block = resp.read(16384)
                if not block:
                    return
                yield block
                continue
            block = resp.read(metaint)
            if not block:
                return
            yield block
            n = resp.read(1)
            if not n:
                return
            meta = resp.read(n[0] * 16)
            m = re.search(rb"StreamTitle='(.*?)';", meta)
            if m:
                title = m.group(1).decode('utf-8', 'replace').strip()
                if title != self.title:
                    self.title = title
                    print(f"[CAPTURE {self.args.station}] now playing: {title}", flush=True)

    # ── chunking ──────────────────────────────────────────────────────────────

    def publish(self, frames, duration: float, codec: str) -> None:
        audio = b''.join(frames)
        self.seq += 1
        start = self.t0 + self.position
        self.position += duration
        if self.args.source_is_file and not self.args.fast:
            wait = start + duration - time.time()        # a file goes out at its own pace
            if wait > 0 and self.stopping.wait(wait):
                return
        kbps = int(round(len(audio) * 8 / duration / 1000)) if duration else 0
        try:
            self.agent.send(mtype=self.args.type, subtype=AUDIO_CHUNK, tlvs=chunk_tlvs(
                self.args.station, self.seq, start, int(round(duration * 1000)),
                kbps, codec, self.title, audio))
        except Exception as exc:
            print(f"[CAPTURE {self.args.station}] send failed: {exc}", flush=True)
            return
        if not self.args.quiet:
            print(f"[CAPTURE {self.args.station}] chunk {self.seq}: {duration:.1f} s, "
                  f"{len(audio) // 1024} KB, {codec} {kbps} kbit/s", flush=True)

    def run_once(self) -> None:
        splitter = FrameSplitter()
        frames, duration, codec = [], 0.0, None
        for block in self.stream_blocks():
            for frame, dur, kind in splitter.feed(block):
                if self.t0 is None:
                    self.t0 = time.time()
                if codec and kind != codec:                # the stream changed format
                    self.publish(frames, duration, codec)
                    frames, duration = [], 0.0
                codec = kind
                frames.append(frame)
                duration += dur
                if duration >= self.args.chunk:
                    self.publish(frames, duration, codec)
                    frames, duration = [], 0.0
            if self.stopping.is_set():
                return
        if frames:
            self.publish(frames, duration, codec)

    def run(self) -> None:
        while not self.stopping.is_set():
            try:
                self.run_once()
            except SystemExit as exc:
                print(f"[CAPTURE {self.args.station}] {exc}", flush=True)
                self.agent.disconnect()
                return
            except Exception as exc:
                print(f"[CAPTURE {self.args.station}] source failed: {exc}", flush=True)
            if self.stopping.is_set():
                return
            if self.args.source_is_file and not self.args.loop:
                print(f"[CAPTURE {self.args.station}] end of {self.args.source}", flush=True)
                return
            if not self.args.source_is_file:
                print(f"[CAPTURE {self.args.station}] reconnecting in 5 s", flush=True)
                if self.stopping.wait(5):
                    return
                # a gap in a live stream: start the clock again from now
                self.t0, self.position = None, 0.0


def main() -> None:
    p = standard_parser('UMM Radio Capture Agent: an internet radio stream as messages',
                        default_type=MT_RADIO, default_name='RadioCapture')
    p.add_argument('--station', type=int, default=1, help='station number, sent as Int[index]')
    p.add_argument('--source', required=True, help='stream URL, playlist URL or file')
    p.add_argument('--chunk', type=float, default=10.0,
                   help='seconds of audio in each message (default 10)')
    p.add_argument('--loop', action='store_true', help='play a file again when it ends')
    p.add_argument('--fast', action='store_true',
                   help='send a file as fast as possible, not at its own speed')
    p.add_argument('--quiet', action='store_true', help='don\'t print each chunk')
    args = parse_standard(p)
    args.source_is_file = not args.source.startswith(('http://', 'https://'))
    if args.source_is_file and not Path(args.source).is_file():
        p.error(f'no such file: {args.source}')

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    cap = Capture(agent, args)

    def stop(*_):
        cap.stopping.set()
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, capability('capture', args.type, args.source))
    print(f"[CAPTURE {args.station}] {args.name} (mtype {args.type}): "
          f"{args.source}, {args.chunk:g} s chunks", flush=True)
    threading.Thread(target=cap.run, daemon=True).start()
    try:
        agent.run()
    except KeyboardInterrupt:
        pass
    cap.stopping.set()


if __name__ == '__main__':
    main()
