"""
Recording by itself: media/camera/camera_control.fsm, run by the state machine
agent with a real router and timer.  The test is the camera, the observer and
the recorder.  Also what it needed: SET, Set and ON_STOP.

    python3 -m unittest tests.test_camera_control -v
"""

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from media.camera.common import META_AREA           # noqa: E402
from media.radio.common import META_CAUSE, fields   # noqa: E402
from router_procs import free_port, wait_until      # noqa: E402
from test_ruby_agent import wait_listening          # noqa: E402
from umm.agent import UMMAgent                      # noqa: E402
from umm.core.meta import INT_META_INDEX, CHAR_META_IDENTIFIER, UTIME_META_START  # noqa: E402
from umm.modules import fsm                         # noqa: E402
from umm.tools import send                          # noqa: E402

FILE = ROOT / 'media/camera/camera_control.fsm'
ME = 5516


def quiet(line):
    with contextlib.redirect_stdout(io.StringIO()):
        return send.parse_message(line)


class SettingsTest(unittest.TestCase):

    def parse(self, text, values=None):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 't.fsm'
            p.write_text(text)
            return fsm.parse_config(p, values)[0]

    def fill(self, line, **v):
        return fsm._fill_in(line, v)

    def test_filled_in(self):
        self.assertEqual(self.fill('2,101 UTime $t Int 1', t='2.5'), '2,101 UTime 2.5 Int 1')
        self.assertEqual(self.fill('1,2 Char[area] $a', a='the door'), '1,2 Char[area] "the door"')
        self.assertEqual(self.fill('1,2 Char "c-$n/x" Msg{1,3 Int[index] $n}', n='4'),
                         '1,2 Char "c-4/x" Msg{1,3 Int[index] 4}')
        self.assertEqual(self.fill('1,2 Int meta=4 >= $n', n='7'), '1,2 Int meta=4 >= 7')

    def test_an_empty_one_leaves_its_field_out(self):
        self.assertEqual(self.fill('1,2 Int 1 Char[cause] $c Int 2', c='').split(), ['1,2', 'Int', '1', 'Int', '2'])

    def test_mistakes(self):
        for text in ('STATE A\nON_START\n SND_MSG 1,2', 'ON_START\n RCV_MSG 1,2', 'SET a\nSTATE A', 'STATE A\nSET a 1', 'ON_STOP\n SND_MSG 1,2',
                     'STATE A\n ON_STOP\n  RCV_MSG 1,2',
                     'SET a 1\nSTATE A\n NEXT_STATE A\n  RCV_MSG 1,2 Int $b'):
            with self.subTest(text), self.assertRaises(ValueError):
                self.parse(text)

    def test_a_dollar_means_nothing_without_settings(self):
        s = self.parse('STATE A\n NEXT_STATE A\n  SND_MSG 1,2 Char "$5"')
        self.assertEqual(s[0].transitions[0].snd_msgs[0].tlvs[0].value, b'$5\0')

    def test_what_a_setting_can_be(self):
        s = fsm.parse_settings(['SET after 30  # Seconds', 'SET cause "" movement sound', 'SET area "" # "A"'])
        self.assertEqual((s['after'].number, s['after'].about, s['cause'].allowed),
                         (True, 'Seconds', ['', 'movement', 'sound']))
        for name, value in (('after', '-1'), ('after', ''), ('after', 'x'), ('cause', 'noise'), ('area', 'a"b')):
            with self.subTest(name + value), self.assertRaises(ValueError):
                s[name].check(value)
        self.assertEqual(s['area'].check('door'), 'door')


class ControlTest(unittest.TestCase):

    def setUp(self):
        self.port, self.procs = free_port(), {}
        self.run_('router', 'umm.router')
        self.assertTrue(wait_listening(self.port))
        self.run_('timer', 'umm.modules.timer', '--router', '127.0.0.1')
        self.control = self.run_('control', 'umm.modules.fsm', '--router', '127.0.0.1', '--type', str(ME),
                                 '--config', str(FILE))
        self.got, self.records, self.info = [], [], []
        self.agent = UMMAgent(host='127.0.0.1', port=self.port, process_name='Test')
        self.agent.connect()
        self.addCleanup(self.agent.disconnect)
        self.agent.register(mtype=5514, subtype=101, callback=self.on_record)
        self.agent.register(mtype=5514, subtype=102, callback=lambda m: self.got.append(
            f"stop {fields(m)[('Int', INT_META_INDEX)]}"))
        self.agent.register(mtype=ME, subtype=104, callback=lambda m: self.info.append(fields(m)))
        self.assertTrue(wait_until(lambda: self.state(), 10))
        self.set('after', '0.5')

    def run_(self, name, *a):
        p = subprocess.Popen([sys.executable, '-m', *a, '--port', str(self.port)], cwd=ROOT,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs[name] = p
        self.addCleanup(lambda: (p.kill(), p.wait()))
        return p

    def on_record(self, m):
        f = fields(m)
        self.records.append(f)
        self.got.append(f"record {f[('Int', INT_META_INDEX)]}")

    def send(self, line):
        mtype, subtype, tlvs = quiet(line)
        self.agent.send(mtype=mtype, subtype=subtype, tlvs=tlvs)

    def ask(self, line=f'{ME},103'):
        n = len(self.info)
        self.send(line)
        return self.info[-1] if wait_until(lambda: len(self.info) > n, 2) else None

    def state(self):
        f = self.ask()
        return f and f[('Char', CHAR_META_IDENTIFIER)]

    def set(self, name, value):
        f = self.ask(f'CameraControl,Set Char[name] "{name}" Char[value] "{value}"')
        doc = f[('JSON', 0)]
        return json.loads(doc) if isinstance(doc, str) else doc

    def camera(self, state='on', n=1):
        self.send(f'Camera,CameraState Char[state] "{state}" Int[index] {n} Int[seq] 1')

    def started(self, n=1, cause='movement', area='picture', active=1):
        self.send(f'Observer,Started Int[index] {n} Char[cause] "{cause}" Char[area] "{area}" Int[level] 50 '
                  f'Int[trigger] 40 UTime[start] 1798000000 Int[active] {active}')

    def ended(self, active=0, n=1):
        self.send(f'Observer,Ended Int[index] {n} Char[cause] "movement" Char[area] "picture" Int[level] 50 '
                  f'UTime[start] 1798000000 Int[duration-ms] 900 Char[why] "quiet" Int[active] {active}')

    def test_the_whole_sequence(self):
        self.assertEqual(self.state(), 'START')
        self.camera()
        self.assertEqual(self.state(), 'RUNNING')
        self.camera('off', n=2)
        self.started(n=2)                                 # camera 2's, with Int[active] 1
        self.assertEqual((self.state(), self.got), ('RUNNING', []))
        self.started(area='door')
        self.assertEqual((self.state(), self.got), ('RECORDING', ['record 1']))
        f = self.records[0]                               # what the observer said is passed on
        self.assertEqual((f[('Char', META_CAUSE)], f[('Char', META_AREA)], f[('UTime', UTIME_META_START)]),
                         ('movement', 'door', 1798000000))
        self.ended(active=1)
        self.ended(n=2)
        self.assertEqual(self.state(), 'RECORDING')
        self.ended()
        self.assertEqual(self.state(), 'FINISHING')
        self.started()                                    # again, before the time is up
        time.sleep(0.8)
        self.assertEqual((self.state(), 'stop 1' in self.got), ('RECORDING', False))
        self.ended()
        self.assertTrue(wait_until(lambda: 'stop 1' in self.got, 3))
        self.assertEqual((self.state(), self.got.count('stop 1')), ('RUNNING', 1))
        self.camera('off')
        self.assertEqual(self.state(), 'START')

    def test_the_camera_goes(self):
        for how in ('off', 'lost'):
            for finishing in (False, True):
                with self.subTest(how, finishing=finishing):
                    self.got.clear()
                    self.camera()
                    self.started()
                    if finishing:
                        self.ended()
                    self.camera('off') if how == 'off' else self.send('Observer,Lost Int[index] 1')
                    self.assertEqual((self.state(), self.got), ('START', ['record 1', 'stop 1']))
                    time.sleep(0.7)                       # the timer was cancelled
                    self.assertEqual(self.got.count('stop 1'), 1)
        self.send('Observer,Back Int[index] 1')
        self.assertEqual(self.state(), 'RUNNING')

    def test_what_starts_it(self):
        self.set('cause', 'sound')
        self.camera()
        self.started()
        self.assertEqual(self.state(), 'RUNNING')
        self.started(cause='sound', area='')
        self.assertEqual(self.state(), 'RECORDING')
        self.camera('off')
        self.set('cause', '')
        self.set('area', 'the door')
        self.started(area='window')
        self.assertEqual(self.state(), 'START')
        self.started(area='the door')
        self.assertEqual(self.state(), 'RECORDING')

    def test_settings(self):
        self.camera()
        self.started()
        doc = self.set('after', '0.3')                    # changes nothing that is going on
        self.assertEqual((self.state(), self.got), ('RECORDING', ['record 1']))
        self.assertEqual({s['name']: s['value'] for s in doc['settings']},
                         {'camera': '1', 'after': '0.3', 'cause': '', 'area': ''})
        self.assertIn('movement', self.set('cause', 'noise')['note'])
        self.assertIn('no setting', self.set('nonsense', '1')['note'])
        self.assertEqual(self.state(), 'RECORDING')
        self.set('camera', '2')                           # stops the one it had begun
        self.assertEqual((self.state(), self.got), ('START', ['record 1', 'stop 1']))
        self.started(n=2)
        self.assertEqual((self.state(), self.got[-1]), ('RECORDING', 'record 2'))

    def test_stopped_while_recording(self):
        self.camera()
        self.started()
        self.assertEqual(self.state(), 'RECORDING')
        self.control.terminate()
        self.assertEqual(self.control.wait(timeout=6), 0)
        self.assertTrue(wait_until(lambda: self.got == ['record 1', 'stop 1'], 2))

    def test_it_asks_whether_the_camera_is_on(self):
        self.agent.register(mtype=5510, subtype=105, callback=lambda m: self.camera_answers())
        self.set('after', '3')                            # nothing it is waiting for: no question
        self.assertEqual((self.state(), self.asked), ('START', 0))
        self.set('camera', '2')                           # it starts over, and asks
        self.assertTrue(wait_until(lambda: self.state() == 'RUNNING', 2))
        self.assertEqual(self.asked, 1)
        self.run_('second', 'umm.modules.fsm', '--router', '127.0.0.1', '--type', '5517', '--config', str(FILE))
        self.assertTrue(wait_until(lambda: self.asked >= 2, 5))

    asked = 0

    def camera_answers(self):
        # from a thread: this is the event loop's, which sending needs
        self.asked += 1
        threading.Thread(target=self.camera, kwargs={'n': 2}).start()

    def test_shut_down_by_message_when_quiet(self):
        self.camera()
        self.send(f'{ME},4')
        self.assertEqual(self.control.wait(timeout=6), 0)
        self.assertEqual(self.got, [])

    def test_the_observer_falls_silent(self):
        self.camera()
        self.started()
        self.send('Observer,Level Int[index] 1 Char[cause] "movement" Int[level] 50')
        self.assertEqual(self.state(), 'RECORDING')
        self.send(f'{ME},901 Int[index] 1')               # what the timer sends a minute later
        self.assertTrue(wait_until(lambda: 'stop 1' in self.got, 3))
        self.assertEqual(self.state(), 'RUNNING')


if __name__ == '__main__':
    unittest.main()
