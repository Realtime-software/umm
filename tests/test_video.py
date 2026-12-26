"""
tests/test_video.py
===================
The video agent's Play, Pause, Seek, Stop, Settings, its folder and its
refusals, with a pretend player; the viewer's videos; and, where PyAV and
numpy are installed (runumm setup whisper), a small film encoded for real,
with its sound in step.
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
import unittest
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import umm_ctl  # noqa: E402
from media.camera import viewer as V  # noqa: E402
from media.video import common as C  # noqa: E402
from media.video import video as K  # noqa: E402
from media.video.common import fields, segment_tlvs, INT, CHAR  # noqa: E402

try:
    import av
    import numpy
except ImportError:
    av = None


def msg(tlvs, channel=1) -> SimpleNamespace:
    return SimpleNamespace(tdata=SimpleNamespace(value=b''.join(t.encode() for t in tlvs)),
                           channel=channel, flags=0)


class FakeAgent:
    def __init__(self):
        self.sent = []

    def send(self, mtype, subtype, tlvs=None, channel=1, **kw):
        self.sent.append((mtype, subtype, fields(msg(tlvs or []))))


class FakePlaying:
    made = []

    def __init__(self, path, start, settings, paused, on_segment, on_event):
        self.path, self.start, self.settings, self.paused = path, start, dict(settings), paused
        self.on_segment, self.on_event = on_segment, on_event
        self.halted, self.encoder, self.length, self.sound, self.late = False, 'x', 60.0, True, 0
        FakePlaying.made.append(self)

    def begin(self):
        self.on_event(self, 'started', '')

    def pause(self, on):
        self.paused = on

    def halt(self):
        self.halted = True

    def position(self):
        return self.start + 5


class VideoTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        top = Path(tmp.name).resolve()
        self.folder = top / 'Video'
        (self.folder / 'trips').mkdir(parents=True)
        for n in ('a.mp4', 'notes.txt', '.hidden.mp4', 'trips/b.MOV'):
            (self.folder / n).write_bytes(b'x')
        (top / 'private.mp4').write_bytes(b'x')
        FakePlaying.made = []
        self.agent = FakeAgent()
        self.v = K.Video(self.agent, C.MT_VIDEO, self.folder, quiet=True,
                         make_playing=FakePlaying)

    def state(self):
        self.v.outbox.flush()
        f = [f for _, st, f in self.agent.sent if st == C.VIDEO_STATE][-1]
        doc = next(v for (t, _), v in f.items() if t == 'JSON')
        return (f[('Char', C.META_STATE)], f[('Char', C.META_FILE)],
                doc if isinstance(doc, dict) else json.loads(doc))

    def test_play_pause_go_on_stop(self):
        self.v.on_play(msg([CHAR.make_tlv('a.mp4', meta=C.META_FILE),
                            INT.make_tlv(2000, meta=C.META_POSITION)]))
        (p,) = FakePlaying.made
        self.assertEqual((p.path.name, p.start), ('a.mp4', 2.0))
        self.assertEqual(self.state()[:2], ('playing', 'a.mp4'))
        self.v.pause()
        self.assertTrue(p.paused)
        self.assertEqual(self.state()[0], 'paused')
        self.v.play()                                    # no file: go on
        self.assertEqual((p.paused, len(FakePlaying.made)), (False, 1))
        self.v.stop()
        self.assertTrue(p.halted)
        self.assertEqual(self.state()[0], 'stopped')
        self.v.play()                                    # the last one again
        self.assertEqual(FakePlaying.made[-1].path.name, 'a.mp4')

    def test_seek_keeps_it_paused(self):
        self.v.play('trips/b.MOV')
        self.v.pause()
        self.v.on_seek(msg([INT.make_tlv(30500, meta=C.META_POSITION)]))
        old, new = FakePlaying.made
        self.assertTrue(old.halted)
        self.assertEqual((new.start, new.paused), (30.5, True))
        self.assertEqual(self.state()[:2], ('paused', 'trips/b.MOV'))

    def test_settings_go_on_from_the_same_place(self):
        self.v.play('a.mp4')
        self.v.change({'loop': True})                    # nothing to encode again
        self.assertEqual(len(FakePlaying.made), 1)
        self.v.change({'width': 640})
        self.assertEqual((FakePlaying.made[1].start, FakePlaying.made[1].settings['width']),
                         (5, 640))

    def test_end_and_loop(self):
        self.v.play('a.mp4', new={'loop': True})
        FakePlaying.made[0].on_event(FakePlaying.made[0], 'finished', '')
        self.assertEqual((len(FakePlaying.made), FakePlaying.made[1].start), (2, 0.0))
        self.v.change({'loop': False})
        FakePlaying.made[0].on_event(FakePlaying.made[0], 'finished', '')    # an old one: ignored
        self.assertEqual(self.state()[0], 'playing')
        FakePlaying.made[1].on_event(FakePlaying.made[1], 'finished', '')
        self.assertEqual(self.state()[0], 'finished')

    def test_only_its_own_folder(self):
        for name in ('../private.mp4', str(self.folder.parent / 'private.mp4'), 'none.mp4', '..'):
            self.v.play(name)
            self.assertEqual(FakePlaying.made, [])
            self.assertRegex(self.state()[2]['note'], 'only files in|no such file')
        self.assertEqual(self.state()[2]['files'], ['a.mp4', 'trips/b.MOV'])

    def test_refusals(self):
        self.v.play()
        self.assertIn('which file', self.state()[2]['note'])
        self.v.seek(1000)
        self.assertIn('nothing is playing', self.state()[2]['note'])
        self.v.play('a.mp4', new={'bitrate': 9000})
        self.assertIn('bitrate', self.state()[2]['note'])
        self.assertEqual(FakePlaying.made, [])

    def test_a_segment_too_big_for_a_message_is_left_out(self):
        self.v.play('a.mp4')
        p = FakePlaying.made[0]
        p.on_segment(p, 1, 0.0, 640, 360, 'avc1', b'I', b'V' * 1024 * 1024)
        p.on_segment(p, 2, 1.0, 640, 360, 'avc1', b'I', b'V' * 1000)
        self.assertIn('too big', self.state()[2]['note'])
        self.assertEqual([f[('Int', C.META_SEQ)] for _, st, f in self.agent.sent
                          if st == C.SEGMENT], [2])


class ViewerVideoTest(unittest.TestCase):

    def test_a_video_beside_a_camera(self):
        import queue
        v = V.Viewer(SimpleNamespace(only=None, quiet=True))
        seg = lambda n: msg(segment_tlvs(1, n, 1.0 * n, 1000, 640, 360, 'avc1.64001F, mp4a.40.2',
                                         b'I', b'V%d' % n))
        v.on_segment(seg(1))
        for n in range(1, 6):
            v.on_video(seg(n))
        self.assertEqual(v.feeds['v1'].recent, [b'V3', b'V4', b'V5'])      # for who joins
        self.assertEqual(v.feeds[1].recent, [b'V1'])
        v.on_video_state(msg([CHAR.make_tlv('paused', meta=C.META_STATE), INT.make_tlv(1, meta=4),
                              CHAR.make_tlv('a.mp4', meta=C.META_FILE)]))
        st = v.status()['cameras']
        self.assertEqual([(c['key'], c['name'], c['state'], c['file']) for c in st],
                         [(1, 'Camera 1', '', ''), ('v1', 'Video 1', 'paused', 'a.mp4')])
        q = queue.Queue(maxsize=20)
        v.feeds['v1'].watchers.add(q)
        v.on_video(seg(1))                               # a Seek: its times start again
        self.assertEqual([q.get_nowait(), q.get_nowait()], [None, b'V1'])
        self.assertEqual(v.feeds['v1'].recent, [b'V1'])


@unittest.skipUnless(av, 'needs PyAV and numpy (runumm setup whisper)')
class EncodeTest(unittest.TestCase):
    """A film with a white flash and a beep at each second."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.film = Path(cls.tmp.name) / 'film.mp4'
        with av.open(str(cls.film), 'w') as out:
            v = out.add_stream('libx264' if K.h264_encoder() == 'libx264' else 'mpeg4', rate=25)
            v.width, v.height, v.pix_fmt = 320, 180, 'yuv420p'
            a = out.add_stream('aac', rate=48000)
            a.codec_context.layout = 'stereo'
            for i in range(100):
                img = numpy.full((180, 320, 3), 255 if i % 25 < 3 else 20, dtype='uint8')
                f = av.VideoFrame.from_ndarray(img, format='rgb24')
                f.pts, f.time_base = i, Fraction(1, 25)
                out.mux(v.encode(f))
            for k in range(2 * 48000 // 1024):           # sound for only half of it
                n = numpy.arange(k * 1024, (k + 1) * 1024)
                s = (numpy.sin(n * 0.115) * 0.4 * (n % 48000 < 4800)).astype('float32')
                f = av.AudioFrame.from_ndarray(numpy.stack([s, s]), format='fltp',
                                               layout='stereo')
                f.sample_rate, f.pts, f.time_base = 48000, k * 1024, Fraction(1, 48000)
                out.mux(a.encode(f))
            out.mux(v.encode(None))
            out.mux(a.encode(None))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def play(self, path, start=0.0):
        got, events, done = [], [], threading.Event()

        def event(p, what, why):
            events.append((what, why))
            if what != 'started':
                done.set()
        p = K.Playing(path, start, K.DEFAULTS, False,
                      lambda p, seq, t, w, h, mime, init, video: got.append((init, video, mime)),
                      event)
        p.begin()
        self.assertTrue(done.wait(20))
        return got, events

    def starts(self, times_levels, over, gap):
        out, before = [], -9.0
        for t, level in times_levels:
            if level > over:
                if t - before > gap:
                    out.append(t)
                before = t
        return out

    def test_sound_and_picture_in_step(self):
        got, events = self.play(self.film, 1.0)
        self.assertEqual([e[0] for e in events], ['started', 'finished'])
        self.assertEqual(len(got), 3)                    # a Segment a second
        self.assertIn('mp4a.40.2', got[0][2])
        data = got[0][0] + b''.join(g[1] for g in got)
        pictures = [(f.time, f.to_ndarray(format='gray').mean())
                    for f in av.open(io.BytesIO(data)).decode(video=0)]
        sound = [(f.time + i / 48000, abs(f.to_ndarray()[0][i:i + 256]).max())
                 for f in av.open(io.BytesIO(data)).decode(audio=0)
                 for i in range(0, f.samples, 256)]
        flashes = self.starts(pictures, 128, 0.5)
        beeps = self.starts(sound, 0.1, 0.5)
        self.assertEqual((len(flashes), len(beeps)), (3, 1))
        self.assertAlmostEqual(flashes[0], beeps[0], delta=0.05)
        # silence is added where its sound has ended, so the picture plays on
        self.assertGreater(sound[-1][0], pictures[-1][0] - 0.05)

    def test_a_file_that_is_no_video(self):
        bad = Path(self.tmp.name) / 'bad.mp4'
        bad.write_bytes(b'not a video')
        got, events = self.play(bad)
        self.assertEqual((got, events[0][0]), ([], 'failed'))
        self.assertIn('cannot read bad.mp4', events[0][1])

    def test_a_cameras_segment_times(self):
        from media.camera.camera import H264
        times = []
        enc = H264(320, 10, 1000, 500, lambda init, video, start, *a: times.append(start))
        for i in range(25):
            enc.encode(av.VideoFrame.from_ndarray(numpy.zeros((180, 320, 3), dtype='uint8'),
                                                  format='rgb24'), 100 + i / 10)
        enc.close()
        self.assertEqual([round(t, 1) for t in times], [100.0, 101.0, 102.0])


class ConfigTest(unittest.TestCase):

    def test_umm_conf_has_the_video_agent(self):
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf')
        self.assertEqual(sorted(a for a, d in cfg.agents.items() if 'video' in d.groups),
                         ['camera-viewer', 'video'])
        self.assertEqual(cfg.agents['video'].agent_type, C.MT_VIDEO)
        self.assertTrue(cfg.agents['video'].is_manual)


if __name__ == '__main__':
    unittest.main()
