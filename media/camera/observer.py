"""
media/camera/observer.py
========================
Observer Agent - watches what cameras send, and says when something moves in
the picture, or in a part of it, and when there is a sound loud enough.  It
only reports: whether to record, sound an alarm or do nothing is up to
whoever hears it, such as a state machine (umm.modules.fsm).

mtype = 5513  (Observer)

Receives:
    5510,101 Frame and 5510,109 Segment, every camera's; 5510,106 CameraState
    101  Watch      report movement: [Char[area] a name, default "picture"]
                    [Int[index] camera: default every camera] [Int[x] Int[y]
                    Int[across] Int[down] the part to watch, in percent of the
                    picture from its top left: default all of it]
                    [Int[trigger] 40] [Int[countdown] 2 seconds]
                    The same area and camera again changes what is given.
    102  Listen     report sound: [Int[index] camera] [Int[trigger] 60]
                    [Int[countdown] 2]
    103  Forget     [Int[index] camera] [Char[area]] stop watching an area;
                    with Char[cause] "sound", stop listening; with nothing,
                    forget everything
    104  Settings   Int[every] ms between Level messages (default 1000, 0 none)
    105  ObserverStatus       the answer is ObserverState
    107  View       Int[index] camera: the answer is Picture
    109  Start      watch again after a Stop (it watches from the beginning)
    110  Stop       look at nothing, and use no processor time
    116  Ignore     Int[index] camera [Bool[on] true]: leave this one out: do not
                    look at what it sends, whatever is watched.  It is still said
                    when it is lost.  Bool[on] false: watch it as the others are
    118  Skip       Int[index] camera, Char[cause] movement or sound [Bool[on]
                    true]: do not watch this camera for that, though the others
                    are.  Bool[on] false, or a Watch or Listen for it: do
    117  Expect     Int[index] camera [Bool[on] true]: there should be one of this
                    number: if it is not heard at all, that is said (Lost) too
Sends:
    106  ObserverState  Char[state] on or off, JSON: watches, cameras, ignored,
                    skipped, expected, missing (those not heard), note
    108  Picture    Int[index] camera, JSON: a small grey picture, and which
                    parts of it have changed (for its tab, to choose areas on)
    111  Level      Int[index] camera, Char[cause] movement or sound, Char[area],
                    Int[level], Int[trigger]: the highest since the last one.
                    Int[active] 1 while it is going on, for one who missed Started
    112  Started    Int[index] camera, Char[cause], Char[area], Int[level],
                    Int[trigger], UTime[start], Int[active]
    113  Ended      Int[index] camera, Char[cause], Char[area], Int[level] the
                    highest, UTime[start], Int[duration-ms], Char[why],
                    Int[active]
    114  Lost       Int[index] camera, UTime[start] when it was last heard, Char[why]
    115  Back       Int[index] camera, UTime[start] when

Started comes when a level reaches its trigger, and Ended once it has stayed
below it for the countdown.  Int[active] is how many triggers are going on
that camera, this one included in Started and not in Ended: after an Ended
with Int[active] 0 the camera is quiet.  Char[why] is quiet, stopped (the
camera was, or this agent), lost (nothing more came) or changed (the watch).

A camera with a Watch of its own uses only its own; those with no Int[index]
are for the cameras that have none.  The same goes for Listen.

The movement level is Video Recorder with Trigger's: about ten times a second
the picture's brightness is taken on a 64 x 48 grid and compared with a
background that follows it over a couple of seconds.  A change in the whole
picture's brightness is allowed for, so a cloud or a dimmed light is not
movement, and something that stops moving stops counting.  The level is
100 x the square root of the part of the area that changed: 1 % reads 10,
4 % reads 20, a quarter reads 50.  The trigger must be reached twice running.
The sound level is the microphone agent's: 0 silence, 100 the loudest.

    python3 -m media.camera.observer    (needs PyAV and numpy: runumm setup
                                         whisper installs both)

With H.264 it hears of a movement when the Segment ends, up to a second late;
UTime[start] is when it happened.
"""

from __future__ import annotations

import base64
import io
import json
import queue
import signal
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent, reply_channel
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.capability import register_capability_handler
from umm.core.meta import BOOL_META_ON, INT_META_INDEX, UTIME_META_START
from umm.types.builtin import BoolType, JsonType
from media.radio.common import (META_TRIGGER, META_COUNTDOWN, META_EVERY, META_LEVEL,
                                META_CAUSE, META_WHY)
from media.camera.common import (
    fields, Outbox, INT, CHAR, UTIME, frame_from, segment_from, MT_CAMERA, FRAME, SEGMENT,
    CAMERA_STATE, META_STATE, META_DURATION, MT_OBSERVER, WATCH, LISTEN, FORGET,
    OBS_SETTINGS, OBS_STATUS, OBS_STATE, VIEW, VIEW_PICTURE, OBS_START, OBS_STOP, LEVEL,
    STARTED, ENDED, LOST, BACK, META_AREA, META_X, META_Y, META_ACROSS, META_DOWN,
    META_ACTIVE, IGNORE, EXPECT, SKIP, CAMERA_STATUS)

JSON, BOOL = JsonType(), BoolType()
COLUMNS, ROWS = 64, 48
CELL = 25              # brightness (0-255) a cell must differ by to have changed
FOLLOW = 0.05          # how far the background follows the picture each INTERVAL
INTERVAL = 0.1         # seconds between looks
WARM_UP = 5            # looks that only build the background
NEEDED = 2             # looks running at the trigger before it is a movement
GAP = 3.0              # seconds without a picture that make the background too old
LOST_AFTER = 10.0      # seconds without anything from a camera: it is lost
EXPECT_FOR = 45.0      # seconds an expected camera has to be heard at all
BLOCK_S = 0.05         # the sound level is measured over this long
BACKLOG = 30           # frames and segments waiting before new ones are dropped
VIEW_WIDTH = 160       # of the small grey picture

WHOLE = {'x': 0, 'y': 0, 'across': 100, 'down': 100}
DEFAULTS = {'movement': {'trigger': 40, 'countdown': 2, **WHOLE},
            'sound': {'trigger': 60, 'countdown': 2}}
_FIELDS = [('trigger', META_TRIGGER), ('countdown', META_COUNTDOWN), ('x', META_X),
           ('y', META_Y), ('across', META_ACROSS), ('down', META_DOWN)]
PICTURE_NAME = 'picture'       # the area that is all of it, unless it is given another name


def check(s: dict) -> str:
    if not 1 <= s['trigger'] <= 100:
        return 'Int[trigger] must be 1 to 100'
    if not 0 <= s['countdown'] <= 3600:
        return 'Int[countdown] must be 0 to 3600 seconds'
    if 'x' in s and not (0 <= s['x'] < 100 and 0 <= s['y'] < 100 and s['across'] >= 1
                         and s['down'] >= 1 and s['x'] + s['across'] <= 100
                         and s['y'] + s['down'] <= 100):
        return ('the area must lie inside the picture: Int[x] + Int[across] and '
                'Int[y] + Int[down] at most 100 (percent)')
    return ''


# ── looking and listening ─────────────────────────────────────────────────────

def luma_of(frame):
    """A PyAV frame's brightness, one byte a pixel: rows x columns."""
    import numpy as np
    if not frame.format.name.startswith(('yuv', 'nv', 'gray')) or 'p1' in frame.format.name:
        frame = frame.reformat(format='gray')
    p = frame.planes[0]
    return np.frombuffer(p, np.uint8).reshape(-1, p.line_size)[:frame.height, :frame.width]


def grid_of(luma):
    """The picture on the grid, each cell the mean of 3 x 3 pixels two apart."""
    import numpy as np
    h, w = luma.shape
    ys = (np.arange(ROWS) * h + h // 2) // ROWS
    xs = (np.arange(COLUMNS) * w + w // 2) // COLUMNS
    out = np.zeros((ROWS, COLUMNS), np.float32)
    for dy in (-2, 0, 2):
        for dx in (-2, 0, 2):
            out += luma[np.clip(ys + dy, 0, h - 1)][:, np.clip(xs + dx, 0, w - 1)]
    return out / 9


def area_mask(a: dict):
    """The cells whose centre is inside the area."""
    import numpy as np
    cx = (np.arange(COLUMNS) + 0.5) * 100 / COLUMNS
    cy = (np.arange(ROWS) + 0.5) * 100 / ROWS
    return np.outer((cy >= a['y']) & (cy < a['y'] + a['down']),
                    (cx >= a['x']) & (cx < a['x'] + a['across']))


def movement_level(changed, mask) -> float:
    n = int(mask.sum())
    return 100 * (int((changed & mask).sum()) / n) ** 0.5 if n else 0.0


class Background:
    """What has changed in a picture against its own recent past."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.grid, self.looks, self.at = None, 0, 0.0

    def look(self, luma, t: float):
        """The changed cells, or None while the background is being built."""
        import numpy as np
        grid, old = grid_of(luma), self.grid         # reset() may come from another thread
        if old is None or not 0 <= t - self.at <= GAP:
            self.grid, self.looks, self.at = grid, 0, t
            return None
        diff = grid - old
        # the median, not the mean: something large and dark in one part must
        # not make the still parts look brighter
        changed = abs(diff - np.median(diff)) > CELL
        self.grid = old + diff * (1 - (1 - FOLLOW) ** (max(t - self.at, 0) / INTERVAL))
        self.looks, self.at = self.looks + 1, t
        return changed if self.looks >= WARM_UP else None


def sound_levels(samples, rate: int) -> list:
    """The level of each BLOCK_S of mono float samples, as the microphone
    agent measures it: dBFS + 100."""
    import numpy as np
    n = int(rate * BLOCK_S)
    out = []
    for i in range(0, len(samples) - n + 1, n):
        rms = float(np.sqrt(np.mean(samples[i:i + n] ** 2)))
        out.append(max(0.0, 20 * np.log10(rms) + 100) if rms > 0 else 0.0)
    return out


def decode_jpeg(image: bytes):
    import av
    ctx = av.CodecContext.create('mjpeg', 'r')
    for f in ctx.decode(av.Packet(image)):
        return f
    return next(iter(ctx.decode(None)), None)


def decode_segment(init: bytes, video: bytes, want_video: bool, want_sound: bool,
                   last: float = None, start: float = 0.0):
    """([(time, luma)] about every INTERVAL, sound samples, rate, has sound)
    of one Segment, times being the computer's clock."""
    import av
    import numpy as np
    looks, sound, rate = [], [], 0
    with av.open(io.BytesIO(init + video)) as box:
        streams = (list(box.streams.video[:1]) if want_video else []) + \
                  (list(box.streams.audio[:1]) if want_sound else [])
        has_sound = bool(box.streams.audio)
        first = None
        for frame in (f for p in box.demux(streams) for f in p.decode()) if streams else ():
            if isinstance(frame, av.AudioFrame):
                a = frame.to_ndarray()
                sound.append(a.mean(axis=0) if a.ndim > 1 else a)
                rate = frame.sample_rate
                continue
            first = frame.time if first is None else first
            t = start + frame.time - first
            if last is None or not 0 <= t - last < INTERVAL * 0.95:
                looks.append((t, luma_of(frame)))
                last = t
    samples = np.concatenate(sound) if sound else np.zeros(0, np.float32)
    return looks, samples, rate, has_sound


# ── one trigger on one camera ─────────────────────────────────────────────────

class Trigger:
    """A level against its trigger: started, and ended after the countdown."""

    def __init__(self, watch: dict, needed: int) -> None:
        self.watch, self.needed = watch, needed
        self.mask = area_mask(watch) if 'x' in watch else None
        self.run, self.active = 0, False
        self.began = self.first = self.last_over = 0.0
        self.highest = 0.0
        self.peak, self.since = 0.0, None         # for the next Level message

    def feed(self, level: float, t: float) -> str:
        """'started', 'ended' or ''."""
        self.peak = max(self.peak, level)
        self.since = t if self.since is None else self.since
        if level >= self.watch['trigger']:
            self.first = t if self.run == 0 else self.first
            self.run += 1
            self.last_over = t
            self.highest = max(self.highest, level)
            if not self.active and self.run >= self.needed:
                self.active, self.began = True, self.first
                return 'started'
            return ''
        self.run = 0
        if self.active and t - self.last_over >= self.watch['countdown']:
            self.active = False
            return 'ended'
        if not self.active:
            self.highest = 0.0
        return ''


class Seen:
    """One camera: its background, its triggers, and when it was last heard."""

    def __init__(self, number: int) -> None:
        self.number, self.state = number, 'live'
        self.background = Background()
        self.triggers = {}                 # (cause, area) -> Trigger
        self.heard = time.time()           # when its last message came
        self.wait = LOST_AFTER
        self.asked = 0.0                   # time of the last Frame queued
        self.shape, self.codec = None, ''
        self.sound = False
        self.luma = self.changed = None    # the latest look, for View
        self.viewed = 0.0                  # when View last asked

    def looking(self) -> bool:
        """Someone is looking at it, so look even if nothing is watched."""
        return time.time() - self.viewed < 5


class Observer:
    def __init__(self, agent, mtype: int, quiet: bool = False, worker: bool = True) -> None:
        self.agent, self.mtype, self.quiet = agent, mtype, quiet
        self.lock = threading.RLock()
        self.outbox = Outbox(agent, self.say)
        self.on, self.note, self.every = True, '', 1000
        self.watches = {}                  # (cause, camera or None, area) -> settings
        self.cameras = {}
        self.ignored = set()               # cameras left out
        self.skipped = set()               # (camera, cause): not watched for that
        self.expected = {}                 # camera -> since when, or None: it is off, not missing
        self.missing = set()               # those of them that were said to be Lost
        self.dropped = 0
        self.q = queue.Queue(maxsize=BACKLOG)
        if worker:
            threading.Thread(target=self.work, daemon=True).start()

    def say(self, text: str) -> None:
        if not self.quiet:
            print(f"[OBSERVER] {text}", flush=True)

    def send(self, subtype: int, tlvs: list, channel: int = 1) -> None:
        self.outbox.send(mtype=self.mtype, subtype=subtype, tlvs=tlvs, channel=channel)

    # ── which watches a camera has ────────────────────────────────────────────

    def watches_for(self, camera: int, cause: str) -> dict:
        """{area: watch}: the camera's own, or if it has none, everyone's."""
        if camera in self.ignored or (camera, cause) in self.skipped:
            return {}
        def of(number):
            return {a: w for (c, n, a), w in self.watches.items() if c == cause and n == number}
        return of(camera) or of(None)

    def match(self, cam: Seen) -> None:
        """Its triggers as the watches now say; one that changed ends first."""
        want = {(cause, a): w for cause in ('movement', 'sound')
                for a, w in self.watches_for(cam.number, cause).items()}
        for key, trig in list(cam.triggers.items()):
            if want.get(key) != trig.watch:
                self.finish(cam, key, 'changed')
                del cam.triggers[key]
        for key, w in want.items():
            if key not in cam.triggers:
                cam.triggers[key] = Trigger(dict(w), NEEDED if key[0] == 'movement' else 1)

    # ── what the cameras send ─────────────────────────────────────────────────

    def camera(self, number: int) -> Seen:
        cam = self.cameras.get(number)
        if cam is None:
            cam = self.cameras[number] = Seen(number)
            self.match(cam)
            self.say(f"camera {number}")
            if number in self.missing or number in self.expected:
                # said of one that was never lost, as far as this knows, too:
                # it may have been before the observer was started again
                self.missing.discard(number)
                self.back(number)
        cam.heard = time.time()
        if cam.state != 'live':
            back, cam.state = cam.state == 'lost', 'live'
            cam.background.reset()
            if back:
                self.back(number)
        return cam

    def back(self, number: int) -> None:
        self.send(BACK, [INT.make_tlv(number, meta=INT_META_INDEX),
                         UTIME.make_tlv(time.time(), meta=UTIME_META_START)])
        self.say(f"camera {number} is back")

    def put(self, item) -> None:
        try:
            self.q.put_nowait(item)
        except queue.Full:                 # this machine cannot keep up
            self.dropped += 1

    def on_frame(self, msg) -> None:
        f = frame_from(fields(msg))
        if f is None:
            return
        with self.lock:
            if not self.on:
                return
            cam = self.camera(f['camera'])
            cam.wait = LOST_AFTER
            if 0 <= f['start'] - cam.asked < INTERVAL * 0.95:
                return
            cam.asked = f['start']
            if self.watches_for(cam.number, 'movement') or cam.looking():
                self.put(('frame', cam, f))

    def on_segment(self, msg) -> None:
        f = segment_from(fields(msg))
        if f is None:
            return
        with self.lock:
            if self.on:
                cam = self.camera(f['camera'])
                cam.wait = max(LOST_AFTER, 3 * f['duration_ms'] / 1000)
                self.put(('segment', cam, f))

    def on_camera_state(self, msg) -> None:
        f = fields(msg)
        if f.get(('Char', META_STATE)) != 'off':
            return
        try:
            note = json.loads(f.get(('JSON', 0)) or '{}').get('note', '')
        except (ValueError, AttributeError, TypeError):
            note = ''
        self.put(('off', f.get(('Int', INT_META_INDEX), 0), note))

    def work(self) -> None:
        while True:
            item = self.q.get()
            try:
                self.handle(item)
            except Exception as exc:
                self.trouble(str(exc) or exc.__class__.__name__)
            finally:
                self.q.task_done()

    def trouble(self, why: str) -> None:
        with self.lock:
            new, self.note = why != self.note, why
        if new:
            self.say(why)
            self.send_state()

    def handle(self, item) -> None:
        kind, cam, f = item
        if kind == 'off':
            return self.camera_off(cam, f)
        try:
            import numpy as np                                      # noqa: F401
            import av                                               # noqa: F401
        except ImportError:
            return self.trouble('the observer needs PyAV and numpy: run "./runumm setup '
                                'whisper", which installs both')
        shape = (f['width'], f['height'])
        if shape != cam.shape or f['codec'] != cam.codec:
            new = cam.shape is None
            cam.shape, cam.codec = shape, f['codec']
            cam.background.reset()
            if new:
                self.send_state()
        if kind == 'frame':
            frame = decode_jpeg(f['image'])
            if frame is not None:
                self.look(cam, luma_of(frame), f['start'])
            return
        with self.lock:
            causes = {c for c, _ in cam.triggers}
        if not causes and not cam.looking():
            return                         # nothing to look for: do not even open it
        looks, samples, rate, sound = decode_segment(
            f['init'], f['video'], 'movement' in causes or cam.looking(), 'sound' in causes,
            cam.background.at or None, f['start'])
        if sound != cam.sound:
            cam.sound = sound
            self.send_state()
        events = [(t, 0, luma) for t, luma in looks] + [
            (f['start'] + i * BLOCK_S, 1, level)
            for i, level in enumerate(sound_levels(samples, rate) if rate else [])]
        for t, is_sound, what in sorted(events, key=lambda e: e[:2]):
            if is_sound:
                self.level(cam, 'sound', lambda trig: what, t)
            else:
                self.look(cam, what, t)

    def look(self, cam: Seen, luma, t: float) -> None:
        changed = cam.background.look(luma, t)
        cam.luma, cam.changed = luma, changed
        if changed is not None:
            self.level(cam, 'movement', lambda trig: movement_level(changed, trig.mask), t)

    # ── the triggers ──────────────────────────────────────────────────────────

    def level(self, cam: Seen, cause: str, measure, t: float) -> None:
        with self.lock:
            if not self.on or cam.state != 'live':
                return                                # stopped while this was waiting
            for (c, area), trig in list(cam.triggers.items()):
                if c != cause:
                    continue
                what = trig.feed(measure(trig), t)
                if what == 'started':
                    self.started(cam, cause, area, trig)
                elif what == 'ended':
                    self.ended(cam, cause, area, trig, 'quiet')
                if self.every and t - trig.since >= self.every / 1000 - INTERVAL / 2:
                    self.send(LEVEL, self.about(cam, cause, area) + [
                        INT.make_tlv(round(trig.peak), meta=META_LEVEL),
                        INT.make_tlv(trig.watch['trigger'], meta=META_TRIGGER)]
                        + ([INT.make_tlv(1, meta=META_ACTIVE)] if trig.active else []))
                    trig.peak, trig.since = 0.0, None

    @staticmethod
    def about(cam: Seen, cause: str, area: str) -> list:
        return [INT.make_tlv(cam.number, meta=INT_META_INDEX),
                CHAR.make_tlv(cause, meta=META_CAUSE), CHAR.make_tlv(area, meta=META_AREA)]

    @staticmethod
    def active(cam: Seen):
        return INT.make_tlv(sum(t.active for t in cam.triggers.values()), meta=META_ACTIVE)

    def started(self, cam: Seen, cause: str, area: str, trig: Trigger) -> None:
        self.say(f"camera {cam.number}: {cause} started in {area}, level {trig.highest:.0f}")
        self.send(STARTED, self.about(cam, cause, area) + [
            INT.make_tlv(round(trig.highest), meta=META_LEVEL),
            INT.make_tlv(trig.watch['trigger'], meta=META_TRIGGER),
            UTIME.make_tlv(trig.began, meta=UTIME_META_START), self.active(cam)])

    def ended(self, cam: Seen, cause: str, area: str, trig: Trigger, why: str) -> None:
        self.say(f"camera {cam.number}: {cause} ended in {area} ({why})")
        self.send(ENDED, self.about(cam, cause, area) + [
            INT.make_tlv(round(trig.highest), meta=META_LEVEL),
            UTIME.make_tlv(trig.began, meta=UTIME_META_START),
            INT.make_tlv(round(1000 * (trig.last_over - trig.began)), meta=META_DURATION),
            CHAR.make_tlv(why, meta=META_WHY), self.active(cam)])
        trig.highest = 0.0

    def finish(self, cam: Seen, key: tuple, why: str) -> None:
        trig = cam.triggers[key]
        trig.run = 0
        if trig.active:
            trig.active = False
            self.ended(cam, key[0], key[1], trig, why)

    def gone(self, cam: Seen, state: str, ended: str, why: str = '') -> None:
        """The camera is off or lost: what was going on has ended."""
        cam.state = state
        for key in cam.triggers:
            self.finish(cam, key, ended)
        cam.background.reset()
        cam.asked = 0.0
        if state == 'lost':
            self.lost(cam.number, cam.heard, why)

    def lost(self, number: int, since: float, why: str) -> None:
        self.say(f"camera {number} is lost: {why}")
        self.send(LOST, [INT.make_tlv(number, meta=INT_META_INDEX),
                         UTIME.make_tlv(since, meta=UTIME_META_START),
                         CHAR.make_tlv(why, meta=META_WHY)])

    def camera_off(self, number: int, note: str) -> None:
        with self.lock:
            cam = self.cameras.get(number)
            if cam is None and self.on and number in self.expected and number not in self.missing:
                if not note:               # someone stopped it: it is not missing
                    self.expected[number] = None
                    return
                self.missing.add(number)
                self.lost(number, time.time(), note)
            elif cam is None or cam.state != 'live':
                return
            elif note:                       # it did not mean to stop
                self.gone(cam, 'lost', 'lost', note)
            else:
                self.gone(cam, 'off', 'stopped')
        self.send_state()

    def tick(self) -> None:
        """Once a second: a camera that has gone quiet is lost."""
        now, lost = time.time(), False
        with self.lock:
            for cam in self.cameras.values():
                if self.on and cam.state == 'live' and now - cam.heard > cam.wait:
                    self.gone(cam, 'lost', 'lost', f'nothing for {cam.wait:.0f} seconds')
                    lost = True
            for number, since in self.expected.items():
                if self.on and since and number not in self.cameras and number not in self.missing \
                        and now - since > EXPECT_FOR:
                    self.missing.add(number)
                    self.lost(number, since, 'nothing has been heard from it')
                    lost = True
        if lost:
            self.send_state()

    # ── messages ──────────────────────────────────────────────────────────────

    def refuse(self, why: str) -> None:
        with self.lock:
            self.note = why
        self.say(f"refused: {why}")
        self.send_state()

    def changed(self) -> None:
        with self.lock:
            self.note = ''
            for cam in self.cameras.values():
                self.match(cam)
        self.send_state()

    def watch(self, cause: str, f: dict) -> None:
        area = (str(f.get(('Char', META_AREA), '')).strip() or PICTURE_NAME
                if cause == 'movement' else 'sound')
        key = (cause, f.get(('Int', INT_META_INDEX)), area)
        given = {k: f[('Int', m)] for k, m in _FIELDS
                 if ('Int', m) in f and k in DEFAULTS[cause]}
        with self.lock:
            new = {**DEFAULTS[cause], **self.watches.get(key, {}), **given}
            why = check(new)
            if not why:
                self.watches[key] = new
                self.skipped.discard((key[1], cause))
        if why:
            self.refuse(why)
        else:
            self.changed()

    def forget(self, f: dict) -> None:
        cause, area = f.get(('Char', META_CAUSE)), f.get(('Char', META_AREA))
        camera = f.get(('Int', INT_META_INDEX))
        with self.lock:
            if cause is None and area is None and camera is None:
                gone = list(self.watches)
            else:
                # with no camera given, the watch meant is every camera's
                cause = cause or ('sound' if area == 'sound' else 'movement' if area else None)
                gone = [k for k in self.watches if k[1] == camera
                        and cause in (None, k[0]) and area in (None, k[2])]
            for k in gone:
                del self.watches[k]
        if gone:
            self.changed()
        else:
            self.refuse('nothing to forget: it is not watching that')

    def ignore(self, f: dict) -> None:
        number = f.get(('Int', INT_META_INDEX))
        if number is None:
            return self.refuse('Ignore takes Int[index], the camera')
        with self.lock:
            (self.ignored.add if f.get(('Bool', BOOL_META_ON), True) else self.ignored.discard)(number)
        self.changed()

    def skip(self, f: dict) -> None:
        key = f.get(('Int', INT_META_INDEX)), f.get(('Char', META_CAUSE))
        if key[0] is None or key[1] not in DEFAULTS:
            return self.refuse('Skip takes Int[index], the camera, and Char[cause], movement or sound')
        with self.lock:
            (self.skipped.add if f.get(('Bool', BOOL_META_ON), True) else self.skipped.discard)(key)
        self.changed()

    def expect(self, f: dict) -> None:
        number = f.get(('Int', INT_META_INDEX))
        if number is None:
            return self.refuse('Expect takes Int[index], the camera')
        with self.lock:
            if f.get(('Bool', BOOL_META_ON), True):
                if number not in self.expected and number in self.cameras \
                        and self.cameras[number].state == 'live':
                    self.back(number)
                self.expected.setdefault(number, time.time())
            else:
                self.expected.pop(number, None)
        self.changed()

    def turn(self, on: bool) -> None:
        with self.lock:
            self.note = ''
            if on and not self.on:
                self.expected = {n: time.time() for n in self.expected}
            if self.on and not on:
                for cam in self.cameras.values():
                    if cam.state == 'live':
                        self.gone(cam, 'off', 'stopped')
            self.on = on
        self.send_state()

    def view(self, camera: int, channel: int) -> None:
        import numpy as np
        with self.lock:
            cam = self.cameras.get(camera)
            if cam:
                cam.viewed = time.time()
            luma, changed = (cam.luma, cam.changed) if cam else (None, None)
        doc = {}
        if luma is not None:
            h, w = luma.shape
            vw = min(VIEW_WIDTH, w)
            vh = max(1, round(vw * h / w))
            small = luma[(np.arange(vh) * h + h // 2) // vh][:, (np.arange(vw) * w + w // 2) // vw]
            doc = {'width': vw, 'height': vh,
                   'grey': base64.b64encode(np.ascontiguousarray(small).tobytes()).decode(),
                   'columns': COLUMNS, 'rows': ROWS,
                   'changed': ('' if changed is None else base64.b64encode(
                       np.packbits(changed).tobytes()).decode())}
        self.send(VIEW_PICTURE, [INT.make_tlv(camera, meta=INT_META_INDEX),
                                 JSON.make_tlv(json.dumps(doc))], channel=channel)

    def send_state(self, channel: int = 1) -> None:
        with self.lock:
            doc = {'watches': [{'cause': c, 'camera': n, 'area': a, **w}
                               for (c, n, a), w in self.watches.items()],
                   'cameras': [{'camera': n, 'state': cam.state, 'codec': cam.codec,
                                'width': (cam.shape or (0, 0))[0],
                                'height': (cam.shape or (0, 0))[1], 'sound': cam.sound,
                                'active': [f'{c} in {a}' if c == 'movement' else c
                                           for (c, a), t in cam.triggers.items() if t.active]}
                               for n, cam in sorted(self.cameras.items())],
                   'ignored': sorted(self.ignored),
                   'skipped': [{'camera': n, 'cause': c} for n, c in sorted(self.skipped)],
                   'expected': sorted(self.expected),
                   'missing': sorted(self.missing & set(self.expected)),
                   'every': self.every, 'dropped': self.dropped, 'note': self.note}
            tlvs = [CHAR.make_tlv('on' if self.on else 'off', meta=META_STATE),
                    JSON.make_tlv(json.dumps(doc))]
        self.send(OBS_STATE, tlvs, channel=channel)

    def on_settings(self, msg) -> None:
        every = fields(msg).get(('Int', META_EVERY))
        if every is None or not (every == 0 or 100 <= every <= 3600000):
            return self.refuse('Int[every] must be 0 (no levels), or 100 ms or more')
        with self.lock:
            self.every = every
        self.changed()


# ── capability ────────────────────────────────────────────────────────────────

def capability(mtype: int, name: str):
    from umm.capability import make_capability, SubtypeSpec, TLVSpec as T

    def camera(text, required=False):
        return T(2, 'Int', text, meta=INT_META_INDEX, required=required)
    only = camera('Only this camera (empty: every camera that has none of its own).')
    area = T(8, 'Char', 'The area\'s name (default picture).', meta=META_AREA, required=False)

    def number(text, meta, lo, hi, unit=''):
        return T(2, 'Int', text, meta=meta, required=False, minimum=lo, maximum=hi, unit=unit)
    count = number('How long below the trigger before it has ended.', META_COUNTDOWN, 0, 3600, 's')
    about = [camera('The camera.', True),
             T(8, 'Char', 'movement or sound.', meta=META_CAUSE),
             T(8, 'Char', 'The area.', meta=META_AREA),
             T(2, 'Int', 'The level, 0 to 100.', meta=META_LEVEL)]
    trigger = T(2, 'Int', 'Its trigger level.', meta=META_TRIGGER)
    active = T(2, 'Int', 'How many triggers are going on this camera now.', meta=META_ACTIVE)
    start = T(9, 'UTime', 'When it started.', meta=UTIME_META_START)
    return make_capability(
        what='Observer', instance=name, mtype=mtype,
        description='Watches the cameras, and says when something moves in the picture or in '
                    'an area of it, and when there is a sound loud enough. It only reports: '
                    'what to do about it is up to whoever hears it.',
        subtypes=[
            SubtypeSpec(WATCH, 'Watch', 'Report movement in an area (or change one).', 'in',
                        input_tlvs=[area, only,
                                    number('Its left edge.', META_X, 0, 99, '%'),
                                    number('Its top edge.', META_Y, 0, 99, '%'),
                                    number('Its width.', META_ACROSS, 1, 100, '%'),
                                    number('Its height.', META_DOWN, 1, 100, '%'),
                                    number('The level that is movement (default 40).',
                                           META_TRIGGER, 1, 100), count]),
            SubtypeSpec(LISTEN, 'Listen', 'Report sound, from cameras that send it.', 'in',
                        input_tlvs=[only, number('The level that counts (default 60).',
                                                 META_TRIGGER, 1, 100), count]),
            SubtypeSpec(FORGET, 'Forget', 'Stop watching an area, or listening (Char[cause] '
                        '"sound"); with no fields, everything.', 'in',
                        input_tlvs=[only, area,
                                    T(8, 'Char', 'movement or sound.', meta=META_CAUSE,
                                      required=False)]),
            SubtypeSpec(OBS_SETTINGS, 'Settings', 'How often to send Level.', 'in',
                        input_tlvs=[T(2, 'Int', 'Between Level messages (0: none).', unit='ms',
                                      meta=META_EVERY, default='1000')]),
            SubtypeSpec(OBS_START, 'Start', 'Watch again after a Stop.', 'in'),
            SubtypeSpec(OBS_STOP, 'Stop', 'Look at nothing until Start.', 'in'),
            SubtypeSpec(OBS_STATUS, 'ObserverStatus', 'Ask what it is watching.', 'in',
                        response_subtype=OBS_STATE),
            SubtypeSpec(OBS_STATE, 'ObserverState', 'What it is watching, on every change.',
                        'out', output_tlvs=[T(8, 'Char', 'on or off.', meta=META_STATE),
                                            T(18, 'JSON', 'watches, cameras, note.')]),
            SubtypeSpec(VIEW, 'View', 'Ask for a small grey picture of what it sees.', 'in',
                        response_subtype=VIEW_PICTURE,
                        input_tlvs=[camera('The camera.', True)]),
            SubtypeSpec(VIEW_PICTURE, 'Picture', 'The answer to View.', 'out',
                        responds_to=VIEW, output_tlvs=[camera('The camera.', True), T(
                            18, 'JSON', 'The picture, and which parts have changed.')]),
            SubtypeSpec(LEVEL, 'Level', 'The highest level since the last one.', 'out',
                        output_tlvs=about + [trigger, T(2, 'Int', '1 while it is going on.',
                                                        meta=META_ACTIVE)]),
            SubtypeSpec(STARTED, 'Started', 'Movement, or a sound, has started.', 'out',
                        output_tlvs=about + [trigger, start, active]),
            SubtypeSpec(ENDED, 'Ended', 'It has ended: below the trigger for the countdown. '
                        'Int[active] 0 means the camera is quiet.', 'out',
                        output_tlvs=about + [start,
                                             T(2, 'Int', 'How long it went on.', unit='ms',
                                               meta=META_DURATION),
                                             T(8, 'Char', 'quiet, stopped, lost or changed.',
                                               meta=META_WHY), active]),
            SubtypeSpec(LOST, 'Lost', 'A camera failed, or nothing more came from it.', 'out',
                        output_tlvs=[camera('The camera.', True),
                                     T(9, 'UTime', 'When it was last heard.',
                                       meta=UTIME_META_START),
                                     T(8, 'Char', 'What is known of why.', meta=META_WHY)]),
            SubtypeSpec(BACK, 'Back', 'A camera that was lost is sending again.', 'out',
                        output_tlvs=[camera('The camera.', True),
                                     T(9, 'UTime', 'When.', meta=UTIME_META_START)]),
            SubtypeSpec(IGNORE, 'Ignore', 'Leave a camera out, whatever is watched: one recorded '
                        'with another, or always, need not be looked at.', 'in',
                        input_tlvs=[camera('The camera.', True),
                                    T(7, 'Bool', 'false: watch it again.', meta=BOOL_META_ON,
                                      required=False, default='true')]),
            SubtypeSpec(SKIP, 'Skip', 'Do not watch one camera for movement, or for sound, though '
                        'the others are.', 'in',
                        input_tlvs=[camera('The camera.', True),
                                    T(2, 'Char', 'movement or sound.', meta=META_CAUSE),
                                    T(7, 'Bool', 'false: watch it for that again.', meta=BOOL_META_ON,
                                      required=False, default='true')]),
            SubtypeSpec(EXPECT, 'Expect', 'There should be a camera of this number: say Lost if it is '
                        'not heard at all.', 'in',
                        input_tlvs=[camera('The camera.', True),
                                    T(7, 'Bool', 'false: there is no longer one.', meta=BOOL_META_ON,
                                      required=False, default='true')]),
        ])


def main() -> None:
    p = standard_parser('UMM Observer Agent: says when a camera sees movement or hears a sound',
                        default_type=MT_OBSERVER, default_name='Observer')
    p.add_argument('--quiet', action='store_true', help='don\'t print as it goes')
    args = parse_standard(p)

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    obs = Observer(agent, args.type, args.quiet)

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, capability(args.type, args.name))
    agent.register(mtype=MT_CAMERA, subtype=FRAME, callback=obs.on_frame)
    agent.register(mtype=MT_CAMERA, subtype=SEGMENT, callback=obs.on_segment)
    agent.register(mtype=MT_CAMERA, subtype=CAMERA_STATE, callback=obs.on_camera_state)
    for sub, cb in ((WATCH, lambda m: obs.watch('movement', fields(m))),
                    (LISTEN, lambda m: obs.watch('sound', fields(m))),
                    (FORGET, lambda m: obs.forget(fields(m))),
                    (IGNORE, lambda m: obs.ignore(fields(m))),
                    (SKIP, lambda m: obs.skip(fields(m))),
                    (EXPECT, lambda m: obs.expect(fields(m))),
                    (OBS_SETTINGS, obs.on_settings),
                    (VIEW, lambda m: obs.view(fields(m).get(('Int', INT_META_INDEX), 1),
                                              reply_channel(m, 1))),
                    (OBS_START, lambda m: obs.turn(True)), (OBS_STOP, lambda m: obs.turn(False))):
        agent.register(mtype=args.type, subtype=sub, callback=cb)
    agent.register_request(args.type, OBS_STATUS, lambda m: obs.send_state(reply_channel(m, 1)))
    agent.send(MT_CAMERA, CAMERA_STATUS)       # which are there, and stopped on purpose

    def ticker():
        while True:
            time.sleep(1)
            obs.tick()

    threading.Thread(target=ticker, daemon=True).start()
    print(f"[OBSERVER] {args.name} (mtype {args.type}): ready, watching nothing until told "
          f"to (Observer,Watch and Observer,Listen)", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
