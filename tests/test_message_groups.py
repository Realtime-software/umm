"""
A group with no agents, only startup_msg lines, is a group of messages:
'runumm start NAME' sends them and 'runumm stop NAME' cancels the relays
they made.

    python3 -m unittest tests.test_message_groups -v
"""

from __future__ import annotations

import json
import socket
import subprocess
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
startup_msg_4 = Relay,RelayReplace Msg{2000,103} Msg{24,101 Char[text] "{Char[1002]}"}
startup_msg_5 = 21,107 Msg{2000,105} Msg{24,101 Char[text] "New game"}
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
            '21,103 Msg{2000,105} Msg{5100,101 Int[index] 1 Bool false}',
            'Relay,RelayCancel Msg{2000,103} Msg{24,101 Char[text] "{Char[1002]}"}',
            '21,103 Msg{2000,105} Msg{24,101 Char[text] "New game"}'])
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


ON_CONF = """
[settings]
router  = 127.0.0.1
port    = {port}
pid_dir = {tmp}/pids
log_dir = {tmp}/logs

[agent.router]
module = umm.router
options = --port {port}

[agent.umm-relay]
module = umm.modules.relay
after  = manual

[startup.rules]
Relay,RelayRequest Msg{{2000,105}} Msg{{5100,103}}

[startup.once]
5100,103
"""


class OnOffTest(unittest.TestCase):
    """A group of messages is on from its start to its stop, or until the
    relay that keeps its rules, or the router, stops."""

    def runumm(self, *args):
        r = subprocess.run([sys.executable, str(ROOT / 'umm_ctl.py'), '--config', str(self.conf),
                            '--no-local-conf', *args], cwd=ROOT, capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL)
        return r.stdout + r.stderr

    def groups(self):
        out = self.runumm('--json', 'status')
        return {g['name']: g for g in json.loads(out)['groups']}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]
        self.conf = Path(tmp.name) / 'umm.conf'
        self.conf.write_text(ON_CONF.format(port=port, tmp=Path(tmp.name).as_posix()),
                             encoding='utf-8')
        self.addCleanup(self.runumm, 'stop')

    def test_on_and_off(self):
        self.assertIs(self.groups()['rules']['on'], False)
        self.runumm('start', 'router')
        out = self.runumm('start', 'rules')                  # no relay to keep them
        self.assertIn('was not started', out)
        self.assertIn('runumm start umm-relay', out)
        self.assertIs(self.groups()['rules']['on'], False)

        self.runumm('start', 'umm-relay')
        self.runumm('start', 'rules')
        self.assertIs(self.groups()['rules']['on'], True)
        self.runumm('stop', 'rules')
        self.assertIs(self.groups()['rules']['on'], False)

        self.runumm('start', 'rules')
        self.runumm('restart', 'umm-relay')                  # it forgets its rules
        self.assertIs(self.groups()['rules']['on'], False)

        out = self.runumm('start', 'once')                   # nothing to undo: never on
        self.assertIn('Startup: 5100,103', out)
        self.assertIs(self.groups()['once']['on'], False)
        self.assertNotIn('on', self.groups().get('umm-relay', {}))


SECTIONS_CONF = """
[settings]
port = 1

[agent.supervisor]
module = umm.modules.supervisor

[agent.umm-relay]
module = umm.modules.relay
after  = manual

[agent.bridge-pi]
module = umm.modules.bridge
after  = manual
startup_msg = Bridge,ForwardRequest Int 1 Int 0

[startup.bridge-pi]
# the radio, both ways round
Bridge,ForwardRequest Int 5500 Int 101
Bridge,ForwardRequest Int 9300 Int 0 Bool[outgoing] true   # answers to the Mac

[startup.lights]
Relay,RelayRequest Msg{2000,103 Int[1001] 1 Int[1002] 1} Msg{5100,101 Int[index] 0 Bool true}
wait 1
9300,101 Int 1 Char "echo a#b"

[stop.lights]
5100,101 Int[index] 0 Bool false

[settings.after]
key = value
"""


class MessageSectionsTest(unittest.TestCase):
    """[startup.NAME] and [stop.NAME]: plain message lines, no keys."""

    def parse(self, conf, local=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        c = Path(tmp.name) / 'umm.conf'
        c.write_text(conf, encoding='utf-8')
        loc = None
        if local is not None:
            loc = Path(tmp.name) / 'umm.local.conf'
            loc.write_text(local, encoding='utf-8')
        return umm_ctl.parse_config(c, loc)

    def test_an_agents_lines_follow_its_startup_msg_keys(self):
        cfg = self.parse(SECTIONS_CONF)
        self.assertEqual(cfg.agents['bridge-pi'].startup_messages, [
            'Bridge,ForwardRequest Int 1 Int 0',
            'Bridge,ForwardRequest Int 5500 Int 101',
            'Bridge,ForwardRequest Int 9300 Int 0 Bool[outgoing] true'])

    def test_a_name_that_is_no_agent_is_a_group_of_messages(self):
        cfg = self.parse(SECTIONS_CONF)
        g = cfg.groups['lights']
        self.assertEqual([m.raw_line for m in g.startup_messages], [
            'Relay,RelayRequest Msg{2000,103 Int[1001] 1 Int[1002] 1} Msg{5100,101 Int[index] 0 Bool true}',
            'wait 1',
            '9300,101 Int 1 Char "echo a#b"'])                     # '#' in quotes kept
        self.assertEqual([m.raw_line for m in g.stop_messages], ['5100,101 Int[index] 0 Bool false'])
        self.assertIn('Relay,RelayCancel', g.stop_lines()[-1])
        self.assertIs(umm_ctl._message_group(cfg, 'lights'), g)

    def test_the_ini_sections_around_them_still_read(self):
        cfg = self.parse(SECTIONS_CONF)
        self.assertEqual(cfg.port, 1)
        self.assertIn('umm-relay', cfg.agents)

    def test_a_local_section_replaces_the_whole_list(self):
        cfg = self.parse(SECTIONS_CONF, '[startup.lights]\n5100,101 Int[index] 1 Bool true\n')
        self.assertEqual([m.raw_line for m in cfg.groups['lights'].startup_messages],
                         ['5100,101 Int[index] 1 Bool true'])
        self.assertEqual(len(cfg.groups['lights'].stop_messages), 1)   # not replaced

    def test_old_keys_in_the_local_file_still_override(self):
        conf = SECTIONS_CONF + '\n[agent.radio-capture]\nmodule = media.radio.capture\nafter = manual\n' \
               '\n[startup.radio-capture]\nRadio,Listen Int[index] 1 Char[url] "bbc"\n'
        cfg = self.parse(conf, '[agent.radio-capture]\nstartup_msg = Radio,Listen Int[index] 1 Char[url] "mine"\n')
        self.assertEqual(cfg.agents['radio-capture'].startup_messages,
                         ['Radio,Listen Int[index] 1 Char[url] "mine"'])
        cfg = self.parse(conf, '[group.lights]\nstop_msg = 5100,101 Int[index] 9 Bool false\n')
        self.assertEqual([m.raw_line for m in cfg.groups['lights'].stop_messages],
                         ['5100,101 Int[index] 9 Bool false'])
        self.assertEqual(len(cfg.groups['lights'].startup_messages), 3)       # untouched

    def test_validate_names_the_file_and_line(self):
        cfg = self.parse(SECTIONS_CONF + '\n[startup.umm-relay]\nwait 2\nNoSuch,Thing Int 1\n'
                         '\n[stop.umm-relay]\n5100,101 Int 0 Bool false\n')
        errs = [i for i in cfg.validate() if 'startup.' in i or 'stop.' in i]
        self.assertTrue(any("umm.conf:" in e and "'wait' lines are for groups" in e for e in errs), errs)
        self.assertTrue(any("NoSuch,Thing" in e for e in errs), errs)
        self.assertTrue(any("only a group has stop messages" in e for e in errs), errs)
        self.assertFalse(any('[startup.lights]' in e or '[startup.bridge-pi]' in e for e in errs), errs)


if __name__ == '__main__':
    unittest.main()
