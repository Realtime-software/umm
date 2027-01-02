"""
media/video/video.py
=======================
Video Agent - plays a video file as messages, picture and sound together, at
its own speed, so a viewer anywhere the messages reach can show it.

mtype = 5512  (Video)

Receives:
    102  Play         [Char[file]] [Int[position-ms]] [settings]  play a file;
                      with no file, go on after a Pause, or play the last again
    103  Pause        -           hold it where it is
    104  Stop         -           stop
    105  Seek         Int[position-ms]   go to there
    106  Settings     settings    change the settings (they last until it
                                  restarts: put them in [startup.video] to keep them)
    107  VideoStatus  -           the answer is VideoState
Sends:
    101  Segment      Int[index] video, Int[seq], UTime[start], Int[duration-ms],
                      Int[width], Int[height], Char[codec] h264, Char[mime],
                      Raw[init], Raw[video]
    108  VideoState   Char[state] stopped, starting, playing, paused or finished,
                      Int[index], Char[file], Int[position-ms], Int[length-ms],
                      JSON settings, note, files, encoder, kbps, sound

Settings (each optional, in Settings or Play):
    Int[index] 1         the video number its segments carry
    Int[width] 1280      the picture's width, at most: a smaller file is not
                         made bigger, and the height keeps its shape
    Int[bitrate] 2500    kbit/s for the picture, 100 to 5000
    Bool[loop] false     play it again when it ends

    python3 -m media.video.video --files ~/umm/Video
    Send: Video,Play Char[file] "holiday.mp4"

Any file FFmpeg can read will do (MP4, M4V, MOV, MKV, WebM, AVI ...): the
picture is encoded again as H.264 and the sound as AAC, which every browser
plays, in Segments of about a second.  They go a little ahead of time (LEAD),
so a viewer always has the next ones ready and a slow moment does not show.

Play is a message anyone may send, so the agent plays only files inside the
folder it is started with (--files), and does not read others.  It needs PyAV
and numpy: runumm setup camera installs them, and runumm gives it that Python.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent, reply_channel
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.capability import register_capability_handler
from umm.core.messages import MAX_MSG_SIZE
from umm.types.builtin import JsonType
from media.camera.camera import _Sink, mp4_boxes, avc_mime, h264_encoder
from media.camera.sound import AacTrack
from media.video.common import (
    fields, VIDEO_CHANNEL, Outbox, INT, CHAR, MT_VIDEO, SEGMENT, PLAY, PAUSE, STOP, SEEK, SETTINGS,
    VIDEO_STATUS, VIDEO_STATE, META_STATE, META_WIDTH, META_BITRATE, META_LOOP, META_FILE,
    META_POSITION, META_LENGTH, INDEX, BOOL, segment_tlvs, segment_specs)

JSON = JsonType()
DEFAULTS = {'index': 1, 'width': 1280, 'bitrate': 2500, 'loop': False}
_FIELDS = [('index', 'Int', INDEX), ('width', 'Int', META_WIDTH),
           ('bitrate', 'Int', META_BITRATE), ('loop', 'Bool', META_LOOP)]
SUFFIXES = {'.mp4', '.m4v', '.mov', '.mkv', '.webm', '.avi', '.mpg', '.mpeg', '.ts', '.wmv',
            '.flv', '.ogv', '.3gp'}
MAX_FILES = 200        # names listed in VideoState
SEGMENT_S = 1.0        # a Segment's length
LEAD      = 3.0        # seconds the encoder may be ahead of the clock
MAX_FPS   = 30
STILL     = 0.25       # a picture held longer than this is sent again meanwhile
RATE      = 48000      # the sound: 48 kHz stereo AAC
AAC_KBPS  = 128
ROOM      = 4096       # of a message, for the fields beside the video


def settings_from(f: dict) -> dict:
    return {k: f[(t, m)] for k, t, m in _FIELDS if (t, m) in f}


def check(s: dict) -> str:
    if 'width' in s and not 160 <= s['width'] <= 1920:
        return 'width must be 160 to 1920'
    if 'bitrate' in s and not 100 <= s['bitrate'] <= 5000:
        return 'bitrate must be 100 to 5000 kbit/s'
    if 'index' in s and s['index'] < 0:
        return 'index must be 0 or more'
    return ''


class VideoError(Exception):
    pass


class Halted(Exception):
    """The playing was stopped, or replaced by another."""


# ── the encoder ───────────────────────────────────────────────────────────────

class Encoder:
    """Pictures and sound in, Segments out: one fragmented MP4 with both, cut
    at a keyframe every SEGMENT_S seconds.  Times are seconds from its start."""

    def __init__(self, width: int, height: int, kbps: int, sound: bool, on_segment) -> None:
        import av
        self.on_segment = on_segment
        self.size = (width, height)
        self.name = h264_encoder()
        if self.name is None:
            raise VideoError('this PyAV has no H.264 encoder')
        self.sink, self.init, self.count = _Sink(), None, 0
        # a fragment for each keyframe; the sound of a file that has none for a
        # while must not hold the picture back (max_interleave_delta, in us)
        self.out = av.open(self.sink, mode='w', format='mp4', options={
            'movflags': 'frag_keyframe+empty_moov+default_base_moof',
            'max_interleave_delta': '500000'})
        st = self.out.add_stream(self.name, rate=MAX_FPS)
        st.width, st.height, st.pix_fmt = width, height, 'yuv420p'
        st.time_base = Fraction(1, 1000)
        cc = st.codec_context
        cc.time_base = Fraction(1, 1000)
        cc.gop_size = 10 * MAX_FPS              # the keyframes are asked for, below
        cc.max_b_frames = 0
        cc.bit_rate = kbps * 1000
        # held to its bitrate, so that no Segment outgrows a message
        opts = {'maxrate': str(kbps * 1000), 'bufsize': str(kbps * 500)}
        if self.name == 'libx264':
            opts.update({'preset': 'veryfast', 'tune': 'zerolatency', 'forced-idr': '1',
                         'x264-params': 'scenecut=0'})
        cc.options = opts
        self.video, self.audio = st, None
        if sound:
            self.audio = AacTrack(self.out, RATE, 'stereo', AAC_KBPS)
        self.last_pts, self.next_key = -1, 0.0

    def picture(self, frame, t: float) -> None:
        import av
        kinds = av.video.frame.PictureType
        f = frame.reformat(width=self.size[0], height=self.size[1], format='yuv420p')
        key = t >= self.next_key - 0.001
        if key:
            self.next_key = (int(t / SEGMENT_S + 0.001) + 1) * SEGMENT_S
        f.pict_type = kinds.I if key else kinds.NONE
        self.last_pts = max(round(t * 1000), self.last_pts + 1)
        f.pts, f.time_base = self.last_pts, Fraction(1, 1000)
        if self.audio is not None and self.audio.end() < t - 1.0:
            self.audio.silence(t - 0.5)               # the file's sound has stopped, or not begun
        self.out.mux(self.video.encode(f))
        self.drain()

    def sound(self, samples, t: float) -> None:
        """Stereo samples at RATE, the first at time t."""
        if self.audio is not None:
            self.audio.put(samples, t)

    def mime(self) -> str:
        return avc_mime(self.init or b'') + (', mp4a.40.2' if self.audio is not None else '')

    def drain(self) -> None:
        boxes, _ = mp4_boxes(self.sink.buf)
        keep = i = 0
        while i < len(boxes):
            kind, data = boxes[i]
            if kind == 'moof':
                if i + 1 >= len(boxes):
                    break                       # its mdat is still coming
                data += boxes[i + 1][1]
                i += 1
                self.count += 1
                self.on_segment(self.count, self.init or b'', data, self.mime())
            elif kind == 'ftyp':
                self.init = data
            elif kind == 'moov':
                self.init = (self.init or b'') + data
            keep += len(data)
            i += 1
        del self.sink.buf[:keep]

    def abandon(self) -> None:
        """Close it with nothing more to send."""
        try:
            self.out.close()
        except Exception:
            pass

    def close(self) -> None:
        """The last, shorter Segment."""
        if self.audio is not None:
            self.audio.silence(self.last_pts / 1000 + 0.1)
        self.out.mux(self.video.encode(None))
        if self.audio is not None:
            self.audio.close()
        self.out.close()
        self.drain()


# ── playing one file ──────────────────────────────────────────────────────────

def upright(frame, turn):
    """A phone's picture the right way up: files say how far to turn it."""
    if not turn:
        return frame
    import av
    import numpy
    a = frame.to_ndarray(format='rgb24')
    return av.VideoFrame.from_ndarray(numpy.ascontiguousarray(numpy.rot90(a, turn // 90)),
                                      format='rgb24')


class Playing:
    """One run through a file, from a position to its end, on a thread of its
    own.  The clock says where a viewer is; the encoder keeps up to LEAD
    seconds ahead of it, and both hold still while it is paused."""

    def __init__(self, path: Path, start: float, settings: dict, paused: bool,
                 on_segment, on_event, clock=time.monotonic) -> None:
        self.path, self.start_at, self.settings = path, start, dict(settings)
        self.on_segment, self.on_event, self.clock = on_segment, on_event, clock
        self.cond = threading.Condition()
        self.halted = False
        self.at, self.since = 0.0, None         # played so far, and since when it runs
        self.paused = paused
        self.length, self.sound, self.encoder = 0.0, False, ''
        self.late = 0.0
        self.began = time.time()
        self.thread = threading.Thread(target=self.run, name='video', daemon=True)

    def begin(self) -> None:
        self.thread.start()

    # the clock
    def played(self) -> float:
        return self.at + (self.clock() - self.since if self.since is not None else 0.0)

    def position(self) -> float:
        p = self.start_at + self.played()
        return min(p, self.length) if self.length else p

    def pause(self, on: bool) -> None:
        with self.cond:
            if on == self.paused:
                return
            self.paused = on
            if on:
                self.at, self.since = self.played(), None
            elif self.encoder:                  # not before the first picture
                self.since = self.clock()
            self.cond.notify_all()

    def halt(self) -> None:
        with self.cond:
            self.halted = True
            self.cond.notify_all()

    def wait_for(self, t: float) -> None:
        """Until the clock reads t (seconds from the start of the run)."""
        with self.cond:
            while not self.halted:
                left = t - self.played()
                if left <= 0:
                    return
                self.cond.wait(None if self.since is None else min(left, 1.0))
            raise Halted

    def run(self) -> None:
        why = ''
        try:
            self.play()
        except Halted:
            return
        except VideoError as exc:
            why = str(exc)
        except Exception as exc:
            why = f'{self.path.name}: {exc}'
        self.on_event(self, 'failed' if why else 'finished', why)

    def play(self) -> None:
        import av
        try:
            box = av.open(str(self.path))
        except Exception as exc:
            raise VideoError(f'cannot read {self.path.name}: {exc}') from None
        with box:
            # not a cover picture; PyAV before 14 (macOS 10.13) can't say which is one
            pictures = next((s for s in box.streams.video if not hasattr(s, 'disposition')
                             or not s.disposition & av.stream.Disposition.attached_pic), None)
            if pictures is None:
                raise VideoError(f'{self.path.name} has no video in it')
            pictures.thread_type = 'AUTO'
            sounds = box.streams.audio[0] if box.streams.audio else None
            base = (box.start_time or 0) / av.time_base
            self.length = (box.duration or 0) / av.time_base
            if self.length and self.start_at >= self.length:
                self.start_at = 0.0
            if self.start_at > 0:
                box.seek(int((self.start_at + base) * av.time_base))
            self.sound = sounds is not None
            self.pump(box, pictures, sounds, base + self.start_at)

    def pump(self, box, pictures, sounds, origin: float) -> None:
        import av
        resampler = (av.AudioResampler(format='fltp', layout='stereo', rate=RATE)
                     if sounds is not None else None)
        enc, last, last_t, end = None, None, None, 0.0
        early = []                              # sound from before the first picture
        try:
            for packet in box.demux([s for s in (pictures, sounds) if s is not None]):
                try:
                    frames = packet.decode()
                except av.error.InvalidDataError:
                    continue                        # a damaged bit: go on after it
                for frame in frames:
                    if self.halted:
                        raise Halted
                    if frame.time is None:
                        continue
                    t = frame.time - origin
                    if isinstance(frame, av.AudioFrame):
                        if t + frame.samples / frame.sample_rate <= 0:
                            continue
                        for f in resampler.resample(frame):
                            a = f.to_ndarray()
                            if t < 0:
                                a, t = a[:, round(-t * RATE):], 0.0
                            if enc is None:         # before the first picture: wait for it
                                early.append((a, t))
                            else:
                                enc.sound(a, t)
                            t += a.shape[1] / RATE
                        continue
                    if t < -0.001:
                        continue
                    if last_t is not None and t - last_t < 1 / MAX_FPS - 0.004:
                        continue                    # 50 and 60 fps: every other one
                    frame = upright(frame, getattr(frame, 'rotation', 0))
                    if enc is None:
                        enc = self.make_encoder(frame)
                        t = min(t, 0.0)             # the first picture shows from the start
                        for a, at in early:
                            enc.sound(a, at)
                    while last is not None and t - last_t > STILL:
                        last_t += STILL / 1.25      # a still picture: Segments must go on
                        self.wait_for(last_t - LEAD)
                        enc.picture(last, last_t)
                    self.wait_for(t - LEAD)
                    behind = self.played() - t      # this machine cannot keep up: the clock waits
                    if behind > 0:
                        with self.cond:
                            self.at -= behind
                            self.late += behind
                    enc.picture(frame, max(t, 0.0))
                    last, last_t = frame, max(t, 0.0)
                    end = last_t
            if enc is None:
                raise VideoError(f'no pictures in {self.path.name}'
                                 + (' after there' if self.start_at else ''))
            enc.close()
            enc = None
        finally:
            if enc is not None:                 # stopped, or it failed: never just dropped
                enc.abandon()
        if not self.length:
            self.length = self.start_at + end
        self.wait_for(end)

    def make_encoder(self, frame) -> Encoder:
        w = min(self.settings['width'], frame.width) & ~1
        h = max(2, round(w * frame.height / frame.width) & ~1)
        enc = Encoder(w, h, self.settings['bitrate'], self.sound,
                      lambda seq, init, video, mime: self.on_segment(
                          self, seq, self.began + (seq - 1) * SEGMENT_S, w, h, mime, init,
                          video))
        with self.cond:
            self.encoder = enc.name
            if not self.paused:
                self.since = self.clock()
        self.on_event(self, 'started', '')
        return enc


# ── the agent ─────────────────────────────────────────────────────────────────

class Video:
    def __init__(self, agent, mtype: int, folder: Path, quiet: bool = False,
                 make_playing=Playing) -> None:
        self.agent, self.mtype, self.folder, self.quiet = agent, mtype, folder, quiet
        self.make_playing = make_playing
        self.lock = threading.RLock()
        self.outbox = Outbox(agent, self.say)
        self.settings = dict(DEFAULTS)
        self.state, self.note = 'stopped', ''
        self.file, self.playing = '', None
        self.sent = []                          # (time, bytes) of the last Segments
        self.segments = 0

    def say(self, text: str) -> None:
        if not self.quiet:
            print(f"[VIDEO] {text}", flush=True)

    def send(self, subtype: int, tlvs: list, channel: int = 1) -> None:
        self.outbox.send(mtype=self.mtype, subtype=subtype, tlvs=tlvs, channel=channel)

    # ── the files ─────────────────────────────────────────────────────────────

    def files(self) -> list:
        """The videos in the folder and those inside it, by name."""
        out = []
        for top, dirs, names in os.walk(self.folder):
            dirs[:] = sorted(d for d in dirs if not d.startswith('.'))
            for n in sorted(names, key=str.lower):
                if Path(n).suffix.lower() in SUFFIXES and not n.startswith('.'):
                    out.append((Path(top) / n).relative_to(self.folder).as_posix())
                    if len(out) >= MAX_FILES:
                        return out
        return out

    def path(self, name: str) -> Path:
        p = (self.folder / name).resolve()
        if self.folder not in p.parents:
            raise VideoError(f'only files in {self.folder} may be played')
        if not p.is_file():
            raise VideoError(f'no such file in {self.folder}: {name}')
        return p

    # ── playing ───────────────────────────────────────────────────────────────

    def run(self, path: Path, start: float, paused: bool = False) -> None:
        """Play path from start, in place of what is playing (lock held)."""
        self.end()
        self.sent, self.segments = [], 0
        self.state = 'paused' if paused else 'starting'
        self.playing = self.make_playing(path, start, self.settings, paused, self.on_segment,
                                         self.on_event)
        self.playing.begin()

    def end(self) -> None:
        p, self.playing = self.playing, None
        if p is not None:
            p.halt()

    def on_segment(self, playing, seq, start, w, h, mime, init, video) -> None:
        with self.lock:
            if playing is not self.playing:
                return
            if len(init) + len(video) + ROOM > MAX_MSG_SIZE:
                why = 'a segment was too big for a message, and left out: use a lower bitrate'
                if self.note != why:
                    self.note = why
                    self.send_state()
                return
            self.segments = seq
            now = time.time()
            self.sent = [(t, n) for t, n in self.sent if t > now - 5] + [(now, len(video))]
            self.send(SEGMENT, segment_tlvs(self.settings['index'], seq, start,
                                            round(SEGMENT_S * 1000), w, h, mime, init, video), channel=VIDEO_CHANNEL)

    def on_event(self, playing, what: str, why: str) -> None:
        with self.lock:
            if playing is not self.playing:
                return
            if what == 'started':
                if self.state == 'starting':
                    self.state = 'playing'
                self.say(f'playing {self.file}')
            elif what == 'finished' and self.settings['loop']:
                self.run(playing.path, 0.0)
            else:
                self.playing = None
                self.state = 'stopped' if what == 'failed' else 'finished'
                self.note = why
                self.say(why or f'{self.file} finished')
        self.send_state()

    # ── messages ──────────────────────────────────────────────────────────────

    def refuse(self, why: str) -> None:
        self.note = why
        self.say(f'refused: {why}')
        self.send_state()

    def play(self, file=None, position=None, new=None) -> None:
        why = check(new or {})
        if not why and position is not None and position < 0:
            why = 'position-ms must be 0 or more'
        if why:
            return self.refuse(why)
        with self.lock:
            try:
                if not file and self.playing is None and not self.file:
                    raise VideoError('say which file to play: Video,Play Char[file] "NAME"')
                path = self.path(file or self.file)
            except VideoError as exc:
                return self.refuse(str(exc))
            self.settings.update(new or {})
            self.note = ''
            if not file and position is None and self.playing is not None:
                self.playing.pause(False)               # go on
                if self.state == 'paused':
                    self.state = 'playing' if self.playing.encoder else 'starting'
            else:
                self.file = path.relative_to(self.folder).as_posix()
                self.run(path, (position or 0) / 1000)
        self.send_state()

    def pause(self) -> None:
        with self.lock:
            if self.playing is not None:
                self.playing.pause(True)
                self.state = 'paused'
        self.send_state()

    def stop(self) -> None:
        with self.lock:
            self.end()
            self.state, self.note = 'stopped', ''
        self.send_state()

    def seek(self, position) -> None:
        if position is None or position < 0:
            return self.refuse('Seek needs Int[position-ms], 0 or more')
        with self.lock:
            if self.playing is None:
                return self.refuse('nothing is playing: Play takes Int[position-ms] too')
            self.note = ''
            self.run(self.playing.path, position / 1000, paused=self.state == 'paused')
        self.send_state()

    def change(self, new: dict) -> None:
        why = check(new)
        if why:
            return self.refuse(why)
        with self.lock:
            again = any(new.get(k, self.settings[k]) != self.settings[k]
                        for k in ('index', 'width', 'bitrate'))
            self.settings.update(new)
            self.note = ''
            if again and self.playing is not None:      # the same place, encoded anew
                self.run(self.playing.path, self.playing.position(),
                         paused=self.state == 'paused')
        self.send_state()

    def send_state(self, channel: int = 1) -> None:
        with self.lock:
            p = self.playing
            span = self.sent[-1][0] - self.sent[0][0] if len(self.sent) > 1 else 0
            note = self.note
            if not note and p is not None and p.late > 2:
                note = (f'this computer cannot encode it fast enough ({p.late:.0f} s behind so '
                        'far): a smaller width is quicker')
            doc = {'settings': dict(self.settings), 'note': note, 'folder': str(self.folder),
                   'files': self.files(), 'segments': self.segments,
                   'encoder': p.encoder if p else '', 'sound': bool(p and p.sound),
                   'kbps': round(sum(n for _, n in self.sent[1:]) * 8 / 1000 / span)
                   if span else 0}
            tlvs = [CHAR.make_tlv(self.state, meta=META_STATE),
                    INT.make_tlv(self.settings['index'], meta=INDEX),
                    CHAR.make_tlv(self.file, meta=META_FILE),
                    INT.make_tlv(round(p.position() * 1000) if p else 0, meta=META_POSITION),
                    INT.make_tlv(round(p.length * 1000) if p else 0, meta=META_LENGTH),
                    JSON.make_tlv(json.dumps(doc))]
        self.send(VIDEO_STATE, tlvs, channel=channel)

    def on_play(self, msg) -> None:
        f = fields(msg)
        self.play(f.get(('Char', META_FILE)), f.get(('Int', META_POSITION)), settings_from(f))

    def on_pause(self, msg) -> None:
        self.pause()

    def on_stop(self, msg) -> None:
        self.stop()

    def on_seek(self, msg) -> None:
        self.seek(fields(msg).get(('Int', META_POSITION)))

    def on_settings(self, msg) -> None:
        self.change(settings_from(fields(msg)))

    def on_status(self, msg) -> None:
        self.send_state(reply_channel(msg, 1))


# ── capability ────────────────────────────────────────────────────────────────

def capability(mtype: int, name: str):
    from umm.capability import make_capability, SubtypeSpec, TLVSpec as T
    sets = [T(2, 'Int', 'The video number its segments carry (default 1).', meta=INDEX,
              required=False, minimum=0),
            T(2, 'Int', 'Width of the picture, at most.', unit='px', meta=META_WIDTH,
              required=False, minimum=160, maximum=1920),
            T(2, 'Int', 'Bitrate of the picture.', unit='kbit/s', meta=META_BITRATE,
              required=False, minimum=100, maximum=5000),
            T(BOOL.TYPE_ID, 'Bool', 'Play it again when it ends.', meta=META_LOOP, required=False)]
    where = T(2, 'Int', 'Where in the file.', unit='ms', meta=META_POSITION, minimum=0)
    opt_where = T(2, 'Int', 'Where to start (default: the beginning).', unit='ms',
                  meta=META_POSITION, required=False, minimum=0)
    return make_capability(
        what='Video', instance=name, mtype=mtype,
        description='Plays a video file as messages, picture and sound together, for any '
                    'viewer to show.',
        subtypes=[
            SubtypeSpec(PLAY, 'Play', 'Play a file from its folder. With no file: go on after '
                        'a Pause, or play the last one again.', 'in',
                        input_tlvs=[T(8, 'Char', 'The file, inside the agent\'s folder.',
                                      meta=META_FILE, required=False), opt_where] + sets),
            SubtypeSpec(PAUSE, 'Pause', 'Hold it where it is. Play goes on.', 'in'),
            SubtypeSpec(STOP, 'Stop', 'Stop.', 'in'),
            SubtypeSpec(SEEK, 'Seek', 'Go to another place in the file.', 'in',
                        input_tlvs=[where]),
            SubtypeSpec(SETTINGS, 'Settings', 'Change the settings, until the agent restarts '
                        '(keep them in [startup.video]).', 'in', input_tlvs=sets),
            SubtypeSpec(VIDEO_STATUS, 'VideoStatus', 'Ask what it is doing.', 'in',
                        response_subtype=VIDEO_STATE),
            SubtypeSpec(VIDEO_STATE, 'VideoState', 'What it is doing, on every change.', 'out',
                        output_tlvs=[
                            T(8, 'Char', 'stopped, starting, playing, paused or finished.',
                              meta=META_STATE),
                            T(2, 'Int', 'Video number.', meta=INDEX),
                            T(8, 'Char', 'The file.', meta=META_FILE), where,
                            T(2, 'Int', 'The file\'s length.', unit='ms', meta=META_LENGTH),
                            T(18, 'JSON', 'settings, note, folder, files, encoder, kbps, '
                                          'sound.')]),
            SubtypeSpec(SEGMENT, 'Segment', 'About a second of picture and sound: one fragment '
                        'of an MP4, from a keyframe, with the start-up part it needs.', 'out',
                        output_tlvs=segment_specs()),
        ])


def main() -> None:
    p = standard_parser('UMM Video Agent: plays a video file as messages, with its sound',
                        default_type=MT_VIDEO, default_name='Video')
    p.add_argument('--files', metavar='DIR', default='~/umm/Video',
                   help='the folder whose files Play may play (default ~/umm/Video)')
    p.add_argument('--quiet', action='store_true', help='don\'t print as it goes')
    args = parse_standard(p)
    folder = Path(args.files).expanduser()
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        p.error(f'--files {folder}: {exc}')
    folder = folder.resolve()

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    video = Video(agent, args.type, folder, args.quiet)

    def stop(*_):
        try:
            video.stop()
            time.sleep(0.2)                     # its last VideoState
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, capability(args.type, args.name))
    for sub, cb in ((PLAY, video.on_play), (PAUSE, video.on_pause), (STOP, video.on_stop),
                    (SEEK, video.on_seek), (SETTINGS, video.on_settings),
                    (VIDEO_STATUS, video.on_status)):
        agent.register(mtype=args.type, subtype=sub, callback=cb)
    print(f"[VIDEO] {args.name} (mtype {args.type}): ready, playing files from {folder}",
          flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass
    video.stop()


if __name__ == '__main__':
    main()
