"""
A group whose agents run in a terminal (foreground = true): starting the
group starts none of them here, as each would take over the terminal, and
says how to open each one.  Before, `runumm start GROUP` ran the first one
in the foreground and never came back (in the UMM Manager, a job that never
ended).

    python3 -m unittest tests.test_terminal_group -v
"""

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CONF = """\
[settings]
router   = 127.0.0.1
port     = 5997
log_dir  = {logs}

[agent.look]
module     = umm.modules.parser
group      = tools
after      = manual
name       = Look
foreground = true

[agent.look-more]
module     = umm.modules.parser
group      = tools
after      = manual
name       = LookMore
foreground = true
"""


class TerminalGroupTest(unittest.TestCase):

    def test_starting_the_group_comes_back(self):
        with tempfile.TemporaryDirectory() as d:
            conf = Path(d) / 'tools.conf'
            conf.write_text(CONF.format(logs=Path(d) / 'logs'))
            env = dict(os.environ)
            env.pop('UMM_ROUTER', None)
            r = subprocess.run([sys.executable, str(ROOT / 'umm_ctl.py'), '--config', str(conf),
                                'start', 'tools'], cwd=str(ROOT), stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=60, env=env)
            out = re.sub(r'\x1b\[[0-9;]*m', '', r.stdout + r.stderr)
            self.assertIn('Not started here', out, out)
            self.assertIn('look, look-more', out)
            self.assertIn("./runumm start look'", out)
            self.assertNotIn('Starting foreground', out)


if __name__ == '__main__':
    unittest.main()
