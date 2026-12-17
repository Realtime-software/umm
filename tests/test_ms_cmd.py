"""
umm_ms (standard input as messages) and umm_cmd (run command lines).

    python3 -m unittest discover -s tests -v

umm_ms, mtype 16 by default:
    101 Line   Int request_id · Int seq · Char text
    102 End    Int request_id · Int count

umm_cmd, mtype 17 by default:
    101 Run      Int request_id · Char command · [Int timeout]
    102 Started  Int request_id · MsgRef · Int pid
    103 Exit     Int request_id · MsgRef · Int exit_code · Char stderr_tail
    104 Error    Int request_id · MsgRef · Char reason
    105 Kill     Int request_id
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from umm.agent import UMMAgent                                    # noqa: E402
from umm.core.messages import Channel                             # noqa: E402
from umm.core.tlv import decode_all, TLV_INT, TLV_STRING          # noqa: E402
from umm.modules.bridge import BridgeModule                       # noqa: E402
from umm.modules.cmd import AllowList                             # noqa: E402
from umm.types.builtin import IntType                              # noqa: E402

from test_slow_subscriber import _RouterThread, _wait_until       # noqa: E402

MS, CMD = 16, 17
BIN = os.path.join(ROOT, 'bin')
WINDOWS = os.name == 'nt'


def tool(name: str) -> str:
    """bin/umm_ms or bin/umm_cmd, or their .cmd twins on Windows."""
    return os.path.join(BIN, name + ('.cmd' if WINDOWS else ''))


def fields(msg) -> list:
    """Payload as Python values (Int → int, Char → str, others → bytes)."""
    out = []
    for t in decode_all(msg.tdata.value):
        if t.type_id == TLV_INT:
            out.append(IntType().unpack(t.value))
        elif t.type_id == TLV_STRING:
            out.append(t.value.rstrip(b'\x00').decode('utf-8'))
        else:
            out.append(t.value)
    return out


class _Base(unittest.TestCase):

    def setUp(self):
        import logging
        logging.getLogger('umm').setLevel(logging.CRITICAL)
        self.procs, self.agents, self.extra = [], [], []
        self.rt = _RouterThread()
        self.rt.start()
        self.env = dict(os.environ, UMM_ROUTER=f'127.0.0.1:{self.rt.port}',
                        PYTHONPATH=ROOT, UMM_NODE='testnode', UMM_PYTHON=sys.executable)

    def tearDown(self):
        for p in self.procs:
            if WINDOWS:     # the .cmd's Python too, not only cmd.exe
                subprocess.run(['taskkill', '/T', '/F', '/PID', str(p.pid)],
                               capture_output=True)
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
        for a in self.agents:
            try:
                a.disconnect()
            except Exception:
                pass
        for x in self.extra:
            x.stop()
        self.rt.stop()

    def agent(self, name='Watcher', router=None):
        r = router or self.rt
        a = UMMAgent(host='127.0.0.1', port=r.port, process_name=name)
        self.assertTrue(a.connect())
        self.agents.append(a)
        return a

    def watch(self, agent, mtype, subtype, channel=1):
        got = []
        agent.register(mtype, subtype, lambda m: got.append(m), channel=channel)
        return got

    def ms(self, data: bytes, *args, env=None):
        p = subprocess.run([tool('umm_ms')] + list(args), input=data,
                           env=env or self.env, timeout=20, capture_output=True)
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        return p


class UmmMsTest(_Base):

    def test_lines_then_end(self):
        w = self.agent()
        lines, ends = self.watch(w, MS, 101), self.watch(w, MS, 102)
        time.sleep(0.2)
        self.ms(b'alpha\nbeta\ngamma\n')
        self.assertTrue(_wait_until(lambda: len(ends) == 1, 3))
        self.assertEqual([fields(m) for m in lines],
                         [[0, 1, 'alpha'], [0, 2, 'beta'], [0, 3, 'gamma']])
        self.assertEqual(fields(ends[0]), [0, 3])

    def test_type_option(self):
        w = self.agent()
        got = self.watch(w, 9301, 101)
        time.sleep(0.2)
        self.ms(b'x\n', '--type', '9301')
        self.assertTrue(_wait_until(lambda: len(got) == 1, 3))

    def test_refuses_umm_cmds_mtype(self):
        # Inside a command, umm_cmd says its mtype; umm_ms must not use it,
        # or its Lines would read as Run commands.
        env = dict(self.env, UMM_CMD_TYPE='9300')
        p = subprocess.run([tool('umm_ms'), '--type', '9300'], input=b'x\n',
                           env=env, timeout=20, capture_output=True)
        self.assertEqual(p.returncode, 2)
        self.assertIn(b'mtype of its own', p.stderr)

    def test_abbreviated_option_is_an_error(self):
        p = subprocess.run([tool('umm_ms'), '--ty', '9300'], input=b'',
                           env=self.env, timeout=20, capture_output=True)
        self.assertNotEqual(p.returncode, 0)

    def test_chunks(self):
        w = self.agent()
        lines = self.watch(w, MS, 101)
        time.sleep(0.2)
        self.ms(b'abcdefghij', '--chunk', '4')
        self.assertTrue(_wait_until(lambda: len(lines) == 3, 3))
        self.assertEqual([fields(m)[2] for m in lines], ['abcd', 'efgh', 'ij'])

    def test_request_id_from_environment(self):
        w = self.agent()
        lines = self.watch(w, MS, 101)
        time.sleep(0.2)
        self.ms(b'hello\n', env=dict(self.env, UMM_REQUEST_ID='42'))
        self.assertTrue(_wait_until(lambda: len(lines) == 1, 3))
        self.assertEqual(fields(lines[0])[0], 42)

    def test_request_id_option_overrides_environment(self):
        w = self.agent()
        lines, ends = self.watch(w, MS, 101), self.watch(w, MS, 102)
        time.sleep(0.2)
        self.ms(b'hello\n', '--request-id', '7', env=dict(self.env, UMM_REQUEST_ID='42'))
        self.assertTrue(_wait_until(lambda: len(ends) == 1, 3))
        self.assertEqual(fields(lines[0])[0], 7)
        self.assertEqual(fields(ends[0])[0], 7)

    def test_unicode_and_last_line_without_newline(self):
        w = self.agent()
        lines = self.watch(w, MS, 101)
        time.sleep(0.2)
        self.ms('Größe 12°C\nend'.encode())
        self.assertTrue(_wait_until(lambda: len(lines) == 2, 3))
        self.assertEqual([fields(m)[2] for m in lines], ['Größe 12°C', 'end'])


class AllowListTest(unittest.TestCase):

    def allow(self, text):
        f = tempfile.NamedTemporaryFile('w', suffix='.allow', delete=False)
        f.write(text)
        f.close()
        self.addCleanup(os.unlink, f.name)
        return AllowList.load(f.name)

    def test_exact_and_wildcards(self):
        a = self.allow("# comment\ndf -h | umm_ms\nsystemctl status *\n"
                       "tail -n * /var/log/syslog | umm_ms *\n")
        self.assertTrue(a.permits('df -h | umm_ms'))
        self.assertTrue(a.permits('systemctl status pump.service'))
        self.assertTrue(a.permits('tail -n 50 /var/log/syslog | umm_ms --type 9301'))
        self.assertTrue(a.permits('tail -n 50 /var/log/syslog | umm_ms'))   # trailing ' *' optional
        self.assertFalse(a.permits('tail -n 50 /var/log/syslog | umm_ms; reboot'))
        self.assertFalse(a.permits('df -h'))
        self.assertFalse(a.permits('uptime'))

    def test_wildcard_cannot_smuggle_shell_syntax(self):
        a = self.allow("systemctl status *\n")
        for bad in ('systemctl status x; rm -rf /', 'systemctl status $(reboot)',
                    'systemctl status `reboot`', 'systemctl status x && reboot',
                    'systemctl status x | sh', "systemctl status 'x'; reboot",
                    'systemctl status x > /etc/passwd', 'systemctl status x\nreboot'):
            self.assertFalse(a.permits(bad), bad)


class _CmdBase(_Base):

    def start_cmd(self, *args, router=None, name='Cmd'):
        r = router or self.rt
        env = dict(self.env, UMM_ROUTER=f'127.0.0.1:{r.port}')
        p = subprocess.Popen([tool('umm_cmd'), '--name', name] + list(args),
                             env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.procs.append(p)
        self.assertTrue(_wait_until(lambda: name in r.attached_names() or p.poll() is not None, 10),
                        "umm_cmd did not attach")
        if p.poll() is not None:
            self.fail("umm_cmd exited: " + p.stderr.read().decode())
        return p

    def run_cmd(self, agent, request_id, command, timeout=None, mtype=CMD):
        from umm.core.tlv import TLV
        tlvs = [IntType().make_tlv(request_id)]
        tlvs.append(TLV(type_id=TLV_STRING, value=command.encode() + b'\x00'))
        if timeout is not None:
            tlvs.append(IntType().make_tlv(timeout))
        agent.send(mtype, 101, tlvs)

    def replies(self, agent, mtype=CMD, channel=1):
        return {st: self.watch(agent, mtype, st, channel) for st in (102, 103, 104)}


@unittest.skipIf(WINDOWS, 'Unix shell commands: WindowsCmdTest covers Windows')
class UmmCmdTest(_CmdBase):

    # ── starting ──────────────────────────────────────────────────────────────

    def test_refuses_to_start_without_a_safety_choice(self):
        p = subprocess.run([tool('umm_cmd')], env=self.env,
                           timeout=20, capture_output=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn(b'--allow', p.stderr)

    # ── running ───────────────────────────────────────────────────────────────

    def test_run_pipe_into_umm_ms(self):
        self.start_cmd('--allow-any')
        w = self.agent()
        r = self.replies(w)
        lines = self.watch(w, MS, 101)
        time.sleep(0.3)
        self.run_cmd(w, 7, "printf 'one\\ntwo\\n' | umm_ms")
        self.assertTrue(_wait_until(lambda: r[103], 10), "no Exit")
        self.assertEqual(fields(r[102][0])[0], 7)
        rid, _ref, code, _err, source = fields(r[103][0])
        self.assertEqual((rid, code), (7, 0))
        self.assertEqual(source, 'Cmd@testnode')              # NAME@NODE
        self.assertEqual(fields(r[102][0])[-1], source)
        self.assertTrue(_wait_until(lambda: len(lines) == 2, 3))
        self.assertEqual([fields(m) for m in lines],
                         [[7, 1, 'one', source], [7, 2, 'two', source]])

    def test_run_without_a_request_id(self):
        # the id is made up by umm_cmd and sent back in Started, Exit and
        # umm_ms's Lines
        from umm.core.tlv import TLV
        self.start_cmd('--allow-any')
        w = self.agent()
        r = self.replies(w)
        lines = self.watch(w, MS, 101)
        time.sleep(0.3)
        w.send(CMD, 101, [TLV(type_id=TLV_STRING, value=b"printf 'hi\\n' | umm_ms\x00")])
        self.assertTrue(_wait_until(lambda: r[103], 10), r[104] and fields(r[104][0]))
        rid = fields(r[102][0])[0]
        self.assertGreater(rid, 0)
        self.assertEqual(fields(r[103][0])[0], rid)
        self.assertTrue(_wait_until(lambda: lines, 3))
        self.assertEqual(fields(lines[0])[:3], [rid, 1, 'hi'])

    def test_exit_code_and_stderr(self):
        self.start_cmd('--allow-any')
        w = self.agent()
        r = self.replies(w)
        time.sleep(0.3)
        self.run_cmd(w, 1, 'echo oops >&2; exit 3')
        self.assertTrue(_wait_until(lambda: r[103], 10))
        _rid, _ref, code, err, _from = fields(r[103][0])
        self.assertEqual(code, 3)
        self.assertIn('oops', err)

    def test_pipeline_failure_is_reported(self):
        """pipefail: a failing first command is not hidden by umm_ms succeeding."""
        self.start_cmd('--allow-any')
        w = self.agent()
        r = self.replies(w)
        time.sleep(0.3)
        self.run_cmd(w, 2, 'false | umm_ms')
        self.assertTrue(_wait_until(lambda: r[103], 10))
        self.assertNotEqual(fields(r[103][0])[2], 0)

    def test_kill(self):
        self.start_cmd('--allow-any')
        w = self.agent()
        r = self.replies(w)
        time.sleep(0.3)
        self.run_cmd(w, 9, 'sleep 30')
        self.assertTrue(_wait_until(lambda: r[102], 10))
        w.send(CMD, 105, [IntType().make_tlv(9)])
        self.assertTrue(_wait_until(lambda: r[103], 10), "Kill did not end the command")
        self.assertLess(fields(r[103][0])[2], 0)              # ended by a signal

    def test_timeout(self):
        self.start_cmd('--allow-any')
        w = self.agent()
        r = self.replies(w)
        time.sleep(0.3)
        self.run_cmd(w, 4, 'sleep 30', timeout=1)
        self.assertTrue(_wait_until(lambda: r[104], 10), "no timeout Error")
        self.assertIn('timed out', fields(r[104][0])[2])
        self.assertTrue(_wait_until(lambda: r[103], 10))

    def test_allow_file_refusal(self):
        f = tempfile.NamedTemporaryFile('w', suffix='.allow', delete=False)
        f.write('uptime\n')
        f.close()
        self.addCleanup(os.unlink, f.name)
        self.start_cmd('--allow-file', f.name)
        w = self.agent()
        r = self.replies(w)
        time.sleep(0.3)
        self.run_cmd(w, 5, 'uptime; touch /tmp/umm_cmd_should_not_exist')
        self.assertTrue(_wait_until(lambda: r[104], 10))
        self.assertIn('not allowed', fields(r[104][0])[2])
        self.assertEqual(r[102], [])
        self.assertFalse(os.path.exists('/tmp/umm_cmd_should_not_exist'))

    def test_allowed_lists_the_patterns(self):
        # Allowed (106) -> AllowedList (107): the allow-file's patterns, or any;
        # with NAME@NODE, from each umm_cmd on the mtype
        f = tempfile.NamedTemporaryFile('w', suffix='.allow', delete=False)
        f.write('# a comment\nuptime | umm_ms *\ndf -h | umm_ms *\n')
        f.close()
        self.addCleanup(os.unlink, f.name)
        self.start_cmd('--allow-file', f.name, '--type', '9410', name='CmdF')
        self.start_cmd('--allow-any', '--type', '9410', name='CmdAny2')
        w = self.agent()
        got = self.watch(w, 9410, 107)
        time.sleep(0.3)
        w.send(9410, 106, [IntType().make_tlv(42)])
        self.assertTrue(_wait_until(lambda: len(got) == 2, 10), got)
        lists = {}
        for m in got:
            rid, _ref, body = fields(m)
            self.assertEqual(rid, 42)
            d = json.loads(body.rstrip(b'\x00'))
            lists[d['from']] = d
        self.assertEqual(lists['CmdF@testnode']['patterns'], ['uptime | umm_ms *', 'df -h | umm_ms *'])
        self.assertFalse(lists['CmdF@testnode']['any'])
        self.assertEqual((lists['CmdF@testnode']['node'], lists['CmdF@testnode']['mtype']), ('testnode', 9410))
        self.assertTrue(lists['CmdAny2@testnode']['any'])
        self.assertEqual(lists['CmdAny2@testnode']['patterns'], [])

    def test_last_allow_option_wins(self):
        # runumm adds options after umm.conf's: --allow-any must replace the
        # --allow-file there, and an --allow-file after it must replace it back
        f = tempfile.NamedTemporaryFile('w', suffix='.allow', delete=False)
        f.write('uptime\n')
        f.close()
        self.addCleanup(os.unlink, f.name)
        self.start_cmd('--allow-file', f.name, '--allow-any', name='CmdAny')
        w = self.agent()
        r = self.replies(w)
        time.sleep(0.3)
        self.run_cmd(w, 6, 'echo not-in-the-file')
        self.assertTrue(_wait_until(lambda: r[103], 10))
        self.assertEqual(r[104], [])

    def test_type_option_and_two_nodes_on_one_mtype(self):
        """Two umm_cmd agents on the same mtype both run the command."""
        self.start_cmd('--allow-any', '--type', '9400', name='CmdA')
        self.start_cmd('--allow-any', '--type', '9400', name='CmdB')
        w = self.agent()
        r = self.replies(w, mtype=9400)
        time.sleep(0.3)
        self.run_cmd(w, 3, 'true', mtype=9400)
        self.assertTrue(_wait_until(lambda: len(r[103]) == 2, 10))

    def test_across_a_bridge(self):
        """Controller on router A; umm_cmd on router B.  The bridge's own
        options forward A's Run to B and B's replies and output back to A
        — umm_cmd knows nothing about the bridge."""
        rb = _RouterThread(router_id=(1 << 16) | 2)
        rb.start()
        self.extra.append(rb)
        ra_id = (1 << 16) | 1
        # restart router A with a known id
        self.rt.stop()
        self.rt = _RouterThread(router_id=ra_id)
        self.rt.start()
        br = BridgeModule(host_a='127.0.0.1', port_a=self.rt.port,
                          host_b='127.0.0.1', port_b=rb.port, reconnect_delay=0.5,
                          forwards_to_b=[(CMD, 101), (CMD, 105)],
                          forwards_to_a=[(CMD, 0), (MS, 0)])
        br.start()
        self.extra.append(br)
        self.assertTrue(_wait_until(lambda: br.status()['sides']['B']['connected'], 5))

        self.start_cmd('--allow-any', router=rb, name='RemoteCmd')
        w = self.agent(router=self.rt)
        exits, lines = [], []
        w.register(CMD, 103, lambda m: exits.append(m), channel=int(Channel.BRIDGE))
        w.register(MS, 101, lambda m: lines.append(m), channel=int(Channel.BRIDGE))
        time.sleep(2.0)
        self.run_cmd(w, 11, 'echo from-b | umm_ms')
        self.assertTrue(_wait_until(lambda: exits and lines, 10),
                        f"exits={len(exits)} lines={len(lines)}")
        self.assertEqual(fields(lines[0])[:3], [11, 1, 'from-b'])   # the RouterId comes last
        self.assertEqual(fields(exits[0])[0], 11)

    def test_old_from_router_option_is_accepted(self):
        p = subprocess.run([tool('umm_cmd'), '--allow-any', '--from-router', '1.1',
                            '--help'], env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(p.returncode, 0)



@unittest.skipUnless(WINDOWS, 'PowerShell command lines: Windows only')
class WindowsCmdTest(_CmdBase):
    """umm_cmd on Windows: command lines run with PowerShell, | umm_ms finds
    bin\\umm_ms.cmd, and Kill ends the whole pipeline."""

    def test_run_pipe_into_umm_ms(self):
        self.start_cmd('--allow-any')
        w = self.agent()
        r = self.replies(w)
        lines = self.watch(w, MS, 101)
        time.sleep(0.3)
        self.run_cmd(w, 7, "'one', 'two' | umm_ms")
        self.assertTrue(_wait_until(lambda: r[103], 20), "no Exit")
        self.assertEqual(fields(r[103][0])[2], 0)
        self.assertTrue(_wait_until(lambda: len(lines) == 2, 5))
        self.assertEqual([fields(m)[2] for m in lines], ['one', 'two'])

    def test_exit_code_and_stderr(self):
        self.start_cmd('--allow-any')
        w = self.agent()
        r = self.replies(w)
        time.sleep(0.3)
        self.run_cmd(w, 1, "[Console]::Error.WriteLine('oops'); exit 3")
        self.assertTrue(_wait_until(lambda: r[103], 20))
        _rid, _ref, code, err, _from = fields(r[103][0])
        self.assertEqual(code, 3)
        self.assertIn('oops', err)

    def test_kill(self):
        self.start_cmd('--allow-any')
        w = self.agent()
        r = self.replies(w)
        time.sleep(0.3)
        self.run_cmd(w, 9, 'Start-Sleep 30')
        self.assertTrue(_wait_until(lambda: r[102], 20))
        t0 = time.time()
        w.send(CMD, 105, [IntType().make_tlv(9)])
        self.assertTrue(_wait_until(lambda: r[103], 10), "Kill did not end the command")
        self.assertLess(time.time() - t0, 10)

    def test_shipped_allow_file_disk_space(self):
        self.start_cmd('--allow-file', os.path.join(ROOT, 'cmd.allow'))
        w = self.agent()
        r = self.replies(w)
        lines = self.watch(w, MS, 101)
        time.sleep(0.3)
        self.run_cmd(w, 5, '[int]((Get-PSDrive C).Free/1MB) | umm_ms')
        self.assertTrue(_wait_until(lambda: r[103], 20), r)
        self.assertEqual(fields(r[103][0])[2], 0)
        self.assertTrue(_wait_until(lambda: lines, 5))
        self.assertGreater(int(fields(lines[0])[2]), 0)        # MB free on C:
        self.run_cmd(w, 6, 'Get-Process; Remove-Item x | umm_ms')
        self.assertTrue(_wait_until(lambda: r[104], 10))
        self.assertIn('not allowed', fields(r[104][0])[2])


if __name__ == '__main__':
    unittest.main()
