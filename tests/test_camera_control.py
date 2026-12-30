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
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from media.camera.common import META_AREA           # noqa: E402
from media.radio.common import META_CAUSE, fields   # noqa: E402
from router_procs import free_port, wait_until      # noqa: E402
from test_ruby_agent import wait_listening          # noqa: E402
from umm.agent import UMMAgent                      # noqa: E402
from umm.core.meta import (CHAR_META_FILENAME, CHAR_META_IDENTIFIER, CHAR_META_SUBJECT,   # noqa: E402
                           CHAR_META_TEXT, CHAR_META_TO, INT_META_COUNT, INT_META_INDEX, UTIME_META_START)
from umm.modules import fsm                         # noqa: E402
from umm.tools import send                          # noqa: E402

FILE = ROOT / 'media/camera/camera_control.fsm'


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

    def test_when(self):
        text = ('SET a x y z\nSET b 1\nSTATE S\n NEXT_STATE S\n  RCV_MSG 1,1\n'
                '  SND_MSG 1,2 Char "WHEN $a" WHEN $a y "z"\n  SND_MSG 1,3 WHEN $a x WHEN $b 1\n')
        for values, want in (({}, [3]), ({'a': 'y'}, [2]), ({'b': '2'}, []), ({'a': 'z', 'b': '2'}, [2])):
            with self.subTest(values):
                sent = self.parse(text, values)[0].transitions[0].snd_msgs
                self.assertEqual([m.subtype for m in sent], want)
        for bad in ('WHEN $a', 'WHEN a x', 'WHEN $a nope', 'WHEN $c 1', 'WHEN'):
            with self.subTest(bad), self.assertRaises(ValueError):
                self.parse(text + f'  SND_MSG 1,4 {bad}')

    def test_every(self):
        text = 'SET b 1\nSTATE S\n NEXT_STATE S\n  RCV_MSG 1,1 Char "a EVERY 9" EVERY 20 WHEN $b 1\n  RCV_MSG 1,2\n'
        a, b = self.parse(text)[0].transitions[0].rcv_msgs
        self.assertEqual((a.every, a.tlvs[0].value.rstrip(b'\0'), b.every), (20.0, b'a EVERY 9', 0.0))
        for bad in ('EVERY', 'EVERY soon', 'EVERY -1'):
            with self.subTest(bad), self.assertRaises(ValueError):
                self.parse(text + f'  RCV_MSG 1,3 {bad}')

    def test_each(self):
        text = 'SET cam ""\nEACH cam Int[index]\nSTATE A\n NEXT_STATE A\n  RCV_MSG 1,2 Int[index] $cam\n'
        self.assertEqual(fsm.parse_each(text.splitlines()), ('cam', 2, INT_META_INDEX))
        s = fsm.parse_settings(text.splitlines())['cam']
        self.assertEqual((s.check(''), s.check('12'), s.number, s.each), ('', '12', False, 'number'))
        self.assertEqual(self.parse(text)[0].transitions[0].rcv_msgs[0].tlvs, [])
        for bad in (text.replace('EACH cam', 'EACH other'), text.replace('Int[index]\nSTATE', 'Int\nSTATE'),
                    'STATE A\nEACH cam Int[index]\nSET cam ""'):
            with self.subTest(bad), self.assertRaises(ValueError):
                self.parse(bad)

    def test_the_same_as_another(self):
        text = ('SET camera 1\nSET with $camera # whose\nSTATE S\n NEXT_STATE S\n  RCV_MSG 1,1 Int[index] $with\n'
                '  SND_MSG 1,2 WHEN $with $camera\n  SND_MSG 1,3 WHEN NOT $with $camera\n')
        for values, want, n in (({}, [2], 1), ({'camera': '4'}, [2], 4), ({'camera': '4', 'with': '3'}, [3], 3)):
            with self.subTest(values):
                t = self.parse(text, values)[0].transitions[0]
                self.assertEqual([m.subtype for m in t.snd_msgs], want)
                self.assertEqual(int.from_bytes(t.rcv_msgs[0].tlvs[0].value, 'big'), n)
        s = fsm.parse_settings(text.splitlines())['with']
        self.assertEqual((s.value, s.like, s.check(''), s.check('2')), ('', 'camera', '', '2'))
        with self.assertRaises(ValueError):
            s.check('two')
        for bad in ('SET with $nobody', 'SET with $with'):
            with self.subTest(bad), self.assertRaises(ValueError):
                self.parse(bad + '\n' + text.split('\n', 2)[2])
        with self.assertRaises(ValueError):
            self.parse(text + '  SND_MSG 1,4 WHEN $with $nobody')

    def test_what_a_setting_can_be(self):
        s = fsm.parse_settings(['SET after 30  # Seconds', 'SET cause "" movement sound', 'SET area "" # "A"'])
        self.assertEqual((s['after'].number, s['after'].about, s['cause'].allowed),
                         (True, 'Seconds', ['', 'movement', 'sound']))
        for name, value in (('after', '-1'), ('after', ''), ('after', 'x'), ('cause', 'noise'), ('area', 'a"b')):
            with self.subTest(name + value), self.assertRaises(ValueError):
                s[name].check(value)
        self.assertEqual(s['area'].check('door'), 'door')


class Machine:
    """One of the camera's state machines, with a real router and timer."""
    FILE, ME, NAME = FILE, 5516, 'CameraControl'

    def setUp(self):
        self.port, self.procs = free_port(), {}
        self.run_('router', 'umm.router')
        self.assertTrue(wait_listening(self.port))
        self.run_('timer', 'umm.modules.timer', '--router', '127.0.0.1')
        self.control = self.run_('control', 'umm.modules.fsm', '--router', '127.0.0.1', '--type', str(self.ME),
                                 '--config', str(self.FILE))
        self.got, self.records, self.info = [], [], []
        self.agent = UMMAgent(host='127.0.0.1', port=self.port, process_name='Test')
        self.agent.connect()
        self.addCleanup(self.agent.disconnect)
        self.agent.register(mtype=5514, subtype=101, callback=self.on_record)
        self.agent.register(mtype=5514, subtype=102, callback=lambda m: self.got.append(
            f"stop {fields(m)[('Int', INT_META_INDEX)]}"))
        self.agent.register(mtype=self.ME, subtype=104, callback=lambda m: self.info.append(fields(m)))
        self.assertTrue(wait_until(lambda: self.state(), 10))
        self.ready()

    def ready(self):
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

    def ask(self, line=None):
        line = line or f'{self.ME},103'
        n = len(self.info)
        self.send(line)
        return self.info[-1] if wait_until(lambda: len(self.info) > n, 2) else None

    def state(self):
        f = self.ask()
        return f and f[('Char', CHAR_META_IDENTIFIER)]

    def doc(self):
        d = self.ask()[('JSON', 0)]
        return json.loads(d) if isinstance(d, str) else d

    def set(self, name, value):
        f = self.ask(f'{self.NAME},Set Char[name] "{name}" Char[value] "{value}"')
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


class ControlTest(Machine, unittest.TestCase):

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

    def test_it_had_started_already(self):
        """This started, or was turned on, while something was going on."""
        level = 'Observer,Level Int[index] 1 Char[cause] "sound" Char[area] "" Int[level] 80 Int[trigger] 60'
        self.set('cause', 'off')
        self.camera()
        self.send(level + ' Int[active] 1')
        self.assertEqual(self.got, [])
        self.set('cause', 'both')
        self.camera()
        self.send(level)                                  # loud, but not going on
        self.assertEqual((self.state(), self.got), ('RUNNING', []))
        self.send(level + ' Int[active] 1')
        self.assertEqual((self.state(), self.got), ('RECORDING', ['record 1']))
        self.assertEqual(self.records[0][('Char', META_CAUSE)], 'sound')
        self.ended()
        self.assertEqual(self.state(), 'FINISHING')

    def test_what_starts_it(self):
        """Whatever the observer reports: what counts is set there."""
        for about in ({'area': 'picture'}, {'area': 'the door'}, {'cause': 'sound', 'area': ''}):
            with self.subTest(about):
                self.camera()
                self.assertEqual(self.state(), 'RUNNING')
                self.started(**about)
                self.assertEqual(self.state(), 'RECORDING')
                self.camera('off')

    def test_off(self):
        self.set('cause', 'off')
        self.camera()
        self.started()
        self.started(cause='sound', area='sound')
        self.assertEqual((self.state(), self.got), ('RUNNING', []))
        for finishing in (False, True):
            with self.subTest(finishing=finishing):
                self.set('cause', 'both')
                self.got.clear()
                self.started()
                if finishing:
                    self.ended()
                self.set('cause', 'off')                  # ends the one going on
                self.assertTrue(wait_until(lambda: self.got == ['record 1', 'stop 1'], 2))
                self.camera()
                self.assertEqual(self.state(), 'RUNNING')

    def test_with_another_camera(self):
        self.set('camera', '2')
        self.set('with', '1')
        self.camera(n=2)
        self.started(n=2)                                 # its own no longer counts
        self.assertEqual((self.state(), self.got), ('RUNNING', []))
        self.started(area='door')
        self.assertEqual((self.state(), self.got), ('RECORDING', ['record 2']))
        f = self.records[0]                               # from when it started on camera 1
        self.assertEqual((f[('Char', META_CAUSE)], f.get(('Char', META_AREA), ''), f[('UTime', UTIME_META_START)]),
                         ('with camera 1', '', 1798000000))
        self.ended(n=2)
        self.assertEqual(self.state(), 'RECORDING')
        self.ended()
        self.assertTrue(wait_until(lambda: self.got[-1] == 'stop 2', 3))
        self.started()
        self.send('Observer,Lost Int[index] 1')           # so nobody could say it is over
        self.assertEqual(self.state(), 'FINISHING')
        self.assertTrue(wait_until(lambda: self.got == ['record 2', 'stop 2'] * 2, 3))
        self.assertEqual(self.state(), 'RUNNING')
        self.started()
        self.camera('off', n=2)
        self.assertEqual((self.state(), self.got[-1]), ('START', 'stop 2'))

    def test_always(self):
        self.camera()
        self.set('cause', 'always')
        self.assertEqual(self.state(), 'START')
        self.camera()
        self.assertEqual((self.state(), self.got), ('ALWAYS', ['record 1']))
        self.assertEqual(self.records[0][('Char', META_CAUSE)], 'always')
        self.started()
        self.ended()
        self.assertEqual((self.state(), self.got), ('ALWAYS', ['record 1']))
        self.camera()                                     # said again: the recorder may be new
        self.assertEqual((self.state(), self.got), ('ALWAYS', ['record 1'] * 2))
        self.send('Observer,Lost Int[index] 1')
        self.assertEqual((self.state(), self.got[-1]), ('START', 'stop 1'))
        self.send('Observer,Back Int[index] 1')
        self.assertEqual((self.state(), self.got[-1]), ('ALWAYS', 'record 1'))
        self.set('cause', 'both')
        self.assertTrue(wait_until(lambda: self.got[-1] == 'stop 1', 2))

    def test_settings(self):
        self.camera()
        self.started()
        doc = self.set('after', '0.3')                    # changes nothing that is going on
        self.assertEqual((self.state(), self.got), ('RECORDING', ['record 1']))
        self.assertEqual({s['name']: s['value'] for s in doc['settings']},
                         {'camera': '1', 'after': '0.3', 'cause': 'both', 'with': ''})
        self.assertIn('always', self.set('cause', 'movement')['note'])        # the observer's to say
        self.assertIn('no setting', self.set('area', 'door')['note'])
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
        self.send(f'{self.ME},4')
        self.assertEqual(self.control.wait(timeout=6), 0)
        self.assertEqual(self.got, [])

    def test_the_safety_timer_is_not_set_at_every_level(self):
        mt, st, _ = quiet('Timer,Request')
        asked = []
        self.agent.register(mtype=mt, subtype=st, callback=lambda m: asked.append(b'unheard' in m.tdata.value))
        self.camera()
        for turn in (1, 2):                                    # afresh each time it records
            self.started()
            for _ in range(6):
                self.send('Observer,Level Int[index] 1 Char[cause] "movement" Int[level] 50')
            self.assertEqual(self.state(), 'RECORDING')
            self.assertTrue(wait_until(lambda: asked.count(True) == turn, 3), asked)
            self.send('Observer,Ended Int[index] 1 Char[cause] "movement" Char[area] "picture" Int[active] 0')
            self.assertTrue(wait_until(lambda: self.state() == 'FINISHING', 3))
        self.assertEqual(asked.count(True), 2)

    def test_the_observer_falls_silent(self):
        self.camera()
        self.started()
        self.send('Observer,Level Int[index] 1 Char[cause] "movement" Int[level] 50')
        self.assertEqual(self.state(), 'RECORDING')
        self.send(f'{self.ME},901 Int[index] 1')               # what the timer sends a minute later
        self.assertTrue(wait_until(lambda: 'stop 1' in self.got, 3))
        self.assertEqual(self.state(), 'RUNNING')


class AlarmTest(Machine, unittest.TestCase):
    """media/camera/camera_alarm.fsm, with the test as observer and speaker."""
    FILE, ME, NAME = ROOT / 'media/camera/camera_alarm.fsm', 5519, 'CameraAlarm'

    def ready(self):
        self.agent.register(mtype=24, subtype=108, callback=lambda m: self.got.append(
            f"play {fields(m)[('Char', CHAR_META_FILENAME)]} x{fields(m)[('Int', INT_META_COUNT)]}"))
        self.agent.register(mtype=24, subtype=101, callback=lambda m: self.got.append(
            f"say {fields(m)[('Char', CHAR_META_TEXT)]}"))
        self.agent.register(mtype=24, subtype=103, callback=lambda m: self.got.append('silence'))
        self.assertEqual(self.set('cause', 'both')['note'], '')     # off until it is chosen
        self.set('again', '0.5')

    def test_every_camera(self):
        """With no camera chosen, each camera has a state, and a wait, of its own."""
        each = lambda: [(x['value'], x['state']) for x in self.doc()['each']]      # noqa: E731
        self.set('alarm', 'speech')
        self.set('again', '30')
        self.assertEqual(each(), [])
        self.started(n=2)
        self.started(n=2)                                 # it waits
        self.started(n=12, cause='sound', area='')        # that one does not
        self.assertEqual((self.state(), self.got), ('SOUNDED', ['say Movement on camera 2', 'say Sound on camera 12']))
        self.assertEqual(each(), [('2', 'SOUNDED'), ('12', 'SOUNDED')])
        self.send('CameraAlarm,TimeUp Int[index] 2')      # the timer's, for camera 2
        self.assertTrue(wait_until(lambda: each() == [('12', 'SOUNDED')], 2))
        self.set('alarm', 'both')                         # nothing it waits for: it goes on
        self.assertEqual(each(), [('12', 'SOUNDED')])
        self.set('alarm', 'speech')
        self.got.clear()
        self.set('camera', '2')                           # one only: the others end
        self.assertTrue(wait_until(lambda: self.got == ['silence'], 2))
        self.started(n=12)
        self.started(n=2)
        self.assertEqual((self.state(), self.got[1:]), ('SOUNDED', ['say Movement on camera 2']))
        self.assertNotIn('each', self.doc())
        self.assertIn('a number, or empty', self.set('camera', 'two')['note'])
        self.set('camera', '')
        self.assertEqual((self.state(), each()), ('READY', []))
        self.started(n=3)
        self.assertEqual(each(), [('3', 'SOUNDED')])
        self.set('cause', 'off')
        self.assertEqual(each(), [])

    def test_the_waits_end_by_themselves(self):
        for n in (1, 2):
            self.started(n=n)
        self.assertEqual(len(self.doc()['each']), 2)
        self.assertTrue(wait_until(lambda: not self.doc()['each'], 4))
        self.assertEqual(self.state(), 'READY')

    def test_it_sounds_and_then_waits(self):
        self.set('camera', '1')
        self.started(n=2)                                 # another camera's
        self.assertEqual((self.state(), self.got), ('READY', []))
        self.started()
        self.assertEqual((self.state(), self.got), ('SOUNDED', ['play alarm.wav x3']))
        self.started(cause='sound', area='')              # such as the alarm itself
        self.assertEqual(len(self.got), 1)
        self.assertTrue(wait_until(lambda: self.state() == 'READY', 3))
        self.started()
        self.assertTrue(wait_until(lambda: len(self.got) == 2, 2))

    def test_its_settings(self):
        self.set('sound', '/My Sounds/a bell.wav')
        self.set('times', '1')
        self.set('cause', 'sound')
        self.started()
        self.assertEqual((self.state(), self.got), ('READY', []))
        self.started(cause='sound', area='')
        self.assertEqual((self.state(), self.got), ('SOUNDED', ['play /My Sounds/a bell.wav x1']))

    def test_what_it_says(self):
        self.set('again', '0.1')
        def goes_off(cause, area):
            self.assertTrue(wait_until(lambda: self.state() == 'READY', 3))
            self.got.clear()
            self.started(cause=cause, area=area)
            self.state()                                  # its answer comes after what it sent
            return self.got
        self.set('alarm', 'speech')
        self.assertEqual(goes_off('movement', 'picture'), ['say Movement on camera 1'])
        self.assertEqual(goes_off('movement', 'front door'), ['say Movement on camera 1, front door'])
        self.assertEqual(goes_off('sound', 'sound'), ['say Sound on camera 1'])
        self.set('alarm', 'both')
        self.set('says', 'camera')
        self.assertEqual(goes_off('sound', 'sound'), ['play alarm.wav x3', 'say Camera 1'])
        self.assertIn('alarm can be', self.set('alarm', 'light')['note'])

    def test_off(self):
        self.started()
        self.assertEqual(self.state(), 'SOUNDED')
        self.set('cause', 'off')                          # silences it now
        self.assertTrue(wait_until(lambda: self.got[-1] == 'silence', 2))
        self.started()
        self.started(cause='sound', area='sound')
        self.assertEqual((self.state(), self.got), ('READY', ['play alarm.wav x3', 'silence']))
        self.set('cause', 'both')
        self.set('area', 'door')                          # that is for movement: any sound will do
        self.started()
        self.assertEqual(self.state(), 'READY')
        self.started(cause='sound', area='sound')
        self.assertEqual(self.state(), 'SOUNDED')

    def test_stopping_it_silences_it(self):
        self.started()
        self.assertEqual(self.state(), 'SOUNDED')
        self.control.terminate()
        self.assertEqual(self.control.wait(timeout=6), 0)
        self.assertTrue(wait_until(lambda: self.got[-1] == 'silence', 2))

    def test_its_sounds_come_with_umm(self):
        for name in ('alarm.wav', 'chime.wav'):
            with wave.open(str(ROOT / 'sounds' / name)) as w:
                self.assertLess(w.getnframes() / w.getframerate(), 3)


class NotifyTest(Machine, unittest.TestCase):
    """media/camera/camera_notify.fsm, with the test as observer and notify agent."""
    FILE, ME, NAME = ROOT / 'media/camera/camera_notify.fsm', 5520, 'CameraNotify'

    def ready(self):
        def told(m):
            f = fields(m)
            self.got.append(tuple(f[('Char', k)] for k in (CHAR_META_TO, CHAR_META_SUBJECT, CHAR_META_TEXT)))
        self.agent.register(mtype=22, subtype=101, callback=told)

    WHEN = time.strftime('at %H:%M on %d %B', time.localtime(1798000000))      # the 23rd

    def test_it_tells_them_and_then_waits(self):
        self.started()                                    # off until it is chosen
        self.assertEqual((self.state(), self.got), ('READY', []))
        self.set('cause', 'both')
        self.set('who', 'anna, phil')
        self.set('again', '0.5')
        self.started(area='front door')
        self.assertEqual((self.state(), self.got), ('TOLD', [
            ('anna, phil', 'Movement on camera 1', f'Movement on camera 1, front door, {self.WHEN}')]))
        self.started(cause='sound', area='sound')
        self.assertEqual(len(self.got), 1)
        self.assertTrue(wait_until(lambda: self.state() == 'READY', 3))
        self.started(cause='sound', area='sound')
        self.assertEqual((self.state(), self.got[1:]), ('TOLD', [
            ('anna, phil', 'Sound on camera 1', f'Sound on camera 1, {self.WHEN}')]))
        self.assertTrue(wait_until(lambda: self.state() == 'READY', 3))
        self.started()
        self.state()
        self.assertEqual(self.got[2][2], f'Movement on camera 1, {self.WHEN}')

    def test_off(self):
        self.set('cause', 'movement')
        self.started(cause='sound', area='sound')
        self.assertEqual(self.state(), 'READY')
        self.started()
        self.assertEqual(self.state(), 'TOLD')
        self.set('cause', 'off')
        self.assertEqual(self.state(), 'READY')
        self.started()
        self.assertEqual((self.state(), len(self.got)), ('READY', 1))

    def test_every_camera(self):
        self.set('cause', 'both')
        for n in (1, 2, 1, 2):
            self.started(n=n)
        self.state()
        self.assertEqual([g[1] for g in self.got], ['Movement on camera 1', 'Movement on camera 2'])


class DownTest(Machine, unittest.TestCase):
    """media/camera/camera_down.fsm, with the test as observer, notify agent and speaker."""
    FILE, ME, NAME = ROOT / 'media/camera/camera_down.fsm', 5521, 'CameraDown'
    T1, T2 = (time.strftime('%H:%M on %d %B', time.localtime(t)) for t in (1798000000, 1798000600))

    def ready(self):
        self.agent.register(mtype=22, subtype=101, callback=lambda m: self.got.append(
            'tell ' + ' | '.join(fields(m)[('Char', k)] for k in (CHAR_META_TO, CHAR_META_SUBJECT, CHAR_META_TEXT))))
        self.agent.register(mtype=24, subtype=108, callback=lambda m: self.got.append('play'))
        self.agent.register(mtype=24, subtype=101, callback=lambda m: self.got.append(
            f"say {fields(m)[('Char', CHAR_META_TEXT)]}"))
        self.agent.register(mtype=25, subtype=101, callback=lambda m: self.got.append(
            f"window {fields(m)[('Char', CHAR_META_TEXT)]}"))
        self.set('wait', '0.4')

    def lost(self, n=3):
        self.send(f'Observer,Lost Int[index] {n} UTime[start] 1798000000 Char[why] "it was unplugged"')

    def back(self, n=3):
        self.send(f'Observer,Back Int[index] {n} UTime[start] 1798000600')

    def test_a_message_and_another_when_it_is_back(self):
        self.lost()                                       # off until it is chosen
        time.sleep(0.7)
        self.assertEqual((self.state(), self.got), ('UP', []))
        self.set('tell', 'message')
        self.set('who', 'phil')
        self.lost()
        self.assertEqual((self.state(), self.got), ('WAITING', []))
        self.assertTrue(wait_until(lambda: self.got, 3))
        self.assertEqual(self.got, ['tell phil | Camera 3 has stopped working | Camera 3 has not been working since '
                                    f'{self.T1}: it was unplugged'])
        self.assertEqual(self.state(), 'DOWN')
        self.lost()                                       # once is enough
        self.back()
        self.assertEqual((self.state(), len(self.got)), ('UP', 2))
        self.assertEqual(self.got[1], 'tell phil | Camera 3 is working again | Camera 3 is working again, since '
                                      + self.T2)

    def test_a_window(self):
        self.set('window', 'on')                          # by itself
        self.lost()
        self.assertTrue(wait_until(lambda: self.got, 3))
        said = f'window Camera 3 has stopped working. It has not been working since {self.T1}: it was unplugged'
        self.assertEqual(self.got, [said])
        self.back()                                       # and no window for that
        self.assertEqual((self.state(), len(self.got)), ('UP', 1))
        self.set('tell', 'message')                       # with a message
        self.lost()
        self.assertTrue(wait_until(lambda: len(self.got) == 3, 3))
        self.assertEqual({g.split()[0] for g in self.got[1:]}, {'window', 'tell'})
        self.set('tell', 'off')                           # all off while it is down
        self.set('window', 'off')
        self.back()
        self.assertEqual((self.state(), len(self.got)), ('UP', 3))

    def test_back_in_time_says_nothing(self):
        self.set('tell', 'both')
        self.lost()
        self.back()
        time.sleep(0.8)
        self.assertEqual((self.state(), self.got), ('UP', []))

    def test_an_alarm_each_camera(self):
        self.set('tell', 'alarm')
        self.set('alarm', 'both')
        self.lost(3)
        self.lost(12)
        self.back(12)
        self.assertTrue(wait_until(lambda: len(self.got) == 2, 3))
        self.assertEqual(self.got, ['play', 'say Camera 3 has stopped working'])
        self.assertEqual([(x['value'], x['state']) for x in self.doc()['each']], [('3', 'DOWN')])
        self.back()
        self.state()
        self.assertEqual(self.got[2:], ['say Camera 3 is working again'])


class OtherDownTest(Machine, unittest.TestCase):
    """media/camera/other_down.fsm, with the test as the bridge, notify agent and speaker."""
    FILE, ME, NAME = ROOT / 'media/camera/other_down.fsm', 5524, 'OtherDown'
    ready = DownTest.ready
    T1, T2 = DownTest.T1, DownTest.T2
    LOST = 'SurveillanceBridge,LinkLost UTime[start] 1798000000 Char[text] "the connection to mini:5300 was lost"'
    BACK = 'SurveillanceBridge,LinkBack UTime[start] 1798000600'

    def test_a_message_and_another_when_it_is_back(self):
        self.send(self.LOST)                              # off until it is chosen
        self.assertEqual((self.state(), self.got), ('UP', []))
        self.set('tell', 'message')
        self.send(self.LOST)
        self.assertEqual((self.state(), self.got), ('WAITING', []))
        self.send(self.LOST)                              # the bridge says it again and again
        self.assertTrue(wait_until(lambda: self.got, 3))
        self.send(self.LOST)
        self.assertEqual((self.state(), len(self.got)), ('DOWN', 1))
        self.assertIn(f'since {self.T1}: the connection to mini:5300 was lost.', self.got[0])
        self.send(self.BACK)
        self.assertEqual((self.state(), len(self.got)), ('UP', 2))
        self.assertIn(f'answering again, since {self.T2}', self.got[1])

    def test_a_window(self):
        self.set('window', 'on')
        self.send(self.LOST)
        self.assertTrue(wait_until(lambda: self.got, 3))
        self.assertTrue(self.got[0].startswith('window The other surveillance computer has stopped answering.'))
        self.send(self.BACK)
        self.assertEqual((self.state(), len(self.got)), ('UP', 1))

    def test_a_restart_says_nothing(self):
        self.set('tell', 'both')
        self.send(self.LOST)
        self.send(self.BACK)
        time.sleep(0.8)
        self.assertEqual((self.state(), self.got), ('UP', []))


if __name__ == '__main__':
    unittest.main()
