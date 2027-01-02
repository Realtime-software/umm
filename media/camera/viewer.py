"""
media/camera/viewer.py
=========================
Camera Viewer Agent - shows the Frame messages of every camera (or one), and
the videos the video agent plays, with their sound, on a small web page, live,
wherever the messages reach: the camera can be on another computer, behind a
bridge.

mtype = 5511  (CameraViewer) - its mtype names it; it sends only
    5510,105  CameraStatus    which cameras are there?
    5522,101  ForwardRequest  to SurveillanceBridge, for a camera of the other
                              surveillance computer, while somebody watches it

The other computer's cameras: SurveillanceBridge brings their CameraState
here on channel 7, and this lists them after the cameras here ("Camera 1,
front-door (on mac-mini)", ?camera=o1).  Their Frames and Segments are asked
for one camera at a time, for FETCH seconds at once, renewed while a page shows
that camera, and they too come on channel 7, which the observer and the
recorder here do not listen to: a camera is watched and recorded where it is.

Receives:
    5510,101  Frame     every camera's (or one, with --only)
    5510,108  Picture   a Snapshot's answer, shown as that camera's latest
    5510,109  Segment   a camera's H.264 video, played with the browser's MediaSource
    5512,101  Segment   a video's picture and sound (media/video), played the same way
    5512,108  VideoState  whether it is playing or paused: the page holds still too
    5515,105  QueryDone, 5515,106 Row, 5515,100 Failed: the database's answers

    python3 -m media.camera.viewer
        then open http://localhost:8910/ ; choose the camera on the page, or
        open http://localhost:8910/?camera=2 ; ?camera=v1 is video 1

The page shows JPEG Frames as a motion-JPEG stream (/stream?camera=N), which
every browser shows in an ordinary image, and H.264 Segments as one MP4 that
keeps growing (/video?camera=N: the start-up part, then the latest segment
and each one after it), which the page plays with the browser's MediaSource
(ManagedMediaSource on an iPhone), keeping to the live end.  /frame.jpg is
the latest JPEG picture on its own, and /status says what the viewer has.  A
browser that falls behind skips pictures, or jumps ahead in the video,
rather than showing old ones.  A video is not live: the page keeps the few
seconds it is sent ahead, so it plays smoothly.  A browser starts a page
silent until it is clicked, so there is a button for the sound.
"""

from __future__ import annotations

import collections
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
from umm.core.messages import Channel
from umm.core.meta import INT_META_INDEX
from umm.types._base import MatchOp
from umm.capability import register_capability_handler
from media.camera.common import (label_of, CAMERA_STATUS, CAMERA_STATE,
                                 MT_CAMERA, MT_VIEWER, MT_OTHER, FRAME, PICTURE, SEGMENT, INT,
                                    fields, frame_from, segment_from)
from media.video.common import MT_VIDEO, SEGMENT as V_SEGMENT, VIDEO_STATE, META_FILE
from media.camera.common import META_STATE

PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>UMM Viewer</title>
<style>
 body{font:15px/1.5 system-ui,sans-serif;max-width:68rem;margin:1.5rem auto;padding:0 1rem;
      background:#f6f7f9;color:#1d2330}
 h1{font-size:1.3rem;margin:0 0 .2rem} .sub{color:#5b6475;margin:0 0 .8rem;font-variant-numeric:tabular-nums}
 #cam{font:inherit;padding:.2rem .4rem;margin-left:.4rem}
 .view{position:relative;background:#000;border-radius:6px;overflow:hidden;min-height:12rem;display:flex;
       align-items:center;justify-content:center;color:#98a1b3}
 #snd{position:absolute;right:.7rem;bottom:.7rem;font:inherit;padding:.3rem .8rem;border:0;border-radius:1rem;
      background:rgba(255,255,255,.9);color:#1d2330;cursor:pointer} #snd.on{opacity:.45} #snd.on:hover{opacity:1}
 .view img,.view video{display:block;width:100%;height:auto} a{color:#2b5fd9}
 @media (prefers-color-scheme:dark){body{background:#14171d;color:#e3e6ec}.sub{color:#98a1b3}
   #cam{background:#1c2029;color:#e3e6ec} a{color:#7aa2ff}}
 body.embed{margin:0;padding:0;max-width:none;background:#000} body.embed h1,body.embed .sub{display:none}
 body.embed .view{border-radius:0;min-height:100vh}
 body.embed .view img,body.embed .view video{max-height:100vh;object-fit:contain}
</style></head><body>
<script>if(new URLSearchParams(location.search).has('embed'))document.body.className='embed';</script>
<h1>UMM Viewer <select id="cam" aria-label="Camera or video" hidden></select></h1>
<p class="sub"><span id="what">Waiting for a camera or a video…</span> <a id="save" href="#" hidden download>Save this picture</a></p>
<div class="view" id="view"><span>Nothing yet: start a camera (Camera,Start) or play a video (Video,Play).</span></div>
<script>
const sel=document.getElementById('cam'), view=document.getElementById('view');
let camera=new URLSearchParams(location.search).get('camera'), showing=null, kind=null, gen=0;
const MS=window.ManagedMediaSource||window.MediaSource;
let hold=false, quiet=false;                      // paused at the other end; sound turned off here
const mute=new URLSearchParams(location.search).has('mute');   // one of several: silent until asked
const asked=new URLSearchParams(location.search).has('listen');  // and it was, before: the page it is in keeps that
try{quiet=mute?!asked:localStorage.getItem('ummQuiet')==='1';}catch(e){quiet=mute&&!asked;}
// one of several on a page: a browser opens six connections to one address and
// no more, so ask again and again for what is new instead of keeping one
const share=new URLSearchParams(location.search).has('share'), rest=ms=>new Promise(ok=>setTimeout(ok,ms));
const isVideo=()=>/^v/.test(camera||'');
function soundButton(v,has){let b=document.getElementById('snd');
 if(!has){if(b)b.remove(); return;}
 if(!b){b=document.createElement('button'); b.id='snd'; view.appendChild(b);
  b.onclick=()=>{quiet=!v.muted; v.muted=quiet; if(!hold)v.play().catch(()=>{});
   if(mute)parent.postMessage({umm:'listen',on:!quiet},'*'); else try{localStorage.setItem('ummQuiet',quiet?'1':'0');}catch(e){} soundButton(v,true);};}
 b.textContent=v.muted?'Listen':'Listening'; b.className=v.muted?'':'on';
 b.title=(v.muted?'Hear it here.':'Click to stop hearing it here.')+(isVideo()?'':' This changes nothing about recording, or what sets the camera off.');}
async function start(v,has){if(hold)return;
 if(has&&!quiet)v.muted=false;
 try{await v.play();}catch(e){                    // a page not clicked yet may only play silently
  if(!v.muted&&e.name==='NotAllowedError'){v.muted=true; v.play().catch(()=>{});}}
 soundButton(v,has);}
const esc=t=>String(t).replace(/&/g,'&amp;').replace(/</g,'&lt;');
let getting=null;                                 // the video being fetched: let go of when another is shown,
                                                  // as a browser has only six connections for this page
function show(c,codec,mime){camera=String(c); showing=camera; kind=codec+mime; const g=++gen;
 if(getting)getting.abort(); getting=new AbortController(); const signal=getting.signal;
 const q='camera='+encodeURIComponent(camera)+'&t='+Date.now();
 if(!codec)view.innerHTML='<span>Fetching the picture from the other computer\u2026</span>';   // the next /status asks for it
 else if(codec!=='h264'){view.innerHTML='<img alt="Camera '+camera+'" src="'+(share?'/frame.jpg?':'/stream?')+q+'">';
  if(share){const i=view.querySelector('img'), next=ms=>setTimeout(()=>{if(g===gen)i.src='/frame.jpg?camera='+encodeURIComponent(camera)+'&t='+Date.now();},ms);
   i.onload=()=>next(150); i.onerror=()=>next(1500);}}
 else if(!MS||!MS.isTypeSupported('video/mp4; codecs="'+mime+'"')){
  view.innerHTML='<span>This browser cannot play the H.264 video from this camera ('+mime+').'+(/Linux/.test(navigator.userAgent)&&!/Chrome|Firefox/.test(navigator.userAgent)?' On Ubuntu and Debian: sudo apt install gstreamer1.0-libav gstreamer1.0-plugins-bad, then close this window and open it again. Or use Firefox.':'')+'</span>';}
 else{let v=view.querySelector('video');           // the same one again keeps its sound
  if(!v){view.innerHTML='<video muted playsinline></video>'; v=view.querySelector('video');}
  const video=isVideo(), has=mime.includes('mp4a'), ms=new MS(); v.disableRemotePlayback=true;
  v.src=URL.createObjectURL(ms); soundButton(v,has);
  ms.addEventListener('sourceopen',async()=>{
   const queue=[], sb=ms.addSourceBuffer('video/mp4; codecs="'+mime+'"'); sb.mode='segments'; v.playbackRate=1;
   // A camera is live: what is still unplayed when more arrives is delay for
   // nothing, so play a little fast until only enough is left to be smooth.
   let spare=[], enough=0.3; const began=performance.now();
   v.onwaiting=()=>{if(g===gen&&spare.length)enough=Math.min(1.5,enough+0.15);};
   const catchUp=()=>{if(video||!v.buffered.length)return;
    const now=performance.now(); spare.push([now,v.buffered.end(v.buffered.length-1)-v.currentTime]);
    while(spare[0][0]<now-6000)spare.shift();
    const over=Math.min(...spare.map(x=>x[1]))-enough;
    if(now-began>3000)v.playbackRate=over>0.3?1.1:over>0.05?Math.min(v.playbackRate,1.04):1;};
   const pump=()=>{if(!sb.updating&&queue.length&&ms.readyState==='open'){
     catchUp(); try{sb.appendBuffer(queue.shift());}catch(e){}}};
   sb.addEventListener('updateend',()=>{pump();
    if(g!==gen)return;
    if(v.buffered.length){const end=v.buffered.end(v.buffered.length-1), from=v.buffered.start(0);
     if(v.currentTime<from)v.currentTime=from;
     if(end-v.currentTime>(video?8:has?4:2.5))v.currentTime=Math.max(end-(video?3:has?1.5:0.5),from);   // keep to the live end
     if(v.paused&&!hold)start(v,has);
     if(!sb.updating&&end>60&&v.buffered.start(0)<end-30){try{sb.remove(0,end-30);}catch(e){}}}});
   try{for(let after=0;share&&g===gen;){
     const r=await fetch('/new?'+q+'&after='+after,{signal}); if(!r.ok||r.headers.get('X-Again'))break;
     const b=await r.arrayBuffer(); after=r.headers.get('X-Upto'); if(b.byteLength){queue.push(b); pump();}
     await rest(250);}
    if(!share){const r=await fetch('/video?'+q,{signal}); const rd=r.body.getReader();
    for(;;){const {value,done}=await rd.read(); if(done||g!==gen)break; queue.push(value); pump();}}
   }catch(e){}
   if(g===gen)setTimeout(()=>{if(g===gen)show(camera,'h264',mime)},video?100:1000);   // the stream ended: again
  },{once:true});}
 history.replaceState(null,'','?camera='+encodeURIComponent(camera)+(document.body.className?'&embed':'')+(mute?'&mute'+(quiet?'':'&listen'):'')+(share?'&share':''));}
sel.onchange=()=>{const c=last.find(x=>String(x.key)===sel.value); if(c)show(c.key,c.codec,c.mime);};
let last=[];
async function poll(){try{
 const s=await (await fetch('/status?camera='+encodeURIComponent(camera||''))).json();
 if(s.cameras.length>1||camera){sel.hidden=false;
  sel.innerHTML=s.cameras.map(x=>'<option value="'+x.key+'">'+esc(x.name)+'</option>').join('');}
 last=s.cameras;
 if(camera===null&&s.cameras.length){const x=s.cameras.find(x=>x.age<5)||s.cameras[0]; show(x.key,x.codec,x.mime);}   // one that is live
 const c=s.cameras.find(x=>String(x.key)===camera);
 if(c){hold=c.state==='paused'||c.state==='stopped';
  const v=view.querySelector('video');
  if(v&&hold&&!v.paused)v.pause(); else if(v&&!hold&&v.paused&&v.buffered.length)start(v,c.mime.includes('mp4a'));}
 if(c&&(showing===null||c.codec+c.mime!==kind))show(c.key,c.codec,c.mime);   // first, or it changed
 if(camera!==null)sel.value=camera;
 const save=document.getElementById('save'), what=document.getElementById('what');
 if(!c&&/^o/.test(camera||'')){save.hidden=true; what.textContent='The other computer, or that camera, is not answering.';}
 else if(c&&!c.codec){save.hidden=true; what.textContent=c.name; const s=view.querySelector('span');
  if(s)s.textContent=c.off?'This camera is turned off, on the other computer.':'Fetching the picture from the other computer\u2026';}
 else if(c){save.hidden=!c.picture; save.href='/frame.jpg?camera='+encodeURIComponent(camera);
  save.download='camera'+camera+'-'+c.seq+'.jpg';
  what.textContent=c.name+(c.file?' \\u00b7 '+c.file:'')+' \\u00b7 '+c.width+'\\u00d7'+c.height+
   (c.codec==='h264'?' \\u00b7 H.264 \\u00b7 '+c.kbs+' KB/s':' \\u00b7 '+c.fps+' fps \\u00b7 '+Math.round(c.kb)+' KB a picture')+
   ' \\u00b7 '+(c.state||(c.age<5?'live':'last '+Math.round(c.age)+' s ago'))+' \\u00b7 '+c.frames+' received';}
 }catch(e){} setTimeout(poll,isVideo()?400:1000)}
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

    def __init__(self, key, place: str = '') -> None:
        self.key = key
        # a camera of the other surveillance computer: key 'o1' is its camera 1
        self.other = int(key[1:]) if isinstance(key, str) and key[0] == 'o' else None
        self.place, self.off = place, False            # where it is, and whether it is off
        self.wanted = self.fetched = float('-inf')     # when a page showed it, when it was asked for
        self.unanswered = 0                            # CameraStatus since its last CameraState
        self.latest = None             # the frame_from() dict: the latest JPEG
        self.codec = 'jpeg'            # what it sends now: jpeg or h264
        self.segment = None            # the segment_from() dict: the latest H.264
        self.received = 0
        self.times = []                # arrival times of the last few seconds
        self.sizes = []                # (time, bytes) of the last few seconds
        self.listeners = set()         # JPEG watchers' queues
        self.watchers = set()          # H.264 watchers' queues
        # a video (media/video), not a camera: key 'v1' is video 1
        self.video = isinstance(key, str) and self.other is None
        self.name = f'Video {key[1:]}' if self.video else f'Camera {key if self.other is None else self.other}'
        self.recent = []               # its last few segments, for a browser that joins
        # the same for a page that asks for what is new: numbered from the time
        # it started, so that a page from before a restart is told to start again
        self.count = self.start = int(time.time())
        self.kept = collections.deque(maxlen=6)        # (its number, the segment)
        self.state = self.file = ''    # what the video agent says it is doing


FETCH = 20             # seconds of another computer's camera asked for at a time
RENEW = 5              # and how often it is asked again while it is watched
ASK = 10               # seconds between asking which cameras there are, while a page is open
SHOWN = 5              # a page asks /status every second: one that has not for this long is gone
GONE = 3               # CameraStatus unanswered before the other's camera is no longer listed

JOIN = 3               # segments of a video a browser that joins starts with


class Viewer:
    def __init__(self, args, agent=None) -> None:
        self.args = args
        self.feeds = {}
        self.labels = {}               # camera number -> what that camera is called
        self.lock = threading.Lock()
        self.agent = agent
        self.page = float('-inf')      # when a page last asked /status
        self.asked = float('-inf')     # when CameraStatus was last sent
        self.wake = threading.Event()  # a page wants something now

    def what(self) -> str:
        return f'camera {self.args.only}' if self.args.only is not None else 'every camera'

    # ── the other surveillance computer's cameras ─────────────────────────────

    def on_other_state(self, msg) -> None:
        """A CameraState that SurveillanceBridge brought: list that camera."""
        f = fields(msg)
        number = f.get(('Int', INT_META_INDEX))
        try:
            doc = json.loads(f.get(('JSON', 0)) or '{}')
        except ValueError:
            return
        if number is None:
            return
        with self.lock:
            key = f'o{number}'
            feed = self.feeds.get(key)
            if feed is None:
                feed = self.feeds[key] = Feed(key)
                feed.codec = ''
            feed.place = str(doc.get('node') or '') or 'the other computer'
            feed.off = f.get(('Char', META_STATE)) == 'off'
            feed.unanswered = 0
            self.labels[key] = label_of(doc)

    def on_other_frame(self, msg) -> None:
        self.on_frame(msg, other=True)

    def on_other_segment(self, msg) -> None:
        self.on_segment(msg, other=True)

    def shown(self, camera: str) -> None:
        """A page is open, and shows CAMERA (its key, or '' for none yet)."""
        now = time.monotonic()
        with self.lock:
            new, self.page = now - self.page > SHOWN, now
            feed = self.feeds.get(camera)
            if feed is not None and feed.other is not None:
                new, feed.wanted = new or now - feed.wanted > SHOWN, now
        if new:
            self.wake.set()

    def tend(self, now: float) -> list:
        """What to ask for now: (mtype, subtype, fields) of each message."""
        out = []
        with self.lock:
            if now - self.page <= SHOWN and now - self.asked >= ASK:
                self.asked = now
                out.append((MT_CAMERA, CAMERA_STATUS, []))
                for feed in [f for f in self.feeds.values() if f.other is not None]:
                    feed.unanswered += 1
                    if feed.unanswered > GONE:
                        for q in list(feed.watchers):
                            put_newest(q, None)
                        del self.feeds[feed.key]
            for feed in self.feeds.values():
                if feed.other is None:
                    continue
                if now - feed.wanted <= SHOWN:
                    if now - feed.fetched >= RENEW:
                        feed.fetched = now
                        out += [(MT_OTHER, 101, [INT.make_tlv(MT_CAMERA), INT.make_tlv(sub), INT.make_tlv(FETCH),
                                                 INT.make_tlv(feed.other, meta=INT_META_INDEX)])
                                for sub in (FRAME, SEGMENT)]
                elif feed.codec and now - feed.fetched > FETCH + RENEW:
                    # nobody has watched it for a while: what it has is old
                    feed.codec, feed.latest, feed.segment, feed.recent = '', None, None, []
                    feed.start = feed.count
                    feed.kept.clear()
                    for q in list(feed.watchers):
                        put_newest(q, None)
        return out

    def tending(self) -> None:
        while True:
            self.wake.wait(1.0)
            self.wake.clear()
            for mtype, subtype, tlvs in self.tend(time.monotonic()):
                try:
                    self.agent.send(mtype, subtype, tlvs)
                except Exception:          # no connection just now: it is asked again
                    pass

    def on_frame(self, msg, other: bool = False) -> None:
        f = frame_from(fields(msg))
        if f is None:
            return
        now = time.time()
        with self.lock:
            key = f"o{f['camera']}" if other else f['camera']
            feed = self.feeds.get(key)
            if feed is None and other:
                return                     # not one that has said what it is
            if feed is None:
                feed = self.feeds[key] = Feed(key)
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

    def on_segment(self, msg, video: bool = False, other: bool = False) -> None:
        f = segment_from(fields(msg))
        if f is None:
            return
        now = time.time()
        key = f"{'v' if video else 'o'}{f['camera']}" if video or other else f['camera']
        with self.lock:
            feed = self.feeds.get(key)
            if feed is None and other:
                return
            if feed is None:
                feed = self.feeds[key] = Feed(key)
                if not self.args.quiet:
                    print(f"[VIEWER] {feed.name.lower()}: {f['width']}x{f['height']} H.264",
                          flush=True)
            if feed.segment is not None and (feed.segment['init'] != f['init']
                                             or f['seq'] <= feed.segment['seq']):
                feed.recent = []
                feed.start = feed.count                # the numbers after this belong together
                for q in list(feed.watchers):      # a new size or encoder, or its times
                    put_newest(q, None)            # start from 0 again: start again
            feed.recent = feed.recent[-(JOIN - 1):] + [f['video']] if video else [f['video']]
            feed.count += 1
            feed.kept.append((feed.count, f['video']))
            feed.segment, feed.codec, feed.received = f, 'h264', feed.received + 1
            self.arrived(feed, now, len(f['video']))
            for q in list(feed.watchers):
                put_newest(q, f['video'])

    def newer(self, feed: Feed, after: int):
        """(What has come since segment AFTER, the last one's number); the
        start-up part and the latest for 0; None to start again."""
        with self.lock:
            if not after:
                return feed.segment['init'] + b''.join(feed.recent), feed.count
            if not feed.start < after <= feed.count:
                return None
            return b''.join(v for n, v in feed.kept if n > after), feed.count

    def on_video(self, msg) -> None:
        self.on_segment(msg, video=True)

    def on_video_state(self, msg) -> None:
        f = fields(msg)
        with self.lock:
            feed = self.feeds.get(f"v{f.get(('Int', INT_META_INDEX), 0)}")
            if feed is not None:
                feed.state = f.get(('Char', META_STATE), '')
                feed.file = f.get(('Char', META_FILE), '')

    def keys(self) -> list:
        """The cameras here by number, the other computer's, then the videos."""
        return sorted(self.feeds, key=lambda k: (0, k) if isinstance(k, int) else
                      ('ov'.index(k[0]) + 1, int(k[1:])))

    def find(self, camera: str):
        with self.lock:
            for k in self.feeds:
                if str(k) == (camera or ''):
                    return self.feeds[k]
            return self.feeds[self.keys()[0]] if self.feeds and not camera else None

    def on_state(self, msg) -> None:
        """A camera's CameraState: what it is called, said beside its number."""
        f = fields(msg)
        try:
            doc = json.loads(f.get(('JSON', 0)) or '{}')
        except ValueError:
            return
        with self.lock:
            self.labels[f.get(('Int', INT_META_INDEX))] = label_of(doc)

    def named(self, feed: Feed) -> str:
        label = '' if feed.video else self.labels.get(feed.key)
        name = f'{feed.name}, {label}' if label else feed.name
        return f'{name} (on {feed.place})' if feed.other is not None else name

    def status(self) -> dict:
        now = time.time()
        with self.lock:
            out = []
            for k in self.keys():
                feed = self.feeds[k]
                f = (feed.segment if feed.codec == 'h264' else feed.latest) or {'seq': 0, 'width': 0, 'height': 0}
                t, sz = feed.times, feed.sizes
                fps = round((len(t) - 1) / (t[-1] - t[0]), 1) if len(t) > 1 and t[-1] > t[0] else 0
                span = sz[-1][0] - sz[0][0] if len(sz) > 1 else 0
                age = round(now - (t[-1] if t else 0), 1)
                # the other computer's camera, turned off there: its last picture is not shown
                codec = '' if feed.other is not None and feed.off and age > 5 else feed.codec
                out.append({'key': k, 'name': self.named(feed), 'state': feed.state,
                            'file': feed.file, 'codec': codec, 'off': feed.off,
                            'mime': feed.segment['mime'] if feed.segment and codec else '',
                            'seq': f['seq'], 'width': f['width'], 'height': f['height'],
                            'kb': len(f.get('image') or f.get('video') or b'') / 1024,
                            'kbs': round(sum(n for _, n in sz[1:]) / 1024 / span) if span else 0,
                            'fps': fps, 'frames': feed.received,
                            'picture': feed.latest is not None,
                            'age': age})
        return {'what': self.what(), 'cameras': out}

    # ── the web page ──────────────────────────────────────────────────────────

    def serve(self) -> None:
        viewer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, body: bytes, kind: str, anyone: bool = False, extra=None) -> None:
                self.send_response(200)
                self.send_header('Content-Type', kind)
                if anyone:     # the console's agents page (another port) reads these
                    self.allow()
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(body)))
                for name, value in (extra or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def allow(self) -> None:
                """Let UMM's own pages, on another port of the same machine, read
                this: not whatever other site is open in the browser."""
                origin = self.headers.get('Origin') or ''
                host = urlparse(origin).hostname
                if host and host in ('localhost', '127.0.0.1', '::1',
                                     urlparse('//' + (self.headers.get('Host') or '')).hostname):
                    self.send_header('Access-Control-Allow-Origin', origin)
                    self.send_header('Vary', 'Origin')

            def do_GET(self):
                url = urlparse(self.path)
                camera = (parse_qs(url.query).get('camera') or [''])[0]
                if url.path == '/':
                    self.reply(PAGE.encode(), 'text/html; charset=utf-8')
                elif url.path == '/status':
                    viewer.shown(camera)
                    self.reply(json.dumps(viewer.status()).encode(), 'application/json',
                               anyone=True)
                elif url.path == '/video':
                    feed = viewer.find(camera)
                    if feed is None or feed.segment is None:
                        self.send_error(404, 'no video from that camera yet')
                    else:
                        self.video(feed)
                elif url.path == '/new':
                    feed = viewer.find(camera)
                    after = (parse_qs(url.query).get('after') or ['0'])[0]
                    if feed is None or feed.segment is None or not after.isdigit():
                        self.send_error(404, 'no video from that camera yet')
                    else:
                        got = viewer.newer(feed, int(after))
                        self.reply(got[0] if got else b'', 'video/mp4', extra={
                            'X-Upto': str(got[1])} if got else {'X-Again': '1'})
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
                q: queue.Queue = queue.Queue(maxsize=20 if feed.video else 3)
                with viewer.lock:
                    init, first = feed.segment['init'], b''.join(feed.recent)
                    feed.watchers.add(q)
                self.send_response(200)
                self.send_header('Content-Type', 'video/mp4')
                self.send_header('Cache-Control', 'no-store')
                self.allow()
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
                self.allow()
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
        description='Shows every camera\'s Frames (JPEG) and Segments (H.264), and the '
                    'videos being played, with their sound, live, on a web page; and '
                    'plays the recordings.'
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
    viewer = Viewer(args, agent)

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
    agent.register(mtype=MT_CAMERA, subtype=CAMERA_STATE, callback=viewer.on_state)
    agent.send(MT_CAMERA, CAMERA_STATUS, [])
    if args.only is None:
        agent.register(mtype=MT_VIDEO, subtype=V_SEGMENT, callback=viewer.on_video)
        agent.register(mtype=MT_VIDEO, subtype=VIDEO_STATE, callback=viewer.on_video_state)
        ch = int(Channel.BRIDGE)
        agent.register(mtype=MT_CAMERA, subtype=CAMERA_STATE, callback=viewer.on_other_state, channel=ch)
        agent.register(mtype=MT_CAMERA, subtype=FRAME, callback=viewer.on_other_frame, channel=ch)
        agent.register(mtype=MT_CAMERA, subtype=SEGMENT, callback=viewer.on_other_segment, channel=ch)
        threading.Thread(target=viewer.tending, daemon=True).start()
    viewer.serve()
    print(f"[VIEWER] {args.name}: showing {viewer.what()}", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
