"""
State machine files (umm.modules.fsm): messages and fields by name, a message
inside a message, and a state's timeout with a named timer - run with a real
router and timer, as a camera's recording is controlled by the observer.

    python3 -m unittest tests.test_fsm -v
"""

from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.agent import UMMAgent                       # noqa: E402
from umm.core.tlv import TLV_MSG, decode_all         # noqa: E402
from umm.modules import fsm                          # noqa: E402
from umm.tools import send                           # noqa: E402
from router_procs import free_port                   # noqa: E402
from test_ruby_agent import wait_listening           # noqa: E402

# The user's design: record while anything is going on, and for TAIL seconds
# after it ends.  20,1 and 20,2 stand in for a recorder's Start and Stop.
CAMERA = '''
STATE START
    NEXT_STATE RUNNING
        RCV_MSG Camera,CameraState Char[state] "on" Int[index] 1
STATE RUNNING
    NEXT_STATE RECORDING
        RCV_MSG Observer,Started Int[index] 1
        SND_MSG 20,1 Int[index] 1
    NEXT_STATE START
        RCV_MSG Camera,CameraState Char[state] "off" Int[index] 1
STATE RECORDING
    NEXT_STATE FINISHING
        RCV_MSG Observer,Ended Int[index] 1 Int[active] 0
        SND_MSG Timer,Request Char[name] "camera-1/finish" UTime 0.6 Int 1 Msg{20,3 Int[index] 1}
STATE FINISHING
    NEXT_STATE RECORDING
        RCV_MSG Observer,Started Int[index] 1
        SND_MSG Timer,Cancel Char[name] "camera-1/finish"
    NEXT_STATE RUNNING
        RCV_MSG 20,3 Int[index] 1
        SND_MSG 20,2 Int[index] 1
'''


def quiet(line):
    with contextlib.redirect_stdout(io.StringIO()):
        return send.parse_message(line)


class ReadingTest(unittest.TestCase):

    def fields(self, line):
        m = fsm._parse_msg_line(line)
        return m.mtype, m.subtype, [(t.type_id, t.meta, t.match, t.value) for t in m.tlvs]

    def same_as_send(self, line):
        mtype, subtype, tlvs = quiet(line)
        self.assertEqual(self.fields(line),
                         (mtype, subtype, [(t.type_id, t.meta, t.match, t.value) for t in tlvs]))

    def test_a_message_inside_a_message(self):
        self.same_as_send('Timer,Request Char[name] "x" UTime 30 Int 1 Msg{20,1 Int[index] 5}')

    def test_several_and_nested(self):
        self.same_as_send('2,101 Int 0 Msg{20,1 Char "a } b"} UTime 1 Msg{2,101 UTime 2 Msg{20,2}} UTime 3')

    def test_names_and_numbers_are_the_same(self):
        self.assertEqual(self.fields('5513,113 Int meta=1218 = 0'),
                         self.fields('Observer,Ended Int[active] = 0'))
        self.assertEqual(self.fields('20,1 Int meta=4 >= 2'), self.fields('20,1 Int[4] >= 2'))

    def test_what_cannot_be_read_is_an_error(self):
        for line in ('Timer,Request Msg{20,1', 'Nobody,Request', '20', '20,1 Int[nonsense] 1',
                     '2,101 Msg{}', '2,101 Msg{20}'):
            with self.subTest(line), self.assertRaises(ValueError):
                fsm._parse_msg_line(line)

    def parse(self, text):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 't.fsm'
            p.write_text(text)
            return fsm.parse_config(p)

    def test_an_error_names_the_line(self):
        with self.assertRaisesRegex(ValueError, 'line 3'):
            self.parse('STATE A\n NEXT_STATE A\n  RCV_MSG Nobody,1\n')
        with self.assertRaisesRegex(ValueError, 'SND_MSG'):
            self.parse('STATE A\n NEXT_STATE A\n  RCV_MSG 2,101 Msg{20,1}\n')

    def test_a_hash_in_quotes_is_not_a_comment(self):
        states, _, _ = self.parse('STATE A\n NEXT_STATE A\n  SND_MSG 20,1 Char "no #1"  # "why"\n')
        self.assertEqual(states[0].transitions[0].snd_msgs[0].tlvs[0].value, b'no #1\0')

    def test_the_examples_still_load(self):
        files = sorted((ROOT / 'examples').rglob('*.fsm'))
        self.assertTrue(files)
        for f in files:
            with self.subTest(f.name):
                self.assertTrue(fsm.parse_config(f)[0])


class CameraTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.port, cls.dir = free_port(), tempfile.TemporaryDirectory()
        path = Path(cls.dir.name) / 'camera.fsm'
        path.write_text(CAMERA)
        run = lambda *a: subprocess.Popen([sys.executable, '-m', *a, '--port', str(cls.port)], cwd=ROOT,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.procs = [run('umm.router')]
        assert wait_listening(cls.port), "router did not start"
        cls.procs += [run('umm.modules.timer', '--router', '127.0.0.1'),
                      run('umm.modules.fsm', '--router', '127.0.0.1', '--config', str(path))]
        cls.got, cls.states = [], []
        cls.agent = UMMAgent(host='127.0.0.1', port=cls.port, process_name='FsmTest')
        cls.agent.connect()
        for sub in (1, 2):
            cls.agent.register(mtype=20, subtype=sub, callback=lambda m: cls.got.append(
                ({1: 'start', 2: 'stop'}[m.subtype], time.monotonic())))
        cls.agent.register(mtype=5, subtype=104, channel=0, callback=lambda m: cls.states.append(
            decode_all(m.tdata.value)[1].value.rstrip(b'\0').decode()))
        for _ in range(40):                  # until the state machine answers
            if cls.state():
                break
        time.sleep(0.5)

    @classmethod
    def tearDownClass(cls):
        cls.agent.disconnect()
        for p in cls.procs:
            p.terminate()
            p.wait(timeout=5)
        cls.dir.cleanup()

    @classmethod
    def state(cls):
        cls.states.clear()
        cls.send('5,103')
        time.sleep(0.2)
        return cls.states[-1] if cls.states else None

    @classmethod
    def send(cls, line):
        mtype, subtype, tlvs = quiet(line)
        cls.agent.send(mtype=mtype, subtype=subtype, tlvs=tlvs)

    def test_recording(self):
        on = lambda n: self.send(f'Observer,Started Int[index] {n} Int[active] 1')
        ended = lambda n, active: self.send(f'Observer,Ended Int[index] {n} Int[active] {active}')
        names = lambda: [w for w, _ in self.got]
        self.assertEqual(self.state(), 'START')
        on(1)
        self.assertEqual(self.state(), 'START')               # the camera is not on yet
        self.send('Camera,CameraState Char[state] "on" Int[index] 1')
        self.assertEqual(self.state(), 'RUNNING')
        on(2)
        self.assertEqual(self.state(), 'RUNNING')             # another camera's
        on(1)
        self.assertEqual((self.state(), names()), ('RECORDING', ['start']))
        ended(1, 1)
        self.assertEqual(self.state(), 'RECORDING')           # something else is still going on
        ended(1, 0)
        self.assertEqual(self.state(), 'FINISHING')
        on(1)                                                 # again, before the time is up
        time.sleep(0.8)
        self.assertEqual((self.state(), names()), ('RECORDING', ['start']))   # the old timer did not end it
        ended(1, 0)
        at = time.monotonic()
        time.sleep(0.9)
        self.assertEqual((self.state(), names()), ('RUNNING', ['start', 'stop']))
        self.assertAlmostEqual(self.got[-1][1] - at, 0.6, delta=0.15)
        self.send('Camera,CameraState Char[state] "off" Int[index] 1')
        self.assertEqual(self.state(), 'START')


if __name__ == '__main__':
    unittest.main()
