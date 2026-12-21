"""
examples/camera/viewer.py
=========================
Camera Viewer Agent - shows the Frame messages of every camera (or one) on a
small web page, live, wherever the messages reach: the camera can be on
another computer, behind a bridge.

mtype = 5511  (CameraViewer) - it only listens: its mtype names it

Receives:
    5510,101  Frame     every camera's (or one, with --only)
    5510,108  Picture   a Snapshot's answer, shown as that camera's latest
    5510,109  Segment   a camera's H.264 video, played with the browser's MediaSource

    python3 -m examples.camera.viewer
        then open http://localhost:8910/ ; choose the camera on the page, or
        open http://localhost:8910/?camera=2

The page shows JPEG Frames as a motion-JPEG stream (/stream?camera=N), which
every browser shows in an ordinary image, and H.264 Segments as one MP4 that
keeps growing (/video?camera=N: the start-up part, then the latest segment
and each one after it), which the page plays with the browser's MediaSource
(ManagedMediaSource on an iPhone), keeping to the live end.  /frame.jpg is
the latest JPEG picture on its own, and /status says what the viewer has.  A
browser that falls behind skips pictures, or jumps ahead in the video,
rather than showing old ones.
"""

from __future__ import annotations

import json
import queue
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.core.meta import INT_META_INDEX
from umm.types._base import MatchOp
from umm.capability import register_capability_handler
from examples.camera.common import (MT_CAMERA, MT_VIEWER, FRAME, PICTURE, SEGMENT, INT,
                                    fields, frame_from, segment_from)

PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>UMM Camera</title>
<style>
 body{font:15px/1.5 system-ui,sans-serif;max-width:68rem;margin:1.5rem auto;padding:0 1rem;
      background:#f6f7f9;color:#1d2330}
 h1{font-size:1.3rem;margin:0 0 .2rem} .sub{color:#5b6475;margin:0 0 .8rem;font-variant-numeric:tabular-nums}
 #cam{font:inherit;padding:.2rem .4rem;margin-left:.4rem}
 .view{background:#000;border-radius:6px;overflow:hidden;min-height:12rem;display:flex;
       align-items:center;justify-content:center;color:#98a1b3}
 .view img,.view video{display:block;width:100%;height:auto} a{color:#2b5fd9}
 @media (prefers-color-scheme:dark){body{background:#14171d;color:#e3e6ec}.sub{color:#98a1b3}
   #cam{background:#1c2029;color:#e3e6ec} a{color:#7aa2ff}}
 body.embed{margin:0;padding:0;max-width:none;background:#000} body.embed h1,body.embed .sub{display:none}
 body.embed .view{border-radius:0;min-height:100vh}
</style></head><body>
<script>if(new URLSearchParams(location.search).has('embed'))document.body.className='embed';</script>
<h1>UMM Camera <select id="cam" aria-label="Camera" hidden></select></h1>
<p class="sub"><span id="what">Waiting for a camera…</span> <a id="save" href="#" hidden download>Save this picture</a></p>
<div class="view" id="view"><span>No pictures yet: start a camera (Camera,Start).</span></div>
<script>
const sel=document.getElementById('cam'), view=document.getElementById('view');
let camera=new URLSearchParams(location.search).get('camera'), showing=null, kind=null, gen=0;
const MS=window.ManagedMediaSource||window.MediaSource;
function show(c,codec,mime){camera=String(c); showing=camera; kind=codec; const g=++gen;
 const q='camera='+encodeURIComponent(camera)+'&t='+Date.now();
 if(codec!=='h264'){view.innerHTML='<img alt="Camera '+camera+'" src="/stream?'+q+'">';}
 else if(!MS||!MS.isTypeSupported('video/mp4; codecs="'+mime+'"')){
  view.innerHTML='<span>This browser cannot play the H.264 video from this camera ('+mime+').</span>';}
 else{view.innerHTML='<video muted autoplay playsinline></video>';
  const v=view.querySelector('video'), ms=new MS(); v.disableRemotePlayback=true;
  v.src=URL.createObjectURL(ms);
  ms.addEventListener('sourceopen',async()=>{
   const sb=ms.addSourceBuffer('video/mp4; codecs="'+mime+'"'); sb.mode='segments';
   const queue=[]; const pump=()=>{if(!sb.updating&&queue.length&&ms.readyState==='open'){
     try{sb.appendBuffer(queue.shift());}catch(e){}}};
   sb.addEventListener('updateend',()=>{pump();
    if(v.buffered.length){const end=v.buffered.end(v.buffered.length-1);
     if(end-v.currentTime>2.5)v.currentTime=Math.max(end-0.5,0);   // keep to the live end
     if(v.paused)v.play().catch(()=>{});
     if(!sb.updating&&end>60&&v.buffered.start(0)<end-30){try{sb.remove(0,end-30);}catch(e){}}}});
   try{const r=await fetch('/video?'+q); const rd=r.body.getReader();
    for(;;){const {value,done}=await rd.read(); if(done||g!==gen)break; queue.push(value); pump();}
   }catch(e){}
   if(g===gen)setTimeout(()=>{if(g===gen)show(camera,'h264',mime)},1000);   // the stream ended: again
  },{once:true});}
 history.replaceState(null,'','?camera='+encodeURIComponent(camera)+(document.body.className?'&embed':''));}
sel.onchange=()=>{const c=last.find(x=>String(x.key)===sel.value); if(c)show(c.key,c.codec,c.mime);};
let last=[];
async function poll(){try{
 const s=await (await fetch('/status?camera='+encodeURIComponent(camera||''))).json();
 if(s.cameras.length>1||camera){sel.hidden=false;
  sel.innerHTML=s.cameras.map(x=>'<option value="'+x.key+'">Camera '+x.key+'</option>').join('');}
 last=s.cameras;
 if(camera===null&&s.cameras.length)show(s.cameras[0].key,s.cameras[0].codec,s.cameras[0].mime);
 const c=s.cameras.find(x=>String(x.key)===camera);
 if(c&&(showing===null||c.codec!==kind))show(c.key,c.codec,c.mime);   // first, or it changed
 if(camera!==null)sel.value=camera;
 const save=document.getElementById('save');
 if(c){save.hidden=!c.picture; save.href='/frame.jpg?camera='+encodeURIComponent(camera);
  save.download='camera'+camera+'-'+c.seq+'.jpg';
  document.getElementById('what').textContent='Camera '+c.key+' \\u00b7 '+c.width+'\\u00d7'+c.height+
   (c.codec==='h264'?' \\u00b7 H.264 \\u00b7 '+c.kbs+' KB/s':' \\u00b7 '+c.fps+' fps \\u00b7 '+Math.round(c.kb)+' KB a picture')+
   ' \\u00b7 '+(c.age<5?'live':'last '+Math.round(c.age)+' s ago')+' \\u00b7 '+c.frames+' received';}
 }catch(e){} setTimeout(poll,1000)}
poll();
</script></body></html>
"""

BOUNDARY = 'ummframe'


def msg_is_frame(msg) -> bool:
    """A Frame (the camera is in JPEG mode), not a Snapshot's Picture."""
    return getattr(msg, 'subtype', FRAME) == FRAME


def put_newest(q: queue.Queue, item) -> None:
    """Queue item, dropping the oldest if a slow browser has let it fill."""
    if q.full():
        try:
            q.get_nowait()
        except queue.Empty:
            pass
    q.put_nowait(item)


class Feed:
    """One camera: its latest picture, the times of recent ones, and who is watching."""

    def __init__(self, key) -> None:
        self.key = key
        self.latest = None             # the frame_from() dict: the latest JPEG
        self.codec = 'jpeg'            # what it sends now: jpeg or h264
        self.segment = None            # the segment_from() dict: the latest H.264
        self.received = 0
        self.times = []                # arrival times of the last few seconds
        self.sizes = []                # (time, bytes) of the last few seconds
        self.listeners = set()         # JPEG watchers' queues
        self.watchers = set()          # H.264 watchers' queues


class Viewer:
    def __init__(self, args) -> None:
        self.args = args
        self.feeds = {}
        self.lock = threading.Lock()

    def what(self) -> str:
        return f'camera {self.args.only}' if self.args.only is not None else 'every camera'

    def on_frame(self, msg) -> None:
        f = frame_from(fields(msg))
        if f is None:
            return
        now = time.time()
        with self.lock:
            feed = self.feeds.get(f['camera'])
            if feed is None:
                feed = self.feeds[f['camera']] = Feed(f['camera'])
                if not self.args.quiet:
                    print(f"[VIEWER] camera {f['camera']}: {f['width']}x{f['height']}", flush=True)
            feed.latest, feed.received = f, feed.received + 1
            if msg_is_frame(msg):
                feed.codec = 'jpeg'
            self.arrived(feed, now, len(f['image']))
            for q in list(feed.listeners):
                put_newest(q, f['image'])

    def arrived(self, feed: Feed, now: float, n: int) -> None:
        feed.times.append(now)
        feed.sizes.append((now, n))
        while feed.times and feed.times[0] < now - 3:
            feed.times.pop(0)
        while feed.sizes and feed.sizes[0][0] < now - 5:
            feed.sizes.pop(0)

    def on_segment(self, msg) -> None:
        f = segment_from(fields(msg))
        if f is None:
            return
        now = time.time()
        with self.lock:
            feed = self.feeds.get(f['camera'])
            if feed is None:
                feed = self.feeds[f['camera']] = Feed(f['camera'])
                if not self.args.quiet:
                    print(f"[VIEWER] camera {f['camera']}: {f['width']}x{f['height']} H.264",
                          flush=True)
            if feed.segment is not None and feed.segment['init'] != f['init']:
                for q in list(feed.watchers):      # a new size or encoder: start again
                    put_newest(q, None)
            feed.segment, feed.codec, feed.received = f, 'h264', feed.received + 1
            self.arrived(feed, now, len(f['video']))
            for q in list(feed.watchers):
                put_newest(q, f['video'])

    def find(self, camera: str):
        with self.lock:
            for k in sorted(self.feeds):
                if str(k) == (camera or ''):
                    return self.feeds[k]
            return self.feeds[min(self.feeds)] if self.feeds and not camera else None

    def status(self) -> dict:
        now = time.time()
        with self.lock:
            out = []
            for k in sorted(self.feeds):
                feed = self.feeds[k]
                f = feed.segment if feed.codec == 'h264' else feed.latest
                t, sz = feed.times, feed.sizes
                fps = round((len(t) - 1) / (t[-1] - t[0]), 1) if len(t) > 1 and t[-1] > t[0] else 0
                span = sz[-1][0] - sz[0][0] if len(sz) > 1 else 0
                out.append({'key': k, 'codec': feed.codec,
                            'mime': feed.segment['mime'] if feed.segment else '',
                            'seq': f['seq'], 'width': f['width'], 'height': f['height'],
                            'kb': len(f.get('image') or f.get('video') or b'') / 1024,
                            'kbs': round(sum(n for _, n in sz[1:]) / 1024 / span) if span else 0,
                            'fps': fps, 'frames': feed.received,
                            'picture': feed.latest is not None,
                            'age': round(now - (t[-1] if t else 0), 1)})
        return {'what': self.what(), 'cameras': out}

    # ── the web page ──────────────────────────────────────────────────────────

    def serve(self) -> None:
        viewer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, body: bytes, kind: str, anyone: bool = False) -> None:
                self.send_response(200)
                self.send_header('Content-Type', kind)
                if anyone:     # the console's agents page (another port) reads these
                    self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                url = urlparse(self.path)
                camera = (parse_qs(url.query).get('camera') or [''])[0]
                if url.path == '/':
                    self.reply(PAGE.encode(), 'text/html; charset=utf-8')
                elif url.path == '/status':
                    self.reply(json.dumps(viewer.status()).encode(), 'application/json',
                               anyone=True)
                elif url.path == '/video':
                    feed = viewer.find(camera)
                    if feed is None or feed.segment is None:
                        self.send_error(404, 'no video from that camera yet')
                    else:
                        self.video(feed)
                elif url.path in ('/frame.jpg', '/stream'):
                    feed = viewer.find(camera)
                    if feed is None or feed.latest is None:
                        self.send_error(404, 'no pictures from that camera yet')
                    elif url.path == '/frame.jpg':
                        self.reply(feed.latest['image'], 'image/jpeg', anyone=True)
                    else:
                        self.stream(feed)
                else:
                    self.send_error(404)

            def video(self, feed: Feed) -> None:
                q: queue.Queue = queue.Queue(maxsize=3)
                with viewer.lock:
                    init, first = feed.segment['init'], feed.segment['video']
                    feed.watchers.add(q)
                self.send_response(200)
                self.send_header('Content-Type', 'video/mp4')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                try:
                    self.wfile.write(init)               # the start-up part, then from the
                    self.wfile.write(first)              # latest segment (a keyframe) on
                    self.wfile.flush()
                    while True:
                        try:
                            video = q.get(timeout=15)
                        except queue.Empty:
                            continue
                        if video is None:                # a new start-up part: start again
                            break
                        self.wfile.write(video)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    with viewer.lock:
                        feed.watchers.discard(q)

            def stream(self, feed: Feed) -> None:
                q: queue.Queue = queue.Queue(maxsize=2)
                with viewer.lock:
                    q.put_nowait(feed.latest['image'])      # show something at once
                    feed.listeners.add(q)
                self.send_response(200)
                self.send_header('Content-Type',
                                 f'multipart/x-mixed-replace; boundary={BOUNDARY}')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                try:
                    while True:
                        try:
                            image = q.get(timeout=15)
                        except queue.Empty:
                            continue                         # the camera is off: keep waiting
                        self.wfile.write(f'--{BOUNDARY}\r\nContent-Type: image/jpeg\r\n'
                                         f'Content-Length: {len(image)}\r\n\r\n'.encode())
                        self.wfile.write(image)
                        self.wfile.write(b'\r\n')
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    with viewer.lock:
                        feed.listeners.discard(q)

        try:
            server = ThreadingHTTPServer((self.args.http_host, self.args.http), Handler)
        except OSError as exc:
            # exit 0: restarting would meet the same port, so runumm leaves it stopped
            print(f"[VIEWER] cannot open the web page on port {self.args.http}: {exc.strerror}. "
                  f"Another viewer may be using it: give this one --http with another port",
                  flush=True)
            sys.exit(0)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(f"[VIEWER] watch at http://{self.args.http_host}:{self.args.http}/", flush=True)


def capability(mtype: int, url: str):
    from umm.capability import make_capability
    return make_capability(
        what='CameraViewer', instance=url, mtype=mtype,
        description='Shows every camera\'s Frames (JPEG) and Segments (H.264), live, '
                    'on a web page.'
                    + (f' Watch at {url}' if url else ''),
        subtypes=[])


def main() -> None:
    p = standard_parser('UMM Camera Viewer Agent: shows Frame messages on a web page',
                        default_type=MT_VIEWER, default_name='CameraViewer')
    p.add_argument('--only', type=int, metavar='CAMERA',
                   help='show only this camera (default: every camera, chosen on the page)')
    p.add_argument('--http', type=int, default=8910, help='port for the web page (default 8910)')
    p.add_argument('--http-host', default='127.0.0.1',
                   help='address for the web page (default 127.0.0.1, this machine only)')
    p.add_argument('--quiet', action='store_true', help='don\'t print each new camera')
    args = parse_standard(p)

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    viewer = Viewer(args)

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    host = 'localhost' if args.http_host in ('127.0.0.1', '0.0.0.0', '') else args.http_host
    url = f"http://{host}:{args.http}/"
    register_capability_handler(agent, capability(args.type, url))
    only = ([INT.make_subscription_tlv(args.only, MatchOp.EQ, meta=INT_META_INDEX)]
            if args.only is not None else None)
    for sub in (FRAME, PICTURE):
        agent.register(mtype=MT_CAMERA, subtype=sub, callback=viewer.on_frame, match_tlvs=only)
    agent.register(mtype=MT_CAMERA, subtype=SEGMENT, callback=viewer.on_segment,
                   match_tlvs=only)
    viewer.serve()
    print(f"[VIEWER] {args.name}: showing {viewer.what()}", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
