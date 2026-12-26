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
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import umm_ctl  # noqa: E402
from router_procs import free_port, wait_until  # noqa: E402
from umm.agent import UMMAgent  # noqa: E402
from umm.modules import database as db  # noqa: E402
from umm.tools.send import parse_message  # noqa: E402
from media.camera import common as C  # noqa: E402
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

    def test_stopping_the_agent_ends_the_recording(self):
        self.segment(n=6)
        self.tell('CameraRecorder,Record')
        self.rec.close()
        self.assertEqual(len(self.sent(C.RECORDED)), 1)


class SavedTest(unittest.TestCase):
    """Through a router, the recorder and the database agent, and back."""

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
        self.start('umm.modules.database', '--config', str(conf), '--type', '5515')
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
        self.assertTrue(wait_until(ready, 20))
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
        self.assertEqual(times(self.view.part(key, 0)), [0, 1, 2, 3, 4])
        self.assertEqual(times(self.view.part(key, 6500))[0], 6)
        self.assertEqual(times(self.view.part(key, 12000)), [12])
        self.assertEqual(self.view.part(key, 13000), b'')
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
        self.assertGreater(len(parts), 8)
        got = self.record([(bytes(p[-2]), bytes(p[-1])) for p in parts], before=5)
        whole = b''.join(self.view.whole(got['key']))
        times = [f.time for f in av.open(io.BytesIO(whole)).decode(video=0)]
        self.assertAlmostEqual(times[0], 0, delta=0.05)
        self.assertEqual(len(times), round(got['ms'] / 100))
        self.assertLess(max(b - a for a, b in zip(times, times[1:])), 0.15)


class ConfigTest(unittest.TestCase):

    def test_umm_conf_has_them(self):
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf')
        a, d = cfg.agents['camera-recorder'], cfg.agents['camera-database']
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
