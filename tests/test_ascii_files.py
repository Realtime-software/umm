"""The configuration, FSM and other data files shipped with UMM are plain ASCII,
and so are the READMEs.

Python on Windows reads text files in the Windows code page (cp1252), not
UTF-8, so a dash or arrow in a supplied file would show up garbled there; and
a README shown with type or cat in Windows Terminal garbles the same way.
Source code is exempt: Python, C, Rust and the rest read their sources as UTF-8.
"""
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Files that a compiler, interpreter or browser reads as UTF-8 regardless
SOURCE_SUFFIXES = {'.py', '.c', '.h', '.rs', '.rb', '.js', '.cob', '.cpy',
                   '.toml', '.html', '.sh', '.cobol-snippet'}
SOURCE_NAMES = {'Makefile', 'runumm', 'umm_cmd', 'umm_ms'}
BINARY_SUFFIXES = {'.db', '.png', '.jpg', '.ico', '.zip', '.mp4', '.pdf'}


def shipped_data_files():
    try:
        out = subprocess.run(['git', 'ls-files'], cwd=ROOT, capture_output=True,
                             check=True).stdout.decode('utf-8')
    except (OSError, subprocess.CalledProcessError):
        return None
    for name in out.splitlines():
        p = ROOT / name
        if (p.suffix in SOURCE_SUFFIXES or p.suffix in BINARY_SUFFIXES
                or p.name in SOURCE_NAMES or not p.is_file()):
            continue
        yield p


class TestAsciiDataFiles(unittest.TestCase):
    def test_supplied_data_files_are_ascii(self):
        files = shipped_data_files()
        if files is None:
            self.skipTest('not a git checkout')
        bad = []
        for p in files:
            data = p.read_bytes()
            if b'\0' in data:
                continue                     # binary
            for n, line in enumerate(data.splitlines(), 1):
                if any(b > 127 for b in line):
                    bad.append(f'{p.relative_to(ROOT)}:{n}')
        self.assertEqual(bad, [], 'non-ASCII characters in supplied data files')


if __name__ == '__main__':
    unittest.main()
