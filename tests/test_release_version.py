"""The release number in VERSION is what runumm and the tools report."""
import pathlib
import re
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _release():
    return (ROOT / 'VERSION').read_text().strip()


class ReleaseVersionTest(unittest.TestCase):

    def test_version_file_is_a_release_number(self):
        self.assertRegex(_release(), r'^\d+\.\d+\.\d+$')

    def test_version_string_names_the_release(self):
        from umm.core.messages import UMM_RELEASE, UMM_VERSION_STR
        self.assertEqual(UMM_RELEASE, _release())
        self.assertTrue(UMM_VERSION_STR.startswith(f'UMM {UMM_RELEASE} '))

    def test_whats_new_has_this_release(self):
        self.assertIn(f'## {_release()} ', (ROOT / 'WHATS_NEW.md').read_text())

    def test_runumm_version_shows_the_release(self):
        out = subprocess.run([sys.executable, str(ROOT / 'umm_ctl.py'), 'version'],
                             cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertIn(f'UMM {_release()}', out.stdout)


if __name__ == '__main__':
    unittest.main()
