"""
media/camera/recordings.py
==========================
The viewer's recordings: what the camera recorder has recorded, read back from
the database agent that keeps it (camera-database, mtype 5515) with Query
messages, and the web page that lists and plays it.

A recording is fetched a few Segments at a time, as the page needs them.  Its
times are moved to start at 0 (mp4_shift), so it plays as a file would.
"""

from __future__ import annotations

import random
import threading
import time

from umm.core.meta import INT_META_INDEX, UTIME_META_START
from umm.modules import database as db
from umm.types._base import MatchOp
from umm.types.builtin import BoolType
from media.camera.common import (
    fields, INT, CHAR, MT_DATABASE, META_DURATION, META_WIDTH, META_HEIGHT, META_MIME, META_INIT,
    META_VIDEO, META_AREA, META_POSITION, META_KB, mp4_time, mp4_shift)
from media.radio.common import META_CAUSE, META_WHY, META_NUMBER

BOOL = BoolType()
ANSWER_IN = 10.0       # seconds to wait for the database
LISTED = 1000          # recordings on the page, the newest
PART = 5               # Segments fetched at a time


class NotThere(Exception):
    """The database did not answer, or has no such thing."""


class Recordings:
    def __init__(self, agent) -> None:
        self.agent = agent
        self.lock = threading.Lock()
        self.waiting = {}              # request -> {'rows', 'more', 'why', 'done'}
        self.open = {}                 # key -> what is known of a recording being played

    def listen(self) -> None:
        for sub in (db.ST_ROW, db.ST_QUERY_DONE, db.ST_FAILED):
            self.agent.register(mtype=MT_DATABASE, subtype=sub, callback=self.on_answer)

    def on_answer(self, msg) -> None:
        f = fields(msg)
        with self.lock:
            w = self.waiting.get(f.get(('Int', db.META_REQUEST)))
        if w is None:
            return                     # another's
        if msg.subtype == db.ST_ROW:
            w['rows'].append(f)
        else:
            w['more'] = f.get(('Bool', db.META_MORE), False)
            w['why'] = f.get(('Char', db.META_TEXT), '')
            w['done'].set()

    def ask(self, table: str, *tests, limit: int = 1, newest: bool = False) -> list:
        request = random.randint(1, 0x7fffffff)
        w = {'rows': [], 'more': False, 'why': '', 'done': threading.Event()}
        with self.lock:
            self.waiting[request] = w
        try:
            self.agent.send(MT_DATABASE, db.ST_QUERY, [
                CHAR.make_tlv(table, meta=db.META_TABLE), INT.make_tlv(limit, meta=db.META_LIMIT),
                BOOL.make_tlv(newest, meta=db.META_NEWEST),
                INT.make_tlv(request, meta=db.META_REQUEST), *tests], channel=1)
            if not w['done'].wait(ANSWER_IN):
                raise NotThere('The recordings\' database is not answering: start camera-database '
                               '(group recording), or its bridge if it is on another machine.')
        finally:
            with self.lock:
                self.waiting.pop(request, None)
        if w['why']:
            raise NotThere(f"The database says: {w['why']}")
        return w['rows']

    # ── the list ──────────────────────────────────────────────────────────────

    @staticmethod
    def key(f: dict) -> str:
        return f"{f.get(('Int', INT_META_INDEX))}-{f.get(('Int', META_NUMBER))}"

    @staticmethod
    def of(key: str) -> list:
        """The tests that pick out one recording."""
        camera, _, number = key.partition('-')
        return [INT.make_tlv(int(camera), meta=INT_META_INDEX),
                INT.make_tlv(int(number), meta=META_NUMBER)]

    def list(self) -> list:
        """The recordings whose video has not all been deleted, newest first."""
        oldest = self.ask('segments')
        if not oldest:
            return []
        since = oldest[0].get(('UTime', UTIME_META_START), 0)
        ends = {self.key(f): f for f in self.ask('finished', limit=LISTED, newest=True)}
        out = {}
        for f in self.ask('recordings', limit=LISTED, newest=True):
            key, start = self.key(f), f.get(('UTime', UTIME_META_START), 0)
            end = ends.get(key)
            ms = end.get(('Int', META_DURATION), 0) if end else 0
            if start + ms / 1000 < since:
                continue
            out[key] = {'key': key, 'camera': f.get(('Int', INT_META_INDEX)), 'start': start,
                        'cause': f.get(('Char', META_CAUSE), ''), 'area': f.get(('Char', META_AREA), ''),
                        'ms': ms if end else None,
                        'kb': end.get(('Int', META_KB)) if end else None,
                        'why': end.get(('Char', META_WHY), '') if end else ''}
        return sorted(out.values(), key=lambda x: -x['start'])

    # ── one of them ───────────────────────────────────────────────────────────

    def opened(self, key: str) -> dict:
        with self.lock:
            known = self.open.get(key)
        if known:
            return known
        rows = self.ask('segments', *self.of(key))
        if not rows:
            raise NotThere('That recording has been deleted: it was among the oldest.')
        f = rows[0]
        init, video = f[('Raw', META_INIT)], f[('Raw', META_VIDEO)]
        first = f.get(('Int', META_POSITION), 0)
        known = {'init': init, 'mime': f.get(('Char', META_MIME), ''), 'first': first,
                 'width': f.get(('Int', META_WIDTH), 0), 'height': f.get(('Int', META_HEIGHT), 0),
                 'start': f.get(('UTime', UTIME_META_START), 0) - first / 1000,
                 'segment': f.get(('Int', META_DURATION), 1000),
                 'zero': mp4_time(init, video) - first / 1000}    # its 0 on the camera's clock
        with self.lock:
            while len(self.open) > 50:
                self.open.pop(next(iter(self.open)))
            self.open[key] = known
        return known

    def info(self, key: str) -> dict:
        with self.lock:
            self.open.pop(key, None)           # its start may have been deleted since
        known = self.opened(key)
        last = self.ask('segments', *self.of(key), newest=True)[0]
        return {**{k: known[k] for k in ('mime', 'width', 'height', 'first', 'start')},
                'length': last.get(('Int', META_POSITION), 0) + last.get(('Int', META_DURATION), 0)}

    def part(self, key: str, start: int) -> bytes:
        """A few Segments from the one that is showing at start (ms); b'' at the end."""
        known = self.opened(key)
        after = INT.make_subscription_tlv(int(start - 1.5 * known['segment'] - 50), MatchOp.GT,
                                          meta=META_POSITION)
        return b''.join(
            mp4_shift(known['init'], f[('Raw', META_VIDEO)], known['zero'])
            for f in self.ask('segments', *self.of(key), after, limit=PART)
            if f[('Int', META_POSITION)] + f.get(('Int', META_DURATION), 0) > start + 50)

    def whole(self, key: str):
        """The recording as an MP4 file, piece by piece."""
        known = self.opened(key)
        yield known['init']
        zero, after = known['zero'] + known['first'] / 1000, 0
        while True:
            rows = self.ask('segments', *self.of(key), INT.make_tlv(after, meta=db.META_AFTER),
                            limit=PART)
            for f in rows:
                after = f[('Int', db.META_ROW)]
                yield mp4_shift(known['init'], f[('Raw', META_VIDEO)], zero)
            if not rows:
                return

    def file_name(self, key: str) -> str:
        return (f"camera{key.partition('-')[0]}-"
                + time.strftime('%Y-%m-%d-%H%M%S', time.localtime(self.opened(key)['start'])) + '.mp4')


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>UMM Recordings</title>
<style>
 :root{--bg:#f6f7f9;--fg:#1d2330;--dim:#5b6475;--line:#dde1e8;--pick:#e4ebfb;--link:#2b5fd9;--bad:#a3271d}
 @media (prefers-color-scheme:dark){:root{--bg:#14171d;--fg:#e3e6ec;--dim:#98a1b3;--line:#2b313d;--pick:#22304f;--link:#7aa2ff;--bad:#ff9a8f}}
 body{font:15px/1.5 system-ui,sans-serif;max-width:68rem;margin:1.5rem auto;padding:0 1rem;background:var(--bg);color:var(--fg)}
 h1{font-size:1.3rem;margin:0 0 .2rem} .sub{color:var(--dim);margin:0 0 .8rem} a{color:var(--link)}
 .view{background:#000;border-radius:6px;overflow:hidden;color:#98a1b3;display:flex;align-items:center;justify-content:center;min-height:9rem}
 .view video{display:block;width:100%;max-height:70vh} .view span{padding:1rem}
 .bar{display:flex;gap:.8rem;align-items:baseline;flex-wrap:wrap;margin:.6rem 0} .bar select,.bar button{font:inherit;padding:.15rem .5rem}
 table{border-collapse:collapse;width:100%} td,th{text-align:left;padding:.35rem .6rem;border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums}
 th{color:var(--dim);font-weight:500;font-size:.87rem} tr.day td{color:var(--dim);font-weight:600;border:0;padding-top:.9rem}
 tr.on td{background:var(--pick)} td button{font:inherit;color:var(--link);background:none;border:0;padding:0;cursor:pointer;text-decoration:underline}
 .n{text-align:right} .bad{color:var(--bad)}
 body.embed{margin:0;max-width:none;padding:0 .6rem .6rem} body.embed h1,body.embed .live{display:none} body.embed .sub{margin:.4rem 0}
</style></head><body>
<script>if(new URLSearchParams(location.search).has('embed'))document.body.className='embed';</script>
<h1>UMM Recordings</h1>
<p class="sub"><span id="what">Choose one below to play it.</span> <a class="live" href="/">Live</a></p>
<div class="view" id="view"><span>Nothing is playing.</span></div>
<div class="bar"><label>Camera <select id="cam"><option value="">every camera</option></select></label>
 <button id="again">Look again</button><span id="note" role="status"></span></div>
<table><thead><tr><th>Time</th><th>Camera</th><th>Recorded for</th><th class="n">Length</th><th class="n">Size</th><th></th></tr></thead><tbody id="list"></tbody></table>
<script>
const $=id=>document.getElementById(id), view=$('view'), MS=window.ManagedMediaSource||window.MediaSource;
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let all=[], playing=null, gen=0;
async function get(url){const r=await fetch(url); if(r.ok)return r;
 let why='It could not be read.'; try{why=(await r.json()).error||why;}catch(e){} throw new Error(why);}
const say=(t,bad)=>{$('note').textContent=t; $('note').className=bad?'bad':'';};
const len=ms=>{const s=Math.round(ms/1000); return Math.floor(s/60)+':'+String(s%60).padStart(2,'0');};
const why=x=>x.cause==='movement'?'Movement'+(x.area&&x.area!=='picture'?' in '+x.area:''):x.cause==='sound'?'Sound':x.cause==='hand'?'By hand':x.cause;
const END={lost:'camera lost',off:'camera turned off',long:'goes on in the next',changed:'camera changed'};
function draw(){const c=$('cam').value; let day='', out='';
 for(const x of all){if(c&&String(x.camera)!==c)continue;
  const d=new Date(x.start*1000), dd=d.toLocaleDateString(undefined,{weekday:'long',day:'numeric',month:'long',year:'numeric'});
  if(dd!==day){day=dd; out+='<tr class="day"><td colspan="6">'+esc(dd)+'</td></tr>';}
  out+='<tr'+(x.key===playing?' class="on"':'')+'><td><button data-k="'+x.key+'" title="Play">'+d.toLocaleTimeString()+'</button></td><td>'+x.camera+
   '</td><td>'+esc(why(x))+(END[x.why]?' <small>('+END[x.why]+')</small>':'')+'</td><td class="n">'+(x.ms===null?'not ended':len(x.ms))+
   '</td><td class="n">'+(x.kb===null?'':(x.kb/1000).toFixed(1)+' MB')+'</td><td><a href="/recording.mp4?key='+x.key+'" download>Save</a></td></tr>';}
 $('list').innerHTML=out||'<tr><td colspan="6">No recordings yet.</td></tr>';}
async function load(){say('Asking the database\\u2026');
 try{all=await (await get('/recordings.json')).json(); say('');}catch(e){say(e.message,true); return;}
 const c=$('cam').value, cams=[...new Set(all.map(x=>x.camera))].sort((a,b)=>a-b);
 $('cam').innerHTML='<option value="">every camera</option>'+cams.map(n=>'<option'+(String(n)===c?' selected':'')+'>'+n+'</option>').join(''); draw();}
$('again').onclick=load; $('cam').onchange=draw;
$('list').onclick=e=>{const b=e.target.closest('button'); if(b)play(b.dataset.k);};
async function play(key){const g=++gen, x=all.find(x=>x.key===key); playing=key; draw();
 view.innerHTML='<span>Opening\\u2026</span>'; scrollTo({top:0});
 let info; try{info=await (await get('/recording.json?key='+key)).json();}catch(e){if(g===gen)view.innerHTML='<span>'+esc(e.message)+'</span>'; return;}
 if(g!==gen)return;
 $('what').textContent='Camera '+x.camera+' \\u00b7 '+new Date(info.start*1000).toLocaleString()+' \\u00b7 '+why(x)+' \\u00b7 '+len(info.length);
 const type='video/mp4; codecs="'+info.mime+'"';
 if(!MS||!MS.isTypeSupported(type)){view.innerHTML='<span>This browser cannot play it: use Save, and open the file.</span>'; return;}
 view.innerHTML='<video controls playsinline></video>';
 const v=view.querySelector('video'), ms=new MS(), q='key='+key, total=info.length/1000; v.disableRemotePlayback=true;
 v.src=URL.createObjectURL(ms);
 ms.addEventListener('sourceopen',async()=>{
  const sb=ms.addSourceBuffer(type); ms.duration=total;
  const put=b=>new Promise((ok,no)=>{sb.onupdateend=ok; sb.onerror=no; sb.appendBuffer(b);});
  const range=t=>{for(let i=0;i<v.buffered.length;i++)if(t>=v.buffered.start(i)-.05&&t<v.buffered.end(i)-.05)return [v.buffered.start(i),v.buffered.end(i)];};
  let busy=true, ended=-1;                       // ended: nothing more from there
  try{await put(await (await get('/recording/init?'+q)).arrayBuffer());}catch(e){return;}
  busy=false; if(info.first)v.currentTime=info.first/1000;
  const timer=setInterval(async()=>{
   if(g!==gen)return clearInterval(timer);
   if(busy||ms.readyState==='closed')return;
   const t=v.currentTime, r=range(t), at=r?r[1]:t;
   if(!r)for(let i=0;i<v.buffered.length;i++){const s=v.buffered.start(i); if(s>t&&s-t<3){v.currentTime=s+.01; return;}}   // over a gap
   if(at>=total-.15||at===ended){if(ms.readyState==='open'&&r)try{ms.endOfStream();}catch(e){} return;}
   if(r&&at-t>12)return;
   busy=true;
   try{const b=await (await get('/recording/part?'+q+'&from='+Math.round(at*1000))).arrayBuffer();
    if(g!==gen)return;
    if(!b.byteLength)ended=at;
    else{await put(b); if(v.buffered.length&&v.buffered.start(0)<t-90){await new Promise(ok=>{sb.onupdateend=ok; sb.remove(0,t-60);});}}
    say('');
   }catch(e){if(g===gen)say(e.message||'It could not be read.',true); await new Promise(ok=>setTimeout(ok,2000));}
   busy=false;},200);
  v.play().catch(()=>{});
 },{once:true});}
load();
</script></body></html>
"""
