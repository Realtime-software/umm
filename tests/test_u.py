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
from u import Interpreter, LangError, Lexer, Parser, load_operators, strip_comment  # noqa: E402
from opbase import META_TEXT, META_WANT, Refused, make, text_of, value_of  # noqa: E402

OPS, CONVERT = load_operators(LANG / 'operators.conf')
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
        self.assertEqual(i.call_channel('Display,Show', 6020), (u.CHANNELS['internal'], 'internal'))
        self.assertEqual(i.call_channel('NumberWords,ToNumber', 8000), (u.CHANNELS['external'], 'external'))
        self.assertEqual((u.CHANNELS['interpreter'], u.CHANNELS['operators'],
                          u.CHANNELS['internal'], u.CHANNELS['external']), (60, 61, 62, 1))
        self.assertIn('display', u.INTERNAL)


if __name__ == '__main__':
    unittest.main()
