"""Tests for U, the language prototype (examples/u): the interpreter's
reading and the Arith and Text agents' rules, with messages delivered to
the agents' handler functions directly, so no router is needed."""

import sys
import unittest
from pathlib import Path

LANG = Path(__file__).resolve().parents[1] / 'examples' / 'u'
sys.path.insert(0, str(LANG))

import arith                                            # noqa: E402
import text as textagent                                # noqa: E402
from u import (program_restart, Interpreter, LangError, Lexer, Parser, check_uses, find_program,  # noqa: E402
               load_operators, program_uses, resolve_uses, strip_comment)
from opbase import META_TEXT, META_WANT, Refused, make, text_of, value_of  # noqa: E402

OPS, CONVERT = load_operators(LANG / 'u.conf')
AGENTS = {'Arith': arith.HANDLERS, 'Text': {101: ('Join', textagent.join)}}


class Local(Interpreter):
    """Messages go straight to the agents' functions; Display,Show is kept."""

    def __init__(self):
        super().__init__(agent=None, ops=OPS, convert=CONVERT)
        self.shown, self.asked = [], []

    def _handler(self, name):
        agent, msg = name.split(',')
        for st, (n, fn) in AGENTS.get(agent, {}).items():
            if n == msg:
                return fn
        raise LangError(f'no {name}')

    def _ask(self, name, fields):
        self.asked.append(name)
        try:
            return self._handler(name)(fields)
        except Refused as e:
            raise LangError(f'{name} refused: {e}')

    def ask(self, name, fields, channel=None):
        return self._ask(name, fields)

    def send(self, name, fields, channel=None):
        assert name == 'Display,Show'
        self.shown.append(' '.join(text_of(t) for t in fields))


def run(source):
    i = Local()
    i.run(source)
    return i


class ReadingTest(unittest.TestCase):
    def test_comment_outside_quotes_only(self):
        self.assertEqual(strip_comment('send X,Y "a # b"  # note'), 'send X,Y "a # b"  ')

    def test_precedence_from_the_file(self):
        node = Parser(Lexer(OPS).tokens('a + b * 4'), OPS).whole()
        self.assertEqual(node[0:2], ('op', '+'))
        self.assertEqual(node[3][1], '*')

    def test_brackets_and_left_to_right(self):
        node = Parser(Lexer(OPS).tokens('(a - b) - c'), OPS).whole()
        self.assertEqual(node[2][1], '-')                  # (a - b) on the left

    def test_negative_number_is_a_value(self):
        node = Parser(Lexer(OPS).tokens('-3'), OPS).whole()
        self.assertEqual(value_of(node[1]), ('Int', -3))

    def test_unreadable(self):
        with self.assertRaises(LangError):
            Lexer(OPS).tokens('a $ b')


class ArithTest(unittest.TestCase):
    def call(self, st, *fields):
        return arith.HANDLERS[st][1](list(fields))

    def test_int_and_float(self):
        self.assertEqual(value_of(self.call(101, make('Int', 2), make('Int', 3))[0]), ('Int', 5))
        self.assertEqual(value_of(self.call(101, make('Int', 2), make('Float', 0.5))[0]), ('Float', 2.5))

    def test_want(self):
        r = self.call(101, make('Int', 2), make('Int', 3), make('Char', 'Float', META_WANT))
        self.assertEqual(value_of(r[0]), ('Float', 5.0))

    def test_divide(self):
        self.assertEqual(value_of(self.call(107, make('Int', 6), make('Int', 3))[0]), ('Int', 2))
        self.assertEqual(value_of(self.call(107, make('Int', 7), make('Int', 2))[0]), ('Float', 3.5))
        with self.assertRaises(Refused):
            self.call(107, make('Int', 1), make('Int', 0))

    def test_refuses_text(self):
        with self.assertRaisesRegex(Refused, 'use & to join'):
            self.call(101, make('Char', 'a'), make('Int', 1))

    def test_past_32_bits_is_a_long(self):
        r = self.call(105, make('Int', 2 ** 20), make('Int', 2 ** 20))
        self.assertEqual(value_of(r[0]), ('Long', 2 ** 40))


class ProgramTest(unittest.TestCase):
    def test_hello(self):
        i = run((LANG / 'hello.u').read_text())
        self.assertEqual(i.shown, ['Hello world'])

    def test_sums(self):
        i = run((LANG / 'sums.u').read_text())
        self.assertEqual(i.shown, ['a + b * 4 = 14', 'The average of a and b is 2.5',
                                   '1 + 2 + 3 + 4 + 5 = 15', 'That is more than ten'])
        self.assertIn('Arith,Multiply', i.asked)           # operators were messages

    def test_refused_stops_with_line(self):
        with self.assertRaises(LangError) as c:
            run((LANG / 'refused.u').read_text())
        self.assertEqual(c.exception.line, 4)
        self.assertIn('not a whole number', str(c.exception))

    def test_conversion_is_a_message(self):
        i = run('Float[x] = 2\nsend Display,Show x')
        self.assertEqual(i.asked, ['Arith,Convert'])
        self.assertEqual(i.shown, ['2.0'])

    def test_variable_keeps_its_type(self):
        with self.assertRaisesRegex(LangError, 'is new'):
            run('n = 1')
        with self.assertRaisesRegex(LangError, 'already an Int'):
            run('Int[n] = 1\nChar[n] = "x"')

    def test_if_needs_bool(self):
        with self.assertRaisesRegex(LangError, 'true or false'):
            run('Int[n] = 1\nif n\nend')

    def test_missing_end(self):
        with self.assertRaisesRegex(LangError, 'has no end'):
            run('Int[n] = 1\nwhile n < 3\n  n = n + 1')

    def test_or_equal_and_not_equal(self):
        i = run('Int[a] = 2\nFloat[b] = 2\n'
                'if a <= b\n  send Display,Show "le"\nend\n'
                'if a >= b\n  send Display,Show "ge"\nend\n'
                'if a != b\n  send Display,Show "ne"\nelse\n  send Display,Show "same"\nend\n'
                'if "pear" != 3\n  send Display,Show "different kinds"\nend')
        self.assertEqual(i.shown, ['le', 'ge', 'same', 'different kinds'])
        self.assertIn('Arith,LessOrEqual', i.asked)

    def test_longest_symbol_first(self):
        node = Parser(Lexer(OPS).tokens('a <= b'), OPS).whole()
        self.assertEqual(node[1], '<=')

    def test_typed_field(self):
        i = Local()
        fields = i.fields('Char[text] "hi", Float 3')
        self.assertEqual([(value_of(t), t.meta) for t in fields],
                         [(('Char', 'hi'), META_TEXT), (('Float', 3.0), 0)])


class ChannelTest(unittest.TestCase):
    def test_internal_external_operator(self):
        import u
        i = Interpreter(agent=None, ops=OPS, convert=CONVERT)
        i.internal = {6020}
        i.uses = {'numberwords': 8000}          # declared: uses NumberWords
        self.assertEqual(i.call_channel('Display,Show', 6020), (u.CHANNELS['internal'], 'internal'))
        self.assertEqual(i.call_channel('NumberWords,ToNumber', 8000), (u.CHANNELS['external'], 'external'))
        self.assertEqual((u.CHANNELS['interpreter'], u.CHANNELS['operators'],
                          u.CHANNELS['internal'], u.CHANNELS['external']), (60, 61, 62, 1))
        self.assertIn('display', u.INTERNAL)


class DirectoriesTest(unittest.TestCase):
    ROOT = LANG.parents[1]

    def test_bare_name_found_in_a_listed_folder(self):
        self.assertEqual(find_program('sums', self.ROOT), (LANG / 'sums.u').resolve())
        self.assertEqual(find_program('hello.u', self.ROOT), (LANG / 'hello.u').resolve())

    def test_path_inside_is_allowed(self):
        self.assertEqual(find_program(str(LANG / 'refused.u'), self.ROOT),
                         (LANG / 'refused.u').resolve())

    def test_outside_is_refused(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / 'evil.u'
            f.write_text('send Display,Show "x"')
            with self.assertRaisesRegex(LangError, 'not in a folder U may run'):
                find_program(str(f), self.ROOT)
        with self.assertRaisesRegex(LangError, 'not in a folder U may run'):
            find_program('examples/u/../../README.md', self.ROOT)

    def test_missing(self):
        with self.assertRaisesRegex(LangError, 'no program called nosuch'):
            find_program('nosuch', self.ROOT)

    def test_settings_read(self):
        import u
        self.assertEqual(u.SETTINGS['timeout'], 3.0)
        self.assertIn('examples/u', u.DIRECTORIES)

    def test_each_run_starts_afresh(self):
        i = run('Int[n] = 1')
        with self.assertRaisesRegex(LangError, 'is new'):
            i.run('n = 2')


class FakeMsg:
    def __init__(self, mtype, subtype, channel, fields):
        self.mtype, self.subtype, self.channel = mtype, subtype, channel
        self.tdata = type('T', (), {'value': b''.join(t.encode() for t in fields)})()


class Watcher(Local):
    """Local, with on handlers' subscriptions kept here, and their messages
    delivered by deliver(); replies are kept in self.replied."""

    def __init__(self):
        super().__init__()
        self.subs, self.replied = [], []
        outer = self

        class Agent:
            def send(self, mtype, subtype, tlvs=None, channel=1):
                outer.replied.append((mtype, subtype, channel, tlvs or []))
        self.agent = Agent()

    def resolve(self, name):
        mt, st = name.split(',')
        return int(mt), int(st)

    def listen(self, mt, st, ch, fn):
        self.subs.append((mt, st, ch, fn))
        return (mt, st, ch), fn

    def unlisten(self, token):
        self.subs = [x for x in self.subs if x[3] is not token[1]]

    def deliver(self, msg):
        for mt, st, ch, fn in list(self.subs):
            if mt == msg.mtype and st in (0, msg.subtype) and ch in (0, msg.channel):
                fn(msg)


def settle(cond, secs=2.0):
    import time
    end = time.time() + secs
    while time.time() < end and not cond():
        time.sleep(0.01)
    return cond()


class FlowTest(unittest.TestCase):
    def test_elif(self):
        src = 'Int[n] = {}\nif n > 10\n  send Display,Show "big"\nelif n > 5\n  send Display,Show "middle"\nelse\n  send Display,Show "small"\nend'
        self.assertEqual(run(src.format(20)).shown, ['big'])
        self.assertEqual(run(src.format(7)).shown, ['middle'])
        self.assertEqual(run(src.format(1)).shown, ['small'])

    def test_else_must_be_last(self):
        with self.assertRaisesRegex(LangError, 'else must come last'):
            run('if true\nelse\nelif true\nend')

    def test_stop_ends_the_program(self):
        i = run('send Display,Show "a"\nstop\nsend Display,Show "b"')
        self.assertEqual(i.shown, ['a'])

    def test_wait(self):
        import time
        t = time.time()
        run('wait 0.2')
        self.assertGreaterEqual(time.time() - t, 0.19)

    def test_on_handler_gets_fields_and_shares_variables(self):
        w = Watcher()
        w.run('Int[seen] = 0\non 7000,101 channel 8\n  seen = seen + 1\n'
              '  send Display,Show "got " & field1 & " " & seen\nend')
        self.assertTrue(w.resident())
        self.assertEqual(len(w.subs), 1)
        w.deliver(FakeMsg(7000, 101, 8, [make('Char', 'Timer')]))
        w.deliver(FakeMsg(7000, 101, 3, [make('Char', 'other channel')]))
        w.deliver(FakeMsg(7000, 101, 8, [make('Char', 'Relay')]))
        self.assertTrue(settle(lambda: len(w.shown) == 2))
        self.assertEqual(w.shown, ['got Timer 1', 'got Relay 2'])
        w.halt()
        self.assertEqual(w.subs, [])
        self.assertFalse(w.resident())

    def test_a_field_name_with_a_hyphen(self):
        # the chess demo's game-status (Int 1002) is game_status in a program
        from umm.core.meta import meta_registry
        from umm.core.tlv import TLV
        meta_registry.register(make('Int', 1).type_id, 1002, 'game-status')
        w = Watcher()
        w.run('on 7000,101\n  send Display,Show game_status\nend')
        t = make('Int', 2)
        w.deliver(FakeMsg(7000, 101, 1, [TLV(type_id=t.type_id, value=t.value, meta=1002)]))
        self.assertTrue(settle(lambda: w.shown))
        self.assertEqual(w.shown, ['2'])
        w.halt()

    def test_on_halt(self):
        # it runs once, however the program ends, after everything else
        source = 'Int[n] = 0\non halt\n  wait 0.1\n  send Display,Show "off " & n\nend\n'
        w = Watcher()
        w.run(source + 'on 7000,101\n  n = n + 1\n  send Display,Show "on"\n  wait 60\n'
              '  send Display,Show "never"\nend')
        self.assertEqual(len(w.subs), 1)                # halt is not a message
        w.deliver(FakeMsg(7000, 101, 1, []))
        self.assertTrue(settle(lambda: w.shown == ['on']))
        w.halt()
        self.assertEqual(w.shown, ['on'])
        w.finish()
        w.finish()
        self.assertEqual(w.shown, ['on', 'off 1'])
        self.assertIsNone(w.error)
        for end in ('stop', 'Int[x] = "text"', ''):     # stop, an error, the last line
            w = Watcher()
            try:
                w.run(source + end)
            except LangError as e:
                w.fail(e)
            w.finish()
            self.assertEqual(w.shown, ['off 0'], end)

    def test_restart_line(self):
        for text, want in (('', ('no', 0.0)), ('restart on-failure', ('on-failure', 5.0)),
                           ('# restart always\nrestart always 30  # note', ('always', 30.0)),
                           ('restart no', ('no', 5.0))):
            self.assertEqual(program_restart(text), want)
        for text, line in (('restart', 1), ('restart often', 1), ('restart = 5', 1), ('restart always x', 1),
                           ('\nrestart always 0.5', 2), ('restart no\nrestart no', 2)):
            with self.assertRaises(LangError) as c:
                program_restart(text)
            self.assertEqual(c.exception.line, line, text)
        # the line does nothing when it is reached, and stop is for good
        i = run('restart always 5\nsend Display,Show restarting')
        self.assertEqual(i.shown, ['false'])
        self.assertFalse(i.final)
        self.assertTrue(run('restart always 5\nstop').final)

    def test_on_halt_has_limits(self):
        import u
        for body, why in (('start\nend', 'start is not for'), ('on 7000,1\nend', 'on is not for'),
                          ('Int[x] = "text"', 'whole number|not')):
            w = Watcher()
            w.run('on halt\n' + body + '\nend')
            w.finish()
            self.assertRegex(str(w.error), why)
        with self.assertRaisesRegex(LangError, 'one on halt'):
            Watcher().run('on halt\nend\non halt\nend')
        was, u.CLOSING = u.CLOSING, 0.3
        try:
            w = Watcher()
            w.run('on halt\n  while true\n    wait 0.05\n  end\nend')
            w.finish()
            self.assertRegex(str(w.error), 'more than 0.3 s')
            self.assertEqual(w.error.line, 1)
        finally:
            u.CLOSING = was

    def test_reply(self):
        w = Watcher()
        w.run('on 7000,111\n  reply Bool true\nend')
        w.deliver(FakeMsg(7000, 111, 5, []))
        self.assertTrue(settle(lambda: w.replied))
        mt, st, ch, fields = w.replied[0]
        self.assertEqual((mt, st, ch, value_of(fields[0])), (7000, 112, 5, ('Bool', True)))
        w.halt()

    def test_reply_outside_on(self):
        with self.assertRaisesRegex(LangError, 'only for an on block'):
            run('reply Bool true')

    def test_start_runs_beside_the_main_body(self):
        w = Watcher()
        w.run('start\n  wait 0.2\n  send Display,Show "later"\nend\nsend Display,Show "now"')
        self.assertEqual(w.shown, ['now'])
        self.assertTrue(w.resident())
        w.wait_done()
        self.assertEqual(w.shown, ['now', 'later'])
        self.assertIsNone(w.error)

    def test_error_in_a_handler_ends_the_program(self):
        w = Watcher()
        w.run('on 7000,101\n  Int[x] = "text"\nend')
        w.deliver(FakeMsg(7000, 101, 1, []))
        w.wait_done()
        self.assertIsNotNone(w.error)
        self.assertEqual(w.error.line, 2)

    def test_stop_from_a_handler(self):
        import threading
        w = Watcher()
        threading.Timer(0.3, lambda: w.deliver(FakeMsg(7000, 101, 1, []))).start()
        w.run('on 7000,101\n  stop\nend\nwhile true\n  wait 0.05\nend')
        # the main body loops until the handler stops the program
        self.assertFalse(w.resident())



class WaitsTest(unittest.TestCase):
    def test_dialog_waits_others_keep_the_timeout(self):
        import u
        i = Local()
        self.assertIsNone(i.wait_for('Dialog,Alert', 25, 101))
        self.assertIsNone(i.wait_for('dialog,alert', 25, 101))
        self.assertEqual(i.wait_for('Arith,Add', 6000, 101), i.timeout)
        u.WAITS['25,103'] = 7.0
        try:
            self.assertEqual(i.wait_for('Dialog,Other', 25, 103), 7.0)
        finally:
            del u.WAITS['25,103']

    def test_ask_takes_the_field_named_like_the_variable(self):
        from umm.core.meta import CHAR_META_BOX, CHAR_META_BUTTON
        reply = [make('Char', 'OK'), make('Char', 'Pump 3'), make('Int', 1)]
        reply[0].meta, reply[1].meta = CHAR_META_BUTTON, CHAR_META_BOX
        self.assertEqual(text_of(Interpreter.pick(reply, 'box')), 'Pump 3')
        self.assertEqual(text_of(Interpreter.pick(reply, 'button')), 'OK')
        self.assertEqual(text_of(Interpreter.pick(reply, 'answer')), 'OK')


class NewIdTest(unittest.TestCase):
    def test_a_new_number_each_time(self):
        i = run('Int[a] = newid\nInt[b] = newid\nsend Display,Show a == b')
        a, b = value_of(i.lookup('a'))[1], value_of(i.lookup('b'))[1]
        self.assertTrue(1 <= a < 2 ** 31 and 1 <= b < 2 ** 31)
        self.assertNotEqual(a, b)
        self.assertEqual(i.shown, ['false'])

    def test_newid_is_not_a_name(self):
        with self.assertRaises(LangError):
            run('Int[newid] = 3')


class UsesTest(unittest.TestCase):
    """uses: the agents a program calls outside U, checked before it runs."""

    @classmethod
    def setUpClass(cls):
        from umm.tools import send as sendtool
        sendtool._setup_names(None, projects=[str(LANG / 'names.conf')])

    def test_reading_the_lines(self):
        got = program_uses('uses auto UmmCmd, Dialog\nuses ignore Speaker  # optional\n'
                           'uses Notify\nsend Display,Show 1')
        self.assertEqual(got, [('UmmCmd', 'auto', 1), ('Dialog', 'auto', 1),
                               ('Speaker', 'ignore', 2), ('Notify', 'notify', 3)])

    def test_mtypes_from_the_names(self):
        got = resolve_uses(program_uses('uses UmmCmd, Dialog, 9400'))
        self.assertEqual([u[3] for u in got], [17, 25, 9400])

    def test_unknown_or_badly_written(self):
        for src in ('uses Dialg', 'uses', 'uses auto', 'uses UmmCmd Dialog', 'uses A, A'):
            with self.subTest(src=src), self.assertRaises(LangError):
                resolve_uses(program_uses(src))

    def channel(self, source, name):
        i = Local()
        i.uses = {n.lower(): mt for n, _, _, mt in resolve_uses(program_uses(source))}
        return i.call_channel(name, i.resolve(name)[0])

    def test_used_agents_are_external(self):
        self.assertEqual(self.channel('uses Dialog', 'Dialog,Alert'), (1, 'external'))
        self.assertEqual(self.channel('uses Dialog', 'Display,Show'), (62, 'internal'))

    def test_an_agent_not_in_uses_is_an_error(self):
        with self.assertRaises(LangError) as e:
            self.channel('uses Dialog', 'Speaker,Play')
        self.assertIn('not in uses', str(e.exception))

    def test_uses_always_needs_a_line(self):
        with self.assertRaises(LangError) as e:
            self.channel('', 'Speaker,Play')
        self.assertIn('Speaker is not in uses', str(e.exception))

    def test_uses_optional_allows_no_lines(self):
        import u
        u.SETTINGS['uses'] = 'optional'
        try:
            self.assertEqual(self.channel('', 'Speaker,Play'), (1, 'external'))
            with self.assertRaises(LangError):            # with lines, all are listed
                self.channel('uses Dialog', 'Speaker,Play')
        finally:
            u.SETTINGS['uses'] = 'always'

    def test_own_agents_need_no_line(self):
        self.assertEqual(self.channel('', 'Display,Show'), (62, 'internal'))

    def uses(self, source):
        return resolve_uses(program_uses(source))

    def test_all_running(self):
        self.assertIsNone(check_uses(self.uses('uses UmmCmd, Dialog'), lambda: {17, 25},
                                     lambda n: self.fail('nothing to start'), out=lambda t: None))

    def test_notify_refuses_and_says_which(self):
        why = check_uses(self.uses('uses UmmCmd, Dialog'), lambda: {25},
                         lambda n: self.fail('notify starts nothing'), out=lambda t: None)
        self.assertIn('line 1: needs UmmCmd (mtype 17)', why)
        self.assertNotIn('Dialog', why)

    def test_ignore_is_not_checked(self):
        self.assertIsNone(check_uses(self.uses('uses ignore Speaker'), lambda: set(),
                                     lambda n: self.fail('ignore starts nothing'), out=lambda t: None))

    def test_auto_starts_it_and_waits(self):
        up, started = {25}, []

        def starter(name):
            started.append(name)
            up.add(17)
            return True, 'runumm start umm-cmd'
        self.assertIsNone(check_uses(self.uses('uses auto UmmCmd\nuses Dialog'), lambda: set(up),
                                     starter, out=lambda t: None))
        self.assertEqual(started, ['UmmCmd'])

    def test_auto_that_does_not_come_up(self):
        why = check_uses(self.uses('uses auto UmmCmd'), lambda: set(),
                         lambda n: (False, 'runumm start umm-cmd'), out=lambda t: None, wait=0.5)
        self.assertIn('runumm start umm-cmd failed', why)

    def test_router_silent_runs_anyway(self):
        said = []
        self.assertIsNone(check_uses(self.uses('uses UmmCmd'), lambda: None,
                                     lambda n: (False, ''), out=said.append))
        self.assertIn('not checked', said[0])

    def test_uses_line_does_nothing_when_run(self):
        i = run('uses ignore Speaker\nsend Display,Show 1')
        self.assertEqual(i.shown, ['1'])
        self.assertEqual(i.uses, {'speaker': 24})


if __name__ == '__main__':
    unittest.main()
