"""runumm setup: the report-only run, and setting python = in umm.local.conf."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import umm_ctl  # noqa: E402


class TestSetLocalPython(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = Path(self.dir.name)
        self.conf = d / 'umm.conf'
        self.conf.write_text('[settings]\nport = 5300\n', encoding='utf-8')
        self.local = d / 'umm.local.conf'

    def tearDown(self):
        self.dir.cleanup()

    def set_python(self, value):
        files = [self.conf] + ([self.local] if self.local.exists() else [])
        cfg = umm_ctl.Config(config_files=files)
        return umm_ctl._set_local_python(cfg, value)

    def test_no_local_file_makes_one(self):
        self.assertEqual(self.set_python('.venv/bin/python3'), self.local)
        self.assertEqual(self.local.read_text(encoding='utf-8').split(),
                         ['[settings]', 'python', '=', '.venv/bin/python3'])

    def test_replaces_an_existing_setting_and_keeps_the_rest(self):
        self.local.write_text('# mine\n[settings]\nrouter_id = 2.1\npython = old\n\n'
                              '[agent.bridge-pi]\noptions = --router-b pi:5300\n',
                              encoding='utf-8')
        self.set_python('new')
        text = self.local.read_text(encoding='utf-8')
        self.assertIn('# mine', text)
        self.assertIn('router_id = 2.1', text)
        self.assertIn('python = new', text)
        self.assertNotIn('python = old', text)
        self.assertIn('options = --router-b pi:5300', text)
        self.assertEqual(text.count('python ='), 1)

    def test_adds_to_settings_before_the_next_section(self):
        self.local.write_text('[settings]\nrouter_id = 2.1\n[agent.x]\nmodule = m\n',
                              encoding='utf-8')
        self.set_python('p')
        lines = self.local.read_text(encoding='utf-8').splitlines()
        self.assertLess(lines.index('python = p'), lines.index('[agent.x]'))

    def test_adds_a_settings_section_when_there_is_none(self):
        self.local.write_text('[agent.x]\nmodule = m\n', encoding='utf-8')
        self.set_python('p')
        self.assertTrue(self.local.read_text(encoding='utf-8').rstrip()
                        .endswith('[settings]\npython = p'))


class TestSetupCheck(unittest.TestCase):
    def test_check_changes_nothing_and_reports_each_part(self):
        before = {p: p.stat().st_mtime for p in ROOT.glob('umm*.conf')}
        r = subprocess.run([sys.executable, str(ROOT / 'umm_ctl.py'), 'setup', 'check'],
                           cwd=str(ROOT), stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
        out = r.stdout.decode('utf-8', errors='replace')
        for part in ('Python', 'Python packages', 'websockets', 'C router and library',
                     'Rust examples', 'COBOL services', 'Configuration'):
            self.assertIn(part, out)
        self.assertNotIn('pip install', out)
        self.assertEqual(before, {p: p.stat().st_mtime for p in ROOT.glob('umm*.conf')})


if __name__ == '__main__':
    unittest.main()
