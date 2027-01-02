"""
tests/test_network_camera.py
============================
Network cameras: cameras.local.conf, reading one (a pretend one, by RTSP, with
a password and its own sound), what is said when it cannot be read, and that
neither its address nor its password is ever said or sent.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import umm_ctl  # noqa: E402
from media.camera import network as N  # noqa: E402

try:
    import av
    import numpy  # noqa: F401
    av.codec.Codec('libx264', 'w')
except Exception:
    av = None


def wait_for(test, seconds=12.0) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if test():
            return True
        time.sleep(0.05)
    return bool(test())


class ConfTest(unittest.TestCase):

    def load(self, text):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'cameras.local.conf'
            p.write_text(text, encoding='utf-8')
            os.chmod(p, 0o600)
            return N.load(p)

    def test_a_camera(self):
        found, wrong = self.load('[Front door]\naddress = rtsp://10.0.0.9/ch01/1\nuser = admin\n'
                                 'password = p@ss: w/%d#1\n')
        self.assertEqual(wrong, [])
        c = found['front door']
        self.assertEqual((c.name, c.host), ('Front door', '10.0.0.9'))
        self.assertEqual(c.url(), 'rtsp://admin:p%40ss%3A%20w%2F%25d%231@10.0.0.9/ch01/1')

    def test_ways_to_write_an_address(self):
        for given, host, url in (
                ('10.0.0.9:8554/live', '10.0.0.9:8554', 'rtsp://10.0.0.9:8554/live'),
                ('RTSP://cam.local/x?a=1', 'cam.local', 'rtsp://cam.local/x?a=1'),
                ('rtsp://[fe80::1%en0]/ch01/1', '[fe80::1%en0]', 'rtsp://[fe80::1%en0]/ch01/1'),
                ('rtsp://me:p%40w@10.0.0.9/x', '10.0.0.9', 'rtsp://me:p%40w@10.0.0.9/x')):
            with self.subTest(given):
                found, wrong = self.load(f'[a]\naddress = {given}\n')
                self.assertEqual((wrong, found['a'].host, found['a'].url()), ([], host, url))
                self.assertNotIn('p%40w', found['a'].address)

    def test_mistakes_are_said_without_the_password(self):
        for text in ('[a]\nuser = x\npassword = S3CRET\n', '[a]\naddress = http://x/S3CRET\n',
                     '[test]\naddress = rtsp://x/S3CRET\n', '[a]\naddress = rtsp://:S3CRET@/x\n',
                     'password S3CRET\n', '[a]\npassword S3CRET\n', '[a]\nuser=1\n[a]\npassword=S3CRET\n'):
            with self.subTest(text):
                found, wrong = self.load(text)
                self.assertEqual((found, len(wrong)), ({}, 1))
                self.assertNotIn('S3CRET', wrong[0])

    def test_no_file_and_the_example(self):
        self.assertEqual(N.load(Path('/nowhere/cameras.local.conf')), ({}, []))
        text = (ROOT / 'cameras.conf.example').read_text()
        self.assertEqual(self.load(text), ({}, []))         # nothing until filled in
        lines = text.splitlines()
        i = lines.index('# [front-door]')
        found, wrong = self.load('\n'.join(x.lstrip('# ') for x in lines[i:]))
        self.assertEqual((list(found), wrong), (['front-door'], []))

    @unittest.skipIf(sys.platform == 'win32', 'file modes')
    def test_one_that_others_can_read(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'cameras.local.conf'
            p.write_text('[a]\naddress = rtsp://x/y\n')
            os.chmod(p, 0o644)
            found, wrong = N.load(p)
            self.assertIn('chmod 600', wrong[0])
            self.assertIn('a', found)


class ExplainTest(unittest.TestCase):

    def test_nothing_private_is_said(self):
        cam = N.NetworkCamera('door', 'rtsp://10.9.8.7/x', 'admin', 'S3CRET')
        for exc in (OSError(65, 'No route to host'), OSError(5, 'Input/output error', cam.url()),
                    ConnectionRefusedError(61, 'refused', cam.url()), TimeoutError(cam.url()),
                    RuntimeError(cam.url())):
            said = N.explain(exc, cam)
            self.assertIn('door', said)
            for private in ('S3CRET', '10.9.8.7', 'admin'):
                self.assertNotIn(private, said)


class TerminalTest(unittest.TestCase):
    """On a Mac, a camera agent for a network camera starts by way of Terminal."""

    def test_only_one_that_needs_it(self):
        cam = N.NetworkCamera('Front "door"', 'rtsp://x/y', '', '')
        for lines, needs, want in (
                (['Camera,Settings Char[device] "Front %22door%22"'], True, 'terminal'),
                (['Camera,Settings Char[device] "Front %22door%22"'], False, ''),
                (['Camera,Settings Char[device] "LifeCam"'], True, ''),
                (['Camera,Settings Int[fps] 10', 'Camera,Start'], True, '')):
            agent = SimpleNamespace(module=umm_ctl.CAMERA_MODULE, start_from='', startup_messages=list(lines))
            other = SimpleNamespace(module='x', start_from='', startup_messages=list(lines))
            with mock.patch.object(umm_ctl, '_lan_needs_terminal', lambda: needs), \
                    mock.patch.object(N, 'load', lambda path=None: ({cam.name.lower(): cam}, [])):
                umm_ctl._network_cameras(SimpleNamespace(agents={'a': agent, 'b': other}))
            self.assertEqual((agent.start_from, other.start_from), (want, ''))

    def test_from_a_real_umm_conf(self):
        cam = N.NetworkCamera('Door', 'rtsp://x/y', '', '')
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'umm.conf'
            p.write_text('[agent.camera]\nmodule = media.camera.camera\ntype = 5510\n\n'
                         '[startup.camera]\nCamera,Settings Char[device] "door"\n')
            with mock.patch.object(umm_ctl, '_lan_needs_terminal', lambda: True), \
                    mock.patch.object(N, 'load', lambda path=None: ({'door': cam}, [])):
                self.assertEqual(umm_ctl.parse_config(p).agents['camera'].start_from, 'terminal')


@unittest.skipIf(av is None, 'needs PyAV, with libx264, and numpy')
class ReadingTest(unittest.TestCase):

    def setUp(self):
        from rtsp_camera import RtspCamera
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        patch = mock.patch.object(N, 'CONF', self.folder / 'cameras.local.conf')
        patch.start()
        self.addCleanup(patch.stop)
        N._refused.clear()
        self.make = RtspCamera

    def device(self, **more):
        cam = self.make(**more)
        self.addCleanup(cam.close)
        return cam

    def conf(self, cam, password='pa ss/w@rd', path='/ch01/1'):
        N.CONF.write_text(f'[Door]\naddress = rtsp://127.0.0.1:{cam.port}{path}\nuser = admin\n'
                          f'password = {password}\n')
        os.chmod(N.CONF, 0o600)

    def source(self, sound=False):
        from media.camera.camera import Source
        from media.camera.sound import CameraSound
        self.pictures, self.heard, self.ended, self.mic_ended = [], [], [], []
        s = Source('door', 10, 1280, lambda f, t: self.pictures.append((f.width, t, time.time())),
                   lambda _s, why: self.ended.append(why))
        if sound:
            CameraSound(s, lambda b, level, t: self.heard.append(level),
                        lambda _m, why: self.mic_ended.append(why)).start()
        self.addCleanup(s.stop)
        s.start()
        return s

    def test_its_pictures_and_its_sound(self):
        self.conf(self.device())
        s = self.source(sound=True)
        self.assertTrue(wait_for(lambda: len(self.pictures) > 30 and len(self.heard) > 25), self.ended)
        self.assertEqual(self.pictures[0][0], 320)
        self.assertTrue(all(t <= now for _, t, now in self.pictures))
        self.assertLess(self.pictures[-1][2] - self.pictures[-1][1], 0.5)
        self.assertGreater(max(self.heard), 70)         # the beep
        self.assertLess(min(self.heard), 50)            # and between two
        s.stop()
        s.thread.join(5)
        self.assertEqual(self.ended, [''])

    def test_one_with_no_sound_says_so(self):
        self.conf(self.device(sound=False))
        self.source(sound=True)
        self.assertTrue(wait_for(lambda: self.mic_ended), self.ended)
        self.assertIn('sends no sound', self.mic_ended[0])
        self.assertTrue(self.pictures)

    def test_a_wrong_password_is_tried_once(self):
        cam = self.device()
        self.conf(cam, password='S3CRET')
        for _ in range(3):
            self.source()
            self.assertTrue(wait_for(lambda: self.ended))
            self.assertIn('refused the user name or password', self.ended[0])
            self.assertNotIn('S3CRET', self.ended[0])
        self.assertEqual(cam.refused, 1)
        self.conf(cam)                                  # put right: at once
        self.source()
        self.assertTrue(wait_for(lambda: self.pictures), self.ended)

    def test_what_is_wrong_is_said(self):
        cam = self.device()
        self.conf(cam, path='/other')
        self.source()
        self.assertTrue(wait_for(lambda: self.ended))
        self.assertIn('no video at that address', self.ended[0])
        self.conf(SimpleNamespace(port=1))
        self.source()
        self.assertTrue(wait_for(lambda: self.ended))
        self.assertIn('takes no video connections', self.ended[0])

    def test_one_that_goes_away(self):
        cam = self.device()
        self.conf(cam)
        self.source()
        self.assertTrue(wait_for(lambda: self.pictures), self.ended)
        cam.close()
        self.assertTrue(wait_for(lambda: self.ended))
        self.assertTrue(self.ended[0])

    def camera(self):
        from media.camera import camera as K
        from test_camera import FakeAgent
        from media.camera import common as C
        agent = FakeAgent()
        cam = K.Camera(agent, C.MT_CAMERA, quiet=True)
        self.addCleanup(cam.stop)
        return cam, lambda sub: [s for s in list(agent.sent) if s[1] == sub], C

    def test_the_agent_sends_it_with_its_own_sound(self):
        self.conf(self.device())
        cam, sent, C = self.camera()
        cam.start({'device': 'Door', 'codec': 'h264', 'sound': True, 'fps': 5})
        self.assertTrue(wait_for(lambda: len(sent(C.SEGMENT)) > 3 and cam.sound_state()['state'] == 'on', 20),
                        (cam.note, cam.sound_state()))
        self.assertIn('mp4a', cam.video.mime())
        cam.send_state()
        self.assertTrue(wait_for(lambda: sent(C.CAMERA_STATE)))
        doc = json.loads(sent(C.CAMERA_STATE)[-1][2][('JSON', 0)])
        self.assertEqual((doc['network'], doc['network_note']), (['Door'], ''))
        self.assertNotIn('127.0.0.1', json.dumps(doc))
        # another of the computer's microphones may be used instead
        first = cam.mic
        cam.change({'mic': 'test'})
        self.assertIsNot(cam.mic, first)
        self.assertIsNone(cam.source.sound)
        cam.change({'mic': 'default'})
        self.assertIs(cam.source.sound, cam.mic)
        cam.change({'fps': 6})                          # opened again: its sound too
        self.assertIs(cam.source.sound, cam.mic)

    def test_an_address_in_a_message_is_refused_and_not_repeated(self):
        cam, sent, C = self.camera()
        cam.start({'device': 'rtsp://admin:S3CRET@10.0.0.9/x'})
        self.assertEqual(cam.state, 'off')
        self.assertIn('cameras.local.conf', cam.note)
        self.assertTrue(wait_for(lambda: sent(C.CAMERA_STATE)))
        self.assertNotIn('S3CRET', str(sent(C.CAMERA_STATE)))

    def test_the_real_agent_says_nothing_private(self):
        """All the real program prints, FFmpeg's own messages among it."""
        from router_procs import free_port, wait_until
        from test_ruby_agent import wait_listening
        from umm.agent import UMMAgent
        from umm.core.tlv import TLV, TLV_STRING
        from media.camera import common as C
        good, port = self.device(), free_port()
        N.CONF.write_text(''.join(f'[{name}]\naddress = rtsp://127.0.0.1:{p}{path}\nuser = admin\npassword = {pw}\n'
                                  for name, p, path, pw in (('door', good.port, '/ch01/1', 'pa ss/w@rd'),
                                                            ('wrong', good.port, '/ch01/1', 'S3CRET'),
                                                            ('lost', good.port, '/none', 'pa ss/w@rd'))))
        os.chmod(N.CONF, 0o600)
        prog, log = self.folder / 'cam.py', self.folder / 'log'
        prog.write_text(f'import sys\nsys.path.insert(0, {str(ROOT)!r})\nfrom pathlib import Path\n'
                        'from media.camera import network, camera\n'
                        f'network.CONF = Path({str(N.CONF)!r})\ncamera.main()\n')
        router = subprocess.Popen([sys.executable, '-m', 'umm.router', '--port', str(port)], cwd=ROOT,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        self.addCleanup(lambda: (router.kill(), router.wait()))
        self.assertTrue(wait_listening(port))
        with open(log, 'wb') as out:
            cam = subprocess.Popen([sys.executable, str(prog), '--router', '127.0.0.1', '--port', str(port),
                                    '--name', 'Camera'], cwd=ROOT, stdout=out, stderr=subprocess.STDOUT)
        self.addCleanup(lambda: (cam.kill(), cam.wait()))
        self.assertTrue(wait_until(lambda: 'ready' in log.read_text(), 20))
        agent, got = UMMAgent(host='127.0.0.1', port=port, process_name='Test'), []
        self.assertTrue(agent.connect())
        self.addCleanup(agent.disconnect)
        agent.register(mtype=C.MT_CAMERA, subtype=C.FRAME, channel=C.VIDEO_CHANNEL, callback=lambda m: got.append(1))
        for device, done in (('wrong', lambda: 'refused' in log.read_text()),
                             ('lost', lambda: 'no video at' in log.read_text()),
                             ('door', lambda: len(got) > 5)):
            agent.send(C.MT_CAMERA, C.STOP, [])
            agent.send(C.MT_CAMERA, C.START, [TLV(type_id=TLV_STRING, meta=C.META_DEVICE, value=device.encode())])
            self.assertTrue(wait_until(done, 20), log.read_text())
        for private in ('S3CRET', 'pa ss', 'pa%20ss', f'127.0.0.1:{good.port}'):
            self.assertNotIn(private, log.read_text())


if __name__ == '__main__':
    unittest.main()
