"""
tests/test_camera_recorder.py
=============================
The camera recorder and its recordings: what it includes from before, Stop,
cameras that stop or change, knowing whether it is being saved, and a whole
recording saved by the database agent and read back as the viewer does.  The
part that needs numpy and PyAV is skipped without them.

    python3 -m unittest tests.test_camera_recorder -v
"""

from __future__ import annotations

import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

os.environ['UMM_RECORDING_KEY'] = os.path.join(tempfile.gettempdir(), 'umm-no-key.json')   # not the one in keys/
import umm_ctl  # noqa: E402
from router_procs import free_port, wait_until  # noqa: E402
from umm.agent import UMMAgent  # noqa: E402
from umm.modules import database as db  # noqa: E402
from umm.tools.send import parse_message  # noqa: E402
from media.camera import common as C  # noqa: E402
from media.camera import files as F  # noqa: E402
from media.camera import recording_viewer as V  # noqa: E402
from media.camera import recorder as R  # noqa: E402
from media.camera import recordings as P  # noqa: E402
from media.camera.common import fields, INT, CHAR  # noqa: E402
from media.radio.common import META_NUMBER, META_CAUSE, META_WHY  # noqa: E402

try:
    import av
    import numpy  # noqa: F401
except ImportError:
    av = None

T0 = 1_800_000_000.0


def box(name: bytes, *content) -> bytes:
    body = b''.join(content)
    return struct.pack('!I', 8 + len(body)) + name + body


def init_of(n=1) -> bytes:
    """A start-up part with a picture track at 1000 ticks a second, and sound at 48000."""
    def trak(number, scale, kind):
        return box(b'trak', box(b'tkhd', bytes(12), struct.pack('!I', number), bytes(60)),
                   box(b'mdia', box(b'mdhd', bytes(12), struct.pack('!I', scale), bytes(8)),
                       box(b'hdlr', bytes(8), kind, bytes(13))))
    return box(b'ftyp', bytes([n])) + box(b'moov', trak(1, 1000, b'vide'), trak(2, 48000, b'soun'))


def fragment(t: float, data=b'x') -> bytes:
    def traf(number, when, v):
        return box(b'traf', box(b'tfhd', bytes(4), struct.pack('!I', number)),
                   box(b'tfdt', bytes([v, 0, 0, 0]), struct.pack('!Q' if v else '!I', when)))
    return box(b'moof', traf(1, round(t * 1000), 1), traf(2, round(t * 48000), 0)) + box(b'mdat', data)


def msg(tlvs) -> SimpleNamespace:
    return SimpleNamespace(tdata=SimpleNamespace(value=b''.join(t.encode() for t in tlvs)), channel=1)


class FakeAgent:
    def __init__(self):
        self.sent = []

    def send(self, mtype, subtype, tlvs=None, channel=1, **kw):
        self.sent.append((mtype, subtype, fields(msg(tlvs or []))))


class Mp4Test(unittest.TestCase):

    def test_times_are_read_and_moved(self):
        init = init_of()
        self.assertEqual(C.mp4_scales(init), {1: (1000, True), 2: (48000, False)})
        self.assertEqual(C.mp4_time(init, fragment(12.5)), 12.5)
        self.assertEqual(C.mp4_shift(init, fragment(12.5), 10.0), fragment(2.5))
        self.assertEqual(C.mp4_shift(init, fragment(1), 3), fragment(0))     # never before 0

    def test_what_is_not_an_mp4_is_left_alone(self):
        for junk in (b'', b'abc', bytes(40), b'\xff' * 64):
            self.assertEqual(C.mp4_shift(init_of(), junk, 5), junk)


class RecorderTest(unittest.TestCase):

    def setUp(self):
        self.agent = FakeAgent()
        self.rec = R.Recorder(self.agent, C.MT_RECORDER, quiet=True)
        self.n = {}

    def segment(self, camera=1, init=init_of(), n=1):
        for _ in range(n):
            i = self.n[camera] = self.n.get(camera, 0) + 1
            self.rec.on_segment(msg(C.segment_tlvs(camera, i, T0 + i, 1000, 640, 360, 'avc1', init,
                                                   fragment(i))))

    def tell(self, line):
        _mt, st, tlvs = parse_message(line)
        f = fields(msg(tlvs))
        {C.RECORD: lambda: self.rec.record(f), C.REC_STOP: lambda: self.rec.stop(f),
         C.REC_SETTINGS: lambda: self.rec.on_settings(msg(tlvs))}[st]()

    def sent(self, subtype, mtype=C.MT_RECORDER):
        self.rec.outbox.flush()
        return [f for m, s, f in self.agent.sent if (m, s) == (mtype, subtype)]

    def starts(self):
        """The camera's number for each Segment saved."""
        return [round(f[('UTime', C.UTIME_META_START)] - T0) for f in self.sent(C.REC_SEGMENT)]

    def state(self):
        return json.loads(self.sent(C.REC_STATE)[-1][('JSON', 0)])

    def camera_state(self, state, codec='h264'):
        self.rec.on_camera_state(msg([CHAR.make_tlv(state, meta=C.META_STATE),
                                      INT.make_tlv(1, meta=C.INT_META_INDEX),
                                      R.JSON.make_tlv(json.dumps({'settings': {'codec': codec}}))]))

    def test_it_starts_before_and_ends_after(self):
        self.segment(n=20)
        self.tell('CameraRecorder,Record Int[index] 1 Char[cause] "movement" Char[area] "door"')
        self.assertEqual(self.starts(), [16, 17, 18, 19, 20])            # the 5 s before
        self.segment(n=2)
        self.tell('CameraRecorder,Stop Int[index] 1')
        self.segment(n=3)                                                # it came in the middle of 23
        self.assertEqual(self.starts()[-3:], [21, 22, 23])
        first, last = self.sent(C.RECORDING)[0], self.sent(C.RECORDED)[0]
        self.assertEqual((first[('Char', META_CAUSE)], first[('Char', C.META_AREA)]), ('movement', 'door'))
        self.assertEqual(first[('Int', META_NUMBER)], int(T0) + 16)
        self.assertEqual((last[('Int', C.META_DURATION)], last[('Char', META_WHY)]), (8000, 'stopped'))
        self.assertEqual([f[('Int', C.META_POSITION)] for f in self.sent(C.REC_SEGMENT)],
                         list(range(0, 8000, 1000)))

    def test_when_it_happened_and_how_long_before(self):
        self.segment(n=20)
        self.tell(f'CameraRecorder,Record Int[index] 1 Int[pre] 2 UTime[start] {T0 + 18.5}')
        self.assertEqual(self.starts(), [16, 17, 18, 19, 20])            # from 16.5
        self.assertEqual(self.sent(C.RECORDING)[0][('Char', META_CAUSE)], 'hand')

    def test_movement_again_takes_back_the_stop(self):
        self.segment(n=8)
        self.tell('CameraRecorder,Record')
        self.tell('CameraRecorder,Stop')
        self.tell('CameraRecorder,Record')
        self.segment(n=4)
        self.assertEqual((len(self.sent(C.RECORDING)), self.sent(C.RECORDED)), (1, []))

    def test_cameras_are_apart(self):
        self.segment(1, n=3)
        self.segment(2, n=3)
        self.tell('CameraRecorder,Record Int[index] 2')
        self.segment(1)
        self.assertEqual({f[('Int', C.INT_META_INDEX)] for f in self.sent(C.REC_SEGMENT)}, {2})
        self.tell('CameraRecorder,Record')                                # the others too
        self.assertEqual(len(self.sent(C.RECORDING)), 2)

    def test_a_long_one_goes_on_as_another(self):
        self.tell('CameraRecorder,Settings Int[minutes] 1')
        self.segment(n=6)
        self.tell('CameraRecorder,Record')
        self.segment(n=100)
        self.assertEqual([(f[('Char', META_WHY)], f[('Int', C.META_DURATION)]) for f in self.sent(C.RECORDED)],
                         [('long', 60000)])
        self.assertEqual(self.starts(), list(range(2, 107)))              # nothing lost, nothing twice

    def test_changed_settings_start_another(self):
        self.segment(n=6)
        self.tell('CameraRecorder,Record')
        self.segment(init=init_of(2), n=2)
        self.assertEqual([f[('Char', META_WHY)] for f in self.sent(C.RECORDED)], ['changed'])
        numbers = [f[('Int', META_NUMBER)] for f in self.sent(C.RECORDING)]
        self.assertEqual((len(numbers), len(set(numbers))), (2, 2))

    def test_off_ends_it_and_lost_goes_on_when_it_is_back(self):
        self.segment(n=6)
        self.tell('CameraRecorder,Record')
        cam = self.rec.cameras[1]
        cam.heard -= 11
        self.rec.tick()
        self.assertEqual(self.sent(C.RECORDED)[-1][('Char', META_WHY)], 'lost')
        self.assertEqual(self.state()['cameras'][0]['state'], 'waiting')
        self.segment(n=2)
        self.assertEqual(len(self.sent(C.RECORDING)), 2)
        self.camera_state('off')
        self.assertEqual(self.sent(C.RECORDED)[-1][('Char', META_WHY)], 'off')
        self.segment(n=2)
        self.assertEqual(len(self.sent(C.RECORDING)), 2)

    def test_a_stop_with_no_more_coming(self):
        self.segment(n=6)
        self.tell('CameraRecorder,Record')
        self.tell('CameraRecorder,Stop')
        self.rec.tick()
        self.assertEqual(self.sent(C.RECORDED), [])
        self.rec.cameras[1].stopping -= 4
        self.rec.tick()
        self.assertEqual(self.sent(C.RECORDED)[0][('Char', META_WHY)], 'stopped')

    def test_what_it_cannot_do_it_says(self):
        self.tell('CameraRecorder,Record')
        self.assertIn('No camera is sending', self.state()['note'])
        self.camera_state('on', 'jpeg')
        self.tell('CameraRecorder,Record Int[index] 1')
        self.assertIn('H.264', self.state()['note'])
        self.assertEqual(self.state()['cameras'][0]['state'], 'ready')
        self.camera_state('on', 'h264')
        self.assertEqual(self.state()['note'], '')          # put right
        self.tell('CameraRecorder,Settings Int[pre] 90')
        self.assertIn('0 to 60', self.state()['note'])
        self.assertEqual(self.state()['settings'], {'pre': 5, 'minutes': 10})

    def test_it_knows_whether_it_is_being_saved(self):
        def answer(rows):
            asked = self.sent(db.ST_QUERY, C.MT_DATABASE)[-1][('Int', db.META_REQUEST)]
            self.rec.on_answer(msg([INT.make_tlv(asked, meta=db.META_REQUEST),
                                    INT.make_tlv(rows, meta=db.META_ROWS)]))

        def later():
            self.rec.cameras[1].rec['ask'] = 0
            self.rec.tick()
        self.segment(n=6)
        self.tell('CameraRecorder,Record')
        later()
        self.assertEqual(self.state()['note'], '')
        later()                                                          # nobody answered
        self.assertIn('not being saved', self.state()['note'])
        self.assertEqual(len(self.sent(C.RECORDING)), 2)                 # said again, for a late one
        answer(0)
        self.assertIn('not being saved', self.state()['note'])
        answer(1)
        self.assertEqual((self.state()['note'], self.state()['cameras'][0]['saved']), ('', True))
        self.rec.on_database_error(msg([CHAR.make_tlv('segments'), CHAR.make_tlv('disk full')]))
        self.assertIn('disk full', self.state()['note'])

    def test_always_recorded(self):
        """Kept apart from a recording of something, and not begun twice."""
        always = 'CameraRecorder,Record Int[index] 1 Char[cause] "always"'
        causes = lambda: [f[('Char', META_CAUSE)] for f in self.sent(C.RECORDING)]      # noqa: E731
        self.segment(n=6)
        self.tell(always)
        self.segment(n=2)
        self.tell(always)
        self.segment(n=2)
        self.assertEqual((causes(), len(self.sent(C.RECORDED))), (['always'], 0))
        self.tell('CameraRecorder,Stop Int[index] 1')     # as when it is changed to movement,
        self.tell('CameraRecorder,Record Int[index] 1 Char[cause] "movement"')      # and it moves at once
        self.segment(n=2)
        self.assertEqual((causes()[-1], len(self.sent(C.RECORDED))), ('movement', 1))

    def test_stopping_the_agent_ends_the_recording(self):
        self.segment(n=6)
        self.tell('CameraRecorder,Record')
        self.rec.close()
        self.assertEqual(len(self.sent(C.RECORDED)), 1)


class SavedTest(unittest.TestCase):
    """Through a router, the recorder and whoever saves, and back."""
    SAVERS = ('database',)

    def start(self, *a):
        env = dict(os.environ, UMM_RESTRICTED_MODE='OPEN')
        env.pop('UMM_ROUTER', None)
        p = subprocess.Popen([sys.executable, '-m', *a, '--port', str(self.port)], cwd=ROOT, env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (p.kill(), p.wait()))
        return p

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conf = Path(tmp.name) / 'db.conf'
        text = (ROOT / 'media/camera/camera_database.conf').read_text()
        self.assertIn('~/umm/Recordings/recordings.db', text)
        conf.write_text(text.replace('~/umm/Recordings/recordings.db', f'{tmp.name}/r.db'))
        self.port = free_port()
        self.start('umm.router')
        self.agent = UMMAgent(host='localhost', port=self.port, process_name='Test', agent_mtype=C.MT_CAMERA)

        def connected():
            try:
                return self.agent.connect()
            except Exception:
                return False
        self.assertTrue(wait_until(connected, 10))
        self.addCleanup(self.agent.disconnect)
        self.states = []
        self.agent.register(C.MT_RECORDER, C.REC_STATE, lambda m: self.states.append(
            json.loads(fields(m)[('JSON', 0)])))
        self.recorder = self.start('media.camera.recorder', '--quiet')
        self.folder = Path(tmp.name) / 'files'
        self.saver = {}
        if 'database' in self.SAVERS:
            self.saver['database'] = self.start('umm.modules.database', '--config', str(conf), '--type', '5515')
        if 'files' in self.SAVERS:
            self.saver['files'] = self.start('media.camera.files', '--quiet')
        self.view = P.Recordings(self.agent)
        self.view.listen()
        P.ANSWER_IN, was = 1.0, P.ANSWER_IN
        self.addCleanup(setattr, P, 'ANSWER_IN', was)

        def ready():
            try:
                return self.view.list() == [] and bool(self.states)
            except P.NotThere:
                return False
            finally:
                self.agent.send(C.MT_RECORDER, C.REC_STATUS)
                self.tell(f'5517,101 Char[1136] "{self.folder}"')
        self.assertTrue(wait_until(lambda: ready() and len(self.view.savers) == len(self.SAVERS), 20))
        P.ANSWER_IN = 10.0

    def tell(self, line):
        mt, st, tlvs = parse_message(line)
        self.agent.send(mt, st, tlvs)

    def record(self, segments, before=3):
        """Send Segments; Record is told after `before` of them."""
        for i, (init, video) in enumerate(segments):
            self.agent.send(C.MT_CAMERA, C.SEGMENT, C.segment_tlvs(
                1, i + 1, T0 + i, 1000, 320, 240, 'avc1.64001F', init, video))
            if i + 1 == before:
                self.tell('CameraRecorder,Record Int[index] 1 Int[pre] 2 Char[cause] "sound"')
                self.assertTrue(wait_until(lambda: any(       # it knows it is being saved
                    c['saved'] for s in self.states for c in s['cameras']), 5))
        self.tell('CameraRecorder,Stop')
        self.assertTrue(wait_until(lambda: self.view.list() and self.view.list()[0]['ms'], 8))
        return self.view.list()[0]

    def test_saved_and_read_back(self):
        init = init_of()
        got = self.record([(init, fragment(100 + i, os.urandom(50_000))) for i in range(14)])
        self.assertEqual((got['camera'], got['cause'], got['ms'], got['start']), (1, 'sound', 13000, T0 + 1))
        key = got['key']
        info = self.view.info(key)
        self.assertEqual((info['first'], info['length'], info['mime']), (0, 13000, 'avc1.64001F'))

        def times(data):
            return [C.mp4_time(init, data[i - 4:]) for i in range(len(data)) if data[i:i + 4] == b'moof']
        self.assertEqual(times(self.view.part(key, 0)[0]), [0, 1, 2, 3, 4])
        self.assertEqual(times(self.view.part(key, 6500)[0])[0], 6)
        self.assertEqual(times(self.view.part(key, 12000)[0]), [12])
        self.assertEqual(self.view.part(key, 13000)[0], b'')
        whole = b''.join(self.view.whole(key))
        self.assertTrue(whole.startswith(init))
        self.assertEqual(times(whole), list(range(13)))
        self.assertRegex(self.view.file_name(key), r'^camera1-\d{4}-\d\d-\d\d-\d{6}\.mp4$')
        with self.assertRaisesRegex(P.NotThere, 'deleted'):
            self.view.info('1-5')

    @unittest.skipUnless(av, 'needs PyAV and numpy')
    def test_a_real_one_plays_from_0(self):
        import numpy as np
        from media.camera.camera import H264
        made = []
        enc = H264(320, 10, 1000, 500, lambda *a, **k: made.append(a))
        for i in range(120):
            picture = np.full((240, 320, 3), i * 2 % 255, dtype=np.uint8)
            enc.encode(av.VideoFrame.from_ndarray(picture, format='rgb24'), T0 + i / 10)
        parts = [[x for x in a if isinstance(x, (bytes, bytearray))] for a in made]
        enc.close()                                       # PyAV 13 crashes if it is only dropped
        self.assertGreater(len(parts), 8)
        got = self.record([(bytes(p[-2]), bytes(p[-1])) for p in parts], before=5)
        whole = b''.join(self.view.whole(got['key']))
        with av.open(io.BytesIO(whole)) as box:
            times = [f.time for f in box.decode(video=0)]
        self.assertAlmostEqual(times[0], 0, delta=0.05)
        self.assertEqual(len(times), round(got['ms'] / 100))
        self.assertLess(max(b - a for a, b in zip(times, times[1:])), 0.15)


class SavedInFilesTest(SavedTest):
    SAVERS = ('files',)

    def test_it_is_a_file(self):
        init = init_of()
        sent = [(init, fragment(100 + i, os.urandom(5_000))) for i in range(6)]
        got = self.record(sent)
        path, = self.folder.glob('*/*.mp4')
        self.assertRegex(str(path.relative_to(self.folder)),
                         r'^\d{4}-\d\d-\d\d/camera-1 \d\d-\d\d-\d\d sound\.mp4$')
        rows, = self.view.ask('segments', *self.view.of(got['key']), limit=50).values()
        self.assertEqual([f[('Raw', C.META_VIDEO)] for f in rows], [v for _, v in sent][1:])
        self.assertEqual({f[('Raw', C.META_INIT)] for f in rows}, {init})

    @unittest.skipUnless(av, 'needs PyAV and numpy')
    def test_any_player_opens_it(self):
        self.test_a_real_one_plays_from_0()
        path, = self.folder.glob('*/*.mp4')
        with av.open(str(path)) as box:
            times = [f.time for f in box.decode(video=0)]
        self.assertAlmostEqual(times[0], 0, delta=0.05)
        self.assertGreater(len(times), 60)


class SavedInBothTest(SavedTest):
    """Two answers to each question, and neither matters."""
    SAVERS = ('database', 'files')

    def test_one_goes_and_it_goes_on(self):
        got = self.record([(init_of(), fragment(100 + i, os.urandom(5_000))) for i in range(6)])
        self.assertEqual(len(self.view.list()), 1)
        self.saver['database'].terminate()
        self.saver['database'].wait(10)
        self.assertEqual([x['key'] for x in self.view.list()], [got['key']])
        t = time.monotonic()
        self.assertEqual(self.view.info(got['key'])['length'], 5000)
        self.assertLess(time.monotonic() - t, 1)        # it is not waited for again


class Saver:
    """Answers as one that has some of the Segments: {position: video}."""

    def __init__(self, name, has, wait=0.0, number=7, cause='sound', ended=True):
        self.origin = SimpleNamespace(pack=lambda: name.encode())
        self.has, self.wait, self.number, self.cause, self.ended = has, wait, number, cause, ended

    def rows(self, table, tests, limit, newest):
        base = [INT.make_tlv(1, meta=P.INT_META_INDEX), INT.make_tlv(self.number, meta=META_NUMBER),
                C.UTIME.make_tlv(T0, meta=P.UTIME_META_START)]
        if table == 'recordings':
            return [base + [CHAR.make_tlv(self.cause, meta=META_CAUSE)]]
        if table == 'finished':
            return [base + [INT.make_tlv(max(self.has) + 1000, meta=C.META_DURATION),
                            CHAR.make_tlv('stop', meta=META_WHY)]] if self.ended and self.has else []
        after = next((INT.unpack(t.value) for t in tests if t.meta == C.META_POSITION), -1)
        at = sorted(p for p in self.has if p > after)
        at = at[-limit:] if newest else at[:limit]
        return [base[:2] + [C.UTIME.make_tlv(T0 + p / 1000, meta=P.UTIME_META_START),
                            INT.make_tlv(p, meta=C.META_POSITION), INT.make_tlv(1000, meta=C.META_DURATION),
                            CHAR.make_tlv('avc1', meta=C.META_MIME), C.RAW.make_tlv(init_of(), meta=C.META_INIT),
                            C.RAW.make_tlv(self.has[p], meta=C.META_VIDEO)] for p in at]


class Bus:
    """An agent whose questions these savers answer, each in its own time."""

    def __init__(self, *savers):
        self.savers, self.view = savers, None

    def send(self, mtype, subtype, tlvs=None, channel=1, **kw):
        f = fields(msg(tlvs))
        request = INT.make_tlv(f[('Int', db.META_REQUEST)], meta=db.META_REQUEST)

        def answer(s):
            time.sleep(s.wait)
            rows = s.rows(f[('Char', db.META_TABLE)], tlvs, f[('Int', db.META_LIMIT)], f[('Bool', db.META_NEWEST)])
            for sub, out in [(db.ST_ROW, r) for r in rows] + [(db.ST_QUERY_DONE, [])]:
                self.view.on_answer(SimpleNamespace(subtype=sub, origin=s.origin,
                                                    tdata=msg([request] + out).tdata))
        for s in self.savers:
            threading.Thread(target=answer, args=(s,), daemon=True).start()


class KeptTest(unittest.TestCase):
    """What the page says of how long recordings are kept."""

    def setUp(self):
        self.view = P.Recordings(FakeAgent())
        was = os.environ.get('UMM_NODE')
        os.environ['UMM_NODE'] = 'here'
        self.addCleanup(lambda: os.environ.pop('UMM_NODE') if was is None else os.environ.update(UMM_NODE=was))

    def say(self, who, node, days, gb, deletes=True, always=0):
        doc = {'settings': {'days': days, 'gb': gb, 'always_gb': 20}, 'node': node, 'deletes': deletes,
               'always': {'recordings': always}}
        m = msg([F.JSON.make_tlv(json.dumps(doc))])
        self.view.on_files(SimpleNamespace(tdata=m.tdata, origin=SimpleNamespace(pack=lambda: who)))

    def test_nobody_says(self):
        self.assertEqual(self.view.kept(wait=0.01), {})
        self.assertEqual([s[:2] for s in self.view.agent.sent], [(C.MT_FILES, C.FILES_STATUS)])
        self.view.kept(wait=0.01)
        self.assertEqual(len(self.view.agent.sent), 1)                   # not asked each time

    def test_this_machines_own_settings_come_first(self):
        self.say(b'a', 'other', 2, 5)
        self.assertEqual(self.view.kept()['days'], 2)
        self.say(b'b', 'here', 7, 10, always=3)
        self.assertEqual(self.view.kept(), {'days': 7, 'gb': 10, 'always_gb': 20, 'always': True})
        self.say(b'b', 'here', 30, 0)                                    # changed since
        self.assertEqual((self.view.kept()['days'], self.view.kept()['gb']), (30, 0))

    def test_of_several_elsewhere_the_shortest(self):
        self.say(b'a', 'x', 0, 10)
        self.say(b'b', 'y', 3, 10)
        self.say(b'c', 'z', 1, 10, deletes=False)                        # not told yet: it deletes nothing
        self.assertEqual(self.view.kept()['days'], 3)

    def test_one_that_deletes_nothing(self):
        self.say(b'a', 'here', 7, 10, deletes=False)
        self.assertEqual((self.view.kept()['days'], self.view.kept()['gb']), (0, 0))


class ThreeRulesTest(unittest.TestCase):
    """However many savers answer, and whatever each of them missed."""

    def view(self, *savers):
        bus = Bus(*savers)
        bus.view = P.Recordings(bus)
        for name, value in (('OTHERS_IN', 0.6), ('NEW_IN', 0.2), ('ANSWER_IN', 1.0)):
            self.addCleanup(setattr, P, name, getattr(P, name))
            setattr(P, name, value)
        return bus.view

    @staticmethod
    def video(positions):
        return {p * 1000: fragment(100 + p, bytes([p]) * 50) for p in positions}

    def shown(self, data):
        return [C.mp4_time(init_of(), data[i - 4:]) for i in range(len(data)) if data[i:i + 4] == b'moof']

    def test_the_first_answer_is_enough(self):
        v = self.view(Saver('quick', self.video(range(8))), Saver('slow', self.video(range(8)), wait=0.4))
        v.list()
        t = time.monotonic()
        self.assertEqual(self.shown(v.part('1-7', 0)[0]), [0, 1, 2, 3, 4])
        self.assertLess(time.monotonic() - t, 0.3)

    def test_what_one_missed_comes_from_the_other(self):
        # the quick one has nothing from 3 to 5; the slow one, not the start
        v = self.view(Saver('quick', self.video([0, 1, 2, 6, 7])), Saver('slow', self.video(range(2, 8)), wait=0.1))
        self.assertEqual(len(v.list()), 1)
        self.assertEqual(v.info('1-7')['first'], 0)
        self.assertEqual(self.shown(v.part('1-7', 0)[0]), [0, 1, 2])
        self.assertEqual(self.shown(v.part('1-7', 3000)[0]), [3, 4, 5, 6])
        self.assertEqual(self.shown(b''.join(v.whole('1-7'))), list(range(8)))

    def test_missing_only_when_nobody_has_it(self):
        v = self.view(Saver('a', self.video([0, 1, 6])), Saver('b', self.video([0, 1, 5, 6])))
        v.list()
        self.assertEqual(self.shown(v.part('1-7', 2000)[0]), [5, 6])
        self.assertEqual(self.shown(b''.join(v.whole('1-7'))), [0, 1, 5, 6])
        self.assertEqual(v.part('1-7', 7000)[0], b'')

    def test_the_list_is_all_of_them_once(self):
        v = self.view(Saver('a', self.video([0, 1]), ended=False), Saver('b', self.video([0, 1, 2]), wait=0.1),
                      Saver('c', self.video([0]), number=9, cause='movement'))
        self.assertEqual(sorted((x['key'], x['ms'], x['cause']) for x in v.list()),
                         [('1-7', 3000, 'sound'), ('1-9', 1000, 'movement')])

    def test_one_that_has_gone_is_waited_for_once(self):
        a, b = Saver('a', self.video([0, 1])), Saver('b', self.video([0, 1]))
        v = self.view(a, b)
        v.list()
        b.wait = 60
        times = []
        for _ in range(2):
            t = time.monotonic()
            self.assertEqual(v.part('1-7', 2000)[0], b'')
            times.append(time.monotonic() - t)
        self.assertGreater(times[0], 0.5)
        self.assertLess(times[1], 0.3)

    def test_a_list_asked_for_again(self):
        """Nothing is asked until something changes; then only the newest."""
        def recording(n):
            return Saver('a', self.video([0, 1]), number=n)
        savers = [recording(n) for n in range(1, 31)]          # one saver, 30 recordings
        one = Saver('a', self.video([0, 1]))
        asked = []

        def rows(table, tests, limit, newest):
            asked.append((table, limit))
            if table == 'segments':
                return Saver.rows(one, table, tests, limit, newest)
            return [r for s in savers for r in s.rows(table, tests, limit, newest)][-limit:]
        one.rows = rows
        v = self.view(one)
        keys = lambda: sorted(int(x['key'][2:]) for x in v.list(known=True))
        event = lambda sub, n: v.on_change(SimpleNamespace(subtype=sub, tdata=msg(
            [INT.make_tlv(1, meta=P.INT_META_INDEX), INT.make_tlv(n, meta=META_NUMBER)]).tdata))
        limits = lambda: [n for table, n in asked if table == 'recordings']

        self.assertEqual(keys(), list(range(1, 31)))
        self.assertEqual(keys(), list(range(1, 31)))
        self.assertEqual(limits(), [P.LISTED])                 # the second time, nothing was asked
        savers.append(Saver('a', self.video([0]), number=31, ended=False))
        event(C.RECORDING, 31)
        self.assertEqual(keys(), list(range(1, 32)))
        self.assertIsNone(next(x for x in v.list(known=True) if x['key'] == '1-31')['ms'])
        savers[-1].ended = True
        event(C.RECORDED, 31)
        self.assertEqual(next(x for x in v.list(known=True) if x['key'] == '1-31')['ms'], 1000)
        self.assertEqual(limits(), [P.LISTED, P.NEWEST, P.NEWEST])
        event(C.RECORDED, 3)                                   # an old one: known already...
        v.known[b'a'][2].pop('1-5')
        event(C.RECORDED, 5)                                   # ...and one that is not
        self.assertEqual(next(x for x in v.list(known=True) if x['key'] == '1-5')['ms'], 2000)
        self.assertEqual(limits()[-1], P.LISTED)
        savers += [recording(n) for n in range(40, 60)]        # more than are asked for
        v.asked_at -= P.LOOK_AGAIN                             # and nothing was said of them
        self.assertEqual(len(keys()), 51)
        del savers[:10]                                        # deleted: seen when all are asked for
        v.all_at -= P.ALL_AGAIN
        self.assertEqual(len(keys()), 41)
        del asked[:]
        v.list()                                               # a page just opened
        self.assertEqual(limits(), [P.LISTED])

    def test_nobody(self):
        with self.assertRaisesRegex(P.NotThere, 'recording-files'):
            self.view().list()


class FilesTest(unittest.TestCase):
    """The files agent alone: cut off, copied, deleted."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.files = self.another()

    def another(self, days=0, gb=0, always_gb=0):
        f = F.Files(FakeAgent(), C.MT_FILES, quiet=True, worker=False)
        f.settings = {'folder': str(self.folder), 'days': days, 'gb': gb, 'always_gb': always_gb}
        f.files.clear()
        f.look()
        return f

    @staticmethod
    def message(subtype, tlvs):
        return SimpleNamespace(mtype=C.MT_RECORDER, subtype=subtype, channel=1, tdata=msg(tlvs).tdata)

    def save(self, number, segments=3, start=None, end=True, files=None, area='door', first=0, cause='movement'):
        files, start = files or self.files, start or T0
        about = [INT.make_tlv(1, meta=P.INT_META_INDEX), INT.make_tlv(number, meta=META_NUMBER)]
        files.on_recording(self.message(C.RECORDING, about + [
            C.UTIME.make_tlv(start, meta=P.UTIME_META_START), CHAR.make_tlv(cause, meta=META_CAUSE),
            CHAR.make_tlv(area, meta=C.META_AREA)]))
        for i in range(first, first + segments):
            files.on_segment(self.message(C.REC_SEGMENT, about + [
                INT.make_tlv(i * 1000, meta=C.META_POSITION), INT.make_tlv(1000, meta=C.META_DURATION),
                C.UTIME.make_tlv(start + i, meta=P.UTIME_META_START), CHAR.make_tlv('avc1', meta=C.META_MIME),
                C.RAW.make_tlv(init_of(), meta=C.META_INIT),
                C.RAW.make_tlv(fragment(100 + i, bytes([i]) * 1000), meta=C.META_VIDEO)]))
        if end:
            files.on_recorded(self.message(C.RECORDED, about + [
                INT.make_tlv(segments * 1000, meta=C.META_DURATION), CHAR.make_tlv('stop', meta=META_WHY)]))
        return files.files[1, number].path

    def test_a_power_cut_keeps_what_came_before(self):
        path = self.save(1, 4, end=False)
        os.truncate(path, path.stat().st_size - 300)           # half of the last Segment
        again = self.another()
        f = again.files[1, 1]
        self.assertEqual(([p.position for p in f.look()], f.length()), ([0, 1000, 2000], 3000))
        self.save(1, 2, files=again, first=3)                  # and it goes on, over the half
        self.assertEqual([p.position for p in self.another().files[1, 1].look()], [0, 1000, 2000, 3000, 4000])
        self.assertEqual(self.another().files[1, 1].end['why'], 'stop')
        self.assertEqual(len(list(self.folder.glob('*/*.mp4'))), 1)

    def test_it_says_what_is_being_recorded_and_the_latest(self):
        def said(files=None):
            files = files or self.files
            files.send_state()
            return json.loads([f for mt, st, f, *_ in files.agent.sent if st == C.FILES_STATE][-1][('JSON', 0)])
        self.assertEqual((said()['now'], said()['latest']), ([], None))
        self.save(1, 3)
        sent = len(self.files.agent.sent)
        path = self.save(2, 2, start=T0 + 60, end=False)
        self.assertEqual(len(self.files.agent.sent), sent + 1)     # as it begins, unasked
        doc = said()
        self.assertEqual([(r['number'], r['ms'], r['cause'], r['area']) for r in doc['now']],
                         [(2, 2000, 'movement', 'door')])
        self.assertEqual(doc['now'][0]['file'], f'{path.parent.name}/{path.name}')
        self.assertEqual((doc['latest']['number'], doc['latest']['ms']), (1, 3000))
        os.utime(path, (time.time() - 60,) * 2)                    # cut off: nothing for a minute
        doc = said(self.another())
        self.assertEqual((doc['now'], doc['latest']['number'], doc['latest']['ms']), ([], 2, 2000))

    def test_names(self):
        path = self.save(1, area='../a/b: "c"')
        self.assertEqual(path.parent.parent, self.folder)
        self.assertRegex(path.name, r'^camera-1 [\d-]{8} movement in \.\. a b c\.mp4$')
        self.assertNotEqual(self.save(2, area='../a/b: "c"'), path)          # at the same second

    def test_only_its_own_are_deleted_and_the_oldest_first(self):
        now = time.time()
        paths = [self.save(n, start=now - (9.5 - n) * 86400) for n in range(1, 6)]
        other = paths[0].parent / 'holiday.mp4'
        other.write_bytes(paths[0].read_bytes()[len(init_of()) + 1024:])
        torn = paths[1].parent / 'notes.mp4'
        torn.write_text('not a video')
        files = self.another(days=7)
        self.assertEqual(files.delete_old(), 0)                # not until it has been told
        files.told = True
        self.assertEqual(files.delete_old(), 2)
        self.assertEqual([p.exists() for p in paths], [False, False, True, True, True])
        self.assertTrue(other.exists() and torn.exists())
        files.settings.update(days=0, gb=1.5 * paths[4].stat().st_size / 1e9)
        self.assertEqual(files.delete_old(), 2)
        self.assertEqual(sorted(files.files), [(1, 5)])
        self.assertFalse(paths[3].parent.exists())             # nor is an empty day kept

    def test_always_recorded_ones_have_a_limit_of_their_own(self):
        now = time.time() - 1000
        for n in range(1, 7):
            self.save(n, 6, start=now + 10 * n, cause='always' if n % 2 else 'movement')
        size = self.files.files[1, 1].size
        files = self.another(gb=1e6, always_gb=1.5 * size / 1e9)
        files.told = True
        self.assertEqual(files.delete_old(), 2)
        self.assertEqual(sorted(files.files), [(1, 2), (1, 4), (1, 5), (1, 6)])
        a = files.always(files.in_order())
        self.assertEqual((a['recordings'], a['bytes']), (1, size))
        files.settings['always_gb'] = 3600 * size / 6 / 1e9 * 5          # five hours of it
        self.assertAlmostEqual(files.always(files.in_order())['hours'], 5, delta=0.1)
        files.settings['gb'] = 1.5 * size / 1e9
        self.assertEqual(files.delete_old(), 2)
        self.assertEqual(sorted(files.files), [(1, 5), (1, 6)])

    def test_the_one_being_recorded_stays(self):
        path = self.save(1, end=False)
        files = self.another(gb=1e-9)
        files.told = True
        self.assertEqual((files.delete_old(), path.exists()), (0, True))

    def test_taken_away_and_put_back(self):
        path = self.save(1)
        kept = self.folder / 'kept.mp4'
        path.rename(kept)
        self.files.look()
        self.assertEqual(self.files.files, {})
        (self.folder / 'old').mkdir()
        kept.rename(self.folder / 'old' / 'the parcel.mp4')
        self.files.look()
        self.assertEqual(self.files.files[1, 1].head['area'], 'door')

    def test_it_says_when_it_cannot_write(self):
        blocked = self.folder / 'file'
        blocked.write_text('')
        self.files.settings['folder'] = str(blocked)
        with self.assertRaises(KeyError):
            self.save(1, 1, end=False)
        sent = [s for s in self.files.agent.sent if s[:2] == (C.MT_DATABASE, db.ST_RECORD_ERROR)]
        self.assertEqual(len(sent), 1)
        self.assertIn('Not saved', self.files.note)

    def test_settings_by_their_words(self):
        line = f'RecordingFiles,Settings Char[folder] "{self.folder}" Int[days] 9 Int[gb] 3'
        self.files.on_settings(msg(parse_message(line)[2]))
        self.assertEqual(self.files.settings, {'folder': str(self.folder), 'days': 9, 'gb': 3, 'always_gb': 0})
        self.assertTrue(self.files.told)
        self.files.on_settings(msg(parse_message('RecordingFiles,Settings Char[folder] "here"')[2]))
        self.assertIn('whole path', self.files.note)
        self.assertEqual(self.files.settings['folder'], str(self.folder))

    def test_what_it_cannot_look_for(self):
        for tlvs in ([CHAR.make_tlv('frames', meta=db.META_TABLE)],
                     [CHAR.make_tlv('segments', meta=db.META_TABLE), CHAR.make_tlv('x', meta=META_CAUSE)]):
            with self.assertRaises(ValueError):
                self.files.query(tlvs, fields(self.message(0, tlvs)))


class PageTest(unittest.TestCase):
    """The recording viewer's web page and what it fetches."""

    def setUp(self):
        has = ThreeRulesTest.video(range(4))
        bus = Bus(Saver('a', has))
        bus.view = P.Recordings(bus)
        server = ThreadingHTTPServer(('127.0.0.1', 0), V.handler(bus.view))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        self.url = f'http://127.0.0.1:{server.server_port}'

    def get(self, path, **headers):
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url + path, headers=headers)) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read(), e.headers

    def test_what_it_serves(self):
        self.assertIn(b'<title>UMM Recordings</title>', self.get('/')[1])
        self.assertEqual([x['key'] for x in json.loads(self.get('/recordings.json')[1])], ['1-7'])
        self.assertEqual(json.loads(self.get('/recording.json?key=1-7')[1])['length'], 4000)
        self.assertEqual(self.get('/recording/init?key=1-7')[1], init_of())
        whole = self.get('/recording.mp4?key=1-7')
        self.assertTrue(whole[1].startswith(init_of()))
        self.assertIn('attachment', whole[2]['Content-Disposition'])
        self.assertEqual([self.get(p)[0] for p in ('/other', '/recording.json?key=x')], [404, 400])

    def test_a_picture_comes_in_parts_too(self):
        status, all_of_it, _ = self.get('/recording/still?key=1-7&at=2000')
        self.assertEqual((status, C.mp4_time(init_of(), all_of_it[len(init_of()):])), (200, 0))
        status, part, headers = self.get('/recording/still?key=1-7&at=2000', Range='bytes=2-9')
        self.assertEqual((status, part), (206, all_of_it[2:10]))
        self.assertEqual(headers['Content-Range'], f'bytes 2-9/{len(all_of_it)}')


class ConfigTest(unittest.TestCase):

    def test_umm_conf_has_them(self):
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf')
        a, d = cfg.agents['camera-recorder'], cfg.agents['camera-database']
        f, v = cfg.agents['recording-files'], cfg.agents['recording-viewer']
        self.assertEqual((v.module, v.agent_type), ('media.camera.recording_viewer', C.MT_REC_VIEWER))
        self.assertEqual((f.module, f.agent_type), ('media.camera.files', C.MT_FILES))
        self.assertEqual([parse_message(line)[:2] for line in f.startup_messages], [(C.MT_FILES, C.FILES_SETTINGS)])
        self.assertEqual((a.module, a.agent_type), ('media.camera.recorder', C.MT_RECORDER))
        self.assertEqual((d.module, d.agent_type), ('umm.modules.database', C.MT_DATABASE))
        self.assertEqual([parse_message(line)[:2] for line in a.startup_messages],
                         [(C.MT_RECORDER, C.REC_SETTINGS)])

    def test_the_database_has_a_table_for_each(self):
        c = db.DatabaseConfig(str(ROOT / 'media/camera/camera_database.conf'))
        self.assertEqual({(t.table_name, t.mtype, t.subtype) for t in c.tables},
                         {('segments', 5514, C.REC_SEGMENT), ('recordings', 5514, C.RECORDING),
                          ('finished', 5514, C.RECORDED)})
        self.assertTrue(c.create and all(t.keeps for t in c.tables))


if __name__ == '__main__':
    unittest.main()
