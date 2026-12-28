"""
runumm setup all: everything is installed and built without a question.

    python3 -m unittest tests.test_setup_all -v

Nothing is really installed or built: pip, Whisper's setup and the build
commands are replaced by stand-ins that record what they were asked to do.
"""

from __future__ import annotations

import builtins
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import umm_ctl                                                    # noqa: E402


class SetupAllTest(unittest.TestCase):

    def run_setup(self, target, extra=(), built=False):
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf')
        did = {'pip': [], 'camera': [], 'whisper': [], 'built': []}

        def pip(cfg, python, pkgs, yes, present):
            did['pip'].append((tuple(pkgs), yes))
            return True

        def whisper(cfg, yes, check):
            did['whisper'].append(yes)
            return 0

        def camera(cfg, yes, check):
            did['camera'].append(yes)
            return 0

        def run(cmd, *a, **kw):
            if cmd[0] == 'xattr':                 # UMM Manager for Mac.app's download mark: none
                return subprocess.CompletedProcess(cmd, 1)
            if '-c' in cmd and 'version_info' in cmd[-1]:   # which Python the .venv has
                return subprocess.CompletedProcess(cmd, 0, stdout=b'3 12')
            did['built'].append(cmd[0])
            return subprocess.CompletedProcess(cmd, 0)

        def no_input(*a):
            raise AssertionError('setup asked a question')

        real_exists, real_is_file = Path.exists, Path.is_file
        with mock.patch.object(umm_ctl, '_has_module', return_value=False), \
                mock.patch.object(umm_ctl, '_pip_install', pip), \
                mock.patch.object(umm_ctl, '_setup_whisper', whisper), \
                mock.patch.object(umm_ctl, '_setup_camera', camera), \
                mock.patch.object(umm_ctl, '_which', return_value='/usr/bin/tool'), \
                mock.patch.object(umm_ctl, '_apple_tools', return_value=True), \
                mock.patch.object(umm_ctl.subprocess, 'run', run), \
                mock.patch.object(Path, 'exists', lambda p: built if '/build' in str(p) or '/target' in str(p)
                                  else real_exists(p)), \
                mock.patch.object(Path, 'is_file', lambda p: built if '/build' in str(p) or '/target' in str(p)
                                  else real_is_file(p)), \
                mock.patch.object(builtins, 'input', no_input), \
                contextlib.redirect_stdout(io.StringIO()):
            code = umm_ctl.cmd_setup(cfg, target, list(extra))
        return code, did

    def test_setup_all_asks_nothing_and_does_everything(self):
        code, did = self.run_setup('all')
        self.assertEqual(code, 0)
        (pkgs, yes), = did['pip']
        self.assertIn('websockets', pkgs)
        self.assertIn('feedparser', pkgs)
        self.assertTrue(yes)                      # and so no venv question either
        self.assertEqual((did['camera'], did['whisper']), ([True], [True]))
        self.assertEqual(len(did['built']), 3)    # C, Rust, COBOL

    def test_setup_camera(self):
        """Only what is ready-made; the Python Whisper can use too, if there is one."""
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf')
        versions = {'/new/python3': (3, 15, 1), '/old/python3.13': (3, 13, 2), '/older/python3': (3, 8, 1)}
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / 'whisper'
            vpy = home / ('Scripts/python.exe' if sys.platform == 'win32' else 'bin/python3')

            def go(have, works=True, check=False):
                ran = []

                def run(cmd, *a, **kw):
                    ran.append(cmd)
                    if cmd[1:3] == ['-m', 'venv']:
                        vpy.parent.mkdir(parents=True)
                        vpy.write_text('')
                    return subprocess.CompletedProcess(cmd, 0)
                pips = lambda: any('pip' in c for c in ran)                       # noqa: E731
                with mock.patch.dict(os.environ, {'UMM_WHISPER_HOME': str(home)}), \
                        mock.patch.object(umm_ctl, '_can_import', lambda py, *m: works and pips()), \
                        mock.patch.object(umm_ctl, '_which', lambda n: next((p for p in have if p.endswith('/' + n)), None)), \
                        mock.patch.object(umm_ctl, '_python_version', lambda p: versions.get(p, versions[have[0]])), \
                        mock.patch.object(umm_ctl, '_apple_python', return_value=[]), \
                        mock.patch.object(umm_ctl, '_venv_support', return_value=True), \
                        mock.patch.object(umm_ctl, '_has_module', return_value=True), \
                        mock.patch.object(umm_ctl.subprocess, 'run', run), \
                        contextlib.redirect_stdout(io.StringIO()):
                    cfg.agents['camera'].python = have[0]
                    return umm_ctl._setup_camera(cfg, True, check), ran

            self.assertEqual(go(['/new/python3'], check=True), (1, []))
            code, ran = go(['/new/python3', '/old/python3.13'])
            self.assertEqual((code, ran[0][0]), (0, '/old/python3.13'))
            self.assertIn('--only-binary=av,numpy', ran[1])
            code, ran = go(['/new/python3'], works=False)            # there already: used as it is
            self.assertEqual((code, len(ran)), (1, 1))
            shutil.rmtree(home)
            self.assertEqual(go(['/new/python3'])[1][0][0], '/new/python3')
            shutil.rmtree(home)
            with mock.patch.object(umm_ctl.sys, 'executable', '/older/python3'):
                self.assertEqual(go(['/older/python3']), (1, []))

    def test_setup_all_does_not_rebuild_what_is_built(self):
        code, did = self.run_setup('all', built=True)
        self.assertEqual(did['built'], [])

    def test_check_changes_nothing(self):
        code, did = self.run_setup('all', ['--check'])
        self.assertEqual((did['pip'], did['built']), ([], []))


if __name__ == '__main__':
    unittest.main()
