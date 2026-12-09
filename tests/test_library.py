"""Agent Library entries: umm.library's checks and runumm library add/list/remove.

Each test builds a small entry zip in a temporary folder and, for runumm,
a temporary project (its own umm.conf), so nothing here touches the real
library/ or umm.local.conf.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from umm import library as L                     # noqa: E402

ENTRY = """[entry]
name = demo
title = Demo
summary = A test entry.
version = 1.0
author = Test
language = Python
umm = 1.3.8
mtype = 8010
"""
AGENT = """[agent.demo]
module = library.demo.demo
name   = Demo
type   = 8010
after  = manual

[startup.demo]
8010,110 Char[8011] "x"
"""
NAMES = """[names]
8010 Demo
8010 101 Ask
1 59 Shutdown
[meta]
Char 8011 style
Char 11 text
"""
SOURCE = "print('demo')\n"


def make_zip(where: Path, files: dict, top: str = 'demo', mac: bool = False) -> Path:
    z = where / f'{top}.zip'
    with zipfile.ZipFile(z, 'w') as zf:
        zf.writestr(f'{top}/', '')
        for name, text in files.items():
            zf.writestr(f'{top}/{name}', text)
        if mac:
            zf.writestr('__MACOSX/demo/._entry.conf', 'x')
            zf.writestr(f'{top}/.DS_Store', 'x')
    return z


def entry_files(**over) -> dict:
    files = {'entry.conf': ENTRY, 'agent.conf': AGENT, 'names.conf': NAMES,
             'demo.py': SOURCE, 'README.md': '# Demo\n', 'LICENSE': 'BSL\n'}
    files.update(over)
    return {k: v for k, v in files.items() if v is not None}


class UnpackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_finder_zip_unpacks_without_leftovers(self):
        z = make_zip(self.tmp, entry_files(), mac=True)
        out = self.tmp / 'out'
        out.mkdir()
        root, mac = L.unpack(z, out)
        self.assertEqual(root.name, 'demo')
        self.assertEqual(mac, 2)
        self.assertFalse((out / '__MACOSX').exists())
        self.assertFalse((root / '.DS_Store').exists())

    def test_path_outside_refused(self):
        z = self.tmp / 'bad.zip'
        with zipfile.ZipFile(z, 'w') as zf:
            zf.writestr('demo/entry.conf', ENTRY)
            zf.writestr('demo/../../evil.py', 'x')
        out = self.tmp / 'out'
        out.mkdir()
        with self.assertRaises(L.LibraryError) as cm:
            L.unpack(z, out)
        self.assertIn('outside', ' '.join(cm.exception.problems))

    def test_two_folders_refused(self):
        z = self.tmp / 'two.zip'
        with zipfile.ZipFile(z, 'w') as zf:
            zf.writestr('a/entry.conf', ENTRY)
            zf.writestr('b/entry.conf', ENTRY)
        with self.assertRaises(L.LibraryError):
            L.unpack(z, self.tmp)


class SectionsTest(unittest.TestCase):
    def check(self, agent_conf: str):
        tmp = Path(tempfile.mkdtemp())
        root = tmp / 'demo'
        root.mkdir()
        for k, v in entry_files(**{'agent.conf': agent_conf}).items():
            (root / k).write_text(v)
        e = L.read_entry(root)
        return L.entry_sections(root, e)

    def refused(self, agent_conf: str, word: str):
        with self.assertRaises(L.LibraryError) as cm:
            self.check(agent_conf)
        self.assertIn(word, ' '.join(cm.exception.problems))

    def test_good(self):
        es = self.check(AGENT)
        self.assertEqual(list(es.agents), ['demo'])
        self.assertEqual(es.mtypes, {'demo': 8010})

    def test_permissions_section_refused(self):
        self.refused(AGENT + '\n[permissions]\ndefault = open\n', 'permissions')

    def test_startup_line_to_other_mtype_refused(self):
        self.refused(AGENT + '1,59\n', 'sends to mtype 1')

    def test_startup_msg_key_to_other_mtype_refused(self):
        self.refused(AGENT.replace('after  = manual', 'after = manual\nstartup_msg = 12,101'),
                     'sends to mtype 12')

    def test_startup_line_by_name_refused(self):
        self.refused(AGENT + 'Timer,SetTimer Int 5\n', 'as a number')

    def test_module_outside_refused(self):
        self.refused(AGENT.replace('library.demo.demo', 'umm.modules.timer'), 'inside the entry')

    def test_option_refused(self):
        self.refused(AGENT.replace('after  = manual', 'after = manual\noptions = --allow-any'),
                     '--allow-any')

    def test_key_refused(self):
        self.refused(AGENT.replace('after  = manual', 'after = manual\npython = /tmp/py'),
                     'python =')

    def test_type_outside_block_refused(self):
        self.refused(AGENT.replace('type   = 8010', 'type = 8020'), 'outside its block')

    def test_startup_for_someone_else_refused(self):
        self.refused(AGENT + '\n[startup.timer]\n8010,101\n', 'not one of')

    def test_bad_mtype_in_entry(self):
        tmp = Path(tempfile.mkdtemp())
        root = tmp / 'demo'
        root.mkdir()
        (root / 'entry.conf').write_text(ENTRY.replace('8010', '8015'))
        with self.assertRaises(L.LibraryError):
            L.read_entry(root)

    def test_line_target(self):
        self.assertEqual(L.line_target('8010,110 Char "a # b"  # note'), 8010)
        self.assertEqual(L.line_target('timer 5 -> 8010 101'), 8010)
        self.assertIsNone(L.line_target('wait 2'))


class NamesTest(unittest.TestCase):
    def test_only_its_own_block(self):
        tmp = Path(tempfile.mkdtemp())
        p = tmp / 'names.conf'
        p.write_text(NAMES)
        text, dropped = L.filtered_names(p, range(8010, 8020))
        self.assertIn('8010 101 Ask', text)
        self.assertNotIn('Shutdown', text)
        self.assertNotIn(' 11 ', text)
        self.assertEqual(len(dropped), 2)

    def test_loaded_into_a_registry(self):
        from umm.names import NameRegistry
        tmp = Path(tempfile.mkdtemp())
        d = tmp / 'library' / 'demo'
        d.mkdir(parents=True)
        for k, v in entry_files().items():
            (d / k).write_text(v)
        reg = NameRegistry()
        reg.load_capabilities()
        before = reg.subtype_name(1, 59)
        L.load_library_names(tmp, reg)
        self.assertEqual(reg.subtype_name(8010, 101), 'Ask')
        self.assertEqual(reg.subtype_name(1, 59), before)


class RunummLibraryTest(unittest.TestCase):
    """runumm library add / list / remove on a temporary project."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.proj = self.tmp / 'proj'
        self.proj.mkdir()
        (self.proj / 'umm.conf').write_text(
            "[settings]\nport = 5397\ngui_port = 8797\n\n"
            "[agent.router]\nmodule = umm.router\n\n"
            "[agent.ticker]\nmodule = umm.modules.timer\ntype = 8030\nafter = manual\n")
        (self.proj / 'umm.local.conf').write_text("[settings]\nrouter_id = 1.1\n")

    def runumm(self, *args):
        env = dict(os.environ, UMM_RESTRICTED_MODE='OPEN', NO_COLOR='1')
        return subprocess.run(
            [sys.executable, str(ROOT / 'umm_ctl.py'), '--config', str(self.proj / 'umm.conf'),
             'library', *args], capture_output=True, text=True, env=env, cwd=str(self.proj))

    def test_add_list_remove(self):
        z = make_zip(self.tmp, entry_files(), mac=True)
        r = self.runumm('add', str(z), '--check', '--json')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rep = json.loads(r.stdout)
        self.assertTrue(rep['ok'])
        self.assertEqual(rep['mac_leftovers'], 2)
        self.assertFalse((self.proj / 'library').exists(), '--check writes nothing')

        r = self.runumm('add', str(z), '--yes')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        local = (self.proj / 'umm.local.conf').read_text()
        self.assertIn('# >>> library demo', local)
        self.assertIn('library = demo', local)
        self.assertIn('router_id = 1.1', local)
        self.assertTrue((self.proj / 'library' / 'demo' / 'demo.py').is_file())
        self.assertFalse(os.access(self.proj / 'library' / 'demo' / 'demo.py', os.X_OK))

        r = self.runumm('list', '--json')
        rows = json.loads(r.stdout)['entries']
        self.assertEqual([(x['name'], x['added']) for x in rows], [('demo', True)])

        # a second add replaces it, keeping the old one aside
        r = self.runumm('add', str(z), '--yes')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.proj / 'umm.local.conf').read_text().count('>>> library demo'), 1)
        self.assertTrue((self.proj / 'library' / '.removed' / 'demo-1.0').is_dir())

        r = self.runumm('remove', 'demo')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        local = (self.proj / 'umm.local.conf').read_text()
        self.assertNotIn('library demo', local)
        self.assertIn('router_id = 1.1', local)
        self.assertFalse((self.proj / 'library' / 'demo').exists())
        self.assertTrue((self.proj / 'library' / '.removed' / 'demo-1.0-2').is_dir())

    def test_mtype_clash_refused(self):
        z = make_zip(self.tmp, entry_files(
            **{'entry.conf': ENTRY.replace('8010', '8030'),
               'agent.conf': AGENT.replace('8010', '8030').replace('8011', '8031')}))
        r = self.runumm('add', str(z), '--yes')
        self.assertEqual(r.returncode, 1)
        self.assertIn("already ticker's", r.stdout)
        self.assertFalse((self.proj / 'library' / 'demo').exists())
        self.assertNotIn('library', (self.proj / 'umm.local.conf').read_text())

    def test_refused_entry_writes_nothing(self):
        z = make_zip(self.tmp, entry_files(**{'agent.conf': AGENT + '1,59\n'}))
        r = self.runumm('add', str(z), '--yes')
        self.assertEqual(r.returncode, 1)
        self.assertIn('sends to mtype 1', r.stdout)
        self.assertEqual((self.proj / 'umm.local.conf').read_text(), "[settings]\nrouter_id = 1.1\n")

    def test_restricted_permissions_warned(self):
        (self.proj / 'umm.local.conf').write_text(
            "[settings]\nrouter_id = 1.1\n\n[permissions]\ndefault = authenticated\n")
        z = make_zip(self.tmp, entry_files())
        env = dict(os.environ, UMM_RESTRICTED_MODE='RESTRICTED', NO_COLOR='1')
        r = subprocess.run(
            [sys.executable, str(ROOT / 'umm_ctl.py'), '--config', str(self.proj / 'umm.conf'),
             'library', 'add', str(z), '--check', '--json'],
            capture_output=True, text=True, env=env, cwd=str(self.proj))
        if os.name == 'nt':
            self.skipTest('Restricted mode is not on Windows')
        rep = json.loads(r.stdout)
        self.assertEqual(rep['permissions'], {'mtype': 8010, 'needs': ['authenticated']})


if __name__ == '__main__':
    unittest.main()
