"""
runumm logs on a system without `tail` (Windows): umm_ctl.follow_log prints
the last lines, then each new one, without the Windows line ends.

    python3 -m unittest tests.test_follow_log -v
"""

import io
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from umm_ctl import follow_log                                   # noqa: E402


class FollowLogTest(unittest.TestCase):

    def test_last_lines_then_new_ones(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'umm.log'
            path.write_bytes(b''.join(f'old {i}\r\n'.encode() for i in range(15)))
            out, done = io.StringIO(), threading.Event()
            t = threading.Thread(target=follow_log,
                                 kwargs=dict(path=path, lines=3, poll=0.05, out=out,
                                             stop=done.is_set))
            t.start()
            time.sleep(0.2)
            with open(path, 'ab') as f:
                f.write(b'new 1\r\nnew ')       # a line written in two parts
                f.flush()
                time.sleep(0.2)
                f.write(b'2\r\n')
            time.sleep(0.3)
            done.set()
            t.join(2)
            self.assertEqual(out.getvalue().splitlines(),
                             ['old 12', 'old 13', 'old 14', 'new 1', 'new 2'])
            self.assertNotIn('\r', out.getvalue())


if __name__ == '__main__':
    unittest.main()
