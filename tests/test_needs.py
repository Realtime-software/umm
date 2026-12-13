"""What agents need, and installing it: the needs list, the installer's
commands, and what runumm start does under each auto_install setting."""

from __future__ import annotations

import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import umm_ctl                                         # noqa: E402
from umm.tools import needs                            # noqa: E402


class ParseTest(unittest.TestCase):

    def test_python_and_program(self):
        got = needs.parse_needs('python:serial=pyserial, program:espeak-ng|espeak')
        self.assertEqual([(n.kind, n.name, n.package) for n in got],
                         [('python', 'serial', 'pyserial'),
                          ('program', 'espeak-ng|espeak', 'espeak-ng')])

    def test_package_defaults_to_the_name(self):
        self.assertEqual(needs.parse_needs('python:feedparser')[0].package, 'feedparser')

    def test_a_bad_entry(self):
        for text in ('serial', 'pip:serial', 'program:'):
            with self.assertRaises(ValueError, msg=text):
                needs.parse_needs(text)

    def test_only_where_it_is_needed(self):
        speaker = needs.NEEDS['umm.modules.speaker']
        self.assertEqual(needs.for_system(speaker, 'darwin'), [])     # say and afplay
        self.assertEqual(needs.for_system(speaker, 'win32'), [])
        self.assertEqual([n.label for n in needs.for_system(speaker, 'linux')],
                         ['espeak-ng', 'ffmpeg'])


class InstallerTest(unittest.TestCase):

    def which(self, *have):
        return lambda name: f'/usr/bin/{name}' if name in have else None

    def test_apt_with_sudo_and_without_a_password(self):
        with mock.patch.object(needs.os, 'geteuid', return_value=1000, create=True):
            inst = needs.installer('linux', self.which('apt-get'))
        self.assertEqual(inst.commands(['espeak-ng', 'ffmpeg']),
                         [['sudo', 'apt-get', 'install', '-y', 'espeak-ng', 'ffmpeg']])
        self.assertEqual(inst.commands(['espeak-ng'], ask=False)[0][:2], ['sudo', '-n'])

    def test_root_needs_no_sudo(self):
        with mock.patch.object(needs.os, 'geteuid', return_value=0, create=True):
            inst = needs.installer('linux', self.which('apt-get'))
        self.assertEqual(inst.commands(['ruby']), [['apt-get', 'install', '-y', 'ruby']])

    def test_brew_winget_and_none(self):
        self.assertEqual(needs.installer('darwin', self.which('brew')).commands(['ruby']),
                         [['brew', 'install', 'ruby']])
        self.assertIsNone(needs.installer('darwin', self.which()))
        win = needs.installer('win32', self.which('winget'))
        self.assertEqual(len(win.commands(['A', 'B'])), 2)          # one id at a time
        ruby = needs.NEEDS['examples/tankLevel/pump.rb'][0]
        self.assertEqual(ruby.package_for('winget'), 'RubyInstallerTeam.Ruby.3.3')
        self.assertEqual(ruby.package_for('apt'), 'ruby')


class DistributionTest(unittest.TestCase):
    """Fedora, Arch and openSUSE as well as Debian and Ubuntu: each
    installer has the window's and venv's packages, in one command."""

    def which(self, *have):
        return lambda name: f'/usr/bin/{name}' if name in have else None

    def test_each_linux_installer(self):
        want = {'apt-get': ['sudo', 'apt-get', 'install', '-y'],
                'dnf': ['sudo', 'dnf', 'install', '-y'],
                'pacman': ['sudo', 'pacman', '-S', '--needed', '--noconfirm'],
                'zypper': ['sudo', 'zypper', '--non-interactive', 'install']}
        with mock.patch.object(needs.os, 'geteuid', return_value=1000, create=True):
            for prog, argv in want.items():
                inst = needs.installer('linux', self.which(prog))
                self.assertIn(inst.name, needs.WINDOW_PACKAGES)
                self.assertIn(inst.name, needs.VENV_PACKAGES)
                pkgs = needs.WINDOW_PACKAGES[inst.name] + needs.VENV_PACKAGES[inst.name]
                self.assertEqual(needs.system_command(pkgs, inst), argv + pkgs)
        self.assertIsNone(needs.installer('linux', self.which()))     # none known: a message instead

    def test_sound_player_without_extra_repositories(self):
        self.assertEqual(needs.PLAYER.package_for('apt'), 'ffmpeg')
        self.assertEqual(needs.PLAYER.package_for('dnf'), 'mpg123')
        self.assertEqual(needs.PLAYER.package_for('zypper'), 'mpg123')
        self.assertEqual(needs.SPEECH.package_for('pacman'), 'espeak-ng')


class StartTest(unittest.TestCase):
    """runumm start, with a need that is missing: what each setting does."""

    FAKE = needs.Need('program', 'umm-no-such-program', 'umm-no-such-package', 'a test')

    def run_check(self, setting, tty, answer=True):
        cfg = umm_ctl.Config()
        cfg.auto_install = setting
        agent = mock.Mock(module='x', needs=[self.FAKE], python=None)
        agent.name = 'tester'
        out = io.StringIO()
        with mock.patch.object(umm_ctl.sys.stdin, 'isatty', return_value=tty), \
                mock.patch.object(umm_ctl, '_ask', return_value=answer) as ask, \
                mock.patch.object(umm_ctl, '_install_gaps', return_value=True) as inst, \
                redirect_stdout(out):
            umm_ctl._check_needs(cfg, [agent], 'tester')
        return out.getvalue(), ask, inst

    def test_ask_with_a_terminal_asks_then_installs(self):
        text, ask, inst = self.run_check('ask', tty=True)
        self.assertIn('umm-no-such-package', text)
        ask.assert_called_once()
        inst.assert_called_once()
        self.assertTrue(inst.call_args.kwargs['ask'])        # sudo may ask for its password

    def test_ask_declined(self):
        text, ask, inst = self.run_check('ask', tty=True, answer=False)
        inst.assert_not_called()
        self.assertIn('Starting without them', text)

    def test_ask_with_nobody_to_ask_only_says(self):
        text, ask, inst = self.run_check('ask', tty=False)
        ask.assert_not_called()
        inst.assert_not_called()
        self.assertIn('auto_install = yes', text)

    def test_yes_installs_without_asking_and_sudo_may_not_ask(self):
        text, ask, inst = self.run_check('yes', tty=False)
        ask.assert_not_called()
        inst.assert_called_once()
        self.assertFalse(inst.call_args.kwargs['ask'])

    def test_no_never_installs(self):
        text, ask, inst = self.run_check('no', tty=True)
        ask.assert_not_called()
        inst.assert_not_called()

    def test_nothing_missing_says_nothing(self):
        cfg = umm_ctl.Config()
        agent = mock.Mock(module='x', needs=[], python=None)
        out = io.StringIO()
        with redirect_stdout(out):
            umm_ctl._check_needs(cfg, [agent], None)
        self.assertEqual(out.getvalue(), '')


class SettingTest(unittest.TestCase):

    def conf(self, text):
        import tempfile
        d = Path(tempfile.mkdtemp())
        (d / 'umm.conf').write_text(text, encoding='utf-8')
        return umm_ctl.parse_config(d / 'umm.conf')

    def test_auto_install_and_an_agents_needs(self):
        cfg = self.conf('[settings]\nauto_install = yes\n\n[agent.mine]\nmodule = mine\n'
                        'needs = python:serial=pyserial\n')
        self.assertEqual(cfg.auto_install, 'yes')
        self.assertEqual(cfg.agents['mine'].needs[0].package, 'pyserial')

    def test_a_wrong_auto_install(self):
        with self.assertRaises(Exception):
            self.conf('[settings]\nauto_install = maybe\n')


if __name__ == '__main__':
    unittest.main()
