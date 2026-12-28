"""The pages work in older browsers, as far as Safari 11 (which is also the
apps' own window on macOS 10.13): no newer JavaScript, which would stop a whole
page there, and compat.js for what those browsers lack."""

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PAGES = [p for p in [*ROOT.glob('umm_gui/*.html'), *ROOT.glob('umm_manager/*.html'),
                     ROOT / 'media/camera/recordings.html'] if p.exists()]
SCRIPTS = [*ROOT.glob('umm_gui/panels/*.js'), ROOT / 'umm_gui/compat.js']
SERVED = [ROOT / 'media/camera/viewer.py', ROOT / 'media/radio/player.py']
# what it is, and how to say it instead
NEWER = {r'\?\?(?!\?)': 'a == null ? b : a', r'\?\.(?=[A-Za-z_(\[])': 'test it first',
         r'(?:\|\||&&|\?\?)=': 'a = a || b', r'\(\?<[=!]': 'no lookbehind',
         r'\.replaceAll\(': 'replace(/x/g, ...)', r'\.at\(-?\d': '[a.length - 1]',
         r'\bstructuredClone\b': 'JSON', r'\bglobalThis\b': 'window'}


class OldBrowsersTest(unittest.TestCase):
    def test_no_newer_javascript(self):
        for path in PAGES + SCRIPTS + SERVED:
            text = path.read_text(encoding='utf-8')
            if path.suffix != '.js':
                text = '\n'.join(re.findall(r'<script[^>]*>(.*?)</script>', text, re.S))
            for n, line in enumerate(text.splitlines(), 1):
                for pattern, instead in NEWER.items():
                    self.assertIsNone(re.search(pattern, line),
                                      f'{path.name}, script line {n}: {line.strip()[:90]} ({instead})')

    def test_pages_that_need_compat_load_it(self):
        for path in PAGES:
            text = path.read_text(encoding='utf-8')
            if re.search(r'showModal|replaceChildren|flatMap|fromEntries', text):
                self.assertIn('<script src="/compat.js"></script>', text, path.name)
            self.assertNotRegex(text, r'\binset\s*:', path.name)


if __name__ == '__main__':
    unittest.main()
