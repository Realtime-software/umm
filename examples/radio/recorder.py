"""
examples/radio/recorder.py
==========================
Recorder Agent - saves stations' audio, and what was said in it, to files:
a radio station, the microphone agent's recordings, or a clip.  The audio
goes in an .mp3 (or .aac) file just as it came, with nothing decoded, and
the transcripts beside it as a .txt (each line with its time) and an .srt
(subtitles that line up with the audio, for a video player).

mtype = 5505  (Recorder)

Receives:
    101  Keep        Int[index] station, [Int[minutes] 60] - save this station;
                     a radio station is cut into files of that many minutes
    102  Drop        [Int[index] station] - stop saving it (default: every one)
    103  KeepClip    Int[index] clip - save a clip (ClipAudio and ClipText)
    104  DropClip    [Int[index] clip]
    105  Settings    [Char[folder]] - the folder it saves in (default ~/umm/Audio;
                     only inside --within, the home folder unless set),
                     [Int[days]] - delete files older than that (0: keep them all)
    106  RecorderStatus  - the answer is RecorderState
    109  Name        Int[index] station (or Int[clip] clip), Char[file] - the name
                     of its next file, inside the folder (a subfolder too:
                     "garden/fox"); a recording going on keeps its name
    5500,101 AudioChunk, 5501,101 Transcript, 5504,113-114 RecordingStarted and
    RecordingEnded, 5502,105-106 ClipAudio and ClipText - of what it keeps
Sends:
    107  RecorderState  JSON: what it keeps, the files it is writing, the latest
                        it saved, and the folder
    108  Saved          Char[file], Int[index] station (or clip), UTime[start],
                        Int[duration-ms] - a file is finished
    110  Named          Int[index] station (or clip), Char[file], Bool[ok],
                        Char[text] - the answer to Name: done, or why not
    111  SettingsDone   Bool[ok], Char[text], Char[folder] - the answer to Settings

Files go in its folder, set by message (Settings Char[folder], sent from
[startup.radio-recorder]; default ~/umm/Audio).  A message can only choose a
folder inside the one given with --within on the command line, a setting on
this machine (default: the home folder), so nothing can make it write
anywhere else:
    station-1/2026-12-03/14.00.00.mp3             a radio station, an hour a file
    station-100/2026-12-03/22.41.07 R3-2.mp3      the microphone: a file a recording
    clip-7/2026-12-03/09.15.40.mp3                a clip
each with a .txt and an .srt of the same name once a transcript comes.
Name gives the next file a name of your own instead, once: the one after
is named as above again.  A name already used gets _1, _2 ... added.

A microphone recording is a file of its own: its chunks carry its run and
number as their title ("R3-2"), so a new title starts a new file even where
RecordingStarted doesn't come (forwarded from another machine, say).  A gap
of more than 30 seconds in any station starts a new file too.

    python3 -m examples.radio.recorder [--within DIR]
    Send: Recorder,Keep Int[index] 100
"""

from __future__ import annotations

import json
import re
import signal
import sys
import threading
import time
from pathlib import Path

from umm.agent import UMMAgent, reply_channel
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.capability import register_capability_handler
from umm.core.meta import INT_META_INDEX, UTIME_META_START
from umm.types._base import MatchOp
from umm.types.builtin import BoolType, JsonType
from examples.radio.common import (
    fields, chunk_from, Outbox, INT, CHAR, UTIME, MT_RADIO, MT_TRANSCRIPT, MT_CLIP, MT_MIC,
    MT_RECORDER, AUDIO_CHUNK, TRANSCRIPT, CLIP_AUDIO, CLIP_TEXT, MIC_STARTED, MIC_ENDED,
    REC_KEEP, REC_DROP, REC_KEEP_CLIP, REC_DROP_CLIP, REC_SETTINGS, REC_STATUS, REC_STATE,
    REC_SAVED, REC_NAME, REC_NAMED, REC_SET, META_OK, META_FOLDER, META_CLIP, META_SEQ, META_DURATION, META_TEXT, META_STATION, META_RUN, META_NUMBER,
    META_FILE, META_DAYS, META_MINUTES)

JSON = JsonType()
BOOL = BoolType()
GAP = 30.0                    # seconds without audio that start a new file
IDLE = 60.0                   # a file with no audio for this long is closed
LATE = 600.0                  # transcripts may still come this long after
DEFAULT_FOLDER = '~/umm/Audio'
MIC_TITLE = re.compile(r'^R\d+-\d+$')
EXTS = {'.mp3', '.aac', '.txt', '.srt'}


def clock(t: float) -> str:
    return time.strftime('%H:%M:%S', time.localtime(t))


def srt_time(s: float) -> str:
    s = max(0.0, s)
    ms = int(round(s * 1000))
    return f'{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}'


BAD_CHARS = set('<>:"|?*\\') | {chr(i) for i in range(32)}


def check_name(root: Path, name: str):
    """(the name as a path inside root, '') or ('', why not).  Only names
    inside the folder: no absolute path, no "..", nothing a Mac, Linux or
    Windows file system would refuse."""
    name = (name or '').strip().replace('\\', '/')
    for ext in ('.mp3', '.aac', '.MP3', '.AAC'):
        if name.endswith(ext):
            name = name[:-len(ext)]
    if not name:
        return '', 'the name is empty'
    if name.startswith(('/', '~')) or (name[:1].isalpha() and name[1:3] in (':', ':/')):
        return '', (f'"{name}" is not inside the folder: give a name, or a path inside '
                    f'{root} (the folder itself is Settings Char[folder])')
    parts = [p for p in name.split('/') if p]
    if any(p in ('.', '..') for p in parts):
        return '', f'"{name}" may not use . or .. : it must stay inside {root}'
    bad = sorted({c for c in name if c in BAD_CHARS})
    if bad:
        shown = ' '.join(repr(c)[1:-1] for c in bad)
        return '', f'"{name}" has characters a file name can\'t have: {shown}'
    if any(len(p.encode('utf-8')) > 200 for p in parts) or any(p != p.strip() or p.endswith('.')
                                                              for p in parts):
        return '', f'"{name}": each part must be under 200 bytes, not end in a space or a dot'
    path = (root / '/'.join(parts)).resolve()
    if root.resolve() not in path.parents:
        return '', f'"{name}" is not inside {root}'
    return '/'.join(parts), ''


class File:
    """One file being written: the audio, and its transcripts as they come."""

    def __init__(self, root: Path, kind: str, number: int, start: float, codec: str,
                 title: str = '', named: str = '') -> None:
        if named:                        # Name: a path inside root, checked by check_name
            folder, name = (root / named).parent, (root / named).name
        else:
            day = time.strftime('%Y-%m-%d', time.localtime(start))
            name = time.strftime('%H.%M.%S', time.localtime(start)) + (f' {title}' if title else '')
            folder = root / f'{kind}-{number}' / day
        folder.mkdir(parents=True, exist_ok=True)
        base = name
        n = 1
        while (folder / f'{base}.mp3').exists() or (folder / f'{base}.aac').exists():
            base = f'{name}_{n}'           # fox.mp3 is there: fox_1.mp3
            n += 1
        self.folder = folder
        self.root, self.kind, self.number = root, kind, number
        self.base, self.codec, self.title = base, codec, title
        self.start = start
        self.end = start                 # the end of the last chunk written
        self.seconds = 0.0
        self.audio = open(self.at('.aac' if codec == 'aac' else '.mp3'), 'wb')
        self.cues = 0
        self.closed_at = 0.0
        self.texts = set()

    def at(self, ext: str) -> Path:
        """The file with this extension: names have dots of their own (22.41.07)."""
        return self.folder / f'{self.base}{ext}'

    @property
    def path(self) -> Path:
        return Path(self.audio.name)

    @property
    def rel(self) -> str:
        return str(self.path.relative_to(self.root))

    def write(self, c: dict) -> None:
        self.audio.write(c['audio'])
        self.audio.flush()
        secs = c['duration_ms'] / 1000
        self.seconds += secs
        self.end = max(self.end, c['start'] + secs)

    def holds(self, t: float) -> bool:
        return self.start - 0.5 <= t < self.end + 0.5

    def text(self, seq: int, start: float, duration_ms: int, text: str) -> None:
        text = (text or '').strip()
        if not text or seq in self.texts:
            return
        self.texts.add(seq)
        with open(self.at('.txt'), 'a', encoding='utf-8') as f:
            f.write(f'[{clock(start)}] {text}\n')
        a = start - self.start
        self.cues += 1
        with open(self.at('.srt'), 'a', encoding='utf-8') as f:
            f.write(f'{self.cues}\n{srt_time(a)} --> {srt_time(a + duration_ms / 1000)}\n'
                    f'{text}\n\n')

    def close(self) -> None:
        if not self.audio.closed:
            self.audio.close()
        self.closed_at = time.time()


class Recorder:
    def __init__(self, agent, mtype: int, root: Path, quiet: bool = False,
                 within: Path = None) -> None:
        self.agent, self.mtype, self.root, self.quiet = agent, mtype, root, quiet
        self.within = (within or root).resolve()     # the folder may only be inside this
        self.lock = threading.RLock()
        self.outbox = Outbox(agent, self.say)
        self.stations = {}        # station -> {'minutes': n, 'regs': [...], 'mic': bool}
        self.clips = {}           # clip -> {'regs': [...]}
        self.open = {}            # ('station' or 'clip', n) -> File
        self.closed = []          # recently closed files: late transcripts go here
        self.recent = []          # the latest saved, for RecorderState
        self.days = 0
        self.last_clean = 0.0
        self.names = {}           # (kind, n) -> the name its next file gets

    def say(self, text: str) -> None:
        print(f"[RECORDER] {text}", flush=True)

    def send(self, subtype: int, tlvs: list, channel: int = 1) -> None:
        self.outbox.send(mtype=self.mtype, subtype=subtype, tlvs=tlvs, channel=channel)

    def register(self, mtype: int, subtype: int, callback, number: int) -> int:
        return self.agent.register(mtype=mtype, subtype=subtype, callback=callback,
                                   match_tlvs=[INT.make_subscription_tlv(
                                       number, MatchOp.EQ, meta=INT_META_INDEX)])

    def unregister(self, regs: list) -> None:
        for r in regs:
            try:
                self.agent.unregister(r)
            except Exception:
                pass

    # ── what to keep ──────────────────────────────────────────────────────────

    def keep(self, station: int, minutes: int = 60) -> None:
        minutes = max(1, min(int(minutes or 60), 24 * 60))
        with self.lock:
            if station in self.stations:
                self.stations[station]['minutes'] = minutes
            else:
                regs = [self.register(MT_RADIO, AUDIO_CHUNK, self.on_chunk, station),
                        self.register(MT_TRANSCRIPT, TRANSCRIPT, self.on_transcript, station),
                        self.register(MT_MIC, MIC_STARTED, self.on_started, station),
                        self.register(MT_MIC, MIC_ENDED, self.on_ended, station)]
                self.stations[station] = {'minutes': minutes, 'regs': regs, 'mic': False}
        self.say(f"keeping station {station} in {self.root} ({minutes} min a file)")
        self.send_state()

    def drop(self, station: int = None) -> None:
        with self.lock:
            for st in ([station] if station is not None else list(self.stations)):
                s = self.stations.pop(st, None)
                if s is None:
                    continue
                self.unregister(s['regs'])
                self.close(('station', st))
                self.names.pop(('station', st), None)
                self.say(f"no longer keeping station {st}")
        self.send_state()

    def keep_clip(self, clip: int) -> None:
        with self.lock:
            if clip not in self.clips:
                self.clips[clip] = {'regs': [
                    self.register(MT_CLIP, CLIP_AUDIO, self.on_clip_audio, clip),
                    self.register(MT_CLIP, CLIP_TEXT, self.on_clip_text, clip)]}
        self.say(f"keeping clip {clip} in {self.root}")
        self.send_state()

    def drop_clip(self, clip: int = None) -> None:
        with self.lock:
            for c in ([clip] if clip is not None else list(self.clips)):
                s = self.clips.pop(c, None)
                if s is None:
                    continue
                self.unregister(s['regs'])
                self.close(('clip', c))
                self.names.pop(('clip', c), None)
                self.say(f"no longer keeping clip {c}")
        self.send_state()

    # ── writing ───────────────────────────────────────────────────────────────

    def close(self, key) -> None:
        f = self.open.pop(key, None)
        if f is None:
            return
        f.close()
        self.closed.append(f)
        if f.seconds < 0.05:
            try:
                f.path.unlink()
            except OSError:
                pass
            return
        self.recent.insert(0, {'file': f.rel, 'seconds': round(f.seconds, 1),
                               'start': f.start, f.kind: f.number})
        del self.recent[20:]
        self.say(f"saved {f.rel} ({f.seconds:.0f} s)")
        self.send(REC_SAVED, [CHAR.make_tlv(f.rel, meta=META_FILE),
                              INT.make_tlv(f.number, meta=INT_META_INDEX),
                              UTIME.make_tlv(f.start, meta=UTIME_META_START),
                              INT.make_tlv(int(round(f.seconds * 1000)), meta=META_DURATION)])

    def write(self, kind: str, number: int, c: dict, mic: bool = False,
              minutes: int = 0) -> None:
        key = (kind, number)
        f = self.open.get(key)
        title = c['title'] if mic else ''
        if f is not None:
            new = (c['codec'] != f.codec or c['start'] - f.end > GAP
                   or (mic and title != f.title)
                   or (minutes and not mic and c['start'] >= f.start + minutes * 60))
            if new:
                self.close(key)
                f = None
        if f is None:
            named = self.names.pop(key, '')
            f = None
            for name in ([named, ''] if named else ['']):
                try:
                    f = File(self.root, kind, number, c['start'], c['codec'], title, name)
                    break
                except OSError as exc:
                    self.say(f"can't write {name or 'its file'} in {self.root}: {exc}"
                             + ('; using the usual name' if name else ''))
            if f is None:
                return
            self.open[key] = f
            self.say(f"writing {f.rel}")
        f.write(c)

    def text(self, kind: str, number: int, f: dict) -> None:
        start = f.get(('UTime', UTIME_META_START))
        if start is None:
            return
        files = [x for x in [self.open.get((kind, number))] if x is not None]
        files += [x for x in reversed(self.closed) if x.kind == kind and x.number == number]
        for x in files:
            if x.holds(start):
                x.text(f.get(('Int', META_SEQ), 0), start, f.get(('Int', META_DURATION), 0),
                       f.get(('Char', META_TEXT), ''))
                return

    # ── messages ──────────────────────────────────────────────────────────────

    def on_chunk(self, msg) -> None:
        c = chunk_from(fields(msg))
        if c is None:
            return
        with self.lock:
            s = self.stations.get(c['station'])
            if s is None:
                return
            mic = s['mic'] or bool(MIC_TITLE.match(c['title'] or ''))
            self.write('station', c['station'], c, mic, s['minutes'])

    def on_transcript(self, msg) -> None:
        f = fields(msg)
        with self.lock:
            st = f.get(('Int', INT_META_INDEX))
            if st in self.stations:
                self.text('station', st, f)

    def on_started(self, msg) -> None:
        f = fields(msg)
        with self.lock:
            st = f.get(('Int', INT_META_INDEX))
            if st in self.stations:
                self.stations[st]['mic'] = True
                self.close(('station', st))       # the next chunk starts its file

    def on_ended(self, msg) -> None:
        f = fields(msg)
        with self.lock:
            st = f.get(('Int', INT_META_INDEX))
            cur = self.open.get(('station', st))
            title = f"R{f.get(('Int', META_RUN), 0)}-{f.get(('Int', META_NUMBER), 0)}"
            if cur is not None and cur.title == title:
                self.close(('station', st))

    def on_clip_audio(self, msg) -> None:
        f = fields(msg)
        c = chunk_from(f)
        clip = f.get(('Int', INT_META_INDEX))
        if c is None or clip is None:
            return
        with self.lock:
            if clip in self.clips:
                self.write('clip', clip, c)

    def on_clip_text(self, msg) -> None:
        f = fields(msg)
        with self.lock:
            clip = f.get(('Int', INT_META_INDEX))
            if clip in self.clips:
                self.text('clip', clip, f)

    def name(self, kind: str, number: int, name: str) -> str:
        """Name the next file of a station or clip; '' if done, or why not."""
        key = (kind, number)
        kept = self.stations if kind == 'station' else self.clips
        if number not in kept:
            return (f'{kind} {number} is not being kept: '
                    f'{"Keep" if kind == "station" else "KeepClip"} it first')
        named, why = check_name(self.root, name)
        if why:
            return why
        try:
            (self.root / named).parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return f'can\'t make the folder {(self.root / named).parent}: {exc.strerror or exc}'
        self.names[key] = named
        going = self.open.get(key)
        self.say(f"{kind} {number}: the next file is {named}"
                 + (f" ({going.rel} carries on until it ends)" if going else ''))
        return ''

    def on_name(self, msg) -> None:
        f = fields(msg)
        clip = f.get(('Int', META_CLIP))
        kind, number = ('clip', clip) if clip is not None else ('station', f.get(('Int', INT_META_INDEX)))
        name = f.get(('Char', META_FILE), '')
        with self.lock:
            if number is None:
                why = 'Name needs Int[index] station (or Int[clip] clip)'
            else:
                why = self.name(kind, number, name)
            pending = self.names.get((kind, number), '') if not why else ''
        if why:
            self.say(f"Name refused: {why}")
        self.send(REC_NAMED, [INT.make_tlv(number if number is not None else 0, meta=INT_META_INDEX),
                              CHAR.make_tlv(pending or name, meta=META_FILE),
                              BOOL.make_tlv(not why, meta=META_OK),
                              CHAR.make_tlv(why or (f'the next file of {kind} {number} is '
                                                    f'{pending}'), meta=META_TEXT)]
                  + ([INT.make_tlv(clip, meta=META_CLIP)] if clip is not None else []),
                  channel=reply_channel(msg, 1))
        if not why:
            self.send_state()

    def on_keep(self, msg) -> None:
        f = fields(msg)
        st = f.get(('Int', INT_META_INDEX))
        if st is None:
            self.say("Keep needs Int[index] station")
            return
        self.keep(st, f.get(('Int', META_MINUTES), 60))

    def on_drop(self, msg) -> None:
        self.drop(fields(msg).get(('Int', INT_META_INDEX)))

    def on_keep_clip(self, msg) -> None:
        clip = fields(msg).get(('Int', INT_META_INDEX))
        if clip is None:
            self.say("KeepClip needs Int[index] clip")
            return
        self.keep_clip(clip)

    def on_drop_clip(self, msg) -> None:
        self.drop_clip(fields(msg).get(('Int', INT_META_INDEX)))

    def set_folder(self, folder: str) -> str:
        """Use this folder from the next file on; '' if done, or why not."""
        text = (folder or '').strip()
        if not text:
            return 'the folder is empty'
        p = Path(text).expanduser()
        if not p.is_absolute():
            p = Path.home() / p
        p = p.resolve()
        if p != self.within and self.within not in p.parents:
            return (f'{text} is not inside {self.within}: the recorder may only save inside '
                    f'that (--within on its command line, in umm.local.conf)')
        try:
            p.mkdir(parents=True, exist_ok=True)
            probe = p / '.umm-recorder-check'
            probe.write_bytes(b'')
            probe.unlink()
        except OSError as exc:
            return f'can\'t write in {p}: {exc.strerror or exc}'
        if p != self.root:
            self.root = p
            self.say(f"saving in {p} from the next file on")
        return ''

    def on_settings(self, msg) -> None:
        f = fields(msg)
        whys, done = [], []
        with self.lock:
            folder = f.get(('Char', META_FOLDER))
            if folder is not None:
                why = self.set_folder(folder)
                if why:
                    whys.append(why)
                else:
                    done.append(f'saving in {self.root}')
            days = f.get(('Int', META_DAYS))
            if days is not None:
                if days < 0:
                    whys.append('Int[days] can\'t be negative')
                else:
                    self.days = days
                    done.append(f'files kept {f"{days} days" if days else "until you delete them"}')
                    self.last_clean = 0.0
            root = str(self.root)
        if folder is None and days is None:
            whys.append('Settings needs Char[folder] or Int[days]')
        for why in whys:
            self.say(f"Settings refused: {why}")
        if done:
            self.say('; '.join(done))
            self.tick()
        self.send(REC_SET, [BOOL.make_tlv(not whys, meta=META_OK),
                            CHAR.make_tlv('; '.join(whys) or '; '.join(done), meta=META_TEXT),
                            CHAR.make_tlv(root, meta=META_FOLDER)],
                  channel=reply_channel(msg, 1))
        self.send_state()

    def on_status(self, msg) -> None:
        self.send_state(reply_channel(msg, 1))

    def send_state(self, channel: int = 1) -> None:
        with self.lock:
            doc = {'dir': str(self.root), 'within': str(self.within), 'days': self.days,
                   'stations': [{'station': st, 'minutes': s['minutes'], 'mic': s['mic']}
                                for st, s in sorted(self.stations.items())],
                   'clips': sorted(self.clips),
                   'writing': [{'file': f.rel, 'seconds': round(f.seconds, 1), k: n}
                               for (k, n), f in self.open.items()],
                   'recent': self.recent,
                   'names': [{k: n, 'file': v} for (k, n), v in self.names.items()]}
        self.send(REC_STATE, [JSON.make_tlv(json.dumps(doc))], channel=channel)

    # ── housekeeping ──────────────────────────────────────────────────────────

    def tick(self) -> None:
        now = time.time()
        with self.lock:
            for key, f in list(self.open.items()):
                if now - f.end > IDLE and now - f.start > IDLE:
                    self.close(key)
            self.closed = [f for f in self.closed if now - f.closed_at < LATE]
            if self.days and now - self.last_clean > 3600:
                self.last_clean = now
                self.clean(now - self.days * 86400)

    def clean(self, before: float) -> None:
        """Delete files older than Int[days]: only the recorder's own kinds of
        file, only in its folder, and never one being written."""
        writing = {f.path for f in self.open.values()}
        n = 0
        for p in self.root.glob('*/*/*'):
            if p.suffix in EXTS and p.is_file() and p not in writing \
                    and p.stat().st_mtime < before:
                try:
                    p.unlink()
                    n += 1
                except OSError:
                    pass
        for d in sorted(self.root.glob('*/*'), reverse=True):
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
        if n:
            self.say(f"deleted {n} files older than {self.days} days")

    def stop(self) -> None:
        with self.lock:
            for key in list(self.open):
                self.close(key)


def capability(mtype: int, root: str):
    from umm.capability import make_capability, SubtypeSpec, TLVSpec as T
    st = T(2, 'Int', 'The station.', meta=INT_META_INDEX, default='100')
    clip = T(2, 'Int', 'The clip.', meta=INT_META_INDEX, default='7')
    return make_capability(
        what='Recorder', instance=root, mtype=mtype,
        description='Saves stations\' audio (a radio station, the microphone\'s '
                    'recordings, a clip) to files, with what was said in them as .txt '
                    'and .srt beside each.',
        subtypes=[
            SubtypeSpec(REC_KEEP, 'Keep', 'Save this station.', 'in', input_tlvs=[
                st, T(2, 'Int', 'A radio station\'s audio in files of this length (the '
                                'microphone\'s: a file a recording).', unit='min',
                      meta=META_MINUTES, required=False, default='60', minimum=1)]),
            SubtypeSpec(REC_DROP, 'Drop', 'Stop saving a station (empty: every one).', 'in',
                        input_tlvs=[T(2, 'Int', 'The station.', meta=INT_META_INDEX,
                                      required=False)]),
            SubtypeSpec(REC_KEEP_CLIP, 'KeepClip', 'Save a clip.', 'in', input_tlvs=[clip]),
            SubtypeSpec(REC_DROP_CLIP, 'DropClip', 'Stop saving a clip (empty: every one).',
                        'in', input_tlvs=[T(2, 'Int', 'The clip.', meta=INT_META_INDEX,
                                            required=False)]),
            SubtypeSpec(REC_SETTINGS, 'Settings', 'Where to save, and how long to keep files.',
                        'in', response_subtype=REC_SET,
                        input_tlvs=[T(8, 'Char', 'The folder (~ is the home folder), inside '
                                                  'the one it was started with (--within).',
                                      meta=META_FOLDER, required=False),
                                    T(2, 'Int', 'Delete files older than this (0: keep '
                                                'them all).', unit='days', meta=META_DAYS,
                                      required=False, minimum=0)]),
            SubtypeSpec(REC_SET, 'SettingsDone', 'The answer to Settings.', 'out',
                        responds_to=REC_SETTINGS,
                        output_tlvs=[T(7, 'Bool', 'Done (true) or refused (false).', meta=META_OK),
                                     T(8, 'Char', 'What was done, or why not.', meta=META_TEXT),
                                     T(8, 'Char', 'The folder it saves in.', meta=META_FOLDER)]),
            SubtypeSpec(REC_STATUS, 'RecorderStatus', 'Ask what it is saving.', 'in',
                        response_subtype=REC_STATE),
            SubtypeSpec(REC_STATE, 'RecorderState', 'What it keeps, is writing, and saved '
                        'lately.', 'out',
                        output_tlvs=[T(18, 'JSON', 'dir, days, stations, clips, writing, '
                                                   'recent.')]),
            SubtypeSpec(REC_NAME, 'Name', 'The name of a station\'s (or clip\'s) next file, '
                        'inside the folder; a recording going on keeps its own.', 'in',
                        response_subtype=REC_NAMED, input_tlvs=[
                            T(2, 'Int', 'The station.', meta=INT_META_INDEX, default='100'),
                            T(8, 'Char', 'The name, without .mp3: a subfolder too, as '
                                         '"garden/fox".', meta=META_FILE),
                            T(2, 'Int', 'A clip instead of a station.', meta=META_CLIP,
                              required=False)]),
            SubtypeSpec(REC_NAMED, 'Named', 'The answer to Name.', 'out', responds_to=REC_NAME,
                        output_tlvs=[T(2, 'Int', 'The station or clip.', meta=INT_META_INDEX),
                                     T(8, 'Char', 'The name.', meta=META_FILE),
                                     T(7, 'Bool', 'Done (true) or refused (false).', meta=META_OK),
                                     T(8, 'Char', 'What happens, or why not.', meta=META_TEXT)]),
            SubtypeSpec(REC_SAVED, 'Saved', 'A file is finished.', 'out', output_tlvs=[
                T(8, 'Char', 'The file, inside the folder.', meta=META_FILE),
                T(2, 'Int', 'The station or clip.', meta=INT_META_INDEX),
                T(9, 'UTime', 'Its first sound.', meta=UTIME_META_START),
                T(2, 'Int', 'Length.', unit='ms', meta=META_DURATION)]),
        ])


def main() -> None:
    p = standard_parser('UMM Recorder Agent: saves stations\' audio and transcripts to files',
                        default_type=MT_RECORDER, default_name='Recorder')
    p.add_argument('--within', metavar='DIR', default=str(Path.home()),
                   help='the folder it may save in, Settings Char[folder] choosing where '
                        'inside it (default: the home folder)')
    p.add_argument('--quiet', action='store_true')
    args = parse_standard(p)
    within = Path(args.within).expanduser().resolve()
    if not within.is_dir():
        p.error(f'--within: no such folder: {args.within}')

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    rec = Recorder(agent, args.type, within, args.quiet, within=within)
    why = rec.set_folder(DEFAULT_FOLDER)      # until Settings Char[folder] says otherwise
    if why:
        rec.say(f"the default folder can't be used: {why}; saving in {within}")

    def stop(*_):
        rec.stop()
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, capability(args.type, str(within)))
    for sub, cb in ((REC_KEEP, rec.on_keep), (REC_DROP, rec.on_drop),
                    (REC_KEEP_CLIP, rec.on_keep_clip), (REC_DROP_CLIP, rec.on_drop_clip),
                    (REC_SETTINGS, rec.on_settings), (REC_STATUS, rec.on_status),
                    (REC_NAME, rec.on_name)):
        agent.register(mtype=args.type, subtype=sub, callback=cb)

    def ticker():
        while True:
            time.sleep(5)
            try:
                rec.tick()
            except Exception as exc:
                rec.say(f"housekeeping: {exc}")

    threading.Thread(target=ticker, daemon=True).start()
    print(f"[RECORDER] {args.name} (mtype {args.type}): ready, saving in {rec.root}; "
          f"Recorder,Keep Int[index] N to save a station", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass
    rec.stop()


if __name__ == '__main__':
    main()
