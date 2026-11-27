"""runumm help NAME and runumm start NAME --help: agents, groups and unknown names.

Only names whose programs print help and exit are used, so nothing attaches
to a router.
"""
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def runumm(*args):
    r = subprocess.run([sys.executable, str(ROOT / 'umm_ctl.py')] + list(args),
                       cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, timeout=60)
    return r.returncode, r.stdout.decode('utf-8', errors='replace')


class TestHelp(unittest.TestCase):
    def test_agent(self):
        code, out = runumm('start', 'parser', '--help')
        self.assertEqual(code, 0)
        self.assertIn('umm.modules.parser', out)
        self.assertIn('usage:', out)

    def test_group_as_start_accepts_it(self):
        code, out = runumm('start', 'bridge', '--help')
        self.assertEqual(code, 0)
        self.assertIn("'bridge' is a group", out)
        self.assertIn('--router-b', out)
        # the header comes before the bridge's own output
        self.assertLess(out.index('Showing help'), out.index('usage:'))

    def test_group_with_several_programs_shows_each_once(self):
        code, out = runumm('help', 'tank')
        self.assertEqual(code, 0)
        for module in ('umm.modules.fsm', 'examples.tankLevel.pump', 'umm.modules.timer'):
            self.assertEqual(out.count(f'({module})'), 1, module)

    def test_unknown_name_lists_agents_and_groups(self):
        code, out = runumm('help', 'no-such-thing')
        self.assertEqual(code, 1)
        self.assertIn("Unknown agent or group 'no-such-thing'", out)
        self.assertIn('Groups:', out)
        agents = out.split('Agents:', 1)[1].split('\n', 1)[0].split(', ')
        self.assertEqual(len(agents), len(set(agents)), 'names listed twice')


if __name__ == '__main__':
    unittest.main()
