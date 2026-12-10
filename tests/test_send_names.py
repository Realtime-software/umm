"""
The send tool takes names as well as numbers.

    python3 -m unittest tests.test_send_names -v

- mtype and subtype names from the supplied agents (Timer,Request = 2,101),
  ignoring case; numbers and hex still work; clear errors for unknown names.
- A running agent's own names, which the tool learns by asking it for its
  capability: LockPanel,Unlock reaches a test agent known by no names file.
"""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import umm.tools.send as S                                       # noqa: E402
from umm.agent import UMMAgent                                   # noqa: E402
from umm.capability import (make_capability, register_capability_handler,  # noqa: E402
                            SubtypeSpec)
from umm.core.tlv import decode_all                              # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402


class NamesTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        S._setup_names()

    def test_names_and_numbers(self):
        for text, want in (('Timer,Request', (2, 101)), ('timer,REQUEST', (2, 101)),
                           ('2,101', (2, 101)), ('0x2,0x65', (2, 101)),
                           ('Timer,101', (2, 101)), ('2,Request', (2, 101)),
                           ('UMM,ListAgents', (1, 110))):
            self.assertEqual(S._parse_mtype_subtype(text)[:2], want, text)

    def test_unknown_names(self):
        with self.assertRaisesRegex(ValueError, "no subtype called 'Nonsense'.*Request"):
            S._parse_mtype_subtype('Timer,Nonsense')
        with self.assertRaisesRegex(ValueError, "no mtype is called 'Nowhere'"):
            S._parse_mtype_subtype('Nowhere,1')


class ChannelNamesTest(unittest.TestCase):
    """The parser's names: a message on another channel keeps its subtype name."""

    def test_bridged_messages_keep_their_names(self):
        import tempfile
        from umm.names import NameRegistry
        with tempfile.NamedTemporaryFile('w', suffix='.conf', delete=False) as f:
            f.write('[names]\n9300 PiCmd\n9300 102 Started\n')
        self.addCleanup(os.unlink, f.name)
        n = NameRegistry()
        n.load_file(f.name)
        self.assertEqual(n.full_name(9300, 102), 'PiCmd,Started')
        self.assertEqual(n.full_name(9300, 102, channel=7), 'PiCmd,Started')
        self.assertEqual(n.full_name(9300, 77, channel=7), 'PiCmd,77')
        # the channel's own names are only for its system messages: an
        # application message there keeps its own (20,1 on channel 3 is not
        # a DebugMsg), while the heartbeat's Ping is still a Ping
        self.assertEqual(n.full_name(9300, 1, channel=4), 'PiCmd,1')
        self.assertEqual(n.full_name(9300, 1, channel=3), 'PiCmd,1')
        self.assertEqual(n.full_name(9300, 13, channel=3), 'PiCmd,DebugMsg')
        self.assertEqual(n.full_name(1, 1, channel=5).split(',')[1], 'Ping')
        self.assertEqual(n.full_name(-1, 2, channel=2).split(',')[1], 'RouterConfirm')


class LiveNamesTest(unittest.TestCase):

    def setUp(self):
        self.port = free_port()
        self.router = subprocess.Popen([sys.executable, '-m', 'umm.router', '--port',
                                        str(self.port)], cwd=ROOT, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
        self.assertTrue(wait_listening(self.port))
        self.lock = UMMAgent(host='127.0.0.1', port=self.port, process_name='Lock')
        self.lock.connect()
        register_capability_handler(self.lock, make_capability(
            what='LockPanel', instance='hall', mtype=7700, description='A test lock.',
            subtypes=[SubtypeSpec(101, 'Unlock', 'Open the door.', 'in')], author='test'))
        self.got = []
        self.lock.register(7700, 101, lambda m: self.got.append(m))
        time.sleep(0.3)

    def tearDown(self):
        self.lock.disconnect()
        self.router.kill()
        self.router.wait()

    def test_learns_names_from_running_agents(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        r = subprocess.run([sys.executable, '-m', 'umm.tools.send', '--router', '127.0.0.1',
                            '--port', str(self.port), 'LockPanel,Unlock', 'Int', '3'],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        end = time.time() + 3
        while not self.got and time.time() < end:
            time.sleep(0.05)
        self.assertEqual(len(self.got), 1)
        self.assertEqual(struct.unpack('!i', decode_all(self.got[0].tdata.value)[0].value)[0], 3)

    def test_unknown_name_is_one_line(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        r = subprocess.run([sys.executable, '-m', 'umm.tools.send', '--router', '127.0.0.1',
                            '--port', str(self.port), 'LockPanel,Explode'],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("no subtype called 'Explode'", r.stdout)
        self.assertIn('Unlock (101)', r.stdout)
        self.assertNotIn('Traceback', r.stdout + r.stderr)


if __name__ == '__main__':
    unittest.main()
