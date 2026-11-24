"""
The parser shows another router's messages through a bridge (--from-router).

    python3 -m unittest tests.test_parser_remote -v

Router A (1.1) and router B (1.2) joined by a bridge; a parser on A with
--from-router 1.2 --mtype 5001 shows what an agent publishes on B, tagged
RouterId 1.2 on channel 7 — and nothing B did not publish.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.agent import UMMAgent                                   # noqa: E402
from umm.types.builtin import IntType, BoolType                  # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402


class ParserFromRouterTest(unittest.TestCase):

    def setUp(self):
        self.procs = []
        self.pa = free_port()
        self.spawn([sys.executable, '-m', 'umm.router', '--port', str(self.pa), '--id', '1.1'])
        self.assertTrue(wait_listening(self.pa))
        self.pb = free_port()                       # chosen after A took port+1
        self.spawn([sys.executable, '-m', 'umm.router', '--port', str(self.pb), '--id', '1.2'])
        self.assertTrue(wait_listening(self.pb))
        self.spawn([sys.executable, '-m', 'umm.modules.bridge', '--router-a',
                    f'127.0.0.1:{self.pa}', '--router-b', f'127.0.0.1:{self.pb}'])
        time.sleep(2)

    def spawn(self, cmd, **kw):
        opts = {'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL}
        opts.update(kw)
        p = subprocess.Popen(cmd, cwd=ROOT, **opts)
        self.procs.append(p)
        return p

    def tearDown(self):
        for p in self.procs:
            p.kill()
            p.wait()

    def test_from_router(self):
        parser = self.spawn([sys.executable, '-m', 'umm.modules.parser', '--router', '127.0.0.1',
                             '--port', str(self.pa), '--from-router', '1.2', '--mtype', '5001',
                             '--no-color'], stdout=subprocess.PIPE, text=True,
                            env=dict(os.environ, PYTHONPATH=str(ROOT)))
        time.sleep(2.5)                              # the bridge mirrors the subscription
        pump = UMMAgent(host='127.0.0.1', port=self.pb, process_name='Pump')
        pump.connect()
        pump.send(5001, 102, [IntType().make_tlv(3), BoolType().make_tlv(True)])
        pump.send(5002, 102, [IntType().make_tlv(9)])          # not asked for
        time.sleep(1.5)
        pump.disconnect()
        parser.terminate()
        out = parser.communicate(timeout=10)[0]
        self.assertIn('from router 1.2 through the bridge', out)
        lines = [l for l in out.splitlines() if 'RouterId 1.2' in l]
        self.assertEqual(len(lines), 1, out)
        self.assertIn('ch=7', lines[0])
        self.assertIn('Int 3', lines[0])

    def test_bad_router_id(self):
        r = subprocess.run([sys.executable, '-m', 'umm.modules.parser', '--port', str(self.pa),
                            '--from-router', 'pi'], cwd=ROOT, capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn('SITE.NODE', r.stderr)


if __name__ == '__main__':
    unittest.main()
