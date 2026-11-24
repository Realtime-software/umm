"""
Security stage 4: sealed fields in C, Ruby and Rust, with Python.

    python3 -m unittest tests.test_language_seal -v

Across a router, both ways, with one key file (keys/seal/door.key):
- C: example_sensor --key door publishes sealed readings that Python opens;
  its subscriber opens readings Python sealed (and applies its threshold).
- Ruby: a script seals a message Python opens, and opens one Python sealed.
- Rust: watch --seal seals one Python opens; watch --key opens Python's.
The self-tests (make test-seal, cargo test) check each library against
RFC 8439 and Python's match tokens.  Each language is skipped when its
tools are missing.
"""

from __future__ import annotations

import os
import shutil
import struct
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
from umm.core.seal import new_key, write_key                     # noqa: E402
from umm.core.tlv import TLV, TLV_FLOAT, TLV_INT, TLV_STRING     # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402

C_SENSOR = ROOT / 'umm-c' / 'build' / 'example_sensor'
RUBY = shutil.which('ruby')
CARGO = shutil.which('cargo') or next(
    (p for p in [Path.home() / '.cargo' / 'bin' / 'cargo'] if p.exists()), None)
WATCH = ROOT / 'umm-rust' / 'target' / 'release' / 'examples' / 'watch'

RUBY_SEAL = """
require 'umm'
port, mode = ARGV[0].to_i, ARGV[1]
a = UMM::Agent.new(host: '127.0.0.1', port: port, name: 'RubySeal', keys: ['door']).connect
if mode == 'send'
  a.publish(700, 101, [a.keyring.seal('door', 700, 101, [UMM.int(7), UMM.string('from ruby')])])
  sleep 0.5
else
  a.subscribe(700, 102) do |m|
    f = a.keyring.open_all(m.fields, 700, 102, check_replay: true)
    puts "opened: #{f.map(&:to_ruby).inspect}"; STDOUT.flush
    exit 0
  end
  puts 'ready'; STDOUT.flush
  a.run
end
"""


class _Base(unittest.TestCase):

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='ummls'))
        self.key = new_key()
        write_key(self.dir / 'keys' / 'seal' / 'door.key', self.key)
        self.procs, self.agents = [], []
        self.port = free_port()
        self.spawn([sys.executable, '-m', 'umm.router', '--port', str(self.port)])
        self.assertTrue(wait_listening(self.port))

    def spawn(self, cmd, **kw):
        opts = {'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL, 'cwd': self.dir,
                'env': dict(os.environ, PYTHONPATH=str(ROOT))}
        opts.update(kw)
        p = subprocess.Popen(cmd, **opts)
        self.procs.append(p)
        if opts['stdout'] == subprocess.PIPE:
            import threading
            p.lines = []
            threading.Thread(target=lambda: p.lines.extend(iter(p.stdout.readline, '')),
                             daemon=True).start()
        return p

    def tearDown(self):
        for a in self.agents:
            try:
                a.disconnect()
            except Exception:
                pass
        for p in self.procs:
            p.kill()
            p.wait()

    def py(self, name='Py'):
        a = UMMAgent(host='127.0.0.1', port=self.port, process_name=name)
        a.keyring.add('door', self.key)
        self.agents.append(a)
        a.connect()
        return a

    def wait(self, cond, secs=8):
        end = time.time() + secs
        while not cond() and time.time() < end:
            time.sleep(0.05)
        return cond()

    def wait_line(self, proc, text, secs=8):
        end = time.time() + secs
        while time.time() < end:
            for line in list(proc.lines):
                if text in line:
                    return line
            time.sleep(0.05)
        self.fail(f"no {text!r} in {proc.lines}")

@unittest.skipUnless(C_SENSOR.exists(), "C example not built (make -C umm-c examples)")
class CSealTest(_Base):

    def test_c_seals_python_opens(self):
        py, got = self.py(), []
        py.register(100, 1, lambda m: got.append(m))
        time.sleep(0.3)
        self.spawn([str(C_SENSOR), '--host', '127.0.0.1', '--port', str(self.port),
                    '--mode', 'publish', '--key', 'door'])
        self.assertTrue(self.wait(lambda: got))
        fields = py.open(got[0])
        self.assertEqual(fields[0].type_id, TLV_FLOAT)
        self.assertGreater(struct.unpack('!d', fields[0].value)[0], 50.0)

    def test_python_seals_c_opens(self):
        c = self.spawn([str(C_SENSOR), '--host', '127.0.0.1', '--port', str(self.port),
                        '--mode', 'subscribe', '--threshold', '80', '--key', 'door'],
                       stdout=subprocess.PIPE, text=True)
        self.wait_line(c, 'Registered')
        py = self.py()
        time.sleep(0.3)
        py.send(100, 1, [py.seal('door', 100, 1, [TLV(type_id=TLV_FLOAT,
                                                       value=struct.pack('!d', 91.5))])])
        self.assertIn('Sealed reading 91.5°C  ALERT', self.wait_line(c, 'Sealed reading'))


@unittest.skipUnless(RUBY, "ruby is not installed")
class RubySealTest(_Base):

    def ruby(self, mode, **kw):
        return self.spawn([RUBY, '-I', str(ROOT / 'umm-ruby'), '-e', RUBY_SEAL,
                           str(self.port), mode], **kw)

    def test_ruby_seals_python_opens(self):
        py, got = self.py(), []
        py.register(700, 101, lambda m: got.append(m))
        time.sleep(0.3)
        self.ruby('send')
        self.assertTrue(self.wait(lambda: got))
        f = py.open(got[0])
        self.assertEqual((struct.unpack('!i', f[0].value)[0], f[1].value), (7, b'from ruby\0'))

    def test_python_seals_ruby_opens(self):
        r = self.ruby('receive', stdout=subprocess.PIPE, text=True)
        self.wait_line(r, 'ready')
        py = self.py()
        time.sleep(0.3)
        py.send(700, 102, [py.seal('door', 700, 102, [TLV(type_id=TLV_INT, value=struct.pack('!i', 42))])])
        self.assertIn('opened: [42]', self.wait_line(r, 'opened'))


@unittest.skipUnless(CARGO, "cargo is not installed")
class RustSealTest(_Base):

    @classmethod
    def setUpClass(cls):
        r = subprocess.run([str(CARGO), 'build', '--release', '--examples', '--quiet'],
                           cwd=ROOT / 'umm-rust', capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError('cargo build failed:\n' + r.stderr)

    def test_rust_seals_python_opens(self):
        py, got = self.py(), []
        py.register(700, 101, lambda m: got.append(m))
        time.sleep(0.3)
        self.spawn([str(WATCH), '700', '101', '--router', f'127.0.0.1:{self.port}',
                    '--key', 'door', '--seal', 'door'])
        self.assertTrue(self.wait(lambda: got))
        f = py.open(got[0])
        self.assertEqual((struct.unpack('!i', f[0].value)[0], f[1].value), (7, b'from rust\0'))

    def test_python_seals_rust_opens(self):
        w = self.spawn([str(WATCH), '700', '102', '--router', f'127.0.0.1:{self.port}',
                        '--key', 'door', '--count', '1'], stdout=subprocess.PIPE, text=True)
        self.wait_line(w, 'watching')
        py = self.py()
        time.sleep(0.3)
        py.send(700, 102, [py.seal('door', 700, 102, [TLV(type_id=TLV_INT, value=struct.pack('!i', 42)),
                                                      TLV(type_id=TLV_STRING, value=b'hi\0')])])
        self.assertIn('sealed{2=42 8="hi"}', self.wait_line(w, 'sealed'))


if __name__ == '__main__':
    unittest.main()
