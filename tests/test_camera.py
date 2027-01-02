"""
tests/test_camera.py
====================
The camera agent's Start, Stop, Settings, Snapshot, frame rate and refusals,
fed frames by hand (no camera, no encoder); and the viewer's feeds.
"""

from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import umm_ctl  # noqa: E402
from umm.core.tlv import TLV, TLV_STRING  # noqa: E402
from umm.core.meta import INT_META_INDEX  # noqa: E402
from media.camera import common as C  # noqa: E402
from media.camera.common import fields, INT, CHAR  # noqa: E402
from media.camera import camera as K  # noqa: E402
from media.camera import viewer as V  # noqa: E402
from media.camera import sound as S  # noqa: E402


def msg(tlvs, channel=1) -> SimpleNamespace:
    return SimpleNamespace(tdata=SimpleNamespace(value=b''.join(t.encode() for t in tlvs)),
                           channel=channel, flags=0)


class FakeAgent:
    def __init__(self):
        self.sent = []

    def send(self, mtype, subtype, tlvs=None, channel=1, **kw):
        self.sent.append((mtype, subtype, fields(msg(tlvs or [])), channel))


class FakeSource:
    made = []

    def __init__(self, device, fps, width, on_frame, on_end):
        self.device, self.fps, self.width = device, fps, width
        self.on_frame, self.on_end, self.running = on_frame, on_end, False
        FakeSource.made.append(self)

    def start(self):
        self.running = True

    def stop(self):
        self.running = False


class FakeJpeg:
    def __init__(self, width, quality):
        self.width, self.quality = width, quality

    def encode(self, frame):
        return b'\xff\xd8JPEG' + bytes([self.quality]), self.width, self.width * 9 // 16


FRAME = SimpleNamespace(width=1920, height=1080)


class CameraTest(unittest.TestCase):

    def setUp(self):
        FakeSource.made = []
        self.backlog, K.BACKLOG = K.BACKLOG, 10 ** 6     # the fake agent is never behind

        self.agent = FakeAgent()
        self.cam = K.Camera(self.agent, C.MT_CAMERA, quiet=True, make_source=FakeSource,
                            make_encoder=FakeJpeg)

    def tearDown(self):
        K.BACKLOG = self.backlog

    def sent(self, subtype=None):
        self.cam.outbox.flush()
        return [s for s in self.agent.sent if subtype is None or s[1] == subtype]

    def state(self):
        import json
        f = self.sent(C.CAMERA_STATE)[-1][2]
        return f[('Char', C.META_STATE)], json.loads(f[('JSON', 0)])

    def feed(self, t0, n, step):
        src = FakeSource.made[-1]
        for i in range(n):
            src.on_frame(FRAME, t0 + i * step)

    def test_start_sends_frames_at_its_rate(self):
        self.cam.start({'fps': 5, 'device': 'test'})
        self.assertTrue(FakeSource.made[-1].running)
        self.assertEqual(FakeSource.made[-1].device, 'test')
        self.feed(1000.0, 30, 1 / 30)          # one second of a 30 fps camera
        frames = self.sent(C.FRAME)
        self.assertEqual(len(frames), 5)
        f = frames[0][2]
        self.assertEqual(f[('Int', INT_META_INDEX)], 1)
        self.assertEqual(f[('Int', C.META_SEQ)], 1)
        self.assertEqual(f[('Int', C.META_WIDTH)], 1280)
        self.assertEqual(f[('Int', C.META_HEIGHT)], 720)
        self.assertEqual(f[('Char', C.META_CODEC)], 'jpeg')
        self.assertTrue(f[('Raw', C.META_IMAGE)].startswith(b'\xff\xd8'))
        self.assertEqual([x[2][('Int', C.META_SEQ)] for x in frames], [1, 2, 3, 4, 5])
        self.assertEqual(self.state()[0], 'on')

    def test_all_of_a_jittery_camera_at_its_own_rate(self):
        self.cam.start({'fps': 30})
        src = FakeSource.made[-1]
        for i in range(30):
            src.on_frame(FRAME, 1000.0 + i / 30 + (0.004 if i % 2 else -0.004))
        self.assertEqual(len(self.sent(C.FRAME)), 30)

    def test_stop_closes_the_camera(self):
        self.cam.start({})
        src = FakeSource.made[-1]
        self.feed(1000.0, 3, 0.1)
        self.cam.stop()
        self.assertFalse(src.running)
        n = len(self.sent(C.FRAME))
        src.on_frame(FRAME, 1001.0)            # a frame already on its way
        self.assertEqual(len(self.sent(C.FRAME)), n)
        self.assertEqual(self.state()[0], 'off')

    def test_settings_while_on_reopen_with_them(self):
        self.cam.start({})
        first = FakeSource.made[-1]
        self.cam.change({'width': 640, 'quality': 40, 'camera': 3})
        self.assertFalse(first.running)
        self.assertTrue(FakeSource.made[-1].running)
        self.assertEqual(FakeSource.made[-1].width, 640)
        self.feed(1000.0, 1, 0.1)
        f = self.sent(C.FRAME)[-1][2]
        self.assertEqual(f[('Int', INT_META_INDEX)], 3)
        self.assertEqual(f[('Int', C.META_WIDTH)], 640)
        self.assertEqual(f[('Raw', C.META_IMAGE)][-1], 40)

    def test_settings_while_off_keep_it_closed(self):
        self.cam.change({'fps': 2})
        self.assertEqual(FakeSource.made, [])
        self.assertEqual(self.state()[1]['settings']['fps'], 2)

    def test_refusals(self):
        for bad, why in (({'fps': 0}, 'fps'), ({'fps': 31}, 'fps'), ({'width': 100}, 'width'),
                         ({'quality': 0}, 'quality'), ({'device': ' '}, 'device')):
            self.cam.start(bad)
            self.assertEqual(FakeSource.made, [], bad)
            self.assertIn(why, self.state()[1]['note'])

    def test_snapshot_when_off_opens_waits_and_closes(self):
        self.cam.snapshot(channel=8)
        src = FakeSource.made[-1]
        self.assertTrue(src.running)
        src.on_frame(FRAME, self.cam.opened_at + 0.1)      # still settling its exposure
        self.assertEqual(self.sent(C.PICTURE), [])
        src.on_frame(FRAME, self.cam.opened_at + K.WARM_UP + 0.1)
        pics = self.sent(C.PICTURE)
        self.assertEqual(len(pics), 1)
        self.assertEqual(pics[0][3], 8)                   # on the asker's channel
        self.assertFalse(src.running)
        self.assertEqual(self.sent(C.FRAME), [])

    def test_snapshot_while_on_uses_the_next_frame(self):
        self.cam.start({})
        self.feed(1000.0, 2, 0.1)
        self.cam.snapshot(channel=1)
        FakeSource.made[-1].on_frame(FRAME, 1000.3)
        self.assertEqual(len(self.sent(C.PICTURE)), 1)
        self.assertTrue(FakeSource.made[-1].running)

    def test_camera_failing_says_why(self):
        self.cam.start({})
        src = FakeSource.made[-1]
        self.cam.ended(src, 'the camera could not be opened: busy')
        state, doc = self.state()
        self.assertEqual(state, 'off')
        self.assertIn('busy', doc['note'])

    def test_a_camera_that_fails_is_tried_again_until_stop(self):
        self.cam.start({})
        for wait in (3, 6, 12):
            self.cam.ended(FakeSource.made[-1], 'unplugged')
            state, doc = self.state()
            self.assertEqual((state, doc['again'], doc['note']), ('off', True, 'unplugged'))
            self.assertAlmostEqual(self.cam.again_at - time.time(), wait, delta=1)
            n = len(FakeSource.made)
            self.cam.tick()
            self.assertEqual(len(FakeSource.made), n)          # not yet
            self.cam.again_at -= wait + 1
            self.cam.tick()
            self.assertEqual(len(FakeSource.made), n + 1)
            self.assertTrue(FakeSource.made[-1].running)
        FakeSource.made[-1].on_frame(FRAME, time.time())       # it is back
        self.assertEqual((self.state()[0], self.state()[1]['note']), ('on', ''))
        self.cam.ended(FakeSource.made[-1], 'unplugged')
        self.cam.stop()
        self.cam.tick()
        self.assertEqual((self.cam.again_at, self.state()[1]['again']), (0.0, False))

    def test_a_camera_that_goes_quiet_is_opened_again(self):
        self.cam.start({})
        FakeSource.made[-1].on_frame(FRAME, time.time())
        self.cam.tick()
        self.assertEqual(self.state()[0], 'on')
        self.cam.opened_at -= 100
        self.cam.last_t -= K.OPEN_WAIT + 1
        self.cam.tick()
        self.assertEqual((self.state()[0], self.state()[1]['again']), ('off', True))

    def test_a_picture_that_cannot_be_read_is_skipped(self):
        class Packet:
            def __init__(self, frames):
                self.got = frames

            def decode(self):
                if self.got is None:
                    raise ValueError("Invalid argument: 'avcodec_send_packet()' returned 22")
                return self.got

        def read(packets):
            src = K.Source('test', 10, 640, None, None)
            return list(src.frames(SimpleNamespace(demux=lambda _s: iter(packets)), None))
        bad = Packet(None)
        self.assertEqual(read([bad, Packet([1]), bad, Packet([2, 3])]), [1, 2, 3])
        with self.assertRaises(ValueError):                    # never a picture: open it again
            read([bad] * (K.BAD_PACKETS + 1))

    def test_a_stuck_camera_is_given_up_and_its_late_frames_ignored(self):
        self.cam.start({'fps': 5, 'device': 'test'})
        stuck = FakeSource.made[-1]
        self.cam.opened_at -= K.OPEN_WAIT + 1           # no picture for too long
        self.cam.tick()
        self.assertFalse(stuck.running)
        self.assertEqual(self.cam.state, 'off')
        self.assertIn('no picture', self.cam.note)
        self.cam.start({})                              # try again: a new camera
        self.assertIsNot(FakeSource.made[-1], stuck)
        n = len(self.sent(C.FRAME))
        stuck.on_frame(FRAME, 100.0)                    # the old one wakes up at last
        self.assertEqual(len(self.sent(C.FRAME)), n)
        self.feed(100.0, 3, 0.2)                        # the new one is used
        self.assertEqual(len(self.sent(C.FRAME)), n + 3)

    def test_messages_read_their_settings(self):
        m = msg([INT.make_tlv(4, meta=C.META_FPS), CHAR.make_tlv('test', meta=C.META_DEVICE),
                 INT.make_tlv(2, meta=C.META_CAMERA)])
        self.assertEqual(K.settings_from(fields(m)), {'fps': 4, 'device': 'test', 'camera': 2})

    def test_no_camera_on_linux_is_said_plainly(self):
        from unittest import mock
        src = K.Source('default', 10, 640, None, None)
        with mock.patch.object(K.sys, 'platform', 'linux'), mock.patch.object(K.os.path, 'exists', return_value=False):
            with mock.patch.object(K, 'list_cameras', return_value=['/dev/video10', '/dev/video11']), \
                    self.assertRaisesRegex(K.SourceError, 'no camera was found. Plug one in'):
                src.tries()
            with mock.patch.object(K, 'list_cameras', return_value=['/dev/video10', '/dev/video2']):
                self.assertEqual(src.tries()[0][0], '/dev/video2')

    def test_quality_scale(self):
        self.assertEqual(K.qscale(100), 2)
        self.assertEqual(K.qscale(1), 31)
        self.assertTrue(2 < K.qscale(75) < 31)


class StuckTest(unittest.TestCase):
    """A camera stuck inside FFmpeg holds on for ever: the agent starts afresh,
    as the same process, and carries on."""

    def test_only_one_that_never_lets_go(self):
        cam = K.Camera(FakeAgent(), C.MT_CAMERA, quiet=True, make_source=FakeSource, make_encoder=FakeJpeg)
        renewed = []
        cam.renew = renewed.append
        cam.start({'device': 'test', 'fps': 7})
        src = FakeSource.made[-1]
        src.thread = SimpleNamespace(is_alive=lambda: True)
        cam.opened_at -= K.OPEN_WAIT + 1
        cam.tick()
        self.assertEqual(renewed, [])                   # it has a moment to let go
        cam.leaving = [(s, t - K.STUCK_WAIT - 1) for s, t in cam.leaving]
        cam.tick()
        self.assertEqual(renewed[0]['settings']['fps'], 7)
        self.assertGreater(renewed[0]['again_at'], 0)   # it is to be tried again
        self.assertIn('no picture', renewed[0]['note'])
        src.thread = SimpleNamespace(is_alive=lambda: False)
        cam.tick()
        self.assertEqual((len(renewed), cam.leaving), (1, []))

    def test_it_says_to_unplug_it_until_there_is_a_picture(self):
        def new():
            return K.Camera(FakeAgent(), C.MT_CAMERA, quiet=True, make_source=FakeSource, make_encoder=FakeJpeg)

        def silent(cam):
            cam.opened_at -= K.OPEN_WAIT + 1
            cam.tick()
        cam = new()
        cam.start({'device': 'cam', 'fps': 5})
        silent(cam)
        self.assertIn('no picture in 20 s. Unplug it', cam.note)
        for tries in (2, 3):
            was, cam = json.loads(json.dumps(cam.to_resume())), new()
            cam.resume(was)
            cam.change({'fps': 5})                      # the supervisor's, on attaching
            cam.start({})
            self.assertEqual(cam.state, 'starting')
            self.assertIn('Unplug it', cam.note)
            silent(cam)
            self.assertIn(f'not answering, after {tries} tries. Unplug it', cam.note)
        cam.start({})
        FakeSource.made[-1].on_frame(FRAME, 100.0)      # plugged in again
        self.assertEqual((cam.state, cam.note, cam.silent), ('on', '', 0))
        for forget in (lambda: cam.change({'device': 'test'}), lambda: (cam.stop(), cam.start({}))):
            cam.silent = 2
            forget()
            self.assertEqual((cam.silent, cam.note), (0, ''))

    @unittest.skipIf(sys.platform == 'win32', 'there it would be another process')
    def test_the_real_agent_carries_on(self):
        import subprocess
        import tempfile
        from router_procs import free_port, wait_until
        from test_ruby_agent import wait_listening
        from umm.agent import UMMAgent
        port = free_port()
        with tempfile.TemporaryDirectory() as d:
            prog, tries, log = Path(d) / 'cam.py', Path(d) / 'tries', Path(d) / 'log'
            prog.write_text(f"""
import os, sys, time
sys.path.insert(0, {str(ROOT)!r})
from media.camera import camera as K
K.OPEN_WAIT, K.STUCK_WAIT, K.AGAIN = 2.0, 0.5, 1.0
real = K.Source.open
def stuck(self, av):
    first = not os.path.exists({str(tries)!r})
    open({str(tries)!r}, 'a').write('%d ' % os.getpid())
    while first:
        time.sleep(0.05)
    return real(self, av)
K.Source.open = stuck
K.main()
""")
            router = subprocess.Popen([sys.executable, '-m', 'umm.router', '--port', str(port)],
                                      cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
            self.addCleanup(lambda: (router.kill(), router.wait()))
            self.assertTrue(wait_listening(port))
            with open(log, 'wb') as out:
                cam = subprocess.Popen([sys.executable, str(prog), '--router', '127.0.0.1', '--port',
                                        str(port), '--name', 'Camera'], cwd=ROOT, stdout=out,
                                       stderr=subprocess.STDOUT)
            self.addCleanup(lambda: (cam.kill(), cam.wait()))
            self.assertTrue(wait_until(lambda: 'ready' in log.read_text(), 20))
            agent, widths = UMMAgent(host='127.0.0.1', port=port, process_name='Test'), []
            self.assertTrue(agent.connect())
            self.addCleanup(agent.disconnect)
            agent.register(mtype=C.MT_CAMERA, subtype=C.FRAME, channel=C.VIDEO_CHANNEL,
                           callback=lambda m: widths.append(fields(m)[('Int', C.META_WIDTH)]))
            agent.send(C.MT_CAMERA, C.START, [TLV(type_id=TLV_STRING, meta=C.META_DEVICE,
                                                  value=b'test')])
            self.assertTrue(wait_until(lambda: len(widths) > 3, 25), log.read_text())
            self.assertIn('starting afresh', log.read_text())
            self.assertEqual(tries.read_text().split(), [str(cam.pid)] * 2)     # the same process
            cam.terminate()                                 # and it still ends when told
            self.assertEqual(cam.wait(10), 0)


class SeveralCamerasTest(unittest.TestCase):
    """Every camera on a router receives what is sent to one."""

    def setUp(self):
        self.cams = []
        for name, node, number in (('Camera', 'pi', 1), ('Camera', 'mac', 2), ('Camera-2', 'mac', 3)):
            cam = K.Camera(FakeAgent(), C.MT_CAMERA, quiet=True, make_source=FakeSource,
                           make_encoder=FakeJpeg)
            cam.name, cam.node = name, node
            cam.settings['camera'] = number
            self.cams.append(cam)

    def send(self, handler, line):
        from umm.tools.send import parse_message
        tlvs = parse_message('5510,102 ' + line)[2]
        for cam in self.cams:
            getattr(cam, handler)(msg(tlvs))

    def on(self):
        return [cam.settings['camera'] for cam in self.cams if cam.sending]

    def test_one_or_all(self):
        for to, want in (('', [1, 2, 3]), ('Int[index] 2', [2]), ('Int[index] 9', []),
                         ('Char[to] "Camera@pi"', [1]), ('Char[to] "camera@MAC"', [2]),
                         ('Char[to] "Camera"', [1, 2]), ('Char[to] "Camera-2"', [3]),
                         ('Int[index] 1 Char[to] "Camera@mac"', [])):
            with self.subTest(to):
                self.send('on_start', to)
                self.assertEqual(self.on(), want)
                self.send('on_stop', '')
                self.assertEqual(self.on(), [])

    def test_settings_snapshot_and_status(self):
        self.send('on_settings', 'Int[fps] 5 Int[camera] 7 Int[index] 1')
        self.assertEqual([c.settings['camera'] for c in self.cams], [7, 2, 3])
        self.assertEqual([c.settings['fps'] for c in self.cams], [5, 10, 10])
        self.send('on_snapshot', 'Int[index] 3')
        self.assertEqual([len(c.snaps) for c in self.cams], [0, 0, 1])
        for c in self.cams:
            c.outbox.flush(); c.agent.sent.clear()
        self.send('on_status', 'Char[to] "Camera@mac"')
        for c in self.cams:
            c.outbox.flush()
        self.assertEqual([len(c.agent.sent) for c in self.cams], [0, 1, 0])

    def test_startup_lines_say_whom_they_are_for(self):
        from umm.modules.onattach import OnAttach, compiled, load
        import tempfile
        a = umm_ctl.parse_config(ROOT / 'umm.conf').agents['camera']
        self.assertTrue(a.several)
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / 'lines'
            f.write_text(compiled({a.display_name: a.lines_to_send, 'Other': ['5510,105']}))
            parsed = OnAttach(None, load(f), node='mac').parsed
        ((_, mt, st, tlvs),) = parsed['Camera']
        self.assertEqual((mt, st), (C.MT_CAMERA, C.SETTINGS))
        for cam in self.cams:
            cam.settings['quality'] = 20
            cam.on_settings(msg(tlvs))
        self.assertEqual([c.settings['quality'] for c in self.cams], [20, 75, 20])
        self.assertFalse(parsed['Other'][0][3])

    def test_a_second_agent_gets_only_its_own_lines(self):
        from umm.modules.onattach import OnAttach
        o = OnAttach(None, {'Camera': ['5510,105'], 'Camera-2': ['5510,105'], 'Bridge': ['5510,105']})
        for proc, want in (('Camera', 'Camera'), ('Camera-2', 'Camera-2'), ('Camera-3', None),
                           ('Bridge-A', 'Bridge'), ('Bridge-B', 'Bridge'), ('Camera@me', 'Camera'),
                           ('Camera-2@me', 'Camera-2'), ('Cameras', None)):
            self.assertEqual(o._owner(proc), want, proc)


class LateCameraTest(unittest.TestCase):
    """On a Mac, a camera plugged in after the agent started is seen only by a
    new process: the agent looks with one, and starts itself afresh."""

    def look(self, known, fresh, device='default'):
        self.cam = K.Camera(FakeAgent(), C.MT_CAMERA, quiet=True, make_source=FakeSource,
                            make_encoder=FakeJpeg)
        renewed, self.asked = [], []
        self.cam.renew = renewed.append
        self.cam.start({'device': device, 'fps': 7})
        with mock.patch.object(K.sys, 'platform', 'darwin'), \
                mock.patch.object(K, 'list_devices', lambda: (known, [])), \
                mock.patch.object(K, 'fresh_devices', lambda: self.asked.append(1) or fresh):
            self.cam.tick()
            self.assertEqual((renewed, self.asked), ([], []))   # it is still opening
            self.cam.ended(self.cam.source, 'no camera on this Mac')
            self.cam.tick()
            self.cam.tick()
        return renewed

    def test_one_plugged_in_later_starts_the_agent_afresh(self):
        for device in ('default', 'LifeCam'):
            renewed = self.look(['Capture screen 0'], (['LifeCam Studio', 'Capture screen 0'], []),
                                device)
            self.assertEqual(len(renewed), 1)
            was = json.loads(json.dumps(renewed[0]))
            self.assertEqual((was['sending'], was['again_at'], was['settings']['fps']), (True, 0, 7))
            self.assertIn('connected now', was['why'])
            new = K.Camera(FakeAgent(), C.MT_CAMERA, quiet=True, make_source=FakeSource,
                           make_encoder=FakeJpeg)
            new.resume(was)
            self.assertEqual(new.state, 'starting')             # opened at once

    def test_it_does_not_when_that_would_not_help(self):
        screen = ['Capture screen 0']
        for known, fresh, device, asked in (
                (screen, (screen, []), 'default', 1),           # still not there
                (screen, (['Other'], []), 'LifeCam', 1),        # another one is
                (screen, None, 'default', 1),
                (['LifeCam'], None, 'default', 0),              # this process has it
                (screen, None, 'test', 0)):
            with self.subTest(device=device, known=known, fresh=fresh):
                self.assertEqual(self.look(known, fresh, device), [])
                self.assertEqual(len(self.asked), asked)        # not at every tick
                self.assertTrue(self.cam.again_at)              # and it is still tried again

    def test_not_after_stop(self):
        self.look(['Capture screen 0'], None)
        self.cam.stop()
        self.cam.look_camera_at = 0.0
        with mock.patch.object(K.sys, 'platform', 'darwin'), \
                mock.patch.object(K, 'fresh_devices', lambda: self.fail('it is off')):
            self.cam.tick()

    def test_the_list_is_brought_up_to_date(self):
        self.look(['Capture screen 0'], (['Other'], ['Mic']), 'LifeCam')
        self.assertEqual((self.cam.cameras, self.cam.mics), (['Other'], ['Mic']))


class LinuxCamerasTest(unittest.TestCase):
    """Which of Linux's /dev/video* are cameras."""

    def about(self, driver, everything, this=0):
        import struct
        return struct.pack('=16s32s32sIII12x', driver, b'', b'', 0, everything, this)

    def test_which_are_cameras(self):
        has = 0x80000000
        for driver, everything, this, camera in (
                (b'uvcvideo', has | 0x04A00001, 0x04200001, True),         # a USB camera's pictures
                (b'uvcvideo', has | 0x04A00001, 0x04A00000, False),        # and its notes about them
                (b'bcm2835-codec', has | 0x04004000, 0x04004000, False),
                (b'bcm2835-isp', has | 0x04200001, 0x04200001, False),     # says that it captures
                (b'rpi-hevc-dec', has | 0x04004000, 0x04004000, False),
                (b'unicam', has | 0x04200001, 0x04200001, True),
                (b'old', 0x04000001, 0, True)):                            # from before device_caps
            with self.subTest(driver=driver, this=this):
                self.assertEqual(K.is_camera('/dev/video0', lambda p: self.about(driver, everything, this)), camera)

        def refuse(path):
            raise PermissionError(13, 'Permission denied')
        self.assertTrue(K.is_camera('/dev/video0', refuse))


class OpenTest(unittest.TestCase):

    def open(self, *formats):
        source = K.Source('/dev/video0', 10, 640, None, None)
        source.tries = lambda: [('/dev/video0', 'v4l2', {})]
        return source.open(SimpleNamespace(formats_available=set(formats),
                                           open=lambda name, format, options: name))

    def test_a_format_listed_under_two_names(self):
        for listed in ('v4l2', 'video4linux2,v4l2'):       # a Raspberry Pi's PyAV has the second
            with self.subTest(listed):
                self.assertEqual(self.open('mp4', listed), ('/dev/video0', 'v4l2'))
        with self.assertRaises(K.SourceError):
            self.open('mp4', 'v4l2m2m')


class FakeVideo:
    """A 'segment' every 3 frames; close sends what is left."""
    made = []

    def __init__(self, width, fps, segment_ms, kbps, on_segment, sound=False):
        self.sound_on, self.heard = sound, []
        self.width, self.on_segment, self.n, self.closed = width, on_segment, 0, False
        FakeVideo.made.append(self)

    def encode(self, frame, t):
        self.n += 1
        if self.n % 3 == 0:
            self.on_segment(b'INIT', b'SEG%d' % self.n, t, self.width, 360, 'avc1.64001F')

    def sound(self, samples, t):
        self.heard.append(t)

    def close(self):
        self.closed = True
        if self.n % 3:
            self.on_segment(b'INIT', b'LAST', 0.0, self.width, 360, 'avc1.64001F')


class H264ModeTest(unittest.TestCase):

    def setUp(self):
        FakeSource.made, FakeVideo.made = [], []
        self.backlog, K.BACKLOG = K.BACKLOG, 10 ** 6
        self.agent = FakeAgent()
        self.cam = K.Camera(self.agent, C.MT_CAMERA, quiet=True, make_source=FakeSource,
                            make_encoder=FakeJpeg, make_video=FakeVideo)

    def tearDown(self):
        K.BACKLOG = self.backlog

    def sent(self, subtype):
        self.cam.outbox.flush()
        return [s for s in self.agent.sent if s[1] == subtype]

    def test_segments_not_frames_and_the_last_on_stop(self):
        self.cam.start({'codec': 'h264', 'fps': 10})
        src = FakeSource.made[-1]
        for i in range(7):
            src.on_frame(FRAME, 1000.0 + i / 10)
        self.assertEqual(self.sent(C.FRAME), [])
        segs = self.sent(C.SEGMENT)
        self.assertEqual(len(segs), 2)
        f = segs[0][2]
        self.assertEqual(f[('Int', C.META_SEQ)], 1)
        self.assertEqual(f[('Char', C.META_CODEC)], 'h264')
        self.assertEqual(f[('Char', C.META_MIME)], 'avc1.64001F')
        self.assertEqual(f[('Raw', C.META_INIT)], b'INIT')
        self.assertEqual(f[('Raw', C.META_VIDEO)], b'SEG3')
        self.assertEqual(f[('Int', C.META_DURATION)], 1000)
        self.cam.stop()
        self.assertTrue(FakeVideo.made[-1].closed)
        self.assertEqual(self.sent(C.SEGMENT)[-1][2][('Raw', C.META_VIDEO)], b'LAST')

    def test_snapshot_is_still_a_jpeg(self):
        self.cam.start({'codec': 'h264'})
        self.cam.snapshot(channel=1)
        FakeSource.made[-1].on_frame(FRAME, 1000.0)
        (pic,) = self.sent(C.PICTURE)
        self.assertTrue(pic[2][('Raw', C.META_IMAGE)].startswith(b'\xff\xd8'))

    def test_switching_codec_while_on_keeps_the_camera_open(self):
        self.cam.start({})
        camera = FakeSource.made[-1]
        self.assertEqual(FakeVideo.made, [])
        self.cam.change({'codec': 'h264'})
        self.assertEqual(len(FakeVideo.made), 1)
        self.cam.change({'codec': 'jpeg'})
        self.assertTrue(FakeVideo.made[0].closed)
        self.assertIsNone(self.cam.video)
        self.assertIs(FakeSource.made[-1], camera)      # never reopened
        self.assertTrue(camera.running)

    def test_a_camera_reopened_waits_for_the_last_one(self):
        self.cam.start({})
        first = FakeSource.made[-1]
        self.cam.change({'fps': 5})                     # needs the camera opened again
        second = FakeSource.made[-1]
        self.assertIsNot(second, first)
        self.assertIs(second.after, first)
        self.cam.stop()
        self.cam.start({})
        self.assertIs(FakeSource.made[-1].after, second)

    def test_refusals(self):
        for bad in ({'codec': 'vp9'}, {'segment': 100}, {'bitrate': 50}, {'mic': ' '}):
            self.cam.start(bad)
            self.assertEqual(FakeSource.made, [], bad)

    def test_an_encoder_that_fails_stops_it_and_says_why(self):
        class Broken(FakeVideo):
            def encode(self, frame, t):
                raise RuntimeError('this PyAV has no H.264 encoder')
        cam = K.Camera(self.agent, C.MT_CAMERA, quiet=True, make_source=FakeSource,
                       make_encoder=FakeJpeg, make_video=Broken)
        cam.start({'codec': 'h264'})
        FakeSource.made[-1].on_frame(FRAME, 1000.0)
        self.assertFalse(cam.sending)
        self.assertIn('no H.264 encoder', cam.note)


class FakeMic:
    made = []

    def __init__(self, device, on_sound, on_end):
        self.device, self.on_sound, self.on_end, self.running = device, on_sound, on_end, False
        FakeMic.made.append(self)

    def start(self):
        self.running = True

    def stop(self):
        self.running = False


class SoundTest(H264ModeTest):
    """The microphone beside the camera (and everything H.264 does without it)."""

    def setUp(self):
        super().setUp()
        FakeMic.made = []
        self.cam.make_mic = FakeMic

    def on(self, **more):
        self.cam.start({'codec': 'h264', 'sound': True, **more})
        FakeSource.made[-1].on_frame(FRAME, 1000.0)
        return FakeMic.made[-1]

    def test_the_microphone_is_open_only_while_it_is_wanted(self):
        self.cam.start({'codec': 'h264'})
        self.cam.stop()
        self.cam.start({'codec': 'jpeg', 'sound': True})
        self.assertEqual(FakeMic.made, [])                  # off by default; not with jpeg
        self.assertIn('h264', self.cam.sound_state()['why'])
        self.cam.change({'codec': 'h264'})
        (mic,) = FakeMic.made
        self.assertTrue(mic.running and FakeVideo.made[-1].sound_on)
        self.cam.change({'mic': 'other'})
        self.assertFalse(mic.running)
        self.assertEqual(FakeMic.made[-1].device, 'other')
        self.cam.stop()
        self.assertFalse(FakeMic.made[-1].running)

    def test_a_snapshot_does_not_open_it(self):
        self.cam.change({'codec': 'h264', 'sound': True})
        self.cam.snapshot(1)
        self.assertEqual(FakeMic.made, [])

    def test_sound_goes_to_the_encoder_and_its_level_is_told(self):
        mic = self.on()
        self.assertEqual(self.cam.sound_state(), {'state': 'starting'})
        mic.on_sound(b'', 40.0, 1000.0)
        mic.on_sound(b'', 62.4, 1000.05)
        self.assertEqual(FakeVideo.made[-1].heard, [1000.0, 1000.05])
        self.assertEqual(self.cam.sound_state(), {'state': 'on', 'level': 62})

    def test_a_microphone_that_fails_leaves_the_video_and_is_tried_again(self):
        mic = self.on()
        mic.on_end(mic, 'unplugged')
        self.assertTrue(self.cam.sending)
        self.assertEqual(self.cam.sound_state(), {'state': 'failed', 'why': 'unplugged'})
        self.cam.tick()
        self.assertEqual(len(FakeMic.made), 1)              # not yet
        self.cam.mic_at -= K.MIC_RETRY + 1
        self.cam.tick()
        self.assertEqual(len(FakeMic.made), 2)
        self.assertEqual(self.cam.sound_state()['state'], 'failed')     # until it is heard
        FakeMic.made[-1].on_sound(b'', 50.0, 1010.0)
        self.assertEqual(self.cam.sound_state()['state'], 'on')
        mic.on_end(mic, 'late news of the old one')
        self.assertEqual(self.cam.sound_state()['state'], 'on')

    def look(self, known, fresh, name='LCS'):
        """The microphone NAME fails; the lists are what this process and a new one see."""
        renewed = []
        self.cam.renew = renewed.append
        mic = self.on(mic=name)
        with mock.patch.object(K.sys, 'platform', 'darwin'), \
                mock.patch.object(K, 'list_devices', lambda: ([], known)), \
                mock.patch.object(K, 'fresh_devices', lambda: None if fresh is None else ([], fresh)):
            self.cam.tick()
            self.assertEqual(renewed, [])                   # it works: nothing to look for
            mic.on_end(mic, 'Input/output error')
            self.cam.tick()
            self.cam.tick()
        return renewed

    def test_a_microphone_plugged_in_later_starts_the_agent_afresh(self):
        renewed = self.look(['Other'], ['Other', 'LCS USB Audio'])
        self.assertEqual(len(renewed), 1)
        self.assertTrue(renewed[0]['sending'])              # it carries on
        self.assertEqual(renewed[0]['settings']['mic'], 'LCS')
        self.assertIn('connected now', renewed[0]['why'])
        self.assertFalse(FakeSource.made[-1].running)       # the camera was let go first
        json.dumps(renewed[0])

    def test_a_microphone_that_is_not_there_is_said_to_be_missing(self):
        self.assertEqual(self.look(['Other'], ['Other']), [])
        said = {'state': 'failed', 'why': 'the microphone "LCS" is not connected', 'missing': True}
        self.assertEqual(self.cam.sound_state(), said)
        self.cam.mic_at -= K.MIC_RETRY + 1
        self.cam.tick()
        FakeMic.made[-1].on_end(FakeMic.made[-1], 'Input/output error')
        self.assertEqual(self.cam.sound_state(), said)      # not one, then the other
        self.assertEqual(self.cam.mics, ['Other'])
        FakeSource.made[-1].on_frame(FRAME, 1001.0)
        self.cam.change({'mic': 'Other'})
        self.assertNotIn('why', self.cam.sound_state())

    def test_it_does_not_start_afresh_when_that_would_not_help(self):
        for known, fresh in ((['LCS'], ['LCS']), (['LCS'], None), ([], None)):
            self.assertEqual(self.look(known, fresh), [])
            self.assertEqual(self.cam.sound_state(), {'state': 'failed', 'why': 'Input/output error'})
            self.cam.stop()
            self.cam.look_at = 0.0

    def test_one_unplugged_and_plugged_in_again(self):
        self.assertEqual(self.look(['LCS'], ['Other']), [])         # this process still lists it
        self.cam.look_at = 0.0
        renewed = []
        self.cam.renew = renewed.append
        with mock.patch.object(K.sys, 'platform', 'darwin'), \
                mock.patch.object(K, 'list_devices', lambda: ([], ['LCS'])), \
                mock.patch.object(K, 'fresh_devices', lambda: ([], ['LCS'])):
            self.cam.tick()
        self.assertEqual(len(renewed), 1)

    def test_the_usual_microphone(self):
        self.assertEqual(len(self.look([], ['Any'], 'default')), 1)
        self.cam.look_at = 0.0
        self.assertEqual(self.look([], [], 'default'), [])
        self.assertEqual(self.cam.sound_state()['why'], 'no microphone is connected')

    def test_a_microphone_that_sends_nothing_is_reported(self):
        self.on()
        self.cam.mic_at -= K.MIC_QUIET + 1
        self.cam.tick()
        self.assertIn('nothing has come', self.cam.sound_state()['why'])

    def test_a_microphone_heard_again_after_a_silence(self):
        self.on()
        mic = FakeMic.made[-1]
        mic.on_sound(b'', 50.0, 1000.0)
        self.cam.mic_at -= K.MIC_QUIET + 1
        self.cam.tick()
        self.assertEqual(self.cam.sound_state()['state'], 'failed')
        mic.on_sound(b'', 50.0, 1010.0)
        self.assertEqual(self.cam.sound_state()['state'], 'on')


class LinuxMicrophoneTest(unittest.TestCase):

    def read(self, works, dev='default', mics=('plughw:2,0', 'plughw:3,0')):
        """The devices tried, with only those in *works* opening."""
        import numpy
        from media.radio import mic as M
        src, tried = M.Source(dev, None, None, None), []
        src.np = numpy
        src.arecord = lambda d: (tried.append(d), None if d in works else f'no {d}')[1]
        old, M.linux_mics = M.linux_mics, lambda: list(mics)
        try:
            src.read_arecord(dev)
        finally:
            M.linux_mics = old
        return tried

    def test_the_first_that_works_when_there_is_no_default(self):
        self.assertEqual(self.read(['default', 'plughw:2,0']), ['default'])
        self.assertEqual(self.read(['plughw:3,0']), ['default', 'plughw:2,0', 'plughw:3,0'])
        from media.radio.mic import SourceError
        with self.assertRaisesRegex(SourceError, 'no default'):
            self.read([])
        with self.assertRaisesRegex(SourceError, 'no plughw:9,0'):      # one chosen by name: only that
            self.read(['plughw:2,0'], dev='plughw:9,0')


class SoundClockTest(unittest.TestCase):

    def errors(self, rate, delay, hours=1.0, start=1000.0):
        """How far out the stamps are, for a microphone really running at rate."""
        import random
        rnd, c, n = random.Random(1), S.SoundClock(), S.BLOCK
        out = []
        for i in range(int(hours * 3600 * 20)):
            heard = start + i * n / rate
            out.append(c.stamp(n, heard + n / rate + delay(rnd)) - heard)
        return out

    def test_jitter_and_a_fast_or_slow_microphone(self):
        for rate in (S.RATE, S.RATE * 1.0002, S.RATE * 0.9998):
            e = self.errors(rate, lambda r: r.random() * 0.08)
            self.assertLess(max(abs(x) for x in e[200:]), 0.02, rate)

    def test_a_break_does_not_leave_it_behind(self):
        c, n = S.SoundClock(), S.BLOCK
        for i in range(100):
            c.stamp(n, 1000.0 + (i + 1) * 0.05)
        self.assertAlmostEqual(c.stamp(n, 1100.0), 1099.95, places=3)     # the computer slept


class Mp4Test(unittest.TestCase):

    @staticmethod
    def box(kind, body=b''):
        return (8 + len(body)).to_bytes(4, 'big') + kind + body

    def test_boxes_whole_ones_only(self):
        buf = self.box(b'moof', b'x' * 4) + self.box(b'mdat', b'y' * 10)
        boxes, used = K.mp4_boxes(buf + buf[:5])
        self.assertEqual([k for k, _ in boxes], ['moof', 'mdat'])
        self.assertEqual(used, len(buf))

    def test_mime_from_avcc(self):
        init = self.box(b'moov', self.box(b'avcC', bytes([1, 0x64, 0x00, 0x1F, 0xFF])))
        self.assertEqual(K.avc_mime(init), 'avc1.64001F')

    def test_fragment_start_v0_and_v1(self):
        v0 = self.box(b'tfdt', bytes([0, 0, 0, 0]) + (1500).to_bytes(4, 'big'))
        v1 = self.box(b'tfdt', bytes([1, 0, 0, 0]) + (2 ** 33).to_bytes(8, 'big'))
        self.assertEqual(K.fragment_start(self.box(b'moof', v0)), 1500)
        self.assertEqual(K.fragment_start(self.box(b'moof', v1)), 2 ** 33)


class ViewerTest(unittest.TestCase):

    def test_feeds_by_camera_and_latest_picture(self):
        v = V.Viewer(SimpleNamespace(only=None, quiet=True))
        for cam, seq in ((1, 1), (2, 1), (1, 2)):
            v.on_frame(msg(C.frame_tlvs(cam, seq, 1000.0 + seq, 640, 360, 'jpeg',
                                        b'\xff\xd8' + bytes([cam, seq]))))
        self.assertEqual(sorted(v.feeds), [1, 2])
        self.assertEqual(v.find('1').latest['image'], b'\xff\xd8\x01\x02')
        self.assertEqual(v.find('').key, 1)
        self.assertIsNone(v.find('9'))
        st = v.status()
        self.assertEqual([c['key'] for c in st['cameras']], [1, 2])
        self.assertEqual(st['cameras'][0]['frames'], 2)

    def test_segments_and_a_new_start_up_part(self):
        import queue
        v = V.Viewer(SimpleNamespace(only=None, quiet=True))
        seg = lambda n, init: msg(C.segment_tlvs(1, n, 1.0 * n, 1000, 640, 360, 'avc1.64001F',
                                                 init, b'V%d' % n))
        v.on_segment(seg(1, b'I1'))
        q = queue.Queue(maxsize=3)
        v.feeds[1].watchers.add(q)
        v.on_segment(seg(2, b'I1'))
        v.on_segment(seg(3, b'I2'))                    # another size: watchers start again
        self.assertEqual([q.get_nowait(), q.get_nowait(), q.get_nowait()], [b'V2', None, b'V3'])
        (c,) = v.status()['cameras']
        self.assertEqual((c['codec'], c['mime'], c['seq'], c['picture']),
                         ('h264', 'avc1.64001F', 3, False))

    def test_asking_for_what_is_new(self):
        """For several cameras on one page: nothing is kept open."""
        v = V.Viewer(SimpleNamespace(only=None, quiet=True))
        seg = lambda n, init: v.on_segment(msg(C.segment_tlvs(              # noqa: E731
            1, n, 1.0 * n, 1000, 640, 360, 'avc1.64001F', init, b'V%d' % n)))
        seg(1, b'I1')
        feed = v.feeds[1]
        first, upto = v.newer(feed, 0)
        self.assertEqual(first, b'I1V1')
        self.assertEqual(v.newer(feed, upto), (b'', upto))
        seg(2, b'I1')
        seg(3, b'I1')
        self.assertEqual(v.newer(feed, upto), (b'V2V3', upto + 2))
        seg(4, b'I2')                                  # another size: start again
        self.assertIsNone(v.newer(feed, upto + 2))
        self.assertEqual(v.newer(feed, 0), (b'I2V4', upto + 3))
        self.assertEqual(v.newer(feed, upto + 3), (b'', upto + 3))
        self.assertIsNone(v.newer(feed, upto + 99))    # from before this viewer started
        self.assertIsNone(v.newer(feed, 5))

    def test_slow_browser_gets_the_newest(self):
        import queue
        v = V.Viewer(SimpleNamespace(only=None, quiet=True))
        v.on_frame(msg(C.frame_tlvs(1, 1, 1.0, 640, 360, 'jpeg', b'a')))
        q = queue.Queue(maxsize=2)
        v.feeds[1].listeners.add(q)
        for i in range(2, 6):
            v.on_frame(msg(C.frame_tlvs(1, i, float(i), 640, 360, 'jpeg', bytes([i]))))
        self.assertEqual([q.get_nowait(), q.get_nowait()], [b'\x04', b'\x05'])

    def other(self, number=1, node='mac-mini', state='on', device='front-door'):
        return msg([CHAR.make_tlv(state, meta=C.META_STATE), INT.make_tlv(number, meta=V.INT_META_INDEX),
                    K.JSON.make_tlv(json.dumps({'node': node, 'settings': {'device': device}}))], channel=7)

    def test_the_other_computers_cameras(self):
        """Listed after those here, by where they are, and fetched only while watched."""
        v = V.Viewer(SimpleNamespace(only=None, quiet=True))
        seg = lambda n: msg(C.segment_tlvs(1, n, 1.0 * n, 1000, 640, 360, 'avc1.64001F', b'I', b'V%d' % n))  # noqa: E731
        v.on_other_segment(seg(1))                     # nobody has said what that is
        self.assertEqual(v.feeds, {})
        v.on_other_state(self.other())
        v.on_segment(seg(7))                           # the camera 1 here is another
        both = v.status()['cameras']
        self.assertEqual([(c['key'], c['name'], c['codec']) for c in both],
                         [(1, 'Camera 1', 'h264'), ('o1', 'Camera 1, front-door (on mac-mini)', '')])
        self.assertEqual(v.tend(1000.0), [])           # no page is open

        with mock.patch.object(V.time, 'monotonic', lambda: 1000.0):
            v.shown('1')
        self.assertTrue(v.wake.is_set())
        self.assertEqual(v.tend(1000.0), [(5510, 105, [])])      # which there are, but no pictures
        with mock.patch.object(V.time, 'monotonic', lambda: 1001.0):
            v.shown('o1')
        asked = [(m, s, [t.value[-1] for t in tl[1:]]) for m, s, tl in v.tend(1001.0)]
        self.assertEqual(asked, [(5522, 101, [101, V.FETCH, 1]), (5522, 101, [109, V.FETCH, 1])])
        self.assertEqual(v.tend(1002.0), [])           # asked already
        self.assertEqual(len(v.tend(1006.0)), 2)       # renewed
        v.on_other_segment(seg(2))
        self.assertEqual(v.find('o1').segment['video'], b'V2')
        self.assertEqual(v.find('1').segment['video'], b'V7')
        self.assertEqual(v.status()['cameras'][1]['codec'], 'h264')
        self.assertEqual(v.tend(1020.0), [])           # the page has gone: not renewed,
        self.assertEqual(v.tend(1040.0), [])           # and what it had is forgotten
        self.assertEqual(v.status()['cameras'][1]['codec'], '')
        self.assertIsNone(v.find('o1').segment)

    def test_another_computer_that_goes(self):
        v = V.Viewer(SimpleNamespace(only=None, quiet=True))
        v.on_other_state(self.other(state='off'))
        self.assertTrue(v.status()['cameras'][0]['off'])
        t = 1000.0
        for _ in range(V.GONE):
            with mock.patch.object(V.time, 'monotonic', lambda: t):
                v.shown('')
            self.assertEqual(v.tend(t), [(5510, 105, [])])
            t += V.ASK
        self.assertEqual(len(v.feeds), 1)
        v.on_other_state(self.other())                 # it answers: counted from 0 again
        for _ in range(V.GONE + 1):
            self.assertEqual(len(v.feeds), 1)
            with mock.patch.object(V.time, 'monotonic', lambda: t):
                v.shown('')
            v.tend(t)
            t += V.ASK
        self.assertEqual(v.feeds, {})

    def test_the_order_they_are_listed(self):
        v = V.Viewer(SimpleNamespace(only=None, quiet=True))
        v.feeds = {k: V.Feed(k) for k in ('v1', 'o10', 10, 'o2', 2)}
        self.assertEqual(v.keys(), [2, 10, 'o2', 'o10', 'v1'])

    def test_only_this_computers_pages_may_read_it(self):
        """Not whatever other site is open in the browser."""
        import urllib.request
        made = []
        real = V.ThreadingHTTPServer

        def server(address, handler):
            made.append(real(('127.0.0.1', 0), handler))
            return made[0]
        v = V.Viewer(SimpleNamespace(only=None, quiet=True, http=1, http_host='127.0.0.1'))
        with mock.patch.object(V, 'ThreadingHTTPServer', server):
            v.serve()
        self.addCleanup(made[0].server_close)
        self.addCleanup(made[0].shutdown)
        url = f'http://127.0.0.1:{made[0].server_address[1]}/status'

        def allowed(origin):
            with urllib.request.urlopen(urllib.request.Request(url, headers={'Origin': origin}), timeout=5) as r:
                return r.headers.get('Access-Control-Allow-Origin')
        for good in ('http://localhost:8765', 'http://127.0.0.1:52817'):
            self.assertEqual(allowed(good), good)
        for bad in ('https://example.com', 'http://localhost.example.com', 'null'):
            self.assertIsNone(allowed(bad))


class CameraConfigTest(unittest.TestCase):

    def test_umm_conf_has_the_camera(self):
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf')
        self.assertEqual(sorted(a for a, d in cfg.agents.items() if 'camera' in d.groups),
                         ['camera', 'camera-viewer'])
        self.assertEqual(cfg.agents['camera'].module, 'media.camera.camera')
        self.assertEqual(cfg.agents['camera-viewer'].agent_type, 5511)
        (line,) = cfg.agents['camera'].startup_messages
        from umm.tools.send import parse_message
        mt, st, tlvs = parse_message(line)
        self.assertEqual((mt, st), (C.MT_CAMERA, C.SETTINGS))
        self.assertEqual(K.settings_from(fields(msg(tlvs))),
                         {'width': 1280, 'fps': 10, 'quality': 75})


if __name__ == '__main__':
    unittest.main()
