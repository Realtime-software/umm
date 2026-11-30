"""
The timer: a start delay (UTime[start]), sequences of messages (several Msg
fields, each followed by its gap), and timing that does not drift.  The
requests are written as the send tool takes them, braces and all.

    python3 -m unittest tests.test_timer_sequence -v
"""

from __future__ import annotations

import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.agent import UMMAgent                       # noqa: E402
from umm.core.tlv import decode_all                  # noqa: E402
from umm.tools import send                           # noqa: E402
from router_procs import free_port                   # noqa: E402
from test_ruby_agent import wait_listening           # noqa: E402

TOL = 0.06          # seconds either way for one edge


class TimerSequenceTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.port = free_port()
        cls.procs = [subprocess.Popen(
            [sys.executable, '-m', 'umm.router', '--port', str(cls.port)], cwd=ROOT,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)]
        assert wait_listening(cls.port), "router did not start"
        cls.procs.append(subprocess.Popen(
            [sys.executable, '-m', 'umm.modules.timer', '--router', '127.0.0.1',
             '--port', str(cls.port)], cwd=ROOT,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        cls.got, cls.errors, cls.refs = [], [], []
        cls.agent = UMMAgent(host='127.0.0.1', port=cls.port, process_name='TimerSeqTest')
        cls.agent.connect()
        for sub in range(1, 4):
            cls.agent.register(mtype=20, subtype=sub, callback=lambda m: cls.got.append(
                (m.subtype, time.monotonic())))
        cls.agent.register(mtype=2, subtype=104, channel=0, callback=lambda m: cls.errors.append(
            decode_all(m.tdata.value)[0].value.rstrip(b'\0').decode()))
        cls.agent.register(mtype=2, subtype=103, channel=0, callback=lambda m: cls.refs.append(
            int.from_bytes(decode_all(m.tdata.value)[0].value, 'big', signed=True)))
        time.sleep(1.5)                       # the timer attached

    @classmethod
    def tearDownClass(cls):
        cls.agent.disconnect()
        for p in cls.procs:
            p.terminate()
            p.wait(timeout=5)

    def setUp(self):
        self.got.clear()
        self.errors.clear()
        self.refs.clear()

    def request(self, fields):
        mtype, subtype, tlvs = send.parse_message('Timer,Request ' + fields)
        self.t0 = time.monotonic()
        self.agent.send(mtype=mtype, subtype=subtype, tlvs=tlvs)

    def collect(self, seconds):
        time.sleep(seconds)
        return [(sub, round(t - self.t0, 3)) for sub, t in self.got]

    def assertTimes(self, seen, want):
        self.assertEqual([s for s, _ in seen], [s for s, _ in want], seen)
        for (_, t), (_, w) in zip(seen, want):
            self.assertAlmostEqual(t, w, delta=TOL, msg=seen)

    # -- one message, as before ----------------------------------------------

    def test_one_message_repeats_without_drift(self):
        self.request('UTime 0.1 Int 10 Msg{20,1 Int 1}')
        seen = self.collect(1.5)
        self.assertTimes(seen, [(1, 0.1 * n) for n in range(1, 11)])
        # nine intervals from the first to the last, however late each send was
        self.assertAlmostEqual(seen[-1][1] - seen[0][1], 0.9, delta=0.03, msg=seen)

    def test_old_arrow_form_still_works(self):
        self.request('UTime 0.2 Int 2 -> 20,1 Int 1')
        self.assertTimes(self.collect(0.8), [(1, 0.2), (1, 0.4)])

    def test_start_delay_then_interval(self):
        self.request('UTime[start] 0.5 UTime 0.2 Int 3 Msg{20,1}')
        self.assertTimes(self.collect(1.3), [(1, 0.5), (1, 0.7), (1, 0.9)])

    # -- every day at the same time (Int[days]) --------------------------------

    def test_days_fires_at_its_start_and_is_confirmed(self):
        self.request('UTime[start] 0.3 Int[days] 1 Msg{20,1}')
        self.assertTimes(self.collect(0.8), [(1, 0.3)])          # the next one is tomorrow
        self.assertEqual(len(self.refs), 1)
        self.assertEqual(self.errors, [])
        send_cancel = send.parse_message(f'Timer,Cancel Int {self.refs[0]}')
        self.agent.send(mtype=send_cancel[0], subtype=send_cancel[1], tlvs=send_cancel[2])

    def test_days_needs_a_start_and_one_message(self):
        self.request('Int[days] 1 Msg{20,1}')
        self.request('UTime[start] 1 Int[days] 1 Msg{20,1} Msg{20,2}')
        time.sleep(0.5)
        self.assertEqual(len(self.errors), 2, self.errors)
        self.assertIn('UTime[start]', self.errors[0])
        self.assertIn('one Msg', self.errors[1])

    # -- sequences -----------------------------------------------------------

    def test_sequence_with_its_own_gaps(self):
        self.request('Int 2 Msg{20,1 Int 1} UTime 0.15 Msg{20,2 Int 2} UTime 0.3')
        self.assertTimes(self.collect(1.2), [(1, 0), (2, 0.15), (1, 0.45), (2, 0.6)])

    def test_sequence_with_the_interval_as_every_gap(self):
        self.request('UTime 0.2 Int 1 Msg{20,1} Msg{20,2} Msg{20,3}')
        self.assertTimes(self.collect(1.0), [(1, 0), (2, 0.2), (3, 0.4)])

    def test_sequence_with_a_start_delay(self):
        self.request('UTime[start] 0.3 Int 1 Msg{20,1} UTime 0.2 Msg{20,2}')
        self.assertTimes(self.collect(0.9), [(1, 0.3), (2, 0.5)])

    def test_cancel_stops_a_sequence(self):
        self.request('Int 0 Msg{20,1} UTime 0.1 Msg{20,2} UTime 0.1')
        time.sleep(0.35)
        self.assertEqual(len(self.refs), 1)
        self.agent.send(mtype=2, subtype=102, tlvs=send.parse_message(
            f'2,102 Int {self.refs[0]}')[2])
        time.sleep(0.2)
        n = len(self.got)
        self.assertGreaterEqual(n, 3)
        time.sleep(0.4)
        self.assertEqual(len(self.got), n)

    # -- refused -------------------------------------------------------------

    def refused(self, fields, text):
        self.request(fields)
        time.sleep(0.5)
        self.assertEqual(self.got, [])
        self.assertEqual(len(self.errors), 1, self.errors)
        self.assertIn(text, self.errors[0])

    def test_a_gap_missing_between_messages(self):
        self.refused('Int 0 Msg{20,1} Msg{20,2} UTime 1', 'No time after message 1 of 2')

    def test_no_gap_after_the_last_message_of_a_repeating_sequence(self):
        self.refused('Int 0 Msg{20,1} UTime 1 Msg{20,2}', 'No time after the last message')

    def test_two_times_after_one_message(self):
        self.refused('Int 1 Msg{20,1} UTime 1 UTime 2 Msg{20,2}', 'Two times after one Msg')

    def test_repeating_with_no_time(self):
        self.refused('UTime[start] 0.1 Int 0 Msg{20,1}', 'needs a time greater than 0')


if __name__ == '__main__':
    unittest.main()
