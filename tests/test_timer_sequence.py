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


class DailySequenceTest(unittest.TestCase):
    """The next day's round starts at the same clock time, however long the
    sequence took, and Int(count) counts days."""

    def entry(self, start, count=0):
        from umm.modules.timer import TimerEntry, TimerStep
        steps = [TimerStep(20, n, b'', gap=g) for n, g in ((1, 60.0), (2, 300.0), (3, 0.0))]
        return TimerEntry(ref=1, next_fire=start, count=count, steps=steps, days=1,
                          anchor=start)

    def test_next_round_is_the_same_time_tomorrow(self):
        import datetime
        from umm.modules.timer import _advance
        start = datetime.datetime(2026, 12, 5, 7, 0).timestamp()
        e = self.entry(start, count=2)
        due = []
        for _ in range(6):
            due.append(e.next_fire)
            now = e.next_fire + 0.01
            if not _advance(e, now):
                break
        day = lambda t: datetime.datetime.fromtimestamp(t).strftime('%d %H:%M:%S')
        self.assertEqual([day(t) for t in due],
                         ['05 07:00:00', '05 07:01:00', '05 07:06:00',
                          '06 07:00:00', '06 07:01:00', '06 07:06:00'])
        self.assertEqual(len(due), 6)               # two days, then done


class CalendarTest(unittest.TestCase):
    """Int[days], Int[weeks], Int[months], Int[years]: N on by the clock, each
    counted from the first date."""

    def run_on(self, when, unit, n, rounds, now=None):
        import datetime
        from umm.modules.timer import _next_on_calendar
        anchor = datetime.datetime(*when).timestamp()
        t, k, out = anchor, 0, []
        now = anchor if now is None else datetime.datetime(*now).timestamp()
        for _ in range(rounds):
            t, k = _next_on_calendar(anchor, unit, n, k, now)
            out.append(datetime.datetime.fromtimestamp(t).strftime('%Y-%m-%d %H:%M'))
            now = t
        return out

    def test_months_keep_the_31st(self):
        self.assertEqual(self.run_on((2027, 1, 31, 7, 0), 'months', 1, 4),
                         ['2027-02-28 07:00', '2027-03-31 07:00',
                          '2027-04-30 07:00', '2027-05-31 07:00'])

    def test_years_from_the_29th_of_february(self):
        self.assertEqual(self.run_on((2028, 2, 29, 9, 30), 'years', 1, 4),
                         ['2029-02-28 09:30', '2030-02-28 09:30',
                          '2031-02-28 09:30', '2032-02-29 09:30'])

    def test_weeks_and_every_other_day(self):
        self.assertEqual(self.run_on((2026, 12, 1, 7, 0), 'weeks', 2, 2),
                         ['2026-12-15 07:00', '2026-12-29 07:00'])
        self.assertEqual(self.run_on((2026, 12, 30, 22, 0), 'days', 2, 2),
                         ['2027-01-01 22:00', '2027-01-03 22:00'])

    def test_a_past_anchor_moves_to_the_first_after_now(self):
        # sent on the 10th at 08:00 for "07:00 on the 1st, monthly": the next is 1 January
        self.assertEqual(self.run_on((2026, 12, 1, 7, 0), 'months', 1, 1,
                                     now=(2026, 12, 10, 8, 0)), ['2027-01-01 07:00'])
        # daily, sent at 06:00 for 07:00 two days ago: today at 07:00
        self.assertEqual(self.run_on((2026, 12, 8, 7, 0), 'days', 1, 1,
                                     now=(2026, 12, 10, 6, 0)), ['2026-12-10 07:00'])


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

    # -- a start in the past, and UTime[next-period] -----------------------------

    def test_a_past_start_fires_now(self):
        self.request(f'UTime[start] {time.time() - 3600:.3f} Msg{{20,1}}')
        self.assertTimes(self.collect(0.5), [(1, 0.0)])

    def test_a_past_start_with_a_period_moves_on_by_whole_periods(self):
        # anchored 10.3 s ago, every 0.5 s: the next is 0.2 s from now, not now
        self.request(f'UTime[start] {time.time() - 10.3:.3f} UTime[next-period] 0.5 '
                     f'Int 2 Msg{{20,1}}')
        self.assertTimes(self.collect(1.0), [(1, 0.2), (1, 0.7)])

    def test_next_period_is_start_to_start_in_a_sequence(self):
        self.request('UTime[next-period] 0.5 Int 2 Msg{20,1} UTime 0.1 Msg{20,2}')
        self.assertTimes(self.collect(0.9), [(1, 0.0), (2, 0.1), (1, 0.5), (2, 0.6)])

    def test_next_period_shorter_than_the_sequence(self):
        self.request('UTime[next-period] 0.1 Msg{20,1} UTime 0.2 Msg{20,2}')
        time.sleep(0.4)
        self.assertEqual(self.got, [])
        self.assertIn('not longer', self.errors[0])

    def test_one_calendar_unit_and_one_period(self):
        for fields in ('UTime[start] 07:00 Int[days] 1 UTime[next-period] 60 Msg{20,1}',
                       'UTime[start] 07:00 Int[days] 1 Int[weeks] 1 Msg{20,1}'):
            self.errors.clear()
            self.request(fields)
            time.sleep(0.3)
            self.assertEqual(len(self.errors), 1, fields)

    # -- the same request twice ---------------------------------------------------

    def test_the_same_fixed_request_twice_is_one_timer(self):
        at = time.time() + 0.3
        line = f'UTime[start] {at:.3f} UTime[next-period] 0.3 Int 2 Msg{{20,1}} UTime 0.1 Msg{{20,2}}'
        self.request(line)
        self.request(line)                          # a second rule sending it, say
        self.assertTimes(self.collect(1.0), [(1, 0.3), (2, 0.4), (1, 0.6), (2, 0.7)])
        self.assertEqual(len(self.refs), 2)         # both confirmed ...
        self.assertEqual(self.refs[0], self.refs[1])  # ... as the one timer

    def test_the_same_relative_request_twice_is_two_timers(self):
        self.request('UTime[start] 0.2 Msg{20,1}')
        self.request('UTime[start] 0.2 Msg{20,1}')
        self.assertTimes(self.collect(0.6), [(1, 0.2), (1, 0.2)])
        self.assertNotEqual(self.refs[0], self.refs[1])

    def test_the_same_request_again_once_the_first_has_finished(self):
        # what a relay rule does: the round ends, and the same request comes back
        at = time.time() - 10.0
        line = f'UTime[start] {at:.3f} UTime[next-period] 0.5 Int 1 Msg{{20,1}}'
        self.request(line)
        time.sleep(0.6)                             # it has fired, and is done
        self.got.clear()
        self.request(line)                          # the next period on
        seen = self.collect(0.7)
        self.assertEqual([s for s, _ in seen], [1], seen)
        self.assertNotEqual(self.refs[0], self.refs[1])

    def test_sent_again_just_after_its_round_goes_to_the_next(self):
        # a relay rule sends the request back as its message arrives: within
        # the two seconds' grace, but that round has been sent, so the next
        at = time.time() + 0.2
        line = f'UTime[start] {at:.3f} UTime[next-period] 0.5 Int 1 Msg{{20,1}}'
        self.request(line)
        time.sleep(0.3)
        self.got.clear()
        sent_at = time.time()
        self.request(line)
        seen = self.collect(0.8)
        self.assertEqual([s for s, _ in seen], [1], seen)
        self.assertAlmostEqual(seen[0][1], at + 0.5 - sent_at, delta=TOL)

    def test_a_one_shot_sent_again_after_its_time_is_not_sent_twice(self):
        at = time.time() + 0.2
        line = f'UTime[start] {at:.3f} Msg{{20,1}}'
        self.request(line)
        time.sleep(0.4)
        self.request(line)
        time.sleep(0.3)
        self.assertEqual(len(self.got), 1)
        self.assertIn('sent already', self.errors[0])

    # -- every day at the same time (Int[days]) --------------------------------

    def test_days_fires_at_its_start_and_is_confirmed(self):
        self.request('UTime[start] 0.3 Int[days] 1 Msg{20,1}')
        self.assertTimes(self.collect(0.8), [(1, 0.3)])          # the next one is tomorrow
        self.assertEqual(len(self.refs), 1)
        self.assertEqual(self.errors, [])
        send_cancel = send.parse_message(f'Timer,Cancel Int {self.refs[0]}')
        self.agent.send(mtype=send_cancel[0], subtype=send_cancel[1], tlvs=send_cancel[2])

    def test_days_needs_a_start_and_the_gaps(self):
        self.request('Int[days] 1 Msg{20,1}')
        self.request('UTime[start] 1 Int[days] 1 Msg{20,1} Msg{20,2}')
        time.sleep(0.5)
        self.assertEqual(len(self.errors), 2, self.errors)
        self.assertIn('UTime[start]', self.errors[0])
        self.assertIn('No time after message 1', self.errors[1])

    def test_days_runs_a_sequence_once_a_day(self):
        # an alarm: a sound, words, more words; then nothing until tomorrow
        self.request('UTime[start] 0.3 Int[days] 1 Msg{20,1} UTime 0.2 Msg{20,2} '
                     'UTime 0.3 Msg{20,3}')
        self.assertTimes(self.collect(1.5), [(1, 0.3), (2, 0.5), (3, 0.8)])
        self.assertEqual(self.errors, [])
        c = send.parse_message(f'Timer,Cancel Int {self.refs[0]}')
        self.agent.send(mtype=c[0], subtype=c[1], tlvs=c[2])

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

    # -- named timers --------------------------------------------------------

    def cancel(self, fields):
        self.agent.send(mtype=2, subtype=102, tlvs=send.parse_message('Timer,Cancel ' + fields)[2])

    def test_the_same_name_again_starts_the_time_again(self):
        self.request('Char[name] "a" UTime 0.5 Int 1 Msg{20,1}')
        time.sleep(0.3)
        self.request('Char[name] "a" UTime 0.5 Int 1 Msg{20,2}')     # t0 is now this one's
        self.assertTimes(self.collect(0.9), [(2, 0.5)])

    def test_two_names_are_two_timers(self):
        self.request('Char[name] "a" UTime 0.3 Int 1 Msg{20,1}')
        self.request('Char[name] "b" UTime 0.3 Int 1 Msg{20,2}')
        self.assertEqual(sorted(s for s, _ in self.collect(0.6)), [1, 2])

    def test_the_same_fixed_start_under_two_names_is_two_timers(self):
        at = time.time() + 0.5
        self.request(f'Char[name] "a" UTime[start] {at} Int 1 Msg{{20,1}}')
        self.request(f'Char[name] "b" UTime[start] {at} Int 1 Msg{{20,1}}')
        self.assertEqual([s for s, _ in self.collect(0.9)], [1, 1])

    def test_cancel_by_name(self):
        self.request('Char[name] "a" UTime 0.1 Int 0 Msg{20,1}')
        self.request('Char[name] "b" UTime 0.4 Int 1 Msg{20,2}')
        time.sleep(0.25)
        self.cancel('Char[name] "a"')
        time.sleep(0.1)
        n = sum(s == 1 for s, _ in self.got)
        self.assertGreater(n, 0)
        time.sleep(0.4)
        self.assertEqual(sum(s == 1 for s, _ in self.got), n)
        self.assertEqual(sum(s == 2 for s, _ in self.got), 1)         # b was left alone
        self.assertEqual(self.errors, [])

    def test_cancelling_a_name_that_is_not_running_is_not_an_error(self):
        self.cancel('Char[name] "nobody"')
        time.sleep(0.4)
        self.assertEqual(self.errors, [])

    def test_a_name_that_has_gone_off_can_be_used_again(self):
        self.request('Char[name] "a" UTime 0.2 Int 1 Msg{20,1}')
        time.sleep(0.4)
        self.request('Char[name] "a" UTime 0.2 Int 1 Msg{20,2}')
        self.assertEqual([s for s, _ in self.collect(0.4)], [1, 2])

    def test_a_bad_request_leaves_the_running_one(self):
        self.request('Char[name] "a" UTime 0.5 Int 1 Msg{20,1}')
        time.sleep(0.1)
        self.request('Char[name] "a" Int 1 Msg{20,2}')                # no time
        time.sleep(0.7)
        self.assertEqual([s for s, _ in self.got], [1])
        self.assertEqual(len(self.errors), 1)

    def test_an_empty_name(self):
        self.refused('Char[name] "" UTime 0.1 Int 1 Msg{20,1}', 'Char[name] is 1 to')

    def test_a_char_with_no_name_field_is_ignored_as_before(self):
        self.request('Char "a" UTime 0.3 Int 1 Msg{20,1}')
        self.request('Char "a" UTime 0.3 Int 1 Msg{20,2}')
        self.assertEqual(sorted(s for s, _ in self.collect(0.6)), [1, 2])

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
