"""
The command console agent (umm.modules.cmd_console, nodes stage 3).

    python3 -m unittest tests.test_cmd_console -v

- It finds the umm_cmd agents, with their machines (NAME@NODE) and allowed
  patterns, on mtype 17 and on another mtype (a capability query).
- A command sent to an mtype two machines share runs on both, and their
  output is kept apart, one block per machine; a machine that refuses it
  says so in its own block.
- Kill stops a long command; a request no umm_cmd answers says so.
- Save writes a file per machine, or one; the folder must be inside
  --within; Forget drops requests.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from umm.core.tlv import TLV, TLV_STRING                         # noqa: E402
from umm.modules import cmd_console                              # noqa: E402
from umm.types.builtin import IntType                             # noqa: E402
from test_ms_cmd import _Base, BIN                               # noqa: E402
from test_slow_subscriber import _wait_until                     # noqa: E402

CC = 23


def body(msg) -> dict:
    _, _, _, objs = cmd_console.payload(msg)
    return json.loads(objs[0])


class WithUmmMsTest(unittest.TestCase):
    def test_umm_ms_is_added_once(self):
        self.assertEqual(cmd_console.with_umm_ms(' df -h '), 'df -h | umm_ms')
        self.assertEqual(cmd_console.with_umm_ms('df -h | umm_ms --type 9'), 'df -h | umm_ms --type 9')


class CmdConsoleTest(_Base):

    def setUp(self):
        super().setUp()
        self.d = Path(tempfile.mkdtemp(prefix='ummcc'))
        self.addCleanup(shutil.rmtree, self.d, True)
        allow = self.d / 'mac.allow'
        allow.write_text('echo * | umm_ms *\n')
        self.start_cmd('--allow-file', str(allow), name='CmdMac', node='mac')
        self.start_cmd('--allow-any', name='CmdPi', node='pi')
        self.start_cmd('--allow-any', '--type', '9420', name='CmdOther', node='pi')
        p = subprocess.Popen([sys.executable, '-m', 'umm.modules.cmd_console',
                              '--within', str(self.d)], cwd=ROOT, env=self.env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.procs.append(p)
        self.assertTrue(_wait_until(lambda: 'umm_cmd_console' in self.rt.attached_names()
                                    or p.poll() is not None, 10))
        self.w = self.agent()
        self.reqs = self.watch(self.w, CC, 105)
        self.changed = self.watch(self.w, CC, 106)
        self.results = self.watch(self.w, CC, 102)
        self.done = self.watch(self.w, CC, 109)
        time.sleep(0.3)
        # the console looks for umm_cmd agents when it starts
        self.assertTrue(_wait_until(lambda: len(self.commanders()) == 3, 10), self.commanders())

    def start_cmd(self, *args, name, node):
        env = dict(self.env, UMM_NODE=node)
        p = subprocess.Popen([os.path.join(BIN, 'umm_cmd'), '--name', name] + list(args),
                             env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.procs.append(p)
        self.assertTrue(_wait_until(lambda: name in self.rt.attached_names()
                                    or p.poll() is not None, 10), f"{name} did not attach")

    def commanders(self):
        self.reqs.clear()
        self.w.send(CC, 104, [])
        if not _wait_until(lambda: self.reqs, 3):
            return {}
        return {c['from']: c for c in body(self.reqs[-1])['commanders']}

    def send_run(self, mtype, command, timeout=None):
        tlvs = [IntType().make_tlv(mtype),
                TLV(type_id=TLV_STRING, value=command.encode() + b'\x00')]
        if timeout is not None:
            tlvs.append(IntType().make_tlv(timeout))
        n0 = len(self.results)
        self.w.send(CC, 101, tlvs)
        self.assertTrue(_wait_until(lambda: len(self.results) > n0, 5))
        ints, strs, _, _ = cmd_console.payload(self.results[-1])
        self.assertGreater(ints[0], 0, strs)
        return ints[0]

    def request(self, n):
        for m in reversed(self.changed):
            r = body(m)
            if r['id'] == n:
                return r
        return None

    def finished(self, n, sources):
        r = self.request(n)
        return r is not None and not r['running'] and len(r['sources']) == sources

    def test_finds_the_umm_cmd_agents(self):
        c = self.commanders()
        self.assertEqual(c['CmdMac@mac']['patterns'], ['echo * | umm_ms *'])
        self.assertFalse(c['CmdMac@mac']['any'])
        self.assertTrue(c['CmdPi@pi']['any'])
        self.assertEqual((c['CmdPi@pi']['mtype'], c['CmdOther@pi']['mtype']), (17, 9420))

    def test_one_block_per_machine(self):
        n = self.send_run(17, 'echo hello')
        self.assertTrue(_wait_until(lambda: self.finished(n, 2), 15), self.request(n))
        r = self.request(n)
        self.assertEqual(r['sent'], 'echo hello | umm_ms')
        by = {s['from']: s for s in r['sources']}
        for who in ('CmdMac@mac', 'CmdPi@pi'):
            self.assertEqual((by[who]['exit'], by[who]['lines']), (0, ['hello']), by[who])
        # printf is not in mac's allow-file: mac says so in its block, pi runs it
        n = self.send_run(17, "printf 'one\\ntwo\\n'")
        self.assertTrue(_wait_until(lambda: self.finished(n, 2), 15), self.request(n))
        by = {s['from']: s for s in self.request(n)['sources']}
        self.assertEqual(by['CmdMac@mac']['state'], 'error')
        self.assertIn('not allowed', by['CmdMac@mac']['error'])
        self.assertEqual(by['CmdPi@pi']['lines'], ['one', 'two'])

    def test_kill_and_no_answer(self):
        n = self.send_run(9420, 'sleep 30')
        self.assertTrue(_wait_until(lambda: (self.request(n) or {}).get('running'), 10))
        self.w.send(CC, 103, [IntType().make_tlv(n)])
        self.assertTrue(_wait_until(lambda: self.finished(n, 1), 15), self.request(n))
        self.assertLess(self.request(n)['sources'][0]['exit'], 0)
        n = self.send_run(9555, 'echo nobody')
        self.assertTrue(_wait_until(lambda: 'no umm_cmd answered' in
                                    ((self.request(n) or {}).get('note') or ''), 12))

    def done_text(self):
        self.assertTrue(_wait_until(lambda: self.done, 5))
        ints, strs, bools, _ = cmd_console.payload(self.done.pop())
        return bools[0], strs[0]

    def test_save_and_forget(self):
        n = self.send_run(17, 'echo saved')
        self.assertTrue(_wait_until(lambda: self.finished(n, 2), 15))
        self.w.send(CC, 108, [TLV(type_id=TLV_STRING, value=b'/\x00')])
        ok, text = self.done_text()
        self.assertFalse(ok)
        self.assertIn('not inside', text)
        out = self.d / 'out'
        self.w.send(CC, 108, [TLV(type_id=TLV_STRING, value=str(out).encode() + b'\x00')])
        self.assertTrue(self.done_text()[0])
        self.w.send(CC, 110, [IntType().make_tlv(n)])
        ok, text = self.done_text()
        self.assertTrue(ok, text)
        files = sorted(out.iterdir())
        self.assertEqual(len(files), 2)
        self.assertTrue(any('CmdPi@pi' in f.name for f in files), files)
        self.assertIn('saved', files[0].read_text())
        self.assertIn('# echo saved | umm_ms', files[0].read_text())
        self.w.send(CC, 110, [IntType().make_tlv(n),
                              TLV(type_id=7, value=b'\x00\x00\x00\x01')])   # Bool true
        self.assertTrue(self.done_text()[0])
        self.assertEqual(len(list(out.iterdir())), 3)
        self.w.send(CC, 111, [IntType().make_tlv(0)])                      # every finished one
        self.assertTrue(self.done_text()[0])
        self.assertTrue(_wait_until(lambda: self.reqs and body(self.reqs[-1])['requests'] == [], 5))


if __name__ == '__main__':
    unittest.main()
