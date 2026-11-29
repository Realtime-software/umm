"""
A group with no agents, only startup_msg lines, is a group of messages:
'runumm start NAME' sends them and 'runumm stop NAME' cancels the relays
they made.

    python3 -m unittest tests.test_message_groups -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import umm_ctl  # noqa: E402

CONF = """
[settings]
router = localhost
port   = 1

[agent.lamp]
module = tests.restart_dummy
group  = lamps
after  = manual

[group.lamps]
startup_msg = 5100,101 Int[index] 0 Bool true

[group.rules]
startup_msg   = Relay,RelayRequest Msg{2000,105} Msg{5100,101 Int[index] 0 Bool false}
startup_msg_2 = 21,101 Msg{2000,105} Msg{5100,101 Int[index] 1 Bool false}
startup_msg_3 = 5100,103
stop_msg      = 5100,101 Int[index] 0 Bool false

[group.keep]
startup_msg   = Relay,RelayRequest Msg{2000,105} Msg{5100,103}
cancel_relays = no

[group.empty]
startup_delay = 1
"""


class MessageGroupTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conf = Path(tmp.name) / 'umm.conf'
        conf.write_text(CONF, encoding='utf-8')
        self.cfg = umm_ctl.parse_config(conf)

    def test_only_a_group_without_agents_is_a_message_group(self):
        self.assertIsNotNone(umm_ctl._message_group(self.cfg, 'rules'))
        self.assertIsNotNone(umm_ctl._message_group(self.cfg, 'empty'))
        self.assertIsNone(umm_ctl._message_group(self.cfg, 'lamps'))
        self.assertIsNone(umm_ctl._message_group(self.cfg, 'lamp'))
        self.assertIsNone(umm_ctl._message_group(self.cfg, 'nothing'))
        self.assertIsNone(umm_ctl._message_group(self.cfg, None))

    def test_stop_lines_are_stop_msg_then_relay_cancels(self):
        self.assertEqual(self.cfg.groups['rules'].stop_lines(), [
            '5100,101 Int[index] 0 Bool false',
            'Relay,RelayCancel Msg{2000,105} Msg{5100,101 Int[index] 0 Bool false}',
            '21,103 Msg{2000,105} Msg{5100,101 Int[index] 1 Bool false}'])
        self.assertEqual(self.cfg.groups['keep'].stop_lines(), [])
        self.assertEqual(self.cfg.groups['lamps'].stop_lines(), [])

    def test_a_group_with_agents_sends_its_stop_lines_too(self):
        cfg = self.cfg
        cfg.groups['lamps'].stop_messages.append(umm_ctl.StartupMessage('5100,103'))
        pm = umm_ctl.ProcessManager(cfg)
        sent = []
        orig, check = umm_ctl._send_lines, pm.check_router
        umm_ctl._send_lines = lambda c, g, lines, label: sent.append((g, lines, label))
        pm.check_router = lambda: True
        self.addCleanup(setattr, umm_ctl, '_send_lines', orig)
        umm_ctl.cmd_stop(cfg, 'lamps', pm)
        umm_ctl.cmd_stop(cfg, 'rules', pm)
        self.assertEqual(sent, [('lamps', ['5100,103'], 'Stop'),
                                ('rules', cfg.groups['rules'].stop_lines(), 'Stop')])

    def test_start_without_a_router_sends_nothing(self):
        pm = umm_ctl.ProcessManager(self.cfg)
        sent = []
        orig = umm_ctl._send_lines
        umm_ctl._send_lines = lambda *a: sent.append(a)
        self.addCleanup(setattr, umm_ctl, '_send_lines', orig)
        umm_ctl.cmd_start(self.cfg, 'rules', pm)          # port 1: no router there
        umm_ctl.cmd_stop(self.cfg, 'rules', pm)
        self.assertEqual(sent, [])


if __name__ == '__main__':
    unittest.main()
