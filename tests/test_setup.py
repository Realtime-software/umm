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


class TestHalfMadeVenv(unittest.TestCase):
    """A system-managed Python and no venv support (a fresh Ubuntu): the
    .venv Setup could not finish is not left behind, and one left without
    pip is made again."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.vpy = self.root / '.venv' / 'bin' / 'python3'
        self.calls = []

    def tearDown(self):
        self.dir.cleanup()

    def run_with(self, venv_ok, has_pip):
        from unittest import mock

        def fake_run(cmd, **kw):
            self.calls.append(cmd)
            if cmd[1:3] == ['-m', 'venv']:
                self.vpy.parent.mkdir(parents=True, exist_ok=True)
                self.vpy.write_text('')                     # made, but maybe without pip
                return subprocess.CompletedProcess(cmd, 0 if venv_ok else 1, b'')
            if cmd[0] == 'python3':                         # the system's pip refuses
                return subprocess.CompletedProcess(cmd, 1, b'error: externally-managed-environment')
            return subprocess.CompletedProcess(cmd, 0, b'')
        with mock.patch.object(umm_ctl, 'UMM_ROOT', self.root), \
                mock.patch.object(umm_ctl.subprocess, 'run', side_effect=fake_run), \
                mock.patch.object(umm_ctl, '_has_module', return_value=has_pip), \
                mock.patch.object(umm_ctl, '_set_local_python', return_value=self.root / 'umm.local.conf'), \
                mock.patch('sys.stdout'):
            return umm_ctl._pip_install(None, 'python3', ['websockets'], True, [])

    def test_failed_venv_is_removed(self):
        self.assertEqual(self.run_with(venv_ok=False, has_pip=False), '')
        self.assertFalse((self.root / '.venv').exists())

    def test_linux_python_without_pip_goes_to_the_venv(self):
        from unittest import mock
        out = []

        def fake_run(cmd, **kw):
            self.calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, b'/usr/bin/python3: No module named pip')
        with mock.patch.object(umm_ctl, 'UMM_ROOT', self.root), \
                mock.patch.object(umm_ctl.sys, 'platform', 'linux'), \
                mock.patch.object(umm_ctl.subprocess, 'run', side_effect=fake_run), \
                mock.patch.object(umm_ctl, '_venv_support', side_effect=lambda py, ask: out.append(py) or False), \
                mock.patch('sys.stdout'):
            self.assertEqual(umm_ctl._pip_install(None, 'python3', ['websockets'], True, []), '')
        self.assertEqual(out, ['python3'])          # it asked for venv support, not python3-pip
        self.assertFalse((self.root / '.venv').exists())

    def test_venv_without_pip_is_made_again(self):
        self.vpy.parent.mkdir(parents=True)
        self.vpy.write_text('')
        self.assertEqual(self.run_with(venv_ok=True, has_pip=False), '')   # still no pip
        self.assertTrue(any(c[1:3] == ['-m', 'venv'] for c in self.calls))
        self.assertTrue(self.vpy.exists())          # not ours to remove: it was there before


class TestOlderPythonForWhisper(unittest.TestCase):
    """A system Python too new for faster-whisper (Fedora 45: 3.15 only):
    the package that adds an older one beside it, per installer."""
    def name(self, inst, apt_has=True):
        from unittest import mock
        from umm.tools.needs import Installer
        i = Installer(inst, [inst, 'install'], sudo=True)
        with mock.patch('umm.tools.needs.installer', return_value=i), \
             mock.patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0 if apt_has else 100)):
            return umm_ctl._older_python_package((3, 14))

    def test_each_installer(self):
        self.assertEqual(self.name('dnf'), 'python3.14')
        self.assertEqual(self.name('zypper'), 'python314')
        self.assertEqual(self.name('apt'), 'python3.14-venv')
        self.assertIsNone(self.name('apt', apt_has=False))
        self.assertIsNone(self.name('pacman'))


class TestSystemPackagesInOneGo(unittest.TestCase):
    """runumm setup on a fresh Ubuntu: venv support and the window's
    packages in one command, so sudo asks for the password once."""

    def test_one_command_and_the_words_the_manager_looks_for(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        from umm.tools.needs import Installer
        import umm_manager
        apt = Installer('apt', ['apt-get', 'install', '-y'], sudo=True)
        cfg = mock.Mock(agents={})
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(umm_ctl, 'UMM_ROOT', Path(d)), \
                mock.patch.object(umm_ctl.sys, 'platform', 'linux'), \
                mock.patch('umm.tools.needs.installer', return_value=apt), \
                mock.patch.object(umm_ctl, '_has_module', return_value=False), \
                mock.patch.object(umm_manager, 'has_webkit', return_value=False), \
                mock.patch.object(umm_ctl.sys.stdin, 'isatty', return_value=False), \
                mock.patch.object(umm_ctl.subprocess, 'run') as run, \
                redirect_stdout(out):
            done = umm_ctl._setup_system(cfg, 'python3', False, True, False, lambda q, d: True)
        self.assertEqual(done, umm_ctl.SYSTEM_WAITING)  # nobody to type the password
        run.assert_not_called()
        text = out.getvalue()
        self.assertIn('sudo needs a password', text)    # the Manager offers Finish in a terminal
        self.assertIn('sudo apt-get install -y python3-venv python3-gi gir1.2-webkit2-4.1', text)


if __name__ == '__main__':
    unittest.main()
