"""runumm help NAME and runumm start NAME --help: agents, groups and unknown names.

Only names whose programs print help and exit are used, so nothing attaches
to a router.
"""
import subprocess
import sys
import tempfile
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
        self.assertIn("Unknown agent, group or command 'no-such-thing'", out)
        self.assertIn('Groups:', out)
        self.assertIn('chess-engines', out.split('Groups:', 1)[1])
        self.assertIn('Commands:', out)
        agents = out.split('Agents:', 1)[1].split('\n', 1)[0].split(', ')
        self.assertEqual(len(agents), len(set(agents)), 'names listed twice')


    def test_help_for_a_command(self):
        for args in (('help', 'start'), ('start', '--help')):
            code, out = runumm(*args)
            self.assertEqual(code, 0, args)
            self.assertIn('it does not start anything', out)
            self.assertIn('Groups:', out)
            groups = out.split('Groups:', 1)[1].split('Agents, by name:', 1)[0]
            self.assertIn('chess-engine-white', groups)
            self.assertIn('Plain', out)
        code, out = runumm('help', 'logs')
        self.assertEqual(code, 0)
        self.assertIn('logs [list|reset]', out)
        self.assertNotIn('Groups:', out)

    def test_every_command_has_help(self):
        # nodes was missing from the list, so 'help nodes' was unknown
        code, out = runumm('help', 'nodes')
        self.assertEqual(code, 0)
        self.assertIn('runumm nodes', out)
        self.assertNotIn('Unknown', out)

    def test_a_command_comes_before_a_group_of_its_name(self):
        # 'setup' is a command and the demos' database group: the command's
        # help, then the group named, rather than the group's programs' help
        code, out = runumm('help', 'setup')
        self.assertEqual(code, 0)
        self.assertIn('runumm setup', out)
        self.assertIn('setup whisper', out)
        self.assertIn("'setup' is also a group", out)
        self.assertNotIn('usage:', out)

    def test_message_group(self):
        # a group of messages only, of one's own
        with tempfile.TemporaryDirectory() as d:
            local = Path(d) / 'umm.local.conf'
            local.write_text('[startup.my-rules]\n'
                             'Relay,RelayRequest Msg{2000,105} Msg{5100,101 Int[index] 0 Bool false}\n')
            with_it = lambda *a: runumm('--local-conf', str(local), *a)
            self.assertIn('my-rules', with_it('help', 'no-such-thing')[1].split('Groups:', 1)[1])
            self.assertRegex(with_it('help', 'start')[1], r'my-rules +messages only')
            code, out = with_it('help', 'my-rules')
        self.assertEqual(code, 0)
        self.assertIn('On start:', out)
        self.assertIn('Relay,RelayCancel', out.split('On stop:', 1)[1])


if __name__ == '__main__':
    unittest.main()
