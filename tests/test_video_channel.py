"""Channel 10 (VIDEO): a subscription on every channel does not bring it, and
the cameras' video goes there and nowhere else."""
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.agent import UMMAgent                                   # noqa: E402
from umm.core.messages import Channel                            # noqa: E402
from media.camera import common as C                             # noqa: E402
from test_protected import C_ROUTER, wait_for                    # noqa: E402
from test_ruby_agent import free_port, wait_listening            # noqa: E402

MT, VIDEO = 710, int(Channel.VIDEO)


class _Router:
    def setUp(self):
        self.port = free_port()
        p = subprocess.Popen(self.CMD + ['--port', str(self.port)], cwd=ROOT,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.assertTrue(wait_listening(self.port))

    def agent(self, name):
        a = UMMAgent(host='127.0.0.1', port=self.port, process_name=name)
        self.assertTrue(a.connect())
        self.addCleanup(a.disconnect)
        return a

    def test_everything_but_video(self):
        ear, got = self.agent('Ear'), {0: [], VIDEO: [], 'both': []}
        for ch in (0, VIDEO):
            ear.register(0, 0, lambda m, ch=ch: m.mtype == MT and got[ch].append((m.subtype, m.channel)), channel=ch)
        C.hear_video(ear, MT, 9, lambda m: got['both'].append(m.channel))
        mouth = self.agent('Mouth')
        time.sleep(0.3)
        for st, ch in ((1, 1), (9, VIDEO), (2, 8), (9, 1), (3, 11)):
            mouth.send(MT, st, [], channel=ch)
        self.assertTrue(wait_for(lambda: len(got[0]) >= 4 and len(got['both']) >= 2))
        time.sleep(0.2)
        self.assertEqual(got, {0: [(1, 1), (2, 8), (9, 1), (3, 11)], VIDEO: [(9, VIDEO)], 'both': [VIDEO, 1]})


class PythonRouterTest(_Router, unittest.TestCase):
    CMD = [sys.executable, '-m', 'umm.router', '--host', '127.0.0.1']


@unittest.skipUnless(C_ROUTER.exists(), 'C router not built')
class CRouterTest(_Router, unittest.TestCase):
    CMD = [str(C_ROUTER)]


class SendersTest(unittest.TestCase):
    """In what each agent sends, only the video is on that channel."""

    def test_encryption_and_recorder(self):
        from media.camera import recorder
        with mock.patch.object(recorder.Recorder, '__init__', lambda self: None):
            rec = recorder.Recorder()
        sent, rec.lock, rec.cameras = [], threading.RLock(), {}
        rec.send = lambda subtype, tlvs, channel=1: sent.append((subtype, channel))
        rec.about, rec.say, rec.send_state = (lambda cam: []), (lambda text: None), (lambda: None)
        cam = mock.Mock(number=1, rec={'start': 1.0, 'end': 1.0, 'bytes': 0, 'encrypted': False, 'number': 3,
                                       'cause': 'hand', 'area': ''})
        s = {'start': 1.0, 'end': 2.0, 'duration_ms': 1000, 'width': 4, 'height': 4, 'mime': 'x', 'init': b'i', 'video': b'v'}
        rec.announce(cam)
        rec.save(cam, s)
        cam.rec['encrypted'] = True
        rec.save(cam, s)
        rec.finish(cam, 'quiet')
        self.assertEqual(sent, [(C.RECORDING, 1), (C.REC_SEGMENT, VIDEO), (C.TO_ENCRYPT, VIDEO), (C.RECORDED, 1)])


if __name__ == '__main__':
    unittest.main()
