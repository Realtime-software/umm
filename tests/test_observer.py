"""
tests/test_observer.py
======================
The cameras' observer: the movement level against made-up scenes, areas,
Started and Ended, cameras that stop or go missing, and real H.264 Segments
with sound.  The parts that need numpy and PyAV are skipped without them.
"""

from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import umm_ctl  # noqa: E402
from umm.core.meta import INT_META_INDEX, UTIME_META_START  # noqa: E402
from umm.tools.send import parse_message  # noqa: E402
from media.camera import common as C  # noqa: E402
from media.camera import observer as O  # noqa: E402
from media.radio.common import (  # noqa: E402
    META_LEVEL, META_CAUSE, META_WHY, META_DURATION)
from media.camera.common import fields, INT, CHAR  # noqa: E402

try:
    import numpy as np
except ImportError:
    np = None
try:
    import av
except ImportError:
    av = None


def msg(tlvs, channel=1) -> SimpleNamespace:
    return SimpleNamespace(tdata=SimpleNamespace(value=b''.join(t.encode() for t in tlvs)),
                           channel=channel, flags=0)


class FakeAgent:
    def __init__(self):
        self.sent = []

    def send(self, mtype, subtype, tlvs=None, channel=1, **kw):
        self.sent.append((subtype, fields(msg(tlvs or [])), channel))


class Base(unittest.TestCase):

    def setUp(self):
        self.agent = FakeAgent()
        self.obs = O.Observer(self.agent, C.MT_OBSERVER, quiet=True, worker=False)
        self.t = 1000.0

    def sent(self, subtype):
        self.obs.outbox.flush()
        return [f for s, f, _ in self.agent.sent if s == subtype]

    def state(self):
        f = self.sent(C.OBS_STATE)[-1]
        return json.loads(f[('JSON', 0)])

    def tell(self, line):
        """A message as it is typed in umm.conf or on the console."""
        _mt, st, tlvs = parse_message(line)
        f = fields(msg(tlvs))
        {C.WATCH: lambda: self.obs.watch('movement', f), C.LISTEN: lambda: self.obs.watch('sound', f),
         C.FORGET: lambda: self.obs.forget(f), C.IGNORE: lambda: self.obs.ignore(f), C.SKIP: lambda: self.obs.skip(f),
         C.EXPECT: lambda: self.obs.expect(f)}[st]()

    def work(self):
        while not self.obs.q.empty():
            self.obs.handle(self.obs.q.get())


class TriggerTest(unittest.TestCase):

    def trig(self, needed=2, countdown=2):
        return O.Trigger({'trigger': 20, 'countdown': countdown}, needed)

    def test_twice_running_and_the_countdown(self):
        t = self.trig()
        self.assertEqual([t.feed(v, i / 10) for i, v in enumerate([25, 5, 30, 40])],
                         ['', '', '', 'started'])
        self.assertEqual((t.began, t.highest), (0.2, 40))
        self.assertEqual(t.feed(0, 2.2), '')                  # 1.9 s below it
        self.assertEqual(t.feed(21, 2.25), '')                # again: the countdown starts again
        self.assertEqual(t.feed(0, 4.2), '')
        self.assertEqual(t.feed(0, 4.3), 'ended')
        self.assertEqual(t.last_over, 2.25)
        self.assertEqual(t.feed(0, 9), '')

    def test_no_countdown_ends_at_once(self):
        t = self.trig(needed=1, countdown=0)
        self.assertEqual([t.feed(v, i) for i, v in enumerate([50, 0])], ['started', 'ended'])


class WatchesTest(Base):

    def test_a_cameras_own_watch_replaces_everyones(self):
        if np is None:
            self.skipTest('needs numpy')
        self.tell('Observer,Watch')
        self.tell('Observer,Watch Int[index] 2 Char[area] "door" Int[x] 10 Int[across] 20')
        self.assertEqual(list(self.obs.watches_for(1, 'movement')), ['picture'])
        self.assertEqual(list(self.obs.watches_for(2, 'movement')), ['door'])
        self.assertEqual(self.obs.watches_for(1, 'sound'), {})

    def test_the_same_area_again_changes_only_what_is_given(self):
        self.tell('Observer,Watch Char[area] "door" Int[x] 10 Int[across] 20 Int[trigger] 30')
        self.tell('Observer,Watch Char[area] "door" Int[trigger] 40')
        (w,) = self.state()['watches']
        self.assertEqual((w['area'], w['x'], w['across'], w['down'], w['trigger'], w['camera']),
                         ('door', 10, 20, 100, 40, None))

    def test_refusals_change_nothing(self):
        for line, why in (('Observer,Watch Int[x] 90 Int[across] 20', 'inside'),
                          ('Observer,Watch Int[trigger] 0', 'trigger'),
                          ('Observer,Listen Int[countdown] -1', 'countdown'),
                          ('Observer,Forget Char[area] "nowhere"', 'nothing to forget')):
            self.tell(line)
            self.assertEqual(self.obs.watches, {}, line)
            self.assertIn(why, self.state()['note'], line)

    def test_forget(self):
        for line in ('Observer,Watch', 'Observer,Watch Char[area] "door"', 'Observer,Listen',
                     'Observer,Listen Int[index] 3'):
            self.tell(line)
        self.tell('Observer,Forget Char[area] "door"')
        self.assertEqual(len(self.obs.watches), 3)
        self.tell('Observer,Forget Char[cause] "sound"')       # every camera's, not 3's own
        self.assertEqual(sorted(k[0] + str(k[1]) for k in self.obs.watches),
                         ['movementNone', 'sound3'])
        self.tell('Observer,Forget')
        self.assertEqual(self.obs.watches, {})


@unittest.skipIf(np is None, 'needs numpy')
class MovementTest(Base):

    H, W = 360, 640

    def scene(self, box=None, light=0, noise=None):
        """A still room, with a dark box in it: (x, y, across, down) in percent."""
        a = np.tile(np.linspace(80, 160, self.W), (self.H, 1)) + light
        if noise is not None:
            a = a + noise.normal(0, 6, a.shape)
        if box:
            x, y, w, h = (v / 100 for v in box)
            a[int(y * self.H):int((y + h) * self.H), int(x * self.W):int((x + w) * self.W)] = 10
        return np.clip(a, 0, 255).astype(np.uint8)

    def show(self, cam, *pictures, step=0.1):
        for p in pictures:
            self.obs.look(cam, p, self.t)
            self.t += step

    def ready(self, *lines):
        for line in lines or ('Observer,Watch Int[trigger] 20',):
            self.tell(line)
        cam = self.obs.camera(1)
        self.show(cam, *[self.scene()] * 10)
        return cam

    def test_movement_starts_and_ends(self):
        cam = self.ready()
        t0 = self.t
        self.show(cam, *[self.scene((10 + 5 * i, 40, 20, 40)) for i in range(10)])
        (s,) = self.sent(C.STARTED)
        self.assertEqual((s[('Int', INT_META_INDEX)], s[('Char', META_CAUSE)],
                          s[('Char', C.META_AREA)], s[('Int', C.META_ACTIVE)]),
                         (1, 'movement', 'picture', 1))
        self.assertAlmostEqual(s[('UTime', UTIME_META_START)], t0, places=2)
        # a box of 8 % of the picture (and where it was, while the background follows)
        self.assertGreater(s[('Int', META_LEVEL)], 25)
        self.assertEqual(self.sent(C.ENDED), [])
        self.assertEqual(self.sent(C.LEVEL)[-1][('Int', C.META_ACTIVE)], 1)     # Level says so too
        self.show(cam, *[self.scene()] * 60)
        self.assertIsNone(self.sent(C.LEVEL)[-1].get(('Int', C.META_ACTIVE)))
        (e,) = self.sent(C.ENDED)
        self.assertEqual((e[('Char', META_WHY)], e[('Int', C.META_ACTIVE)]), ('quiet', 0))
        self.assertGreaterEqual(e[('Int', META_LEVEL)], s[('Int', META_LEVEL)])
        self.assertGreaterEqual(e[('Int', META_DURATION)], 900)

    def test_light_and_grain_are_not_movement(self):
        cam = self.ready()
        rnd = np.random.default_rng(1)
        self.show(cam, *[self.scene(light=v, noise=rnd) for v in range(0, 60, 3)])   # a cloud
        self.show(cam, *[self.scene(light=-40, noise=rnd)] * 10)                     # a lamp
        self.assertEqual(self.sent(C.STARTED), [])
        self.assertEqual(max(f[('Int', META_LEVEL)] for f in self.sent(C.LEVEL)), 0)

    def test_what_stays_put_stops_counting(self):
        cam = self.ready()
        self.show(cam, *[self.scene((40, 40, 20, 40))] * 80)
        self.assertEqual(len(self.sent(C.STARTED)), 1)
        self.assertEqual(len(self.sent(C.ENDED)), 1)

    def test_one_odd_picture_is_not_movement(self):
        cam = self.ready()
        self.show(cam, self.scene((0, 0, 60, 60)), *[self.scene()] * 10)
        self.assertEqual(self.sent(C.STARTED), [])

    def test_areas_are_told_apart_and_counted(self):
        cam = self.ready('Observer,Watch Char[area] "door" Int[across] 40',
                         'Observer,Watch Char[area] "window" Int[x] 60 Int[across] 40')
        self.show(cam, *[self.scene((5 + 2 * i, 30, 15, 50)) for i in range(5)])
        self.assertEqual([f[('Char', C.META_AREA)] for f in self.sent(C.STARTED)], ['door'])
        self.show(cam, *[self.scene((62 + 2 * i, 30, 15, 50)) for i in range(5)])
        self.assertEqual([(f[('Char', C.META_AREA)], f[('Int', C.META_ACTIVE)])
                          for f in self.sent(C.STARTED)], [('door', 1), ('window', 2)])
        self.show(cam, *[self.scene()] * 80)
        self.assertEqual([f[('Int', C.META_ACTIVE)] for f in self.sent(C.ENDED)], [1, 0])

    def test_something_large_does_not_set_off_the_other_areas(self):
        cam = self.ready('Observer,Watch Char[area] "door" Int[across] 30',
                         'Observer,Watch Char[area] "drive" Int[x] 50 Int[across] 50')
        self.show(cam, *[self.scene((55, 5, 45, 95))] * 5)     # a car close by
        self.assertEqual([f[('Char', C.META_AREA)] for f in self.sent(C.STARTED)], ['drive'])

    def test_the_level_scale(self):
        """The square root of the part that changed: 4 % reads 20."""
        changed = np.zeros((O.ROWS, O.COLUMNS), bool)
        changed.flat[:round(0.04 * changed.size)] = True
        self.assertAlmostEqual(O.movement_level(changed, O.area_mask(O.WHOLE)), 20, delta=0.2)

    def test_a_small_picture_works_too(self):
        self.H, self.W = 90, 160
        cam = self.ready()
        self.show(cam, *[self.scene((10 + 5 * i, 40, 20, 40)) for i in range(5)])
        self.assertEqual(len(self.sent(C.STARTED)), 1)

    def test_changing_or_forgetting_a_watch_ends_what_it_started(self):
        cam = self.ready()
        self.show(cam, *[self.scene((10 + 5 * i, 40, 20, 40)) for i in range(5)])
        self.tell('Observer,Forget')
        self.assertEqual(self.sent(C.ENDED)[-1][('Char', META_WHY)], 'changed')

    def test_stop_and_start(self):
        cam = self.ready()
        self.show(cam, *[self.scene((10 + 5 * i, 40, 20, 40)) for i in range(5)])
        self.obs.turn(False)
        self.assertEqual(self.sent(C.ENDED)[-1][('Char', META_WHY)], 'stopped')
        self.show(cam, *[self.scene((50, 40, 20, 40))] * 5)
        self.obs.turn(True)
        cam = self.obs.camera(1)
        self.show(cam, *[self.scene()] * 10)
        self.assertEqual(len(self.sent(C.STARTED)), 1)
        self.assertEqual(self.sent(C.BACK), [])                # it was never lost

    def test_the_view(self):
        import base64
        cam = self.ready()
        self.show(cam, self.scene((50, 50, 50, 50)))
        self.obs.view(1, 1)
        doc = json.loads(self.sent(C.VIEW_PICTURE)[-1][('JSON', 0)])
        self.assertEqual((doc['width'], doc['height']), (160, 90))
        self.assertEqual(len(base64.b64decode(doc['grey'])), 160 * 90)
        cells = np.unpackbits(np.frombuffer(base64.b64decode(doc['changed']), np.uint8))
        cells = cells.reshape(O.ROWS, O.COLUMNS)
        self.assertTrue(cells[30:, 40:].all() and not cells[:20, :20].any())
        self.obs.view(9, 1)                                    # no such camera: an empty one
        self.assertEqual(json.loads(self.sent(C.VIEW_PICTURE)[-1][('JSON', 0)]), {})


class CamerasTest(Base):

    def camera_says(self, state, note=''):
        self.obs.on_camera_state(msg([CHAR.make_tlv(state, meta=C.META_STATE),
                                      INT.make_tlv(1, meta=INT_META_INDEX),
                                      O.JSON.make_tlv(json.dumps({'note': note}))]))
        self.work()

    def heard(self):
        return self.obs.camera(1)

    def test_one_that_was_stopped_is_not_lost(self):
        self.heard()
        self.camera_says('off')
        self.assertEqual(self.obs.cameras[1].state, 'off')
        self.obs.cameras[1].heard -= 100
        self.obs.tick()
        self.heard()
        self.assertEqual(self.sent(C.LOST) + self.sent(C.BACK), [])

    def test_one_that_failed_is_lost_with_its_reason(self):
        self.heard()
        self.camera_says('off', 'unplugged')
        (f,) = self.sent(C.LOST)
        self.assertEqual(f[('Char', META_WHY)], 'unplugged')

    def test_one_that_should_be_there(self):
        self.tell('Observer,Expect Int[index] 1')
        self.tell('Observer,Expect Int[index] 2')
        self.obs.tick()
        self.assertEqual(self.sent(C.LOST), [])
        self.heard()                                      # 1 is there
        self.obs.expected = {n: t - O.EXPECT_FOR - 1 for n, t in self.obs.expected.items()}
        self.obs.tick()
        self.obs.tick()
        (f,) = self.sent(C.LOST)
        self.assertEqual(f[('Int', INT_META_INDEX)], 2)
        self.assertEqual((self.state()['expected'], self.state()['missing']), ([1, 2], [2]))
        self.obs.camera(2)
        self.assertEqual([f[('Int', INT_META_INDEX)] for f in self.sent(C.BACK)], [1, 2])
        self.assertEqual(self.state()['expected'], [1, 2])
        self.tell('Observer,Expect Int[index] 2 Bool[on] false')
        self.assertEqual((self.state()['expected'], self.state()['missing']), ([1], []))

    def test_one_stopped_on_purpose_is_not_missing(self):
        self.tell('Observer,Expect Int[index] 1')
        self.camera_says('off')
        self.obs.tick()
        self.assertIsNone(self.obs.expected[1])
        self.assertEqual(self.sent(C.LOST), [])

    def test_one_that_cannot_start_is_missing_with_its_reason(self):
        self.tell('Observer,Expect Int[index] 1')
        self.camera_says('off', 'no camera found')
        self.camera_says('off', 'no camera found')
        (f,) = self.sent(C.LOST)
        self.assertEqual(f[('Char', META_WHY)], 'no camera found')

    def test_one_left_out(self):
        if np is None:
            self.skipTest('needs numpy')
        self.tell('Observer,Watch')
        self.heard()
        self.assertEqual(len(self.obs.cameras[1].triggers), 1)
        self.tell('Observer,Ignore Int[index] 1')
        self.assertEqual((len(self.obs.cameras[1].triggers), self.state()['ignored']), (0, [1]))
        self.obs.camera(2)
        self.assertEqual(len(self.obs.cameras[2].triggers), 1)
        self.heard().heard = time.time() - O.LOST_AFTER - 1        # still said when it goes
        self.obs.tick()
        self.assertEqual(len(self.sent(C.LOST)), 1)
        self.tell('Observer,Ignore Int[index] 1 Bool[on] false')
        self.heard()
        self.assertEqual(len(self.obs.cameras[1].triggers), 1)

    def test_one_not_watched_for_sound(self):
        if np is None:
            self.skipTest('needs numpy')
        for line in ('Watch', 'Listen', 'Skip Int[index] 1 Char[cause] "sound"'):
            self.tell('Observer,' + line)
        self.heard()
        self.obs.camera(2)
        has = lambda n: {c for c, _ in self.obs.cameras[n].triggers}    # noqa: E731
        self.assertEqual((has(1), has(2)), ({'movement'}, {'movement', 'sound'}))
        self.assertEqual(self.state()['skipped'], [{'camera': 1, 'cause': 'sound'}])
        self.tell('Observer,Skip Int[index] 1 Char[cause] "sound" Bool[on] false')
        self.assertEqual(has(1), {'movement', 'sound'})
        self.tell('Observer,Skip Int[index] 1 Char[cause] "movement"')
        self.assertEqual(has(1), {'sound'})
        self.tell('Observer,Watch Int[index] 1 Int[trigger] 30')          # so it is meant to be
        self.assertEqual((has(1), self.state()['skipped']), ({'movement', 'sound'}, []))
        self.tell('Observer,Skip Int[index] 1 Char[cause] "noise"')
        self.assertIn('movement or sound', self.state()['note'])

    def test_one_that_goes_quiet_is_lost_once_and_can_come_back(self):
        self.heard().heard = time.time() - O.LOST_AFTER - 1
        self.obs.tick()
        self.obs.tick()
        self.assertEqual(len(self.sent(C.LOST)), 1)
        self.heard()
        self.assertEqual(len(self.sent(C.BACK)), 1)


@unittest.skipIf(av is None or np is None, 'needs PyAV and numpy')
class RealTest(Base):
    """Pictures and sound through the camera's own encoders."""

    def setUp(self):
        super().setUp()
        from media.camera import camera as K
        self.K = K

    def frame(self, x=None):
        a = np.full((360, 640, 3), 120, np.uint8)
        if x is not None:
            a[100:250, x:x + 120] = 20
        return av.VideoFrame.from_ndarray(a, format='rgb24')

    def test_segments_with_movement_and_a_loud_sound(self):
        self.tell('Observer,Watch Int[trigger] 20')
        self.tell('Observer,Listen Int[trigger] 70')

        def segment(init, video, start, w, h, mime):
            self.obs.on_segment(msg(C.segment_tlvs(1, 1, start, 1000, w, h, mime, init, video)))
            self.work()

        enc = self.K.H264(640, 25, 1000, 1500, segment, sound=True)
        rate, rnd = self.K.RATE, np.random.default_rng(1)
        for i in range(25 * 12):                         # moves at 4-6 s, loud at 7-8 s
            t = i / 25
            enc.encode(self.frame(100 + int(150 * (t - 4)) if 4 <= t < 6 else None), 1000 + t)
            level = 8000 if 7 <= t < 8 else 60
            enc.sound(rnd.normal(0, level, rate // 25).astype(np.int16), 1000 + t)
        enc.close()
        s, e = self.sent(C.STARTED), self.sent(C.ENDED)
        self.assertEqual([f[('Char', META_CAUSE)] for f in s], ['movement', 'sound'])
        self.assertEqual([f[('Char', META_CAUSE)] for f in e], ['movement', 'sound'])
        self.assertAlmostEqual(s[0][('UTime', UTIME_META_START)], 1004.0, delta=0.15)
        self.assertAlmostEqual(s[1][('UTime', UTIME_META_START)], 1007.0, delta=0.1)
        self.assertAlmostEqual(s[1][('Int', META_LEVEL)], 100 + 20 * np.log10(8000 / 32768),
                               delta=3)
        self.assertAlmostEqual(e[1][('Int', META_DURATION)], 1000, delta=120)
        self.assertTrue(self.state()['cameras'][0]['sound'])

    def test_jpeg_frames(self):
        self.tell('Observer,Watch Int[trigger] 20')
        jpeg = self.K.Jpeg(640, 75)
        for i in range(60):
            image, w, h = jpeg.encode(self.frame(20 * (i - 20) if 20 <= i < 40 else None))
            self.obs.on_frame(msg(C.frame_tlvs(1, i, 1000 + i / 10, w, h, 'jpeg', image)))
        self.work()
        self.assertEqual((len(self.sent(C.STARTED)), len(self.sent(C.ENDED))), (1, 0))


class ConfigTest(unittest.TestCase):

    def test_umm_conf_has_the_observer(self):
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf')
        a = cfg.agents['observer']
        self.assertEqual((a.module, a.agent_type), ('media.camera.observer', C.MT_OBSERVER))
        got = [parse_message(line)[:2] for line in a.startup_messages]
        self.assertEqual(got, [(C.MT_OBSERVER, C.WATCH), (C.MT_OBSERVER, C.LISTEN)])


if __name__ == '__main__':
    unittest.main()
