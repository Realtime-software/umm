"""
Channel 8 (SERVICE): same meanings as the app bus, for requests and their
replies.  A request asked on SERVICE is answered on SERVICE, keeping the app
bus clear of housekeeping.  Every other channel keeps its own meanings.

    python3 -m unittest tests.test_query_channels -v

- The router's read-only questions, asked on 8, are answered on 8 and not on
  1; asked on any other channel (here 128) they are ordinary messages and
  nothing answers them.  A capability reply always goes to META.
- An ATTACH-numbered message off the app bus is just a message.
- The version check at ATTACH: a different major version (B) still attaches,
  with a SysInfo saying so; a different message format (A) is refused.
- Services answer where asked: the timer, umm_cmd (and umm_ms output).

On the Python router and the C router (which implements four of the seven
questions; skipped unless built: make -C umm-c).
"""

from __future__ import annotations

import socket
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

from umm.agent import UMMAgent, reply_channel                    # noqa: E402
from umm.core.messages import (UMMSubType as S, Channel, make_msg,   # noqa: E402
                               VERSION_MAJOR)
from umm.core.tlv import TLV, TLVBuffer, TLV_INT, TLV_STRING, decode_all  # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402

C_ROUTER = ROOT / 'umm-c' / 'build' / 'umm_router_bin'
SVC = int(Channel.SERVICE)
OTHER = 128             # any other channel: here the Sim channel

COMMON = [(S.LIST_AGENTS, S.LIST_AGENTS_RESPONSE),
          (S.LIST_SUBS, S.LIST_SUBS_RESPONSE),
          (S.VERSION_REQUEST, S.VERSION_RESPONSE)]
PYTHON_ONLY = [(S.LIST_TYPES, S.LIST_TYPES_RESPONSE),
               (S.STATUS_REQUEST, S.STATUS_RESPONSE)]


def _wait(cond, secs=4.0):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


class ReplyChannelTest(unittest.TestCase):

    def test_rule(self):
        class M:
            def __init__(self, ch): self.channel = ch
        self.assertEqual(reply_channel(M(SVC)), SVC)
        self.assertEqual(reply_channel(M(1)), 1)
        self.assertEqual(reply_channel(M(1), 2), 2)
        self.assertEqual(reply_channel(M(OTHER), 2), 2)     # other channels: as before


class _RouterTest:
    router_cmd: list = []
    questions: list = COMMON

    def setUp(self):
        self.port = free_port()
        self.router = subprocess.Popen(self.router_cmd + ['--port', str(self.port)], cwd=ROOT,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertTrue(wait_listening(self.port), "router did not start")
        self.a = UMMAgent(host='127.0.0.1', port=self.port, process_name='Asker')
        self.a.connect()

    def tearDown(self):
        try:
            self.a.disconnect()
        except Exception:
            pass
        self.router.kill()
        self.router.wait()

    def _ask(self, channel):
        got = {}
        for q, r in self.questions:
            for ch in (1, SVC, OTHER):
                self.a.register(1, int(r), lambda m, r=r, ch=ch: got.setdefault((int(r), ch), []).append(m),
                                channel=ch)
        time.sleep(0.4)
        for q, _ in self.questions:
            self.a.send(1, int(q), channel=channel)
        _wait(lambda: {(int(r), channel) for _, r in self.questions} <= set(got), 3.0)
        time.sleep(0.4)
        return got

    def test_questions_on_service_answered_on_service(self):
        got = self._ask(SVC)
        for _, r in self.questions:
            self.assertIn((int(r), SVC), got, f"no {r.name} on channel {SVC}")
            self.assertNotIn((int(r), 1), got, f"{r.name} also went out on the app bus")
            self.assertEqual(got[(int(r), SVC)][0].origin.id, 0)

    def test_other_channels_keep_their_own_meanings(self):
        got = self._ask(OTHER)
        self.assertEqual(got, {}, "the router answered a question asked on another channel")

    def test_capability_reply_stays_on_meta(self):
        got = []
        self.a.register(1, int(S.CAPABILITY_RESPONSE), lambda m: got.append(m.channel), channel=0)
        time.sleep(0.4)
        self.a.send(1, int(S.CAPABILITY_QUERY), [TLV(type_id=TLV_INT, value=struct.pack('!i', 1))],
                    channel=SVC)
        self.assertTrue(_wait(lambda: got), "no capability reply to a query on SERVICE")
        self.assertTrue(all(c == int(Channel.META) for c in got), got)

    def test_a_parser_asks_for_names_off_the_app_bus(self):
        # the parser asks ListAgents at start and whenever an agent attaches;
        # it does not show its own question, so on the app bus only the
        # answer was seen, every time anything attached
        seen = []
        self.a.register(1, int(S.LIST_AGENTS_RESPONSE), lambda m: seen.append(m.channel), channel=0)
        time.sleep(0.3)
        p = subprocess.Popen([sys.executable, '-m', 'umm.modules.parser', '--router', '127.0.0.1',
                              '--port', str(self.port)], cwd=ROOT, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertTrue(_wait(lambda: seen, 8.0), "the parser did not ask")
            b = UMMAgent(host='127.0.0.1', port=self.port, process_name='Comer')
            b.connect()
            time.sleep(1.0)
            b.disconnect()
        finally:
            p.kill()
            p.wait()
        self.assertGreaterEqual(len(seen), 2, "no question after an attach")
        self.assertEqual(set(seen), {SVC})

    def test_control_is_not_read_off_the_app_bus(self):
        seen = []
        b = UMMAgent(host='127.0.0.1', port=self.port, process_name='Other')
        b.connect()
        try:
            b.register(1, int(S.ATTACH), lambda m: seen.append(m), channel=SVC)
            time.sleep(0.4)
            self.a.send(1, int(S.ATTACH), channel=SVC)
            self.assertTrue(_wait(lambda: seen, 3.0),
                            "a (1,1) on SERVICE was swallowed as an ATTACH")
        finally:
            b.disconnect()

    # ── version ───────────────────────────────────────────────────────────────

    def _raw_attach(self, version: bytes):
        """Attach by hand with the given four version bytes; return
        (attached, texts of any SysInfo/SysError received)."""
        s = socket.create_connection(('127.0.0.1', self.port), timeout=3)
        try:
            def read_msg():
                hdr = b''
                while len(hdr) < 72:
                    chunk = s.recv(72 - len(hdr))
                    if not chunk:
                        return None
                    hdr += chunk
                ln = struct.unpack('!I', hdr[68:72])[0]
                body = b''
                need = ln + (4 - ln % 4) % 4
                while len(body) < need:
                    chunk = s.recv(need - len(body))
                    if not chunk:
                        return None
                    body += chunk
                st = struct.unpack('!i', hdr[48:52])[0]
                return st, body[:ln]
            init = read_msg()
            self.assertIsNotNone(init)
            buf = TLVBuffer()
            buf.add(TLV(type_id=15, value=b'VersionTest\x00\x00\x00'))
            m = make_msg(1, int(S.ATTACH), buf)
            wire = bytearray(m.encode())
            wire[0:4] = version
            s.sendall(bytes(wire))
            attached, texts = False, []
            end = time.time() + 2
            while time.time() < end:
                try:
                    got = read_msg()
                except (socket.timeout, OSError):
                    break
                if got is None:
                    break
                st, body = got
                if st == int(S.ATTACH_CONFIRM):
                    attached = True
                elif st in (int(S.SYS_INFO), int(S.SYS_ERROR)):
                    texts += [t.value.rstrip(b'\x00').decode() for t in decode_all(body)
                              if t.type_id == TLV_STRING]
                if attached and texts:
                    break
            return attached, texts
        finally:
            s.close()

    def test_same_version_attaches_quietly(self):
        attached, texts = self._raw_attach(bytes([ord('U'), ord('C'), VERSION_MAJOR, 4]))
        self.assertTrue(attached)
        self.assertEqual(texts, [])

    def test_other_major_attaches_with_a_note(self):
        attached, texts = self._raw_attach(bytes([ord('U'), ord('C'), VERSION_MAJOR + 1, 0]))
        self.assertTrue(attached, "a different major version was refused")
        self.assertTrue(any('speak' in t for t in texts), texts)

    def test_other_format_refused(self):
        attached, _ = self._raw_attach(bytes([ord('U'), ord('D'), VERSION_MAJOR, 4]))
        self.assertFalse(attached, "a different message format was attached")


class PythonRouterTest(_RouterTest, unittest.TestCase):
    router_cmd = [sys.executable, '-m', 'umm.router']
    questions = COMMON + PYTHON_ONLY


@unittest.skipUnless(C_ROUTER.exists(), "C router not built (make -C umm-c)")
class CRouterTest(_RouterTest, unittest.TestCase):
    router_cmd = [str(C_ROUTER)]


class ServicesAnswerWhereAskedTest(unittest.TestCase):
    """The timer and umm_cmd answer on 8 when asked on 8."""

    def setUp(self):
        self.port = free_port()
        self.procs = [subprocess.Popen([sys.executable, '-m', 'umm.router', '--port', str(self.port)],
                                       cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)]
        self.assertTrue(wait_listening(self.port))
        self.a = UMMAgent(host='127.0.0.1', port=self.port, process_name='Requester')
        self.a.connect()

    def tearDown(self):
        try:
            self.a.disconnect()
        except Exception:
            pass
        for p in self.procs:
            p.kill()
            p.wait()

    def start(self, *args):
        self.procs.append(subprocess.Popen([sys.executable, '-m', *args, '--router', '127.0.0.1',
                                            '--port', str(self.port)], cwd=ROOT,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        time.sleep(1.5)

    def listen(self, mtype):
        got = []
        for ch in (1, 2, SVC):
            self.a.register(mtype, 0, lambda m, ch=ch: got.append((m.subtype, ch)), channel=ch)
        time.sleep(0.3)
        return got

    def test_timer(self):
        self.start('umm.modules.timer', '--type', '2050')
        got = self.listen(2050)
        from umm.types.builtin import UTimeType
        fire = make_msg(4242, 1)
        self.a.send(2050, 101, [UTimeType().make_tlv(0.2),
                                TLV(type_id=11, value=fire.encode())], channel=SVC)
        self.assertTrue(_wait(lambda: (103, SVC) in got), f"no confirmation on SERVICE: {got}")
        self.assertNotIn((103, 2), got)

    def test_umm_cmd_and_umm_ms(self):
        with tempfile.NamedTemporaryFile('w', suffix='.allow', delete=False) as f:
            f.write('echo hello | umm_ms *\n')
        self.start('umm.modules.cmd', '--allow-file', f.name, '--type', '9400')
        got = self.listen(9400)
        lines = []
        for ch in (1, SVC):
            self.a.register(16, 101, lambda m, ch=ch: lines.append(ch), channel=ch)
        time.sleep(0.3)
        self.a.send(9400, 101, [TLV(type_id=TLV_INT, value=struct.pack('!i', 7)),
                                TLV(type_id=TLV_STRING, value=b'echo hello | umm_ms\x00')],
                    channel=SVC)
        self.assertTrue(_wait(lambda: (103, SVC) in got, 8), f"no Exit on SERVICE: {got}")
        self.assertIn((102, SVC), got)
        self.assertFalse([g for g in got if g[1] == 1], f"replies on the app bus: {got}")
        self.assertTrue(_wait(lambda: lines, 3), "no umm_ms output")
        self.assertEqual(set(lines), {SVC}, "umm_ms output not on SERVICE")


if __name__ == '__main__':
    unittest.main()
