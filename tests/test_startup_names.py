"""
Startup messages by name, for an agent added after the supervisor started.

    python3 -m unittest tests.test_startup_names -v
"""

import contextlib
import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from umm.modules.onattach import OnAttach            # noqa: E402
from umm.names import NameRegistry                   # noqa: E402
from umm.tools import send                           # noqa: E402


class NewAgentTest(unittest.TestCase):

    def test_names_added_since_it_started_are_read(self):
        was = send._NAMES
        self.addCleanup(lambda: setattr(send, '_NAMES', was))
        send._NAMES = NameRegistry()                 # as read before Observer existed
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(ValueError):
                send.parse_message('Observer,Watch Int[trigger] 40')
            got = OnAttach(None, {'Observer': ['Observer,Watch Int[trigger] 40',
                                               'Observer,Listen Int[trigger] 60']}).parsed
        self.assertEqual([(mt, st) for _, mt, st, _ in got['Observer']], [(5513, 101), (5513, 102)])
        self.assertEqual(got['Observer'][0][3][0].meta, 1115)


if __name__ == '__main__':
    unittest.main()
