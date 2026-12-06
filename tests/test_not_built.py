"""Compiled agents that are not built: a note, not a warning, saying whether
Set up can build them here or what the machine lacks."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import umm_ctl  # noqa: E402

CONF = """
[settings]
router = umm-c/build/umm_router_bin

[agent.pump-test-rust]
module = umm-rust/target/release/examples/no-such-pump
binary = true
after  = manual

[agent.cobol-test]
module = umm-cobol/build/no-such-service
binary = true
after  = manual
"""


class NotBuiltTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conf = Path(tmp.name) / 'umm.conf'
        conf.write_text(CONF, encoding='utf-8')
        self.cfg = umm_ctl.parse_config(conf)

    def notes(self, tools):
        with mock.patch.object(umm_ctl, '_which', lambda *names: next((n for n in names if n in tools), None)):
            v = umm_ctl.validate_data(self.cfg)
        self.assertFalse([w for w in v['warnings'] if 'not built' in w])
        return [n for n in v['notes'] if 'not built' in n]

    def test_no_tools_says_what_is_missing(self):
        notes = self.notes(set())
        self.assertEqual(len(notes), 2)
        self.assertIn('Rust (cargo', [n for n in notes if 'pump-test-rust' in n][0])
        self.assertIn('GnuCOBOL', [n for n in notes if 'cobol-test' in n][0])

    def test_with_tools_set_up_builds_them(self):
        for n in self.notes({'cargo', 'cobc', 'cc', 'make'}):
            self.assertIn('Set up builds it', n)


if __name__ == '__main__':
    unittest.main()
