"""
media/radio/mic.py
=====================
Microphone Agent - records when it hears a sound loud enough, like a
sound-triggered recorder.  It listens, measures the level, keeps a few seconds
from before the sound, and decides when a recording starts and ends.  While
it records it sends ordinary AudioChunk messages (5500,101) under a station
number of its own, so the player plays it, the transcriber writes it down, the
clip agent finds words in it and the recorder (recorder.py) saves it.

mtype = 5504  (Mic)

Receives:
    101  Wait        [settings]   wait for a sound at the trigger level, then record
    102  Record      [settings]   record now, without waiting for a sound
    103  Stop        -            end a recording now, and stop listening
    104  Finish      -            let a recording end as usual, then stop listening
                                  (straight away if none is going)
    105  Settings    settings     change the settings (they last until it restarts:
                                  put them in [startup.radio-mic] to keep them)
    106  MicStatus   -            the answer is MicState
    108  Monitor     [Int[seconds]]  open the microphone for that long (default 60,
                                  0 closes it) just to send its level, to set the
                                  trigger level by
Sends:
    107  MicState    Char[state], Int[index] station, Int[run], Int[number],
                     Int[level], JSON settings - on every change
    110  Level       Int[index] station, Int[level], Int[trigger], Char[state]
                     - the loudest in each period (Int[every] ms) while it listens
    111  Loud        Int[index] station, Int[level]  - the sound reached the trigger
    112  Quiet       Int[index] station  - and then stayed below it (Threshold: below
                                         the threshold level) for the countdown
    113  RecordingStarted  Int[index] station, Int[run], Int[number], Char[cause],
                     Int[level], UTime[start], Int[pre] s from before the trigger
    114  RecordingEnded    Int[index] station, Int[run], Int[number], Char[why],
                     Int[duration-ms]
    5500,101 AudioChunk  the recording, Char[title] "R<run>-<number>"

Settings (each optional, in Settings, Wait or Record; in Wait and Record they
apply to that session only, like a schedule's own Re-trigger switch):
    Int[trigger] 60       the level, 0 (silence) to 100 (loudest), that starts one
    Char[mode] timer      timer: a fixed length; threshold: while the sound lasts
    Int[length] 30        Timer: seconds (0: until Stop or Finish)
    Int[threshold]        Threshold: the level that keeps it going (default: trigger)
    Int[countdown] 5      Threshold: seconds of quiet that end it
    Int[pre] 2            seconds kept from before the trigger, up to 10
    Int[trim] 0           end it this many seconds after the last sound (0: off)
    Bool[retrigger] false wait for the next sound when one ends
    Int[station] 100      the station number its chunks carry
    Int[duration-ms] 5000 chunk length
    Int[bitrate] 64       MP3 kbit/s
    Int[every] 1000       ms between Level messages (0: none)
    Char[device] default  the microphone: default, a device (macOS ":1", Linux
                          "hw:1,0"), or file:NAME, a file in --files played as
                          if it were the microphone (for trying settings out)

The level is the sound's RMS in dBFS plus 100, as Recorder with Trigger
measures it: about 0 for silence, 100 for the loudest the microphone takes.
It is relative, not a sound meter's decibels: set the trigger against the
Level messages (or the bar on its tab) where it will listen.

A schedule is two timer messages, a Wait and a Finish:
    Timer,Request UTime[start] 22:00 Int[days] 1 Msg{Mic,Wait Bool[retrigger] true}
    Timer,Request UTime[start] 06:00 Int[days] 1 Msg{Mic,Finish}

    python3 -m media.radio.mic            (needs PyAV and numpy:
                                              runumm setup camera installs both)

The microphone is open only while it waits, records or monitors; MicState
says which.  On a Mac, the first time, macOS asks to let the app that started
UMM use the microphone.
"""

from __future__ import annotations

import collections
import errno
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from umm.agent import UMMAgent, reply_channel
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.capability import register_capability_handler
from umm.core.meta import INT_META_INDEX, UTIME_META_START
from umm.types.builtin import BoolType, JsonType
from media.radio.common import (
    fields, chunk_tlvs, Outbox, INT, CHAR, UTIME, MT_RADIO, AUDIO_CHUNK, MT_MIC,
    MIC_WAIT, MIC_RECORD, MIC_STOP, MIC_FINISH, MIC_SETTINGS, MIC_STATUS, MIC_STATE,
    MIC_MONITOR, MIC_LEVEL, MIC_LOUD, MIC_QUIET, MIC_STARTED, MIC_ENDED,
    META_TRIGGER, META_MODE, META_LENGTH, META_THRESHOLD, META_COUNTDOWN, META_PRE,
    META_TRIM, META_RETRIGGER, META_EVERY, META_DEVICE, META_LEVEL, META_RUN,
    META_NUMBER, META_CAUSE, META_WHY, META_SECONDS, META_STATION, META_DURATION,
    META_BITRATE, META_STATE)

BOOL, JSON = BoolType(), JsonType()
RATE = 44100                     # samples a second, mono
BLOCK = RATE // 20               # 50 ms: the level is measured per block
MAX_PRE = 10
LOOK = 30.0                      # seconds between looks for a microphone that is not there
RESUME = 'UMM_MIC_RESUME'        # what to carry on with, when it starts itself afresh
EPS = 1e-6                       # block times add up to a little under a whole second

DEFAULTS = {'trigger': 60, 'mode': 'timer', 'length': 30, 'threshold': None,
            'countdown': 5, 'pre': 2, 'trim': 0, 'retrigger': False,
            'station': 100, 'chunk': 5000, 'bitrate': 64, 'every': 1000,
            'device': 'default'}

# (setting, type, meta) as they are read from a message
_FIELDS = [('trigger', 'Int', META_TRIGGER), ('mode', 'Char', META_MODE),
           ('length', 'Int', META_LENGTH), ('threshold', 'Int', META_THRESHOLD),
           ('countdown', 'Int', META_COUNTDOWN), ('pre', 'Int', META_PRE),
           ('trim', 'Int', META_TRIM), ('retrigger', 'Bool', META_RETRIGGER),
           ('station', 'Int', META_STATION), ('chunk', 'Int', META_DURATION),
           ('bitrate', 'Int', META_BITRATE), ('every', 'Int', META_EVERY),
           ('device', 'Char', META_DEVICE)]


def settings_from(f: dict) -> dict:
    """The settings a message gives: only those it has."""
    return {name: f[(typ, meta)] for name, typ, meta in _FIELDS if (typ, meta) in f}


def check(s: dict) -> str:
    """Why these settings can't be used, or ''."""
    if s.get('mode', 'timer') not in ('timer', 'threshold'):
        return 'Char[mode] is timer or threshold'
    for k in ('trigger', 'threshold'):
        if s.get(k) is not None and not 0 <= s[k] <= 100:
            return f'Int[{k}] is a level from 0 to 100'
    for k in ('length', 'countdown', 'pre', 'trim', 'every'):
        if s.get(k) is not None and s[k] < 0:
            return f'Int[{k}] can\'t be negative'
    if s.get('countdown') == 0:
        return 'Int[countdown] is at least 1 second'
    if s.get('chunk') is not None and not 1000 <= s['chunk'] <= 60000:
        return 'Int[duration-ms] (the chunk) is from 1000 to 60000'
    if s.get('bitrate') is not None and s['bitrate'] not in (32, 48, 56, 64, 80, 96, 112, 128,
                                                             160, 192, 224, 256, 320):
        return 'Int[bitrate] is an MP3 bitrate such as 64, 96 or 128'
    return ''


# ── the microphone and the encoder (PyAV and numpy, loaded only when used) ────

STANDARD_RATES = (8000, 11025, 16000, 22050, 24000, 32000, 44100, 48000, 88200, 96000,
                  176400, 192000)


def measured_rate(frames, time_base: float, said: int) -> int:
    """The sample rate frames really come at: (pts, samples) of each, in
    order, timed by their pts.  The first frame is left out (a device's first
    may come late), and the answer is the nearest standard rate.  Without
    timestamps, the rate the device said."""
    pts = [(p, n) for p, n in frames[1:] if p is not None]
    if len(pts) < 3 or not time_base:
        return said
    span = (pts[-1][0] - pts[0][0]) * time_base
    if span <= 0:
        return said
    rate = sum(n for _, n in pts[:-1]) / span
    best = min(STANDARD_RATES, key=lambda r: abs(r - rate))
    return best if abs(best - rate) / rate < 0.03 else int(round(rate))


class SourceError(Exception):
    pass


class Source:
    """Reads the microphone (or a file) on a thread of its own, and hands
    50 ms blocks of 16-bit mono PCM, with their level, to on_block(pcm, level, t)."""

    def __init__(self, device: str, files: Path, on_block, on_end) -> None:
        self.device, self.files = device, files
        self.on_block, self.on_end = on_block, on_end
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stopping.set()

    def run(self) -> None:
        why = ''
        try:
            self.read()
        except Exception as exc:
            why = str(exc) or exc.__class__.__name__
        self.on_end(self, '' if self.stopping.is_set() else (why or 'the source ended'))

    def read(self) -> None:
        try:
            import numpy as np
            import av
        except ImportError:
            raise SourceError('the microphone agent needs PyAV and numpy: run '
                              '"./runumm setup camera", which installs both, or '
                              'pip install av numpy for its Python')
        self.np = np
        dev = self.device
        if dev.startswith('file:'):
            return self.read_av(av, self.file_path(dev[5:]), None, {}, paced=True)
        if sys.platform == 'darwin':
            name = dev if dev != 'default' else ':default'
            if not name.startswith(':'):
                name = ':' + name
            return self.read_av(av, name, 'avfoundation', {}, paced=False)
        if sys.platform.startswith('linux'):
            # arecord uses the system's own ALSA and its settings; the ALSA
            # inside PyAV's wheel can't find them ("Unknown PCM default")
            if shutil.which('arecord') or 'alsa' not in av.formats_available:
                return self.read_arecord(dev)
            return self.read_av(av, dev, 'alsa', {}, paced=False)
        raise SourceError(f'no microphone support on {sys.platform} yet: use file:NAME')

    def file_path(self, name: str) -> Path:
        if self.files is None:
            raise SourceError('file: needs the agent started with --files DIR')
        path = (self.files / name).resolve()
        if self.files not in path.parents or not path.is_file():
            raise SourceError(f'no such file in {self.files}: {name}')
        return path

    def blocks_out(self, pcm, t: float) -> None:
        """pcm: int16 samples; split into BLOCKs, each with its level."""
        np = self.np
        self._pending = np.concatenate([self._pending, pcm]) if len(self._pending) else pcm
        while len(self._pending) >= BLOCK and not self.stopping.is_set():
            b, self._pending = self._pending[:BLOCK], self._pending[BLOCK:]
            x = b.astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(x * x)))
            level = max(0.0, 20 * np.log10(rms) + 100) if rms > 0 else 0.0
            self.on_block(b.tobytes(), level, self.t)
            self.t += BLOCK / RATE

    def read_av(self, av, name, fmt, options, paced: bool) -> None:
        try:
            container = av.open(name, format=fmt, options=options)
        except Exception as exc:
            hint = (' (on a Mac, allow the microphone for the app that started UMM: System '
                    'Settings, Privacy & Security, Microphone)' if fmt == 'avfoundation' else '')
            raise SourceError(f'the microphone could not be opened: {exc}{hint}')
        resampler = av.AudioResampler(format='s16', layout='mono', rate=RATE)
        self._pending, self.t = self.np.zeros(0, dtype=self.np.int16), time.time()
        t0 = self.t
        stream = container.streams.audio[0]
        said = stream.rate
        rate, early = (said if paced else None), []
        try:
            for frame in self.frames(container):
                if self.stopping.is_set():
                    return
                if rate is None:
                    # A Mac's microphone may say one rate and send another
                    # (192000 said, 96000 sent): believe the frames' own
                    # timestamps, over the first 40 frames.
                    early.append(frame)
                    if len(early) < 40:
                        continue
                    rate = measured_rate([(f.pts, f.samples) for f in early],
                                         float(stream.time_base or 0), said)
                    if rate != said:
                        print(f"[MIC] the microphone says {said} Hz but sends {rate} Hz: "
                              f"using {rate}", flush=True)
                    todo, early = early, []
                else:
                    todo = [frame]
                for f in todo:
                    f.sample_rate = rate
                    for out in resampler.resample(f):
                        self.blocks_out(out.to_ndarray().reshape(-1), self.t)
                if paced:                      # a file goes at the microphone's pace
                    wait = self.t - time.time()
                    if wait > 0 and self.stopping.wait(wait):
                        return
        finally:
            container.close()
        if not self.stopping.is_set() and paced:
            raise SourceError(f'the file ended ({self.t - t0:.0f} s)')

    def frames(self, container):
        """The audio frames, waiting when there are none yet: a live device
        (avfoundation on a Mac) answers "try again" (EAGAIN, errno 35) until
        it has sound, which is not an error."""
        stream = container.streams.audio[0]
        packets = container.demux(stream)
        tries = 0
        while not self.stopping.is_set():
            try:
                packet = next(packets)
            except StopIteration:
                return
            except OSError as exc:              # av.error.BlockingIOError is one
                if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK) or tries > 10000:
                    raise
                tries += 1                      # up to about 10 s of no sound at all
                time.sleep(0.001)
                packets = container.demux(stream)
                continue
            tries = 0
            yield from packet.decode()

    def read_arecord(self, dev: str) -> None:
        """With the default microphone, the first one there is if the system has
        no default that works, as on a Raspberry Pi with a USB microphone."""
        self._pending, self.t = self.np.zeros(0, dtype=self.np.int16), time.time()
        why = self.arecord(dev)
        for name in linux_mics() if why and dev == 'default' else []:
            if self.arecord(name) is None:
                return
        if why:
            raise SourceError(f'arecord stopped: {why} (is a microphone plugged in? arecord -l '
                              f'lists them; Char[device] "plughw:1,0" picks card 1)')

    def arecord(self, dev: str) -> Optional[str]:
        """Read this device until stopped.  Returns why it would not start, or
        None; raises SourceError if it stops later."""
        cmd = ['arecord', '-q', '-t', 'raw', '-f', 'S16_LE', '-c', '1', '-r', str(RATE)]
        if dev != 'default':
            cmd += ['-D', dev]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError:
            raise SourceError('no microphone support: this PyAV has no ALSA, and arecord '
                              'is not installed (sudo apt install alsa-utils)')
        heard = False
        try:
            while not self.stopping.is_set():
                data = proc.stdout.read(BLOCK * 2)
                if not data:
                    err = proc.stderr.read().decode('utf-8', 'replace').strip() or 'no sound'
                    if heard:
                        raise SourceError(f'arecord stopped: {err}')
                    return err
                heard = True
                self.blocks_out(self.np.frombuffer(data, dtype=self.np.int16), self.t)
        finally:
            proc.kill()
        return None


def linux_mics() -> list:
    """arecord's names for the sound cards that can record: plughw:1,0."""
    if not shutil.which('arecord'):
        return []
    try:
        out = subprocess.run(['arecord', '-l'], capture_output=True, text=True, timeout=5,
                             env={'LC_ALL': 'C', 'PATH': '/usr/bin:/bin'}).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [f'plughw:{a},{b}' for a, b in re.findall(r'^card (\d+):.*?device (\d+):', out, re.M)]


class Encoder:
    """16-bit mono PCM in, MP3 frames out: (frame bytes, seconds) each."""

    def __init__(self, bitrate: int) -> None:
        import av
        import numpy as np
        self.av, self.np = av, np
        self.cc = av.CodecContext.create('libmp3lame', 'w')
        self.cc.sample_rate, self.cc.layout, self.cc.format = RATE, 'mono', 's16p'
        self.cc.bit_rate = bitrate * 1000

    def _out(self, packets) -> list:
        return [(bytes(p), 1152 / RATE) for p in packets]

    def encode(self, pcm: bytes) -> list:
        a = self.np.frombuffer(pcm, dtype=self.np.int16).reshape(1, -1)
        frame = self.av.AudioFrame.from_ndarray(a, format='s16p', layout='mono')
        frame.sample_rate = RATE
        return self._out(self.cc.encode(frame))

    def flush(self) -> list:
        return self._out(self.cc.encode(None))


# ── what it does with the sound ───────────────────────────────────────────────

class Recording:
    def __init__(self, run: int, number: int, cause: str, t0: float, t_trigger: float,
                 encoder) -> None:
        self.run, self.number, self.cause = run, number, cause
        self.t0, self.t_trigger = t0, t_trigger      # first sample (pre-record), trigger
        self.encoder = encoder
        self.frames, self.frames_secs = [], 0.0      # frames waiting to go out as a chunk
        self.sent_secs = 0.0                         # seconds of audio sent so far
        self.last_sound = t_trigger                  # for Trim
        self.last_loud = t_trigger                   # for Threshold's countdown
        self.anchor = False          # by hand: its times start with its first block

    @property
    def title(self) -> str:
        return f'R{self.run}-{self.number}'


class Mic:
    """The state: off, monitoring, waiting, recording; finishing is recording
    with Finish asked for.  feed() is given every block while the microphone
    is open, and does everything else."""

    def __init__(self, agent, mtype: int, files: Path = None, quiet: bool = False,
                 make_source=None, make_encoder=None) -> None:
        self.agent, self.mtype, self.files, self.quiet = agent, mtype, files, quiet
        self.make_source = make_source or (lambda dev, on_block, on_end:
                                           Source(dev, files, on_block, on_end))
        self.make_encoder = make_encoder or Encoder
        self.lock = threading.RLock()
        self.outbox = Outbox(agent, self.say)
        self.settings = dict(DEFAULTS)
        self.over = {}                 # this session's own settings (Wait, Record)
        self.state = 'off'
        self.finishing = False
        self.note = ''                 # why it stopped, or a refusal
        self.renew = None              # starts this agent afresh, with what resume() needs
        self.missed = None             # what the microphone failed in, while looked for
        self.source = None
        self.monitor_until = 0.0
        self.run, self.number = 0, 0
        self.rec = None
        self.seq = 0
        self.pre = collections.deque()   # (t, pcm) blocks before a trigger
        self.last_end = 0.0              # the end of the last recording (pre stops there)
        self.loud = False
        self.loud_t = 0.0
        self.level = 0.0
        self.last_t = 0.0
        self.period_max, self.period_t = 0.0, 0.0

    def say(self, text: str) -> None:
        print(f"[MIC] {text}", flush=True)

    def s(self, key: str):
        """A setting as this session uses it."""
        v = self.over.get(key, self.settings.get(key))
        if key == 'threshold' and v is None:
            v = self.s('trigger')
        if key == 'pre':
            v = max(0, min(MAX_PRE, v))
        return v

    def send(self, subtype: int, tlvs: list, mtype: int = None, channel: int = 1) -> None:
        self.outbox.send(mtype=mtype or self.mtype, subtype=subtype, tlvs=tlvs,
                         channel=channel)

    # ── the microphone ────────────────────────────────────────────────────────

    def open(self) -> bool:
        if self.source is not None:
            return True
        self.pre.clear()
        self.loud, self.period_max, self.period_t = False, 0.0, 0.0
        self.last_t = 0.0
        self.source = self.make_source(self.s('device'), self.feed, self.ended)
        self.source.start()
        return True

    def close(self) -> None:
        src, self.source = self.source, None
        if src is not None:
            src.stop()

    def ended(self, src, why: str) -> None:
        """The source stopped by itself: the device failed, or a file ended."""
        with self.lock:
            if src is not self.source:
                return
            self.source = None
            missed = self.to_resume()
            if self.rec is not None:
                self.end_recording('ended', self.now())
            self.state, self.over, self.finishing = 'off', {}, False
            self.monitor_until = 0.0
            self.note = why
            self.say(f"stopped: {why}")
            looking = (missed is not None and sys.platform == 'darwin' and self.renew is not None
                       and not missed['device'].startswith('file:'))
            self.missed = missed if looking else None
        self.send_state()
        if looking:
            threading.Thread(target=self.look, args=(missed,), daemon=True).start()

    def to_resume(self) -> Optional[dict]:
        """What was asked for, to be asked again of a new process; None for a
        recording that was under way and is not to be followed by another."""
        by_hand = self.over.get('_cause') == 'hand'
        if self.state == 'waiting' or self.state == 'recording' and not by_hand \
                and self.s('retrigger') and not self.finishing:
            do = 'wait'
        elif self.state == 'recording' and by_hand and not self.last_t:
            do = 'record'                       # nothing was heard yet
        elif self.state == 'monitoring':
            do = 'monitor'
        else:
            return None
        return {'do': do, 'over': {k: v for k, v in self.over.items() if k != '_cause'},
                'settings': dict(self.settings), 'device': self.s('device'),
                'until': self.monitor_until, 'run': self.run}

    def look(self, missed: dict) -> None:
        """On a Mac a process never sees a microphone plugged in after it
        started.  When a new process does see it, this agent starts itself
        afresh and carries on.  A Wait goes on looking until then, or until
        something else is asked; a recording by hand or a Monitor does not."""
        from media.camera.camera import list_devices, fresh_devices, has_mic
        name, seen_missing = missed['device'], False
        while True:
            known, fresh = list_devices()[1], fresh_devices()
            there = fresh is not None and has_mic(name, fresh[1])
            with self.lock:
                if self.missed is not missed:
                    return                      # something else was asked for
                if there and (seen_missing or not has_mic(name, known)):
                    self.missed = None
                    break
                if fresh is None or there:      # there, but it cannot be opened
                    self.missed = None
                    return
                seen_missing, first = True, not seen_missing
                keep = missed['do'] == 'wait'
                self.note = ('no microphone is connected' if name == 'default' else
                             f'the microphone "{name}" is not connected') + (
                                 ': it goes on waiting when it is plugged in' if keep else '')
                if not keep:
                    self.missed = None
            if first:
                self.say(self.note)
                self.send_state()
            if not keep:
                return
            time.sleep(LOOK)
            if self.missed is not missed:
                return
        self.renew(missed)

    def resume(self, was: dict) -> None:
        """Carry on with what the process before this one was asked for."""
        with self.lock:
            self.settings.update(was['settings'])
            self.run = was['run']
        if was['do'] == 'wait':
            self.wait(was['over'])
        elif was['do'] == 'record':
            self.record(was['over'])
        elif was['until'] > time.time():
            self.monitor(int(was['until'] - time.time()) + 1)

    def want_open(self) -> bool:
        return self.state in ('waiting', 'recording') or time.time() < self.monitor_until

    def settle(self) -> None:
        """Open or close the microphone, and set off/monitoring, to suit."""
        if self.state in ('off', 'monitoring'):
            self.state = 'monitoring' if time.time() < self.monitor_until else 'off'
        if self.want_open():
            self.open()
        else:
            self.close()

    # ── each block ────────────────────────────────────────────────────────────

    def now(self) -> float:
        """The time on the microphone's clock: just after its last block."""
        return self.last_t if self.source is not None and self.last_t else time.time()

    def feed(self, pcm: bytes, level: float, t: float) -> None:
        out = []
        with self.lock:
            self.last_t = t + BLOCK / RATE
            self.level = level
            self.events(level, t)
            if self.state == 'waiting':
                if level >= self.s('trigger'):
                    self.start_recording('trigger', t, level, pcm)
                else:
                    self.keep_pre(pcm, t)
            elif self.state == 'recording':
                self.record_block(pcm, level, t)
            elif self.state == 'monitoring' and time.time() >= self.monitor_until:
                self.settle()
                out.append('state')
            self.period(level, t)
        if out:
            self.send_state()

    def events(self, level: float, t: float) -> None:
        """Loud when the sound reaches the trigger level; Quiet when it has
        since stayed below the level that keeps a recording going for the
        countdown."""
        st = self.s('station')
        if not self.loud and level >= self.s('trigger'):
            self.loud, self.loud_t = True, t
            self.send(MIC_LOUD, [INT.make_tlv(st, meta=INT_META_INDEX),
                                 INT.make_tlv(int(round(level)), meta=META_LEVEL)])
        elif self.loud:
            keep = self.s('threshold') if self.s('mode') == 'threshold' else self.s('trigger')
            if level >= keep:
                self.loud_t = t
            elif t - self.loud_t >= self.s('countdown') - EPS:
                self.loud = False
                self.send(MIC_QUIET, [INT.make_tlv(st, meta=INT_META_INDEX)])

    def period(self, level: float, t: float) -> None:
        every = self.s('every')
        if not every:
            return
        self.period_max = max(self.period_max, level)
        if not self.period_t:
            self.period_t = t
        if (t - self.period_t) * 1000 >= every - 1:
            self.send(MIC_LEVEL, [INT.make_tlv(self.s('station'), meta=INT_META_INDEX),
                                  INT.make_tlv(int(round(self.period_max)), meta=META_LEVEL),
                                  INT.make_tlv(self.s('trigger'), meta=META_TRIGGER),
                                  CHAR.make_tlv(self.state_text(), meta=META_STATE)])
            self.period_max, self.period_t = 0.0, t

    def keep_pre(self, pcm: bytes, t: float) -> None:
        self.pre.append((t, pcm))
        start = max(t + BLOCK / RATE - self.s('pre'), self.last_end)
        while self.pre and self.pre[0][0] < start - 1e-6:
            self.pre.popleft()

    # ── recordings ────────────────────────────────────────────────────────────

    def start_recording(self, cause: str, t: float, level: float, pcm: bytes = None) -> None:
        self.number += 1
        pre = list(self.pre) if cause == 'trigger' else []
        self.pre.clear()
        t0 = pre[0][0] if pre else t
        try:
            enc = self.make_encoder(self.s('bitrate'))
        except Exception as exc:
            self.note = f'no MP3 encoder: {exc}'
            self.say(self.note)
            self.state = 'off'
            self.settle()
            self.send_state()
            return
        self.rec = Recording(self.run, self.number, cause, t0, t, enc)
        self.rec.anchor = cause == 'hand'
        self.state = 'recording'
        self.say(f"recording {self.rec.title} ({cause}"
                 f"{f', level {level:.0f}' if cause == 'trigger' else ''}"
                 f"{f', {t - t0:.1f} s before it' if pre else ''})")
        self.send(MIC_STARTED, [INT.make_tlv(self.s('station'), meta=INT_META_INDEX),
                                INT.make_tlv(self.run, meta=META_RUN),
                                INT.make_tlv(self.number, meta=META_NUMBER),
                                CHAR.make_tlv(cause, meta=META_CAUSE),
                                INT.make_tlv(int(round(level)), meta=META_LEVEL),
                                UTIME.make_tlv(t0, meta=UTIME_META_START),
                                INT.make_tlv(int(round(t - t0)), meta=META_PRE)])
        self.send_state()
        for bt, bpcm in pre:
            self.encode(bpcm)
        if pcm is not None:
            self.encode(pcm)

    def encode(self, pcm: bytes) -> None:
        r = self.rec
        for frame, dur in r.encoder.encode(pcm):
            r.frames.append(frame)
            r.frames_secs += dur
        if r.frames_secs * 1000 >= self.s('chunk'):
            self.publish()

    def publish(self) -> None:
        r = self.rec
        if not r.frames:
            return
        audio, secs = b''.join(r.frames), r.frames_secs
        start = r.t0 + r.sent_secs
        r.frames, r.frames_secs = [], 0.0
        r.sent_secs += secs
        self.seq += 1
        kbps = int(round(len(audio) * 8 / secs / 1000)) if secs else 0
        self.send(AUDIO_CHUNK, chunk_tlvs(self.s('station'), self.seq, start,
                                          int(round(secs * 1000)), kbps, 'mp3', r.title, audio),
                  mtype=MT_RADIO)
        if not self.quiet:
            self.say(f"chunk {self.seq} of {r.title}: {secs:.1f} s, {len(audio) // 1024} KB")

    def record_block(self, pcm: bytes, level: float, t: float) -> None:
        r = self.rec
        if r.anchor:
            r.anchor = False
            r.t0 = r.t_trigger = r.last_sound = r.last_loud = t
        self.encode(pcm)
        t_end = t + BLOCK / RATE
        threshold = self.s('mode') == 'threshold'
        if level >= (self.s('threshold') if threshold else self.s('trigger')):
            r.last_sound = t_end
        if level >= self.s('threshold'):
            r.last_loud = t_end
        why = ''
        length = self.s('length')
        if threshold:
            if t_end - r.last_loud >= self.s('countdown') - EPS:
                why = 'quiet'
        elif length and t_end - r.t_trigger >= length - EPS:
            why = 'timer'
        trim = self.s('trim')
        if not why and trim and (threshold or length) and t_end - r.last_sound >= trim - EPS:
            why = 'trim'
        if why:
            self.end_recording(why, t_end)
            self.after_recording()

    def end_recording(self, why: str, t_end: float) -> None:
        r = self.rec
        try:
            for frame, dur in r.encoder.flush():
                r.frames.append(frame)
                r.frames_secs += dur
        except Exception:
            pass
        self.publish()
        self.rec = None
        self.last_end = t_end
        self.say(f"{r.title} ended ({why}): {r.sent_secs:.1f} s")
        self.send(MIC_ENDED, [INT.make_tlv(self.s('station'), meta=INT_META_INDEX),
                              INT.make_tlv(r.run, meta=META_RUN),
                              INT.make_tlv(r.number, meta=META_NUMBER),
                              CHAR.make_tlv(why, meta=META_WHY),
                              INT.make_tlv(int(round(r.sent_secs * 1000)), meta=META_DURATION)])

    def after_recording(self) -> None:
        """A recording ended by itself: wait for the next sound, or stop."""
        if self.s('retrigger') and not self.finishing and self.state == 'recording' \
                and self.over.get('_cause') != 'hand':
            self.state = 'waiting'
        else:
            self.stop_session()
        self.send_state()

    def stop_session(self) -> None:
        self.state, self.over, self.finishing = 'off', {}, False
        self.settle()

    # ── messages ──────────────────────────────────────────────────────────────

    def refuse(self, why: str) -> None:
        self.note = why
        self.say(f"refused: {why}")
        self.send_state()

    def wait(self, over: dict) -> None:
        why = check(over)
        if why:
            return self.refuse(why)
        with self.lock:
            self.missed = None
            if self.state == 'recording':
                self.note = 'already recording: Wait changes nothing'
            else:
                if self.state not in ('waiting',):
                    self.run += 1
                    self.number = 0
                    self.last_end = 0.0
                self.over = dict(over)
                self.state, self.finishing, self.note = 'waiting', False, ''
                self.settle()
                self.say(f"waiting for a sound at level {self.s('trigger')} "
                         f"(run {self.run}, {self.s('mode')})")
        self.send_state()

    def record(self, over: dict) -> None:
        why = check(over)
        if why:
            return self.refuse(why)
        with self.lock:
            self.missed = None
            if self.state == 'recording':
                self.note = 'already recording'
            else:
                if self.state != 'waiting':
                    self.run += 1
                    self.number = 0
                    self.over = dict(over, _cause='hand')
                else:
                    self.over.update(over)
                self.finishing, self.note = False, ''
                self.state = 'recording'          # so the microphone opens
                self.settle()
                self.start_recording('hand', self.now(), self.level)
                return                            # start_recording sends MicState

    def stop(self, why: str = 'stop') -> None:
        with self.lock:
            self.missed = None
            if self.rec is not None:
                self.end_recording(why, self.now())
            self.stop_session()
            self.note = ''
        self.send_state()

    def finish(self) -> None:
        with self.lock:
            if self.missed is not None:
                self.missed, self.note = None, ''
            if self.state == 'recording':
                self.finishing = True
                length = self.s('length')
                if self.s('mode') == 'timer' and not length:
                    self.end_recording('finish', self.now())   # Continuous stops now
                    self.stop_session()
            else:
                self.stop_session()
        self.send_state()

    def change(self, new: dict) -> None:
        why = check(new)
        if why:
            return self.refuse(why)
        with self.lock:
            device_changed = 'device' in new and new['device'] != self.s('device')
            self.settings.update(new)
            if self.missed is not None and device_changed:
                self.missed = None              # Wait again, for the new one
            if self.missed is not None:
                self.missed['settings'].update(new)
            else:
                self.note = ''
            if device_changed and self.source is not None and self.rec is None:
                self.close()
                self.settle()
        self.send_state()

    def monitor(self, seconds: int) -> None:
        with self.lock:
            self.monitor_until = time.time() + max(0, min(seconds, 3600)) if seconds else 0.0
            self.settle()
        self.send_state()

    def state_text(self) -> str:
        if self.state == 'recording' and self.finishing:
            return 'finishing'
        return self.state

    def effective(self) -> dict:
        return {k: self.s(k) for k in DEFAULTS}

    def send_state(self, channel: int = 1) -> None:
        with self.lock:
            doc = {'settings': self.effective(), 'saved': {k: v for k, v in self.settings.items()},
                   'note': self.note, 'title': self.rec.title if self.rec else ''}
            tlvs = [CHAR.make_tlv(self.state_text(), meta=META_STATE),
                    INT.make_tlv(self.s('station'), meta=INT_META_INDEX),
                    INT.make_tlv(self.run, meta=META_RUN),
                    INT.make_tlv(self.number, meta=META_NUMBER),
                    INT.make_tlv(int(round(self.level)), meta=META_LEVEL),
                    JSON.make_tlv(json.dumps(doc))]
        self.send(MIC_STATE, tlvs, channel=channel)

    def on_wait(self, msg) -> None:
        self.wait(settings_from(fields(msg)))

    def on_record(self, msg) -> None:
        self.record(settings_from(fields(msg)))

    def on_stop(self, msg) -> None:
        self.stop()

    def on_finish(self, msg) -> None:
        self.finish()

    def on_settings(self, msg) -> None:
        self.change(settings_from(fields(msg)))

    def on_status(self, msg) -> None:
        self.send_state(reply_channel(msg, 1))

    def on_monitor(self, msg) -> None:
        f = fields(msg)
        self.monitor(f.get(('Int', META_SECONDS), f.get(('Int', 0), 60)))

    def tick(self) -> None:
        """Once a second: end monitoring when its time is up, even if the
        microphone stopped sending."""
        with self.lock:
            if self.state == 'monitoring' and time.time() >= self.monitor_until:
                self.settle()
                changed = True
            else:
                changed = False
        if changed:
            self.send_state()


# ── capability ────────────────────────────────────────────────────────────────

def capability(mtype: int, name: str):
    from umm.capability import make_capability, SubtypeSpec, TLVSpec as T
    station = T(2, 'Int', 'The station number its chunks carry.', meta=INT_META_INDEX)
    sets = [T(2, 'Int', 'The level, 0 to 100, that starts a recording.', meta=META_TRIGGER,
              required=False, minimum=0, maximum=100),
            T(8, 'Char', 'timer: a fixed length; threshold: while the sound lasts.',
              meta=META_MODE, required=False),
            T(2, 'Int', 'Timer: length (0: until Stop or Finish).', unit='s',
              meta=META_LENGTH, required=False, minimum=0),
            T(2, 'Int', 'Threshold: the level that keeps it going.', meta=META_THRESHOLD,
              required=False, minimum=0, maximum=100),
            T(2, 'Int', 'Threshold: quiet that ends it.', unit='s', meta=META_COUNTDOWN,
              required=False, minimum=1),
            T(2, 'Int', 'Kept from before the trigger (up to 10).', unit='s', meta=META_PRE,
              required=False, minimum=0, maximum=10),
            T(2, 'Int', 'End it this long after the last sound (0: off).', unit='s',
              meta=META_TRIM, required=False, minimum=0),
            T(7, 'Bool', 'Wait for the next sound when one ends.', meta=META_RETRIGGER,
              required=False)]
    more = [T(2, 'Int', 'The station number its chunks carry (default 100).',
              meta=META_STATION, required=False),
            T(2, 'Int', 'Chunk length.', unit='ms', meta=META_DURATION, required=False),
            T(2, 'Int', 'MP3 bitrate.', unit='kbit/s', meta=META_BITRATE, required=False),
            T(2, 'Int', 'Time between Level messages (0: none).', unit='ms',
              meta=META_EVERY, required=False),
            T(8, 'Char', 'The microphone: default, a device, or file:NAME.',
              meta=META_DEVICE, required=False)]
    return make_capability(
        what='Mic', instance=name, mtype=mtype,
        description='Records when it hears a sound loud enough, and sends the recording '
                    'as AudioChunk messages (5500,101) under a station of its own. Wait, '
                    'Record, Stop and Finish run it; two timer messages make a schedule.',
        subtypes=[
            SubtypeSpec(MIC_WAIT, 'Wait', 'Wait for a sound at the trigger level, then '
                        'record. Settings given here are for this session only.', 'in',
                        input_tlvs=sets),
            SubtypeSpec(MIC_RECORD, 'Record', 'Record now, without waiting for a sound.',
                        'in', input_tlvs=sets),
            SubtypeSpec(MIC_STOP, 'Stop', 'End a recording now, and stop listening.', 'in'),
            SubtypeSpec(MIC_FINISH, 'Finish', 'Let a recording end as usual, then stop '
                        'listening (straight away if none is going).', 'in'),
            SubtypeSpec(MIC_SETTINGS, 'Settings', 'Change the settings, until the agent '
                        'restarts (keep them in [startup.radio-mic]).', 'in',
                        input_tlvs=sets + more),
            SubtypeSpec(MIC_STATUS, 'MicStatus', 'Ask what it is doing.', 'in',
                        response_subtype=MIC_STATE),
            SubtypeSpec(MIC_STATE, 'MicState', 'What it is doing, on every change.', 'out',
                        output_tlvs=[T(8, 'Char', 'off, monitoring, waiting, recording or '
                                                  'finishing.', meta=META_STATE),
                                     station,
                                     T(2, 'Int', 'The run.', meta=META_RUN),
                                     T(2, 'Int', 'The last recording\'s number in it.',
                                       meta=META_NUMBER),
                                     T(2, 'Int', 'The level now.', meta=META_LEVEL),
                                     T(18, 'JSON', 'settings, note, title.')]),
            SubtypeSpec(MIC_MONITOR, 'Monitor', 'Open the microphone for a while just to '
                        'send its level.', 'in',
                        input_tlvs=[T(2, 'Int', 'How long (0: close it).', unit='s',
                                      meta=META_SECONDS, required=False, default='60')]),
            SubtypeSpec(MIC_LEVEL, 'Level', 'The loudest in each period, while it listens.',
                        'out', output_tlvs=[station,
                                            T(2, 'Int', 'Level, 0 to 100.', meta=META_LEVEL),
                                            T(2, 'Int', 'The trigger level.', meta=META_TRIGGER),
                                            T(8, 'Char', 'Its state.', meta=META_STATE)]),
            SubtypeSpec(MIC_LOUD, 'Loud', 'The sound reached the trigger level.', 'out',
                        output_tlvs=[station, T(2, 'Int', 'Level.', meta=META_LEVEL)]),
            SubtypeSpec(MIC_QUIET, 'Quiet', 'Quiet again for the countdown.', 'out',
                        output_tlvs=[station]),
            SubtypeSpec(MIC_STARTED, 'RecordingStarted', 'A recording started.', 'out',
                        output_tlvs=[station, T(2, 'Int', 'Run.', meta=META_RUN),
                                     T(2, 'Int', 'Number in the run.', meta=META_NUMBER),
                                     T(8, 'Char', 'trigger or hand.', meta=META_CAUSE),
                                     T(2, 'Int', 'Level.', meta=META_LEVEL),
                                     T(9, 'UTime', 'Its first sound.', meta=UTIME_META_START),
                                     T(2, 'Int', 'Kept from before the trigger.', unit='s',
                                       meta=META_PRE)]),
            SubtypeSpec(MIC_ENDED, 'RecordingEnded', 'A recording ended.', 'out',
                        output_tlvs=[station, T(2, 'Int', 'Run.', meta=META_RUN),
                                     T(2, 'Int', 'Number in the run.', meta=META_NUMBER),
                                     T(8, 'Char', 'timer, quiet, trim, stop, finish or ended.',
                                       meta=META_WHY),
                                     T(2, 'Int', 'Length.', unit='ms', meta=META_DURATION)]),
        ])


def main() -> None:
    p = standard_parser('UMM Microphone Agent: records when it hears a sound',
                        default_type=MT_MIC, default_name='Mic')
    p.add_argument('--files', metavar='DIR',
                   help='a folder Char[device] file:NAME may play from, as if it were '
                        'the microphone (default: none)')
    p.add_argument('--quiet', action='store_true', help='don\'t print each chunk')
    args = parse_standard(p)
    files = Path(args.files).expanduser().resolve() if args.files else None
    if files is not None and not files.is_dir():
        p.error(f'--files: no such folder: {args.files}')

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    mic = Mic(agent, args.type, files, args.quiet)

    def stop(*_):
        try:
            mic.stop()
        except Exception:
            pass
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    renewing = threading.Event()

    def renew(was: dict) -> None:
        """This program again, in place of itself, as the camera agent does it:
        the same process id, so a Mac still lets it use the microphone."""
        from media.camera.camera import command_line
        renewing.set()
        print('[MIC] the microphone is connected now: starting afresh', flush=True)
        agent.disconnect()
        os.execve(sys.executable, [sys.executable] + command_line(),
                  {**os.environ, RESUME: json.dumps(was)})

    was = os.environ.pop(RESUME, '')
    mic.renew = renew
    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, capability(args.type, args.name))
    for sub, cb in ((MIC_WAIT, mic.on_wait), (MIC_RECORD, mic.on_record),
                    (MIC_STOP, mic.on_stop), (MIC_FINISH, mic.on_finish),
                    (MIC_SETTINGS, mic.on_settings), (MIC_STATUS, mic.on_status),
                    (MIC_MONITOR, mic.on_monitor)):
        agent.register(mtype=args.type, subtype=sub, callback=cb)

    def ticker():
        while True:
            time.sleep(1)
            mic.tick()

    threading.Thread(target=ticker, daemon=True).start()
    print(f"[MIC] {args.name} (mtype {args.type}): ready, microphone closed; waiting for "
          f"Mic,Wait or Mic,Record", flush=True)
    if was:
        mic.resume(json.loads(was))
    try:
        agent.run()
    except KeyboardInterrupt:
        pass
    if renewing.is_set():
        time.sleep(30)                     # until renew() has replaced this
    mic.stop()


if __name__ == '__main__':
    main()
