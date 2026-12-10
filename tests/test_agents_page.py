"""
tests/test_agents_page.py - the console's agents page and what it needs

Times on the clock in UTime ("21:00", "tomorrow 21:00"), the timer's daily
repeat keeping to the clock when the clocks change, capability fields for
forms (and old agents reading new capabilities), and the console server
taking messages as the send tool writes them.
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from umm.types.builtin import UTimeType  # noqa: E402
from umm.capability import AgentCapability, TIMER_CAPABILITY  # noqa: E402
from umm.modules.timer import _next_on_calendar  # noqa: E402


def _next_day(due, days, now):
    """The first of due + days, due + 2 * days ... that is after now."""
    return _next_on_calendar(due, 'days', days, 0, now)[0]


class ClockTimeTest(unittest.TestCase):
    u = UTimeType()

    def at(self, text):
        return datetime.datetime.fromtimestamp(self.u.from_text(text))

    def test_seconds_stay_seconds(self):
        self.assertEqual(self.u.from_text('5'), 5.0)
        self.assertEqual(self.u.from_text('0.5s'), 0.5)

    def test_a_time_of_day_is_the_next_time_the_clock_shows_it(self):
        now = datetime.datetime.now()
        soon = (now + datetime.timedelta(minutes=2)).strftime('%H:%M')
        gone = (now - datetime.timedelta(minutes=2)).strftime('%H:%M')
        self.assertLess(self.at(soon) - now, datetime.timedelta(minutes=3))
        self.assertGreater(self.at(gone) - now, datetime.timedelta(hours=23))

    def test_today_tomorrow_and_dates(self):
        today = datetime.date.today()
        self.assertEqual(self.at('today 21:00:30'),
                         datetime.datetime.combine(today, datetime.time(21, 0, 30)))
        self.assertEqual(self.at('tomorrow 21:00').date(), today + datetime.timedelta(days=1))
        self.assertEqual(self.at('2026-12-01 21:00'), datetime.datetime(2026, 12, 1, 21, 0))
        self.assertEqual(self.at('2026-12-01T21:00:00'), datetime.datetime(2026, 12, 1, 21, 0))

    def test_not_a_time(self):
        for bad in ('25:00', '21:xx', 'tomorrow'):
            with self.assertRaises(ValueError, msg=bad):
                self.u.from_text(bad)


class NextDayTest(unittest.TestCase):

    def setUp(self):
        self.tz = os.environ.get('TZ')
        os.environ['TZ'] = 'Europe/London'
        time.tzset()

    def tearDown(self):
        if self.tz is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = self.tz
        time.tzset()

    def test_the_clocks_going_forward_do_not_move_it(self):
        # British Summer Time starts at 01:00 on 29 March 2026: that day is 23 hours
        due = datetime.datetime(2026, 3, 28, 21, 0).timestamp()
        nxt = _next_day(due, 1, due)
        self.assertEqual(datetime.datetime.fromtimestamp(nxt), datetime.datetime(2026, 3, 29, 21, 0))
        self.assertEqual(nxt - due, 23 * 3600)

    def test_it_never_falls_in_the_past(self):
        due = datetime.datetime(2026, 11, 1, 21, 0).timestamp()
        now = datetime.datetime(2026, 11, 5, 22, 0).timestamp()
        self.assertEqual(datetime.datetime.fromtimestamp(_next_day(due, 1, now)),
                         datetime.datetime(2026, 11, 6, 21, 0))
        self.assertEqual(datetime.datetime.fromtimestamp(_next_day(due, 7, now)),
                         datetime.datetime(2026, 11, 8, 21, 0))


class CapabilityFieldTest(unittest.TestCase):

    def test_form_fields_survive_json(self):
        cap = AgentCapability.from_json(TIMER_CAPABILITY.to_json())
        days = [t for t in cap.subtypes[0].input_tlvs if t.meta == 14]
        self.assertEqual(len(days), 1)
        self.assertEqual(days[0].minimum, 1)

    def test_fields_this_version_does_not_know_are_ignored(self):
        d = json.loads(TIMER_CAPABILITY.to_json())
        d['from_the_future'] = 1
        d['subtypes'][0]['also_new'] = 2
        d['subtypes'][0]['input_tlvs'][0]['newer_still'] = 3
        self.assertEqual(AgentCapability.from_json(json.dumps(d)).what, 'Timer')

    def test_radio_agents_describe_themselves(self):
        from examples.radio.common import capability
        clip = capability('clipper', 5502)
        req = clip.subtypes[0]
        self.assertEqual([t.meta for t in req.input_tlvs], [4, 1107, 1108, 1109, 1110])
        self.assertEqual(capability('player', 5503, 'http://localhost:8900/').instance,
                         'http://localhost:8900/')


class SendTextTest(unittest.TestCase):
    """The agents page sends messages as lines, parsed by the console server."""

    @classmethod
    def setUpClass(cls):
        try:
            import websockets  # noqa: F401
        except ImportError:
            raise unittest.SkipTest('the console server needs websockets')
        sys.path.insert(0, str(ROOT / 'umm_gui'))
        import server
        cls.parse = staticmethod(server.parse_message_line)

    def test_names_metas_clock_times_and_inner_messages(self):
        mtype, subtype, channel, tlvs = self.parse(
            'Timer,Request UTime[start] 21:00 Int[days] 1 '
            'Msg{Relay,RelayRequest Msg{5001,101} Msg{5100,101}}')
        self.assertEqual((mtype, subtype, channel), (2, 101, 1))
        self.assertEqual([(t.type_id, t.meta) for t in tlvs], [(9, 1), (2, 14), (11, 0)])

    def test_an_examples_field_names(self):
        _, _, _, tlvs = self.parse('Clip,ClipRequest Int[index] 7 Char[word] "Australia"')
        self.assertEqual([t.meta for t in tlvs], [4, 1107])

    def test_mistakes_are_refused_not_sent_half_right(self):
        with self.assertRaises(ValueError):
            self.parse('Clip,ClipRequest Char[nope] "x"')
        with self.assertRaises(ValueError):
            self.parse('Nonsense,1')


class PagesTest(unittest.TestCase):

    def test_every_panel_registers_itself(self):
        for js in (ROOT / 'umm_gui' / 'panels').glob('*.js'):
            self.assertIn('UMM.panel(', js.read_text(encoding='utf-8'), js.name)

    def test_a_tab_playing_sound_goes_on_playing_out_of_sight(self):
        # the radio player's tab: switching agents keeps it (and its
        # messages), shows it again as it was, and tells the Manager
        page = (ROOT / 'umm_gui' / 'agents.html').read_text(encoding='utf-8')
        for part in ('function keepPlaying(', 'function takeBack(', 'if (takeBack(agent, el)) return;',
                     'id="bgbar"', "d.umm === 'stop-playing'", "{umm: 'playing', names}"):
            self.assertIn(part, page)
        mgr = (ROOT / 'umm_manager' / 'index.html').read_text(encoding='utf-8')
        self.assertIn('id="hplay"', mgr)
        self.assertIn("framePost({umm: 'stop-playing'})", mgr)

    def test_the_console_links_to_the_agents_page(self):
        self.assertIn('href="/agents"', (ROOT / 'umm_gui' / 'gui.html').read_text(encoding='utf-8'))


class ConfsAndKeptCapabilitiesTest(unittest.TestCase):
    """The console reads the confs runumm uses (UMM_CONFIG, UMM_LOCAL_CONF):
    which agents could run, for the "Not running" line and the Manager's
    embedded tab; and keeps each mtype's capability in .pids/caps."""

    @classmethod
    def setUpClass(cls):
        try:
            import websockets  # noqa: F401
        except ImportError:
            raise unittest.SkipTest('the console server needs websockets')
        sys.path.insert(0, str(ROOT / 'umm_gui'))
        import server
        cls.server = server

    def setUp(self):
        import tempfile, shutil
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        (self.d / 'umm.conf').write_text(
            "[settings]\nport = 5398\n\n"
            "[agent.router]\nmodule = umm.router\n\n"
            "[agent.gui]\nmodule = umm_gui.server\ntype = 2001\n\n"
            "[agent.parser]\nmodule = umm.modules.parser\nforeground = true\n\n"
            "[agent.ticker]\nmodule = umm.modules.timer\ntype = 8030\nname = Ticker\nafter = manual\n")
        (self.d / 'umm.local.conf').write_text(
            "[agent.other]\nmodule = umm.modules.timer\ntype = 8040\nafter = manual\n\n"
            "[agent.cmd-console]\nmodule = umm.modules.cmd_console\nname = umm_cmd_console\nafter = manual\n")
        self.old = {k: os.environ.get(k) for k in ('UMM_CONFIG', 'UMM_LOCAL_CONF')}
        os.environ['UMM_CONFIG'] = str(self.d / 'umm.conf')
        os.environ['UMM_LOCAL_CONF'] = str(self.d / 'umm.local.conf')

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_the_agents_that_could_run(self):
        got = {a['name']: (a['display_name'], a['mtype']) for a in self.server.configured_agents()}
        self.assertEqual(got, {'ticker': ('Ticker', 8030), 'other': ('other', 8040),
                               'cmd-console': ('umm_cmd_console', None)},
                         'not the router, the console or the terminal tools; '
                         'one with its module\'s mtype by its name on the bus')

    def test_capabilities_are_kept_by_mtype(self):
        s = self.server
        self.assertIsNone(s.kept_capability(8030))
        s.keep_capability(8030, '{"what": "Timer", "subtypes": []}')
        self.assertEqual(json.loads(s.kept_capability(8030))['what'], 'Timer')
        self.assertTrue((self.d / '.pids' / 'caps' / '8030.json').is_file(), 'beside the confs')
        s.keep_capability(8030, None)                  # no answer: the kept one stays
        s.keep_capability(8030, 'not json')
        s.keep_capability(8030, '{"x": "' + 'y' * s.CAP_KEEP_MAX + '"}')
        self.assertEqual(json.loads(s.kept_capability(8030))['what'], 'Timer')

    def test_runumm_tells_what_it_starts_its_confs(self):
        import umm_ctl
        cfg = umm_ctl.parse_config(self.d / 'umm.conf', self.d / 'umm.local.conf')
        os.environ.pop('UMM_CONFIG')
        umm_ctl.export_mode(cfg)
        self.assertEqual(os.environ['UMM_CONFIG'], str((self.d / 'umm.conf').resolve()))
        self.assertEqual(os.environ['UMM_LOCAL_CONF'], str((self.d / 'umm.local.conf').resolve()))
        for k in ('UMM_RESTRICTED_MODE', 'UMM_NODE', 'UMM_CONSOLE_PASSWORD_FILE'):
            os.environ.pop(k, None)

    def test_only_this_machine_may_frame_the_pages(self):
        text = (ROOT / 'umm_gui' / 'server.py').read_text(encoding='utf-8')
        self.assertIn("frame-ancestors 'self' http://127.0.0.1:* http://localhost:*", text)
        page = (ROOT / 'umm_gui' / 'agents.html').read_text(encoding='utf-8')
        self.assertIn("QUERY.get('embed') === '1'", page)
        self.assertIn('/kept-capability/', page)

    def test_every_tab_lists_its_messages(self):
        # what an agent takes and sends, under its own panel too, running or
        # stopped, so nobody has to know to look in the console's Capability tab
        page = (ROOT / 'umm_gui' / 'agents.html').read_text(encoding='utf-8')
        self.assertIn('function messagesCard(agent, cap)', page)
        self.assertIn('el.appendChild(messagesCard(agent, ctx.cap));', page)
        self.assertIn('el.appendChild(messagesCard({name: c.name, mtype: c.mtype}, cap));', page)
        self.assertIn("localStorage.setItem('ummMsgsOpen'", page)


if __name__ == '__main__':
    unittest.main()
