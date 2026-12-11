"""The wrapper generator (umm/tools/wrap.py) and the runtime it writes for
(umm/wrapper.py): types from signatures, fields to arguments, results to
fields, and the entry it writes."""
import importlib
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from umm.wrapper import (Function, Param, Refused, arguments, capability,   # noqa: E402
                         convert, to_tlvs)
from umm.tools import wrap                                                  # noqa: E402


def fn(*params, name='F'):
    return Function(call='f', subtype=101, name=name, params=list(params))


class ConvertTest(unittest.TestCase):
    def test_numbers(self):
        self.assertEqual(convert(3, 'Int', 'Float', 'x'), 3.0)
        self.assertEqual(convert(4.0, 'Float', 'Int', 'n'), 4)
        self.assertEqual(convert('2.5', 'Char', 'Float', 'x'), 2.5)
        with self.assertRaises(Refused):
            convert(4.5, 'Float', 'Int', 'n')
        with self.assertRaises(Refused):
            convert('abc', 'Char', 'Float', 'x')

    def test_bool_and_text(self):
        self.assertIs(convert('yes', 'Char', 'Bool', 'b'), True)
        self.assertIs(convert('off', 'Char', 'Bool', 'b'), False)
        self.assertEqual(convert(7, 'Int', 'Char', 's'), '7')

    def test_any_keeps_text_reads_json(self):
        self.assertEqual(convert('123', 'Char', 'Any', 't'), '123')
        self.assertEqual(convert('[1, 2]', 'Char', 'Any', 't'), [1, 2])
        self.assertEqual(convert('{"a": 1}', 'JSON', 'Any', 't'), {'a': 1})
        self.assertEqual(convert('[not json', 'Char', 'Any', 't'), '[not json')
        self.assertEqual(convert(2.5, 'Float', 'Any', 't'), 2.5)


class ArgumentsTest(unittest.TestCase):
    def test_in_order(self):
        f = fn(Param('a', 'Float', meta=11001), Param('b', 'Float', meta=11002))
        self.assertEqual(arguments(f, [('Int', 0, 3), ('Float', 0, 4.0)]), ([3.0, 4.0], {}))

    def test_by_name_then_order(self):
        f = fn(Param('a', 'Float', meta=11001), Param('b', 'Float', meta=11002))
        self.assertEqual(arguments(f, [('Float', 0, 1.0), ('Float', 11001, 9.0)]),
                         ([9.0, 1.0], {}))

    def test_optional_left_out_names_the_rest(self):
        f = fn(Param('a', 'Int', meta=1), Param('b', 'Int', meta=2, required=False),
               Param('c', 'Int', meta=3, required=False))
        self.assertEqual(arguments(f, [('Int', 1, 5), ('Int', 3, 7)]), ([5], {'c': 7}))

    def test_keyword_only(self):
        f = fn(Param('a', 'Any', meta=1), Param('tol', 'Float', meta=2, required=False,
                                                kind='keyword'))
        self.assertEqual(arguments(f, [('Int', 0, 1), ('Float', 2, 0.5)]), ([1], {'tol': 0.5}))

    def test_many(self):
        f = fn(Param('values', 'Float', meta=1, required=False, kind='many'))
        self.assertEqual(arguments(f, [('Int', 0, 3), ('Int', 0, 4)]), ([3.0, 4.0], {}))

    def test_missing_and_too_many(self):
        f = fn(Param('x', 'Float', meta=1), name='Sqrt')
        with self.assertRaisesRegex(Refused, 'Sqrt needs x'):
            arguments(f, [])
        with self.assertRaisesRegex(Refused, 'takes 1 field, but 2 were sent'):
            arguments(f, [('Int', 0, 1), ('Int', 0, 2)])


class ResultTest(unittest.TestCase):
    def test_types(self):
        self.assertEqual([t.type_id for t in to_tlvs(True)], [7])
        self.assertEqual([t.type_id for t in to_tlvs(5)], [2])
        self.assertEqual([t.type_id for t in to_tlvs(2 ** 40)], [18])     # too big: JSON
        self.assertEqual([t.type_id for t in to_tlvs(1.5)], [6])
        self.assertEqual([t.type_id for t in to_tlvs('hi')], [8])
        self.assertEqual([t.type_id for t in to_tlvs(b'\x00')], [1])
        self.assertEqual([t.type_id for t in to_tlvs([1, 2])], [18])
        self.assertEqual(to_tlvs(None), [])
        self.assertEqual(to_tlvs(5, meta=801001)[0].meta, 801001)


class TypeOfTest(unittest.TestCase):
    def test_annotations_and_defaults(self):
        import inspect
        E = inspect.Parameter.empty
        self.assertEqual(wrap.type_of(int), 'Int')
        self.assertEqual(wrap.type_of('float'), 'Float')
        self.assertEqual(wrap.type_of('Optional[str]'), 'Char')
        self.assertEqual(wrap.type_of('list[int]'), 'JSON')
        self.assertEqual(wrap.type_of(E, True), 'Bool')
        self.assertEqual(wrap.type_of(E, 70), 'Int')
        self.assertEqual(wrap.type_of(E, None), 'Any')
        self.assertEqual(wrap.type_of(E), 'Any')

    def test_message_names(self):
        self.assertEqual(wrap.message_name('hypot'), 'Hypot')
        self.assertEqual(wrap.message_name('is_close'), 'IsClose')
        self.assertEqual(wrap.message_name('Path.home'), 'PathHome')


class WriteEntryTest(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix='umm-wrap-test-'))

    def tearDown(self):
        shutil.rmtree(self.out, ignore_errors=True)

    def test_math_entry(self):
        folder = wrap.write_entry('math', 8010, self.out,
                                  names=['hypot', 'sqrt', 'isclose'], author='Test')
        for f in ('agent.py', 'entry.conf', 'agent.conf', 'names.conf', 'README.md',
                  'LICENSE', 'tests/test_math.py'):
            self.assertTrue((folder / f).is_file(), f)
        for f in ('entry.conf', 'agent.conf', 'names.conf', 'README.md', 'LICENSE'):
            (folder / f).read_text().encode('ascii')          # the data files are ASCII
        self.assertIn('module    = library.math.agent', (folder / 'agent.conf').read_text())
        self.assertIn('needs       = \n', (folder / 'entry.conf').read_text())   # stdlib
        names = (folder / 'names.conf').read_text()
        for line in ('8010 101  Hypot', '8010 102  HypotResult', '8010 105  Isclose',
                     '8010 100  Failed'):
            self.assertIn(line, names)
        self.assertIn('Float  801007  rel_tol', names)
        self.assertIn('| Hypot | 101 | anyone |', (folder / 'README.md').read_text())
        self.assertIn('Licensed Work:        Math (math)', (folder / 'LICENSE').read_text())

        sys.path.insert(0, str(folder))
        try:
            sys.modules.pop('agent', None)
            agent = importlib.import_module('agent')
            self.assertEqual([f.name for f in agent.FUNCTIONS], ['Hypot', 'Sqrt', 'Isclose'])
            self.assertEqual([f.subtype for f in agent.FUNCTIONS], [101, 103, 105])
            cap = capability(agent.WHAT, agent.MTYPE, agent.DESCRIPTION, agent.FUNCTIONS,
                             agent.RESULT_META, agent.CALL_META)
            self.assertEqual(len(cap.subtypes), 7)
            replies = [s for s in cap.subtypes if s.responds_to]
            self.assertTrue(all(s.subtype > 0 for s in replies))
        finally:
            sys.path.remove(str(folder))
            sys.modules.pop('agent', None)

    def test_refusals(self):
        with self.assertRaises(SystemExit):
            wrap.write_entry('math', 8011, self.out, names=['sqrt'])        # not a block of 10
        with self.assertRaises(SystemExit):
            wrap.write_entry('math', 8010, self.out)                        # too many functions
        with self.assertRaises(SystemExit):
            wrap.write_entry('math', 8010, self.out, names=['nosuch'])
        with self.assertRaises(SystemExit):
            wrap.write_entry('no_such_library_xyz', 8010, self.out)
        wrap.write_entry('math', 8010, self.out, names=['sqrt'])
        with self.assertRaises(SystemExit):
            wrap.write_entry('math', 8010, self.out, names=['sqrt'])        # already there
        wrap.write_entry('math', 8010, self.out, names=['sqrt'], force=True)


if __name__ == '__main__':
    unittest.main()
