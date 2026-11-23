"""
Security stage 3: supplied agents proving an identity.

    python3 -m unittest tests.test_agent_identity -v

- Every agent's standard options: --identity NAME [--key-file FILE].
- umm.conf: identity = NAME in an agent's section makes runumm start it on
  the authenticated port (auth_port, default 5310) with --identity; runumm
  validate says what is missing.
- End to end: a supplied timer started with --identity attaches through
  umm_link --auth and the router records its identity and tier.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.agent import UMMAgent                                   # noqa: E402
from umm.core import ed25519, identity as I                      # noqa: E402
from umm.core.tlv import decode_all                              # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402

CONF = """[settings]
port = 5300

[agent.router]
module = umm.router
after = -

[agent.secure-timer]
module = umm.modules.timer
after = router
type = 5050
identity = timer-1
{link}"""

LINK = """
[agent.umm-link-auth]
module = umm.modules.link
after = {after}
options = --listen tcp:5310 --auth
"""


class ConfigTest(unittest.TestCase):

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def cfg(self, link='', identity=True):
        import umm_ctl
        (self.dir / 'umm.conf').write_text(CONF.format(link=link))
        if identity:
            seed = ed25519.new_seed()
            I.write_key(self.dir / 'keys' / 'timer-1.key', seed)
            I.add_identity(self.dir / 'identities.conf',
                           I.Identity('timer-1', ed25519.public_key(seed)))
        return umm_ctl.parse_config(self.dir / 'umm.conf')

    def test_command_uses_auth_port(self):
        import umm_ctl
        cfg = self.cfg(LINK.format(after='router'))
        cmd = umm_ctl.ProcessManager(cfg).build_command(cfg.agents['secure-timer'])
        self.assertEqual(cmd[cmd.index('--port') + 1], '5310')
        self.assertEqual(cmd[cmd.index('--identity') + 1], 'timer-1')
        self.assertEqual(cmd[cmd.index('--type') + 1], '5050')
        self.assertEqual([i for i in cfg.validate() if 'timer-1' in i], [])

    def test_validate_reports(self):
        cfg = self.cfg('', identity=False)
        issues = [i for i in cfg.validate() if 'timer-1' in i]
        self.assertTrue(any('not in identities.conf' in i for i in issues))
        self.assertTrue(any('nothing listens' in i for i in issues))
        cfg = self.cfg(LINK.format(after='manual'))
        self.assertTrue(any(i.startswith('WARN') and 'manual' in i for i in cfg.validate()))


class TimerWithIdentityTest(unittest.TestCase):

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='ummai'))
        conf = self.dir / 'identities.conf'
        seed = ed25519.new_seed()
        I.write_key(self.dir / 'timer-1.key', seed)
        I.add_identity(conf, I.Identity('timer-1', ed25519.public_key(seed), 'privileged'))
        self.port, self.procs, self.agents = free_port(), [], []
        lk = str(self.dir / 'lk')
        self.spawn([sys.executable, '-m', 'umm.router', '--port', str(self.port),
                    '--link-dir', lk])
        self.assertTrue(wait_listening(self.port))
        self.lport = free_port()
        self.spawn([sys.executable, '-m', 'umm.modules.link', '--router',
                    f'127.0.0.1:{self.port}', '--link-dir', lk, '--listen',
                    f'tcp:{self.lport}@127.0.0.1', '--auth', '--identities', str(conf)])
        self.assertTrue(wait_listening(self.lport))

    def spawn(self, cmd):
        self.procs.append(subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL))

    def tearDown(self):
        for a in self.agents:
            a.disconnect()
        for p in self.procs:
            p.kill()
            p.wait()

    def test_timer_proves_identity(self):
        self.spawn([sys.executable, '-m', 'umm.modules.timer', '--router', '127.0.0.1',
                    '--port', str(self.lport), '--name', 'SecureTimer', '--type', '5050',
                    '--identity', 'timer-1', '--key-file', str(self.dir / 'timer-1.key')])
        w = UMMAgent(host='127.0.0.1', port=self.port, process_name='Watcher')
        self.agents.append(w)
        lists = []
        w.connect()
        w.register(1, 111, lambda m: lists.append(
            json.loads(decode_all(m.tdata.value)[0].value.rstrip(b'\x00'))))
        facts, end = None, time.time() + 8
        while facts is None and time.time() < end:
            time.sleep(0.4)
            w.send(1, 110)
            time.sleep(0.3)
            if lists:
                facts = {a['name']: a.get('facts', {})
                         for a in lists[-1]['agents']}.get('SecureTimer')
        self.assertIsNotNone(facts, "the timer did not attach")
        self.assertEqual((facts.get('identity'), facts.get('tier')), ('timer-1', 'privileged'))

    def test_missing_key_is_reported(self):
        p = subprocess.run([sys.executable, '-m', 'umm.modules.timer', '--port',
                            str(self.lport), '--identity', 'nobody', '--key-file',
                            str(self.dir / 'none.key')], cwd=ROOT, capture_output=True,
                           text=True, timeout=20)
        self.assertEqual(p.returncode, 2)
        self.assertIn('cannot read its key', p.stderr)


if __name__ == '__main__':
    unittest.main()
