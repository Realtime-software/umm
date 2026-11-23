"""
Security stage 3: agents in C, Ruby and Rust proving an identity.

    python3 -m unittest tests.test_language_identities -v

Each library signs the challenge an authenticating link (umm_link --auth)
adds to INIT, with a key file from `runumm identity new`.  For each one:
attached with the right key, the router records its identity; with a wrong
key, the attach is refused and the agent reports why.  The C case uses a
long identity name, so the signed message spans more than one SHA-512 block.
Each language is skipped when its tools are missing.
"""

from __future__ import annotations

import json
import shutil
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

C_SENSOR = ROOT / 'umm-c' / 'build' / 'example_sensor'
RUBY = shutil.which('ruby')
CARGO = shutil.which('cargo') or next(
    (p for p in [Path.home() / '.cargo' / 'bin' / 'cargo'] if p.exists()), None)
CRATE = ROOT / 'umm-rust'
LONG = 'c-sensor-' + 'x' * 54           # 63 characters: a two-block SHA-512 message

RUBY_AGENT = """
require 'umm'
a = UMM::Agent.new(host: '127.0.0.1', port: ARGV[0].to_i, name: 'RubyAgent',
                   identity: ARGV[1], key_file: ARGV[2])
begin
  a.connect
  puts 'attached'; STDOUT.flush
  sleep 30
rescue UMM::Error => e
  puts e.message; exit 1
end
"""


class _Langs:

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='ummlang'))
        self.conf = self.dir / 'identities.conf'
        for name in (LONG, 'ruby-agent', 'rust-agent'):
            seed = ed25519.new_seed()
            I.write_key(self.dir / f'{name}.key', seed)
            I.add_identity(self.conf, I.Identity(name, ed25519.public_key(seed)))
        I.write_key(self.dir / 'wrong.key', ed25519.new_seed())
        self.procs, self.agents = [], []
        lk = str(self.dir / 'lk')
        self.port = free_port()
        self.spawn([sys.executable, '-m', 'umm.router', '--port', str(self.port),
                    '--link-dir', lk])
        self.assertTrue(wait_listening(self.port))
        self.lport = free_port()
        self.spawn([sys.executable, '-m', 'umm.modules.link', '--router',
                    f'127.0.0.1:{self.port}', '--link-dir', lk, '--listen',
                    f'tcp:{self.lport}@127.0.0.1', '--auth', '--identities', str(self.conf)])
        self.assertTrue(wait_listening(self.lport))

    def spawn(self, cmd, **kw):
        opts = {'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL}
        opts.update(kw)
        p = subprocess.Popen(cmd, cwd=ROOT, **opts)
        self.procs.append(p)
        return p

    def tearDown(self):
        for a in self.agents:
            a.disconnect()
        for p in self.procs:
            p.kill()
            p.wait()

    def facts(self, name, secs=8):
        w = UMMAgent(host='127.0.0.1', port=self.port, process_name='W')
        self.agents.append(w)
        w.connect()
        lists = []
        w.register(1, 111, lambda m: lists.append(
            json.loads(decode_all(m.tdata.value)[0].value.rstrip(b'\x00'))))
        end = time.time() + secs
        while time.time() < end:
            w.send(1, 110)
            time.sleep(0.4)
            if lists:
                f = {a['name']: a.get('facts', {}) for a in lists[-1]['agents']}.get(name)
                if f:
                    return f
        return None

    def refused(self, cmd):
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        return r.stdout + r.stderr


@unittest.skipUnless(C_SENSOR.exists(), "C example not built (make -C umm-c examples)")
class CIdentityTest(_Langs, unittest.TestCase):

    def cmd(self, key):
        return [str(C_SENSOR), '--host', '127.0.0.1', '--port', str(self.lport),
                '--mode', 'subscribe', '--identity', LONG, '--key-file', str(key)]

    def test_c(self):
        self.spawn(self.cmd(self.dir / f'{LONG}.key'))
        self.assertEqual((self.facts('AlarmConsole') or {}).get('identity'), LONG)

    def test_c_wrong_key(self):
        out = subprocess.run(self.cmd(self.dir / 'wrong.key'), cwd=ROOT, capture_output=True,
                             text=True, timeout=30)
        self.assertIn('the attach was refused: proof does not match', out.stderr)


@unittest.skipUnless(RUBY, "ruby is not installed")
class RubyIdentityTest(_Langs, unittest.TestCase):

    def cmd(self, key):
        return [RUBY, '-I', str(ROOT / 'umm-ruby'), '-e', RUBY_AGENT, str(self.lport),
                'ruby-agent', str(key)]

    def test_ruby(self):
        self.spawn(self.cmd(self.dir / 'ruby-agent.key'))
        self.assertEqual((self.facts('RubyAgent') or {}).get('identity'), 'ruby-agent')

    def test_ruby_wrong_key(self):
        self.assertIn('proof does not match', self.refused(self.cmd(self.dir / 'wrong.key')))


@unittest.skipUnless(CARGO, "cargo is not installed")
class RustIdentityTest(_Langs, unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        r = subprocess.run([str(CARGO), 'build', '--release', '--examples', '--quiet'],
                           cwd=CRATE, capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError('cargo build failed:\n' + r.stderr)

    def cmd(self, key):
        return [str(CRATE / 'target' / 'release' / 'examples' / 'watch'), '700', '--router',
                f'127.0.0.1:{self.lport}', '--identity', 'rust-agent', '--key-file', str(key)]

    def test_rust(self):
        self.spawn(self.cmd(self.dir / 'rust-agent.key'))
        self.assertEqual((self.facts('RustWatch') or {}).get('identity'), 'rust-agent')

    def test_rust_wrong_key(self):
        self.assertIn('proof does not match', self.refused(self.cmd(self.dir / 'wrong.key')))


if __name__ == '__main__':
    unittest.main()
