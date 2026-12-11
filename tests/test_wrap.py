"""The wrapper generator (umm/tools/wrap.py) and the runtime it writes for
(umm/wrapper.py): types from signatures, fields to arguments, results to
fields, and the entry it writes."""
import importlib
import re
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
        self.assertEqual(convert(2 ** 40, 'Long', 'Long', 'n'), 2 ** 40)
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
        self.assertEqual([t.type_id for t in to_tlvs(2 ** 40)], [22])     # past Int: Long
        self.assertEqual([t.type_id for t in to_tlvs(2 ** 70)], [18])     # past Long: JSON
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
        folder = wrap.write_entry('math', 9010, self.out,
                                  names=['hypot', 'sqrt', 'isclose'], author='Test')
        for f in ('agent.py', 'entry.conf', 'agent.conf', 'names.conf', 'README.md',
                  'LICENSE', 'tests/test_math.py'):
            self.assertTrue((folder / f).is_file(), f)
        for f in ('entry.conf', 'agent.conf', 'names.conf', 'README.md', 'LICENSE'):
            (folder / f).read_text().encode('ascii')          # the data files are ASCII
        self.assertIn('module    = library.math.agent', (folder / 'agent.conf').read_text())
        entry = (folder / 'entry.conf').read_text()
        self.assertIn('needs       = \n', entry)                # stdlib
        self.assertRegex(entry, r'(?m)^wrapped     = math \d+\.\d+')
        names = (folder / 'names.conf').read_text()
        for line in ('9010 101  Hypot', '9010 102  HypotResult', '9010 105  Isclose',
                     '9010 100  Failed'):
            self.assertIn(line, names)
        self.assertIn('Float  901007  rel_tol', names)
        readme = (folder / 'README.md').read_text()
        self.assertIn('| Hypot | 101 | anyone |', readme)
        self.assertIn('Python Software Foundation License', readme)
        self.assertIn('runumm library add', readme)               # shared: from the library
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

    def test_local_block_by_default(self):
        folder = wrap.write_entry('math', None, self.out, names=['sqrt'])
        entry = (folder / 'entry.conf').read_text()
        mt = int(re.search(r'(?m)^mtype\s*=\s*(\d+)', entry).group(1))
        self.assertIn(mt, range(10000, 11000))
        self.assertEqual(mt % 10, 0)
        self.assertIn('for your own use', (folder / 'README.md').read_text())
        # written again, it keeps its block; another entry takes the next one
        again = wrap.write_entry('math', None, self.out, names=['sqrt'], force=True)
        self.assertIn(f'mtype       = {mt}', (again / 'entry.conf').read_text())
        other = wrap.write_entry('textwrap', None, self.out, names=['dedent'])
        mt2 = int(re.search(r'(?m)^mtype\s*=\s*(\d+)',
                            (other / 'entry.conf').read_text()).group(1))
        self.assertNotEqual(mt2, mt)
        self.assertIn(mt2, range(10000, 11000))

    def test_refusals(self):
        for bad in (8010, 9011, 5000, 11000):                      # hand-written range,
            with self.assertRaises(SystemExit):                    # not a block, outside
                wrap.write_entry('math', bad, self.out, names=['sqrt'])
        with self.assertRaises(SystemExit):
            wrap.write_entry('math', 9010, self.out)                        # too many functions
        with self.assertRaises(SystemExit):
            wrap.write_entry('math', 9010, self.out, names=['nosuch'])
        with self.assertRaises(SystemExit):
            wrap.write_entry('no_such_library_xyz', 9010, self.out)
        wrap.write_entry('math', 9010, self.out, names=['sqrt'])
        with self.assertRaises(SystemExit):
            wrap.write_entry('math', 9010, self.out, names=['sqrt'])        # already there
        wrap.write_entry('math', 9010, self.out, names=['sqrt'], force=True)


class MainThreadTest(unittest.TestCase):
    """The executor macOS needs: calls submitted from elsewhere run on the
    thread that works them (the main thread)."""
    def test_calls_run_on_the_working_thread(self):
        import threading
        from umm.wrapper import MainThreadExecutor
        ex, stop, seen = MainThreadExecutor(), threading.Event(), []

        def client():
            f = ex.submit(lambda x: (threading.current_thread(), x * 2), 21)
            seen.append(f.result(5))
            g = ex.submit(lambda: 1 / 0)
            try:
                g.result(5)
            except ZeroDivisionError:
                seen.append('raised')
            stop.set()
        t = threading.Thread(target=client)
        t.start()
        ex.work(stop)
        t.join(5)
        self.assertIs(seen[0][0], threading.main_thread())
        self.assertEqual(seen[0][1], 42)
        self.assertEqual(seen[1], 'raised')


class OwnSourceTest(unittest.TestCase):
    """A .py file or package folder of your own, copied into its entry."""
    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix='umm-wrap-own-'))
        self.src = Path(tempfile.mkdtemp(prefix='umm-wrap-src-'))

    def tearDown(self):
        shutil.rmtree(self.out, ignore_errors=True)
        shutil.rmtree(self.src, ignore_errors=True)

    def test_file(self):
        f = self.src / 'greetings_xyz.py'
        f.write_text('"""Greetings."""\ndef hello(name: str) -> str:\n'
                     '    """Say hello."""\n    return "Hello, " + name\n')
        folder = wrap.write_entry('', 10030, self.out, names=None, source=f)
        self.assertTrue((folder / 'greetings_xyz.py').is_file())
        agent = (folder / 'agent.py').read_text()
        self.assertIn("LIBRARY     = 'library.greetings_xyz.greetings_xyz'", agent)
        entry = (folder / 'entry.conf').read_text()
        self.assertIn('needs       = \n', entry)
        self.assertIn('your own code', (folder / 'README.md').read_text())
        self.assertIn('10030 101  Hello', (folder / 'names.conf').read_text())

    def test_package_and_refusals(self):
        pkg = self.src / 'mypkg_xyz'
        pkg.mkdir()
        (pkg / '__init__.py').write_text('def double(x: int) -> int:\n    return 2 * x\n')
        folder = wrap.write_entry('', 10040, self.out, source=pkg)
        self.assertTrue((folder / 'mypkg_xyz' / '__init__.py').is_file())
        bad = self.src / 'agent.py'
        bad.write_text('def f():\n    pass\n')
        with self.assertRaises(SystemExit):
            wrap.write_entry('', 10050, self.out, source=bad)        # would overwrite agent.py
        with self.assertRaises(SystemExit):
            wrap.write_entry('', 10050, self.out, source=self.src / 'nosuch.py')

    def test_tkinter_one_thread(self):
        try:
            import tkinter.messagebox  # noqa: F401
        except ImportError:
            self.skipTest('no tkinter')
        folder = wrap.write_entry('tkinter.messagebox', 10060, self.out, names=['showinfo'])
        self.assertIn('ONE_THREAD  = True', (folder / 'agent.py').read_text())


class LibraryRulesTest(unittest.TestCase):
    """runumm library add's rules (umm/library.py) for wrapped entries."""
    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix='umm-wrap-lib-'))

    def tearDown(self):
        shutil.rmtree(self.out, ignore_errors=True)

    def test_wrapped_block_and_metas(self):
        from umm import library as L
        folder = wrap.write_entry('math', 9010, self.out, names=['hypot', 'isclose'])
        e = L.read_entry(folder)
        self.assertEqual(e['mtype'], 9010)
        text, dropped = L.filtered_names(folder / 'names.conf', L.block_of(e),
                                         L.meta_block_of(e))
        self.assertEqual(dropped, [])
        self.assertIn('901007', text)

    def test_9000s_need_wrapped_and_10000s_refused(self):
        from umm import library as L
        folder = wrap.write_entry('math', 9010, self.out, names=['sqrt'])
        ec = folder / 'entry.conf'
        ec.write_text(re.sub(r'(?m)^wrapped.*\n', '', ec.read_text()))
        with self.assertRaisesRegex(L.LibraryError, 'for wrapped libraries'):
            L.read_entry(folder)
        local = wrap.write_entry('textwrap', 10020, self.out, names=['dedent'])
        with self.assertRaisesRegex(L.LibraryError, 'of your own'):
            L.read_entry(local)                       # runumm library add refuses it
        self.assertEqual(L.read_entry(local, local_ok=True)['mtype'], 10020)

    def test_local_entry_names_load(self):
        from umm import library as L
        root = self.out
        wrap.write_entry('textwrap', 10020, root / 'library', names=['dedent', 'shorten'])
        self.assertEqual([e['name'] for _, e in L.installed_entries(root)], ['textwrap'])
        self.assertEqual(L.load_library_names(root), [])          # nothing left out


if __name__ == '__main__':
    unittest.main()
