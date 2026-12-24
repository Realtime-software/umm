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
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import umm_ctl                                                    # noqa: E402


class SetupAllTest(unittest.TestCase):

    def run_setup(self, target, extra=(), built=False):
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf')
        did = {'pip': [], 'whisper': [], 'built': []}

        def pip(cfg, python, pkgs, yes, present):
            did['pip'].append((tuple(pkgs), yes))
            return True

        def whisper(cfg, yes, check):
            did['whisper'].append(yes)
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

        real_exists = Path.exists
        with mock.patch.object(umm_ctl, '_has_module', return_value=False), \
                mock.patch.object(umm_ctl, '_pip_install', pip), \
                mock.patch.object(umm_ctl, '_setup_whisper', whisper), \
                mock.patch.object(umm_ctl, '_which', return_value='/usr/bin/tool'), \
                mock.patch.object(umm_ctl.subprocess, 'run', run), \
                mock.patch.object(Path, 'exists', lambda p: built if '/build' in str(p) or '/target' in str(p)
                                  else real_exists(p)), \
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
        self.assertEqual(did['whisper'], [True])
        self.assertEqual(len(did['built']), 3)    # C, Rust, COBOL

    def test_setup_all_does_not_rebuild_what_is_built(self):
        code, did = self.run_setup('all', built=True)
        self.assertEqual(did['built'], [])

    def test_check_changes_nothing(self):
        code, did = self.run_setup('all', ['--check'])
        self.assertEqual((did['pip'], did['built']), ([], []))


if __name__ == '__main__':
    unittest.main()
