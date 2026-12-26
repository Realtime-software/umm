"""
runumm keep: an agent's settings, saved for its next start.

    python3 -m unittest tests.test_keep -v

- They go in [startup.NAME] of umm.local.conf, in place of the same messages
  (and the subtypes given with --instead); other lines, comments and
  sections stay as they are, and the old file is kept.
- The first time, umm.conf's other lines for the agent come too, because the
  new section replaces umm.conf's whole.
- Refused, with nothing written: what is not one message, another mtype.
- [permissions]: a sender cannot leave the supervisor a message to send that
  is guarded more closely than NodeKeep.
"""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import umm_ctl  # noqa: E402
from umm import nodes  # noqa: E402

CONF = """
[settings]
port = 5399
{more}
[agent.supervisor]
module = umm.modules.supervisor

[agent.camera]
module = media.camera.camera
name   = Camera

[startup.camera]
7401,104 Int 1
7401,102
"""


class Keep(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conf = Path(self.tmp.name) / 'umm.conf'
        self.local = Path(self.tmp.name) / 'umm.local.conf'
        self.conf.write_text(CONF.format(more=''))

    def cfg(self):
        return umm_ctl.parse_config(self.conf, self.local if self.local.exists() else None)

    def keep(self, *words, name='Camera'):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return umm_ctl.cmd_keep(self.cfg(), name, list(words))

    def lines(self):
        return self.cfg().agents['camera'].startup_messages

    def test_first_time_brings_the_other_lines(self):
        self.assertEqual(self.keep('7401,104 Int 2'), 0)
        self.assertEqual(self.lines(), ['7401,102', '7401,104 Int 2'])
        self.assertEqual(self.keep('7401,104 Int 3'), 0)
        self.assertEqual(self.lines(), ['7401,102', '7401,104 Int 3'])

    def test_the_rest_of_the_file_stays(self):
        self.local.write_text('# mine\n[settings]\nrouter_id = 1.1\n\n[startup.camera]\n'
                              '# why\n7401,104 Int 1   # old\n7401,102\n\n'
                              '[startup.other]\n7401,104 Int 9\n')
        was = self.local.read_text()
        self.assertEqual(self.keep('7401,104 Char "a#b \u00ae"'), 0)
        self.assertEqual(self.local.read_text(encoding='utf-8'),
                         was.replace('7401,104 Int 1   # old', '7401,104 Char "a#b \u00ae"'))
        self.assertEqual((self.local.parent / 'umm.local.conf.bak').read_text(), was)

    def test_instead(self):
        self.local.write_text('[startup.camera]\n7401,101 Int 1\n7401,105\n7401,102 Int 2\n[settings]\n')
        self.assertEqual(self.keep('--instead', '101,102', '7401,103'), 0)
        self.assertEqual(self.lines(), ['7401,103', '7401,105'])

    def test_an_empty_section_and_no_newline_at_the_end(self):
        self.local.write_text('[startup.camera]\n\n[settings]\nrouter_id = 1.1')
        self.assertEqual(self.keep('7401,104'), 0)
        self.assertEqual(self.local.read_text(),
                         '[startup.camera]\n7401,104\n\n[settings]\nrouter_id = 1.1\n')

    def test_refused(self):
        for words in (['nonsense'], ['7401,1\n[settings]'], ['7401,1', '7402,1'], [], ['# x'],
                      ['7401,1  # x'], ['7401,1 Char "open'], ['--instead', 'x', '7401,1'], ['7401,1\u2028[settings]']):
            self.assertNotEqual(self.keep(*words), 0, words)
        self.assertNotEqual(self.keep('7401,1', name='nobody'), 0)
        self.assertFalse(self.local.exists())

    def test_the_console_keeps_the_quotes(self):
        sys.path.insert(0, str(ROOT / 'umm_gui'))
        import server
        from umm.core.tlv import decode_all
        line = 'Camera,Settings Char[mic] "test"'
        sent = server.build_tlvs([{'type_id': 8, 'value': line, 'exact': True},
                                  {'type_id': 8, 'value': '', 'exact': True}])
        self.assertEqual([t.value for t in decode_all(sent)], [line.encode() + b'\0', b'\0'])

    def test_permissions(self):
        class Client:
            pass
        self.conf.write_text(CONF.format(more='mode = restricted\n[permissions]\n'
                                              '7401,104 = privileged\n'))
        svc = nodes.NodeService(Client(), 'here', self.conf)
        cfg = svc.config()
        cfg.mode = 'restricted'
        self.assertIn('guards', svc.keep_refusal(['7401,104']))
        self.assertIsNone(svc.keep_refusal(['7401,105']))
        cfg.mode = 'open'
        self.assertIsNone(svc.keep_refusal(['7401,104']))
        self.assertIn('own services', svc.keep_refusal(['12,103 Char "x"']))
        self.assertIn('too much', svc.keep_refusal(['7401,104'] * 1000))


if __name__ == '__main__':
    unittest.main()
