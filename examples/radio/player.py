"""
examples/radio/player.py
========================
Radio Player Agent - puts AudioChunk messages back together as one unbroken
stream, and plays it out of a small web page (or a file, or a program).

mtype = 5503  (RadioPlayer) - it only listens: its mtype names it

Receives:
    5500,101  AudioChunk   for one station (Int[index] = --station), or
    5502,105  ClipAudio    for one clip (Int[index] = --clip)
    5501,101  Transcript   / 5502,106 ClipText, shown on the page

    python3 -m examples.radio.player --station 1
        then open http://localhost:8900/ and press play
    python3 -m examples.radio.player --clip 7 --out australia.mp3
    python3 -m examples.radio.player --station 1 --pipe "ffplay -nodisp -"

The chunks are whole frames of the original stream, so writing them out one
after another gives the stream back exactly.  The web page's player starts
--buffer chunks behind (default 2), so there is always one chunk in hand
while the next is on its way, and the sound does not break between them.
"""

from __future__ import annotations

import collections
import json
import queue
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.core.meta import INT_META_INDEX
from umm.types._base import MatchOp
from umm.capability import register_capability_handler
from examples.radio.common import (MT_RADIO, MT_TRANSCRIPT, MT_CLIP, AUDIO_CHUNK, TRANSCRIPT,
                                   CLIP_AUDIO, CLIP_TEXT, CLIP_MATCH, META_TEXT, META_SEQ,
                                   META_WORD, MT_PLAYER, INT, fields, chunk_from, capability)

PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>UMM Radio</title>
<style>
 body{font:15px/1.5 system-ui,sans-serif;max-width:46rem;margin:2rem auto;padding:0 1rem;
      background:#f6f7f9;color:#1d2330}
 h1{font-size:1.3rem;margin:0 0 .2rem} .sub{color:#5b6475;margin:0 0 1rem}
 audio{width:100%} #title{font-weight:600;margin:.8rem 0}
 #log{background:#fff;border:1px solid #dde1e8;border-radius:6px;padding:.6rem .8rem;
      max-height:24rem;overflow:auto} .t{margin:.3rem 0} .t b{color:#5b6475;font-weight:500;
      font-variant-numeric:tabular-nums;margin-right:.5rem} .m{color:#b5480f}
 @media (prefers-color-scheme:dark){body{background:#14171d;color:#e3e6ec}
   #log{background:#1c2029;border-color:#2c3240} .sub,.t b{color:#98a1b3} .m{color:#f09a5c}}
</style></head><body>
<h1>UMM Radio</h1><p class="sub" id="what"></p>
<audio id="a" controls preload="none" src="/stream"></audio>
<div id="title"></div><div id="log"><i>Transcripts appear here.</i></div>
<script>
let seen=0, codec=null;
async function poll(){try{const s=await (await fetch('/status')).json();
 const a=document.getElementById('a');
 if(codec&&s.codec&&s.codec!==codec&&!a.paused){a.src='/stream?'+Date.now();a.play();}
 if(s.codec)codec=s.codec;
 document.getElementById('what').textContent=s.what+' \\u00b7 '+s.chunks+' chunks received';
 document.getElementById('title').textContent=s.title?('Now playing: '+s.title):'';
 const log=document.getElementById('log');
 for(const t of s.texts.filter(t=>t.n>seen)){if(!seen)log.innerHTML='';seen=t.n;
  const d=document.createElement('div');d.className='t'+(t.match?' m':'');
  const b=document.createElement('b');b.textContent=t.time;d.append(b,t.text);log.append(d);
  log.scrollTop=log.scrollHeight}}catch(e){} setTimeout(poll,2000)}
poll();
</script></body></html>
"""


class Player:
    def __init__(self, args) -> None:
        self.args = args
        self.recent = collections.deque(maxlen=max(1, args.buffer))   # for a new listener
        self.listeners = set()
        self.lock = threading.Lock()
        self.codec = None
        self.title = ''
        self.chunks = 0
        self.texts = collections.deque(maxlen=60)
        self.n = 0
        self.out = open(args.out, 'ab') if args.out else None
        self.pipe = (subprocess.Popen(args.pipe, shell=True, stdin=subprocess.PIPE)
                     if args.pipe else None)

    def what(self) -> str:
        return (f'clip {self.args.clip}' if self.args.clip is not None
                else f'station {self.args.station}')

    def on_chunk(self, msg) -> None:
        c = chunk_from(fields(msg))
        if c is None:
            return
        if c['title']:
            self.title = c['title']
        self.chunks += 1
        audio = c['audio']
        with self.lock:
            if self.codec and c['codec'] != self.codec:
                # a new source in another format: end each listener's stream, so
                # its page starts a new one (with the new format) from here
                self.recent.clear()
                for q in list(self.listeners):
                    q.put(None)
            self.codec = c['codec']
            self.recent.append(audio)
            for q in list(self.listeners):
                q.put(audio)
        if self.out:
            self.out.write(audio)
            self.out.flush()
        if self.pipe:
            try:
                self.pipe.stdin.write(audio)
                self.pipe.stdin.flush()
            except (BrokenPipeError, OSError):
                self.pipe = None
        if not self.args.quiet:
            print(f"[PLAYER] {self.what()}: chunk {c['seq']} "
                  f"({c['duration_ms'] / 1000:.1f} s)", flush=True)

    def on_text(self, msg, match=False) -> None:
        f = fields(msg)
        text = f.get(('Char', META_TEXT))
        if match:
            text = f"Match: “{f.get(('Char', META_WORD), '')}”"
        if not text:
            return
        self.n += 1
        self.texts.append({'n': self.n, 'time': time.strftime('%H:%M:%S'),
                           'seq': f.get(('Int', META_SEQ)), 'text': text, 'match': match})
        if not self.args.quiet:
            print(f"[PLAYER] {'MATCH' if match else 'text'}: {text}", flush=True)

    # ── the web page ──────────────────────────────────────────────────────────

    def serve(self) -> None:
        player = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                path = self.path.split('?')[0]
                if path == '/':
                    body = PAGE.encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif path == '/status':
                    body = json.dumps({'what': player.what(), 'title': player.title,
                                       'codec': player.codec,
                                       'chunks': player.chunks,
                                       'texts': list(player.texts)}).encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif path == '/stream':
                    self.stream()
                else:
                    self.send_error(404)

            def stream(self):
                q: queue.Queue = queue.Queue()
                with player.lock:
                    for audio in player.recent:     # start --buffer chunks behind
                        q.put(audio)
                    player.listeners.add(q)
                self.send_response(200)
                self.send_header('Content-Type',
                                 'audio/aac' if player.codec == 'aac' else 'audio/mpeg')
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                try:
                    while True:
                        audio = q.get()
                        if audio is None:            # the format changed: start again
                            break
                        self.wfile.write(audio)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    with player.lock:
                        player.listeners.discard(q)

        try:
            server = ThreadingHTTPServer((self.args.http_host, self.args.http), Handler)
        except OSError as exc:
            # exit 0: restarting would meet the same port, so runumm leaves it stopped
            print(f"[PLAYER] cannot open the web page on port {self.args.http}: {exc.strerror}. "
                  f"Another player may be using it: give this one --http with another port "
                  f"(--http 0 for no page)", flush=True)
            sys.exit(0)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(f"[PLAYER] listen at http://{self.args.http_host}:{self.args.http}/", flush=True)


def main() -> None:
    p = standard_parser('UMM Radio Player Agent: plays AudioChunk messages as one stream',
                        default_type=MT_PLAYER, default_name='RadioPlayer')
    who = p.add_mutually_exclusive_group()
    who.add_argument('--station', type=int, default=1, help='station to play (default 1)')
    who.add_argument('--clip', type=int, help='play a clip\'s audio instead (its Int[index])')
    p.add_argument('--buffer', type=int, default=2,
                   help='chunks a new listener starts behind (default 2)')
    p.add_argument('--http', type=int, default=8900,
                   help='port for the web page (default 8900; 0 for none)')
    p.add_argument('--http-host', default='127.0.0.1',
                   help='address for the web page (default 127.0.0.1, this machine only)')
    p.add_argument('--out', metavar='FILE', help='also append the audio to a file')
    p.add_argument('--pipe', metavar='COMMAND', help='also feed the audio to a program\'s input')
    p.add_argument('--quiet', action='store_true', help='don\'t print each chunk')
    args = parse_standard(p)

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    player = Player(args)

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    url = (f"http://{'localhost' if args.http_host in ('127.0.0.1', '0.0.0.0', '') else args.http_host}"
           f":{args.http}/") if args.http else ''
    register_capability_handler(agent, capability('player', args.type, url))
    if args.clip is not None:
        mine = [INT.make_subscription_tlv(args.clip, MatchOp.EQ, meta=INT_META_INDEX)]
        agent.register(mtype=MT_CLIP, subtype=CLIP_AUDIO, callback=player.on_chunk,
                       match_tlvs=mine)
        agent.register(mtype=MT_CLIP, subtype=CLIP_TEXT, callback=player.on_text,
                       match_tlvs=mine)
        agent.register(mtype=MT_CLIP, subtype=CLIP_MATCH, match_tlvs=mine,
                       callback=lambda m: player.on_text(m, match=True))
    else:
        mine = [INT.make_subscription_tlv(args.station, MatchOp.EQ, meta=INT_META_INDEX)]
        agent.register(mtype=MT_RADIO, subtype=AUDIO_CHUNK, callback=player.on_chunk,
                       match_tlvs=mine)
        agent.register(mtype=MT_TRANSCRIPT, subtype=TRANSCRIPT, callback=player.on_text,
                       match_tlvs=mine)
    if args.http:
        player.serve()
    print(f"[PLAYER] {args.name}: playing {player.what()}", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
