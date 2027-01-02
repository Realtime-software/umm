"""
media/camera/recorder.py
========================
Camera Recorder Agent - records cameras when it is told to, starting a few
seconds before it was told.  It decides nothing itself: a state machine or a
U script tells it when, from what the observer says (or a person does, on its
tab).  Nor does it keep anything: it sends what is to be kept as messages, and
the files agent saves them (files.py), or a database agent does
(umm/modules/database.py, with camera_database.conf), or both, on this machine
or another.

mtype = 5514  (CameraRecorder)

Receives:
    5510,109 Segment, every camera's; 5510,106 CameraState
    101  Record     [Int[index] camera: default every camera that is sending]
                    [Int[pre] seconds before to include] [UTime[start] when it
                    happened: default now] [Char[cause]] [Char[area]] what for:
                    kept with the recording.  To record a camera that is being
                    recorded changes nothing, but takes back a Stop.  Char[cause]
                    "always" is for one that is always recorded, in recordings
                    of their own, which Recording Files keeps apart
    102  Stop       [Int[index] camera: default every camera]
    103  Settings   [Int[pre] 5: the seconds of each camera it holds, 0 to 60]
                    [Int[minutes] 10: a longer recording goes on as another]
                    [Bool[encrypted]: recordings are to be encrypted.  Only for
                    a recorder on another computer than the key: one beside it
                    sees that for itself (media/camera/locked.py)]
    104  RecorderStatus       the answer is RecorderState
Sends:
    105  RecorderState  Char[state] ready or recording, JSON
    106  Recording  one has started: Int[index] camera, Int[number],
                    UTime[start], Char[cause], Char[area]
    107  Recorded   it has ended: Int[index], Int[number], UTime[start],
                    Int[duration-ms], Int[kb], Char[why]
    108  Segment    to be saved: Int[index], Int[number], Int[position-ms] in the
                    recording, Int[duration-ms], UTime[start], Int[width],
                    Int[height], Char[mime], Raw[init], Raw[video], as the
                    camera sent them (media/camera/common.py)
    109  ToEncrypt  the same, in place of 108, when recordings are to be
                    encrypted.  Nobody saves it: the encryption agent
                    (encryption.py) sends the 108, encrypted

Int[number] is the time a recording began, in seconds since 1970, so that no
two of a camera's are the same, even when the recorder has been restarted.
Char[why] is stopped, off (the camera was turned off), lost (nothing more came
from it), long (Int[minutes]) or changed (the camera's settings): after lost,
long and changed it goes on in a new recording by itself.

It records H.264 (Char[codec] "h264" on the camera), with its sound if it
sends any.  A few seconds after a recording starts it asks the database for
it, and says so if it is not there: nothing else would show that it was not
being saved.

    python3 -m media.camera.recorder
"""

from __future__ import annotations

import json
import signal
import sys
import threading
import time
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent, reply_channel
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.capability import register_capability_handler
from umm.core.meta import INT_META_INDEX, UTIME_META_START
from umm.core.tlv import decode_all
from umm.modules import database as db
from umm.types.builtin import BoolType, JsonType
from media.radio.common import META_CAUSE, META_WHY, META_PRE, META_MINUTES, META_NUMBER
from media.camera import locked
from media.camera.common import (
    fields, hear_video, VIDEO_CHANNEL, Outbox, INT, CHAR, RAW, UTIME, segment_from, MT_CAMERA, SEGMENT, CAMERA_STATUS,
    CAMERA_STATE, META_STATE, META_DURATION, META_WIDTH, META_HEIGHT, META_MIME, META_INIT,
    META_VIDEO, META_AREA, META_POSITION, META_KB, MT_RECORDER, MT_DATABASE, RECORD, REC_STOP,
    REC_SETTINGS, REC_STATUS, REC_STATE, RECORDING, RECORDED, REC_SEGMENT, TO_ENCRYPT, META_ENCRYPTED)

JSON, BOOL = JsonType(), BoolType()
LOST_AFTER = 10.0      # seconds without a Segment: the camera is lost
STOP_WAIT  = 3.0       # seconds a Stop waits for the Segment it came in the middle of
ASK_EVERY  = 4.0       # seconds between asking whether a recording is being saved
NOT_SAVED  = ('Recordings are not being saved: start the recording-files agent (group '
              'recording), or its bridge if it is on another machine')
NOT_ENCRYPTED = ('Recordings are not being saved: they are to be encrypted, and the '
                 'recording-encryption agent or the recording-files agent is not running')


class Camera:
    def __init__(self, number: int) -> None:
        self.number = number
        self.held = deque()            # its last few seconds of Segments
        self.codec = ''                # what it sends, once known
        self.heard = 0.0               # when the last Segment came (this machine's clock)
        self.want = None               # {'cause', 'area', 'since', 'pre'} while it is to record
        self.rec = None                # the recording going on
        self.stopping = 0.0            # when it was told to stop
        self.last = 0                  # the last recording's number

    @property
    def live(self) -> bool:
        return bool(self.held) and time.time() - self.heard < LOST_AFTER


class Recorder:
    def __init__(self, agent, mtype: int, quiet: bool = False) -> None:
        self.agent, self.mtype, self.quiet = agent, mtype, quiet
        self.settings = {'pre': 5, 'minutes': 10}
        self.told = False              # to encrypt, by a message
        self.key = locked.Watch()
        self.cameras = {}
        self.lock = threading.RLock()
        self.outbox = Outbox(agent, self.say)
        self.note = ''
        self.request = int(time.time()) & 0x3fffffff

    def say(self, text: str) -> None:
        if not self.quiet:
            print(f"[RECORDER] {text}", flush=True)

    def send(self, subtype: int, tlvs: list, channel: int = 1) -> None:
        self.outbox.send(mtype=self.mtype, subtype=subtype, tlvs=tlvs, channel=channel)

    @property
    def encrypted(self) -> bool:
        """Whether recordings are to be encrypted.  Once the key's file says so,
        no message can say otherwise."""
        return self.told or self.key.on

    def camera(self, number: int) -> Camera:
        return self.cameras.setdefault(number, Camera(number))

    # ── what cameras send ─────────────────────────────────────────────────────

    def on_segment(self, msg) -> None:
        s = segment_from(fields(msg))
        if s is None:
            return
        s['end'] = s['start'] + s['duration_ms'] / 1000
        with self.lock:
            new = s['camera'] not in self.cameras
            cam = self.camera(s['camera'])
            back = not cam.live
            if cam.held and (cam.held[-1]['init'] != s['init'] or s['seq'] <= cam.held[-1]['seq']):
                cam.held.clear()               # another MP4: the two cannot be joined
                if cam.rec:
                    self.finish(cam, 'changed')
            cam.held.append(s)
            cam.heard, cam.codec = time.time(), 'h264'
            self.jpeg_over(cam)
            while cam.held[0]['end'] < s['end'] - self.settings['pre'] - 1:
                cam.held.popleft()
            if cam.rec and s['end'] - cam.rec['start'] > 60 * self.settings['minutes']:
                self.finish(cam, 'long')
                cam.want.update(since=s['start'], pre=0)
            if cam.rec and cam.rec['encrypted'] != self.encrypted:
                self.finish(cam, 'changed')    # one recording is all encrypted, or not at all
            if cam.rec:
                self.save(cam, s)
            elif cam.want:
                self.begin(cam)
            if cam.stopping and cam.rec:       # the one that Stop came in the middle of
                self.finish(cam, 'stopped')
            if new or back:
                self.send_state()

    def on_camera_state(self, msg) -> None:
        f = fields(msg)
        number, state = f.get(('Int', INT_META_INDEX)), f.get(('Char', META_STATE), '')
        if number is None:
            return
        try:
            doc = f.get(('JSON', 0)) or '{}'
            codec = (json.loads(doc) if isinstance(doc, str) else doc).get('settings', {}).get('codec', '')
        except (ValueError, AttributeError):
            codec = ''
        with self.lock:
            cam = self.camera(number)
            changed = codec and codec != cam.codec
            cam.codec = codec or cam.codec
            if codec == 'h264':
                self.jpeg_over(cam)
            if state == 'off' or state.startswith('failed'):
                had = cam.held or cam.rec or cam.want
                if cam.rec:
                    self.finish(cam, 'off' if state == 'off' else 'lost')
                if state == 'off':
                    cam.want = None
                cam.held.clear()
                cam.heard = 0.0
                changed = changed or had
            elif cam.codec == 'jpeg' and cam.want and not cam.live:
                self.refuse_jpeg(cam)
            if changed:
                self.send_state()

    # ── recording ─────────────────────────────────────────────────────────────

    def refuse_jpeg(self, cam: Camera) -> None:
        cam.want = None
        self.note = (f'Camera {cam.number} sends JPEG pictures: to record it, set it to send as '
                     f'H.264 (on its tab, or Camera,Settings Char[codec] "h264")')
        self.say(self.note)

    def jpeg_over(self, cam: Camera) -> None:
        """It sends H.264 now: stop saying that it does not."""
        if self.note.startswith(f'Camera {cam.number} sends JPEG'):
            self.note = ''
            self.send_state()

    def record(self, f: dict) -> None:
        number = f.get(('Int', INT_META_INDEX))
        pre = f.get(('Int', META_PRE), self.settings['pre'])
        with self.lock:
            self.note = ''
            cams = [self.camera(number)] if number is not None else [
                c for c in self.cameras.values() if c.live]
            if not cams:
                self.note = 'No camera is sending: start one, or say which with Int[index]'
            cause = f.get(('Char', META_CAUSE), 'hand')
            if cause == 'always' and cams and all(c.want and c.want['cause'] == 'always'
                                                  and not c.stopping for c in cams):
                return                         # it is, already: said again in case it was not
            for cam in cams:
                ending, cam.stopping = cam.stopping, 0.0
                if cam.want:
                    # recording always is not the same as for a while: they are
                    # kept apart, so one ends where the other begins
                    was, now = cam.want['cause'] == 'always', cause == 'always'
                    if was == now or not (now or ending):
                        continue
                    if cam.rec:
                        self.finish(cam, 'stopped')
                cam.want = {'cause': cause,
                            'area': f.get(('Char', META_AREA), ''), 'pre': max(0, pre),
                            'since': f.get(('UTime', UTIME_META_START))}
                if cam.live:
                    self.begin(cam)
                elif cam.codec == 'jpeg':
                    self.refuse_jpeg(cam)
                else:
                    self.say(f"camera {cam.number}: waiting for it to send")
            self.send_state()

    def begin(self, cam: Camera) -> None:
        """Start from what is held: the camera's own clock says how much."""
        w, held = cam.want, list(cam.held)
        since = w['since'] if w['since'] is not None else held[-1]['end']
        first = [s for s in held if s['end'] > since - w['pre'] + 0.01] or held[-1:]
        start = first[0]['start']
        cam.last = max(cam.last + 1, int(start))
        cam.rec = {'number': cam.last, 'start': start, 'end': start, 'bytes': 0,
                   'cause': w['cause'], 'area': w['area'], 'saved': False, 'encrypted': self.encrypted,
                   'ask': time.time() + 1.0, 'asked': 0}
        self.say(f"camera {cam.number}: recording {cam.last} ({w['cause']})")
        self.announce(cam)
        for s in first:
            self.save(cam, s)
        self.send_state()

    @staticmethod
    def about(cam: Camera) -> list:
        return [INT.make_tlv(cam.number, meta=INT_META_INDEX),
                INT.make_tlv(cam.rec['number'], meta=META_NUMBER)]

    def announce(self, cam: Camera) -> None:
        self.send(RECORDING, self.about(cam) + [
            UTIME.make_tlv(cam.rec['start'], meta=UTIME_META_START),
            CHAR.make_tlv(cam.rec['cause'], meta=META_CAUSE),
            CHAR.make_tlv(cam.rec['area'], meta=META_AREA)])

    def save(self, cam: Camera, s: dict) -> None:
        rec = cam.rec
        rec['end'] = s['end']
        rec['bytes'] += len(s['video'])
        self.send(TO_ENCRYPT if rec['encrypted'] else REC_SEGMENT, self.about(cam) + [
            INT.make_tlv(round(1000 * (s['start'] - rec['start'])), meta=META_POSITION),
            INT.make_tlv(s['duration_ms'], meta=META_DURATION),
            UTIME.make_tlv(s['start'], meta=UTIME_META_START),
            INT.make_tlv(s['width'], meta=META_WIDTH), INT.make_tlv(s['height'], meta=META_HEIGHT),
            CHAR.make_tlv(s['mime'], meta=META_MIME),
            RAW.make_tlv(s['init'], meta=META_INIT), RAW.make_tlv(s['video'], meta=META_VIDEO)], VIDEO_CHANNEL)

    def finish(self, cam: Camera, why: str) -> None:
        rec = cam.rec
        self.send(RECORDED, self.about(cam) + [
            UTIME.make_tlv(rec['start'], meta=UTIME_META_START),
            INT.make_tlv(round(1000 * (rec['end'] - rec['start'])), meta=META_DURATION),
            INT.make_tlv(round(rec['bytes'] / 1000), meta=META_KB),
            CHAR.make_tlv(why, meta=META_WHY)])
        self.say(f"camera {cam.number}: recording {rec['number']} ended ({why}), "
                 f"{rec['end'] - rec['start']:.1f} s")
        cam.rec, cam.stopping = None, 0.0
        if why == 'stopped':
            cam.want = None
        elif cam.want:                         # it goes on when the camera does
            cam.want.update(since=None, pre=0)
        self.send_state()

    def stop(self, f: dict) -> None:
        number = f.get(('Int', INT_META_INDEX))
        with self.lock:
            for cam in self.cameras.values():
                if number is None or cam.number == number:
                    if cam.rec:
                        cam.stopping = cam.stopping or time.time()
                    else:
                        cam.want = None
            self.send_state()

    def tick(self) -> None:
        now = time.time()
        with self.lock:
            for cam in self.cameras.values():
                if cam.rec is None:
                    if cam.held and not cam.live:
                        cam.held.clear()
                        self.send_state()
                elif cam.stopping and now - cam.stopping > STOP_WAIT:
                    self.finish(cam, 'stopped')
                elif not cam.live:
                    cam.held.clear()
                    self.finish(cam, 'lost')
                elif not cam.rec['saved'] and now >= cam.rec['ask']:
                    self.ask(cam)

    # ── is it being saved? ────────────────────────────────────────────────────

    def ask(self, cam: Camera) -> None:
        rec = cam.rec
        if rec['asked']:                       # no answer, or it was not there
            note = NOT_ENCRYPTED if rec['encrypted'] else NOT_SAVED
            if self.note != note:
                self.note = note
                self.say(self.note)
                self.send_state()
            self.announce(cam)                 # for one that has started since
        self.request += 1
        rec['asked'], rec['ask'] = self.request, time.time() + ASK_EVERY
        self.outbox.send(mtype=MT_DATABASE, subtype=db.ST_QUERY, channel=1, tlvs=[
            CHAR.make_tlv('recordings', meta=db.META_TABLE), *self.about(cam),
            INT.make_tlv(1, meta=db.META_LIMIT), INT.make_tlv(self.request, meta=db.META_REQUEST)])

    def on_answer(self, msg) -> None:
        f = fields(msg)
        with self.lock:
            for cam in self.cameras.values():
                if cam.rec and cam.rec['asked'] and cam.rec['asked'] == f.get(('Int', db.META_REQUEST)) \
                        and f.get(('Int', db.META_ROWS), 0) > 0:
                    cam.rec['saved'] = True
                    if self.note in (NOT_SAVED, NOT_ENCRYPTED):
                        self.note = ''
                    self.send_state()

    def on_database_error(self, msg) -> None:
        text = [CHAR.unpack(t.value) for t in decode_all(msg.tdata.value) if t.type_id == CHAR.TYPE_ID]
        with self.lock:
            note = 'It could not be saved: ' + (text[-1] if text else 'no reason given')
            if note != self.note:
                self.note = note
                self.say(note)
                self.send_state()

    # ── settings and state ────────────────────────────────────────────────────

    def on_settings(self, msg) -> None:
        f = fields(msg)
        new = {'pre': f.get(('Int', META_PRE), self.settings['pre']),
               'minutes': f.get(('Int', META_MINUTES), self.settings['minutes'])}
        with self.lock:
            if not 0 <= new['pre'] <= 60:
                self.note = 'Int[pre] must be 0 to 60 seconds'
            elif not 1 <= new['minutes'] <= 60:
                self.note = 'Int[minutes] must be 1 to 60'
            else:
                self.settings, self.note = new, ''
                self.told = bool(f.get(('Bool', META_ENCRYPTED), self.told))
            self.send_state()

    def send_state(self, channel: int = 1) -> None:
        with self.lock:
            cams = [{'camera': c.number, 'live': c.live, 'codec': c.codec,
                     'state': 'recording' if c.rec else 'waiting' if c.want else 'ready',
                     'saved': bool(c.rec and c.rec['saved']),
                     **({'number': c.rec['number'], 'cause': c.rec['cause'], 'area': c.rec['area'],
                         'seconds': round(c.rec['end'] - c.rec['start'], 1),
                         'kb': round(c.rec['bytes'] / 1000)} if c.rec else {})}
                    for c in sorted(self.cameras.values(), key=lambda c: c.number)]
            doc = {'settings': self.settings, 'cameras': cams, 'note': self.note, 'encrypted': self.encrypted}
        busy = any(c['state'] == 'recording' for c in cams)
        self.send(REC_STATE, [CHAR.make_tlv('recording' if busy else 'ready', meta=META_STATE),
                              JSON.make_tlv(json.dumps(doc))], channel)

    def close(self) -> None:
        """This agent is stopping: end what is going on, so each has its length."""
        with self.lock:
            for cam in self.cameras.values():
                if cam.rec:
                    self.finish(cam, 'stopped')
        self.outbox.flush()


def capability(mtype: int, name: str):
    from umm.capability import make_capability, SubtypeSpec, TLVSpec as T

    def camera(text, required=False):
        return T(2, 'Int', text, meta=INT_META_INDEX, required=required)
    number = T(2, 'Int', 'The recording: when it began, in seconds since 1970.', meta=META_NUMBER)
    start = T(9, 'UTime', 'When it starts.', meta=UTIME_META_START)
    length = T(2, 'Int', 'Its length.', unit='ms', meta=META_DURATION)
    cause = T(8, 'Char', 'What for: movement, sound, hand ...', meta=META_CAUSE, required=False)
    area = T(8, 'Char', 'The area.', meta=META_AREA, required=False)
    return make_capability(
        what='CameraRecorder', instance=name, mtype=mtype,
        description='Records cameras when it is told to, from a few seconds before. The '
                    'recording-files agent keeps the recordings, and the recording viewer plays them.',
        subtypes=[
            SubtypeSpec(RECORD, 'Record', 'Record a camera, until Stop.', 'in', input_tlvs=[
                camera('Which camera (empty: every one that is sending).'),
                T(2, 'Int', 'How long before to include, at most what is held.', unit='s',
                  meta=META_PRE, required=False, minimum=0, maximum=60),
                T(9, 'UTime', 'When it happened (empty: now).', meta=UTIME_META_START,
                  required=False), cause, area]),
            SubtypeSpec(REC_STOP, 'Stop', 'Stop recording.', 'in', input_tlvs=[
                camera('Which camera (empty: every one).')]),
            SubtypeSpec(REC_SETTINGS, 'Settings', 'What it holds, and the longest recording.', 'in',
                        input_tlvs=[
                            T(2, 'Int', 'How much of each camera it holds, to start from.',
                              unit='s', meta=META_PRE, required=False, default='5', minimum=0,
                              maximum=60),
                            T(2, 'Int', 'A longer recording goes on as another.', unit='min',
                              meta=META_MINUTES, required=False, default='10', minimum=1,
                              maximum=60),
                            T(BOOL.TYPE_ID, 'Bool', 'Encrypt recordings (only when the key is on another '
                                                    'computer).', meta=META_ENCRYPTED, required=False)]),
            SubtypeSpec(REC_STATUS, 'RecorderStatus', 'Ask what it is doing.', 'in',
                        response_subtype=REC_STATE),
            SubtypeSpec(REC_STATE, 'RecorderState', 'What it is doing, on every change.', 'out',
                        output_tlvs=[T(8, 'Char', 'ready or recording.', meta=META_STATE),
                                     T(18, 'JSON', 'settings, cameras, note, encrypted.')]),
            SubtypeSpec(RECORDING, 'Recording', 'A recording has started.', 'out',
                        output_tlvs=[camera('The camera.', True), number, start, cause, area]),
            SubtypeSpec(RECORDED, 'Recorded', 'A recording has ended.', 'out', output_tlvs=[
                camera('The camera.', True), number, start, length,
                T(2, 'Int', 'Its size, in thousands of bytes.', unit='KB', meta=META_KB),
                T(8, 'Char', 'stopped, off, lost, long or changed.', meta=META_WHY)]),
            SubtypeSpec(REC_SEGMENT, 'Segment', 'About a second of a recording, to be saved.', 'out',
                        output_tlvs=[
                            camera('The camera.', True), number,
                            T(2, 'Int', 'How far into the recording.', unit='ms',
                              meta=META_POSITION), length, start,
                            T(2, 'Int', 'Width.', unit='px', meta=META_WIDTH),
                            T(2, 'Int', 'Height.', unit='px', meta=META_HEIGHT),
                            T(8, 'Char', 'The codec for a browser.', meta=META_MIME),
                            T(1, 'Raw', 'The MP4\'s start-up part.', meta=META_INIT),
                            T(1, 'Raw', 'The video, and its sound.', meta=META_VIDEO)]),
            SubtypeSpec(TO_ENCRYPT, 'ToEncrypt', 'A Segment, when recordings are to be encrypted: the '
                        'encryption agent sends it on, encrypted, to be saved.', 'out',
                        output_tlvs=[camera('The camera.', True), number]),
        ])


def main() -> None:
    p = standard_parser('UMM Camera Recorder Agent: records cameras when it is told to',
                        default_type=MT_RECORDER, default_name='CameraRecorder')
    p.add_argument('--quiet', action='store_true', help='don\'t print as it goes')
    args = parse_standard(p)

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    rec = Recorder(agent, args.type, args.quiet)

    def stop(*_):
        # from a thread: this one may be the event loop's, which sending needs
        def end():
            try:
                rec.close()
                agent.disconnect()
            finally:
                import os
                os._exit(0)
        threading.Thread(target=end, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, capability(args.type, args.name))
    hear_video(agent, MT_CAMERA, SEGMENT, rec.on_segment)
    agent.register(mtype=MT_CAMERA, subtype=CAMERA_STATE, callback=rec.on_camera_state)
    agent.register(mtype=MT_DATABASE, subtype=db.ST_QUERY_DONE, callback=rec.on_answer)
    agent.register(mtype=MT_DATABASE, subtype=db.ST_RECORD_ERROR, callback=rec.on_database_error)
    for sub, cb in ((RECORD, lambda m: rec.record(fields(m))),
                    (REC_STOP, lambda m: rec.stop(fields(m))),
                    (REC_SETTINGS, rec.on_settings)):
        agent.register(mtype=args.type, subtype=sub, callback=cb)
    agent.register_request(args.type, REC_STATUS, lambda m: rec.send_state(reply_channel(m, 1)))
    agent.send(MT_CAMERA, CAMERA_STATUS)       # which cameras are there already

    def ticker():
        while True:
            time.sleep(0.5)
            rec.tick()

    threading.Thread(target=ticker, daemon=True).start()
    print(f"[RECORDER] {args.name} (mtype {args.type}): ready", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        rec.close()


if __name__ == '__main__':
    main()
