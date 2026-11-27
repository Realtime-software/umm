"""How runumm builds a bridge's command: router B from the command line,
the default port, and a plain error when router B is missing."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import umm_ctl  # noqa: E402


class TestBridgeCommand(unittest.TestCase):
    def setUp(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith('UMM_BRIDGE')}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cfg = umm_ctl.parse_config(ROOT / 'umm.conf')      # not umm.local.conf
        self.cfg.router_b = None
        self.pm = umm_ctl.ProcessManager(self.cfg)
        self.agent = self.cfg.agents['bridge-pi']

    def router_b(self, extra):
        cmd = self.pm.build_command(self.agent, extra_args=extra)
        self.assertEqual(cmd.count('--router-b'), 1, cmd)
        return cmd[cmd.index('--router-b') + 1], cmd

    def test_from_the_command_line_with_the_default_port(self):
        self.assertEqual(self.router_b(['--router-b', '192.168.0.131'])[0], '192.168.0.131:5300')

    def test_port_and_other_options_are_kept(self):
        addr, cmd = self.router_b(['--keepalive', '5', '--router-b', 'pi:5310',
                                   '--identity-b', 'mac'])
        self.assertEqual(addr, 'pi:5310')
        self.assertIn('--keepalive', cmd)
        self.assertEqual(cmd[cmd.index('--identity-b') + 1], 'mac')

    def test_missing_router_b_says_how_to_give_it(self):
        with self.assertRaises(RuntimeError) as cm:
            self.pm.build_command(self.agent)
        self.assertIn('--router-b HOST[:PORT] on the command line', str(cm.exception))


if __name__ == '__main__':
    unittest.main()
