"""
Message-size and queue-size limits, for the Python router, the Python agent
and the C router.

    python3 -m unittest discover -s tests -v

The C-router tests need the router binary built first:

    make -C umm-c router

They are skipped if umm-c/build/umm_router_bin is missing (or point
UMM_C_ROUTER at another build).
"""

from __future__ import annotations

import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from umm.agent import UMMAgent                                   # noqa: E402
from umm.core.messages import (AttachFlag, MAX_MSG_SIZE,          # noqa: E402
                               FIXED_HEADER_SIZE, make_msg)
from umm.core.tlv import TLV, TLV_MSG, TLV_STRING, HEADER_SIZE, decode_all  # noqa: E402
from umm.types.builtin import IntType                            # noqa: E402

from test_slow_subscriber import _RouterThread, _wait_until, _free_port  # noqa: E402

MTYPE, SUBTYPE = 4242, 1
C_ROUTER = os.environ.get('UMM_C_ROUTER',
                          os.path.join(ROOT, 'umm-c', 'build', 'umm_router_bin'))


# ── helpers ───────────────────────────────────────────────────────────────────

def _raw_client(port: int) -> socket.socket:
    """Connect a raw socket and consume the router's INIT message."""
    s = socket.create_connection(('127.0.0.1', port), timeout=3.0)
    hdr = _recv_exact(s, FIXED_HEADER_SIZE + HEADER_SIZE)
    (tlv_len,) = struct.unpack_from('!I', hdr, FIXED_HEADER_SIZE + 12)
    _recv_exact(s, (tlv_len + 3) & ~3)
    return s


def _recv_exact(s: socket.socket, n: int) -> bytes:
    buf = b''
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


def _send_declared_length(s: socket.socket, declared: int) -> None:
    """Send a message header whose TData TLV *claims* `declared` bytes,
    followed by only a few real bytes."""
    head = make_msg(MTYPE, SUBTYPE).encode()[:FIXED_HEADER_SIZE]
    s.sendall(head + struct.pack('!IIII', TLV_MSG, 0, 0, declared) + b'x' * 64)


def _closed_by_peer(s: socket.socket, timeout: float) -> bool:
    """True if the peer closes the connection within `timeout` seconds."""
    s.settimeout(timeout)
    try:
        while True:
            if not s.recv(4096):
                return True
    except socket.timeout:
        return False
    except OSError:
        return True


def _int_payload(msg) -> int:
    return IntType().unpack(decode_all(msg.tdata.value)[0].value)


class _AgentsMixin:
    def setUp(self) -> None:
        import logging
        logging.getLogger('umm').setLevel(logging.CRITICAL)
        self.agents = []
        self.socks  = []

    def tearDown(self) -> None:
        for a in self.agents:
            try:
                a.disconnect()
            except Exception:
                pass
        for s in self.socks:
            s.close()

    def _agent(self, port: int, name: str, flags: int = AttachFlag.NORMAL,
               cls=UMMAgent) -> UMMAgent:
        a = cls(host='127.0.0.1', port=port, process_name=name, flags=flags)
        self.assertTrue(a.connect(), f"{name} failed to attach")
        self.agents.append(a)
        return a

    def _assert_router_still_serves(self, port: int) -> None:
        """A fresh publisher/subscriber pair can still exchange a message."""
        got = []
        sub = self._agent(port, 'AfterSub')
        sub.register(MTYPE, SUBTYPE, lambda m: got.append(_int_payload(m)))
        pub = self._agent(port, 'AfterPub')
        time.sleep(0.2)
        pub.send(MTYPE, SUBTYPE, [IntType().make_tlv(7)])
        self.assertTrue(_wait_until(lambda: got == [7], 3.0),
                        f"router no longer delivering (got {got})")


# ── Python router ─────────────────────────────────────────────────────────────

class PythonRouterLimitsTest(_AgentsMixin, unittest.TestCase):

    def setUp(self) -> None:
        super().setUp()
        self.rt = None

    def tearDown(self) -> None:
        super().tearDown()
        if self.rt:
            self.rt.stop()

    def _start(self, **kw) -> int:
        self.rt = _RouterThread(**kw)
        self.rt.start()
        return self.rt.port

    def test_huge_declared_length_closes_connection(self) -> None:
        port = self._start()
        s = _raw_client(port)
        self.socks.append(s)
        _send_declared_length(s, 0x7FFFFFF0)       # claims ~2 GB
        self.assertTrue(_closed_by_peer(s, 3.0),
                        "router kept waiting for a 2 GB message")
        self._assert_router_still_serves(port)

    def test_limit_is_configurable(self) -> None:
        port = self._start(max_msg_size=1024)
        s = _raw_client(port)
        self.socks.append(s)
        _send_declared_length(s, 2048)
        self.assertTrue(_closed_by_peer(s, 3.0))

    def test_offline_queue_is_capped_keeping_newest(self) -> None:
        port = self._start(max_offline_queue=10)
        flags = AttachFlag.PERM_KEEP_CONN
        first = self._agent(port, 'Keeper', flags)
        first.register(MTYPE, SUBTYPE, lambda m: None)
        pub = self._agent(port, 'Publisher')
        time.sleep(0.2)

        first._loop.call_soon_threadsafe(first._writer.transport.abort)
        self.assertTrue(_wait_until(
            lambda: 'Keeper' not in self.rt.attached_names(), 5.0))
        for i in range(50):
            pub.send(MTYPE, SUBTYPE, [IntType().make_tlv(i)])
        time.sleep(0.3)

        received = []

        class _Recorder(UMMAgent):
            async def _handle_incoming(self, msg):
                if msg.mtype == MTYPE:
                    received.append(_int_payload(msg))
                await super()._handle_incoming(msg)

        self._agent(port, 'Keeper', flags, cls=_Recorder)
        self.assertTrue(_wait_until(lambda: len(received) >= 10, 3.0))
        time.sleep(0.3)
        self.assertEqual(received, list(range(40, 50)))


# ── Python agent ──────────────────────────────────────────────────────────────

class PythonAgentLimitsTest(_AgentsMixin, unittest.TestCase):

    def setUp(self) -> None:
        super().setUp()
        self.rt = _RouterThread()
        self.rt.start()

    def tearDown(self) -> None:
        super().tearDown()
        self.rt.stop()

    def test_send_rejects_oversize_message(self) -> None:
        a = self._agent(self.rt.port, 'Big')
        big = TLV(type_id=TLV_STRING, value=b'x' * MAX_MSG_SIZE)
        with self.assertRaises(ValueError):
            a.send(MTYPE, SUBTYPE, [big])
        # The agent is still usable afterwards.
        self._assert_router_still_serves(self.rt.port)
        a.send(MTYPE, SUBTYPE, [IntType().make_tlv(1)])

    def test_largest_allowed_message_is_delivered(self) -> None:
        got = []
        sub = self._agent(self.rt.port, 'Sub')
        sub.register(MTYPE, SUBTYPE, lambda m: got.append(len(m.tdata.value)))
        pub = self._agent(self.rt.port, 'Pub')
        time.sleep(0.2)
        # TData value = one STRING TLV (16-byte header + value, padded)
        value_len = MAX_MSG_SIZE - HEADER_SIZE
        pub.send(MTYPE, SUBTYPE, [TLV(type_id=TLV_STRING, value=b'y' * value_len)])
        self.assertTrue(_wait_until(lambda: got == [MAX_MSG_SIZE], 5.0),
                        f"got {got}")


# ── C router ──────────────────────────────────────────────────────────────────

@unittest.skipUnless(os.path.isfile(C_ROUTER),
                     "C router not built (make -C umm-c router)")
class CRouterLimitsTest(_AgentsMixin, unittest.TestCase):

    def setUp(self) -> None:
        super().setUp()
        self.port = _free_port()
        self.proc = subprocess.Popen(
            [C_ROUTER, '--port', str(self.port), '--host', '127.0.0.1'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ok = _wait_until(self._listening, 5.0)
        self.assertTrue(ok, "C router did not start")

    def tearDown(self) -> None:
        super().tearDown()
        self.proc.kill()
        self.proc.wait()

    def _listening(self) -> bool:
        try:
            with socket.create_connection(('127.0.0.1', self.port), timeout=0.2):
                return True
        except OSError:
            return False

    def _assert_alive(self) -> None:
        self.assertIsNone(self.proc.poll(),
                          f"C router exited (code {self.proc.poll()})")

    def test_huge_declared_length_closes_connection(self) -> None:
        s = _raw_client(self.port)
        self.socks.append(s)
        _send_declared_length(s, 0x7FFFFFF0)
        self.assertTrue(_closed_by_peer(s, 3.0),
                        "C router kept reading a 2 GB message")
        self._assert_alive()
        self._assert_router_still_serves(self.port)

    def test_wrapping_length_does_not_crash(self) -> None:
        """0xFFFFFFFE + 3 overflows 32 bits; padding must not wrap to 0."""
        s = _raw_client(self.port)
        self.socks.append(s)
        _send_declared_length(s, 0xFFFFFFFE)
        self.assertTrue(_closed_by_peer(s, 3.0))
        time.sleep(0.2)
        self._assert_alive()
        self._assert_router_still_serves(self.port)

    def test_big_messages_are_delivered_whole(self) -> None:
        """As the Python router: anything up to the wire limit gets through,
        to every subscriber and in order with small ones."""
        sizes = [40000, 32 * 1024 - HEADER_SIZE + 1, 187001, MAX_MSG_SIZE - HEADER_SIZE]
        want = [os.urandom(n) for n in sizes]
        got = [[], []]
        for box in got:
            self._agent(self.port, 'Sub').register(
                MTYPE, SUBTYPE,
                lambda m, box=box: box.append(decode_all(m.tdata.value)[0].value))
        pub = self._agent(self.port, 'Pub')
        time.sleep(0.2)
        for big in want:
            pub.send(MTYPE, SUBTYPE, [TLV(type_id=TLV_STRING, value=big)])
            pub.send(MTYPE, SUBTYPE, [TLV(type_id=TLV_STRING, value=b'small')])
        self.assertTrue(_wait_until(lambda: all(len(b) == 8 for b in got), 10.0),
                        f"got {[len(b) for b in got]} of 8")
        for box in got:
            self.assertTrue(box == [x for big in want for x in (big, b'small')],
                            "a message changed or came out of order")
        self._assert_alive()

    def test_one_byte_over_the_limit_closes_connection(self) -> None:
        s = _raw_client(self.port)
        self.socks.append(s)
        _send_declared_length(s, MAX_MSG_SIZE + 1)
        self.assertTrue(_closed_by_peer(s, 3.0))
        self._assert_alive()
        self._assert_router_still_serves(self.port)

    def test_big_messages_wait_for_a_permanent_agent(self) -> None:
        flags = AttachFlag.PERM_KEEP_CONN
        first = self._agent(self.port, 'Keeper', flags)
        first.register(MTYPE, SUBTYPE, lambda m: None)
        pub = self._agent(self.port, 'Pub')
        time.sleep(0.2)
        first._loop.call_soon_threadsafe(first._writer.transport.abort)
        time.sleep(0.5)
        big = os.urandom(187000)
        pub.send(MTYPE, SUBTYPE, [TLV(type_id=TLV_STRING, value=big)])
        time.sleep(0.3)
        received = []

        class _Recorder(UMMAgent):
            async def _handle_incoming(self, msg):
                if msg.mtype == MTYPE:
                    received.append(decode_all(msg.tdata.value)[0].value)
                await super()._handle_incoming(msg)

        self._agent(self.port, 'Keeper', flags, cls=_Recorder)
        self.assertTrue(_wait_until(lambda: received, 5.0))
        self.assertTrue(received == [big])
        self._assert_alive()

    def test_a_small_c_agent_skips_a_big_message(self) -> None:
        """The C library's agents keep a 32 KB buffer: one reads past a bigger
        message, stays connected, and gets the next."""
        bench = os.path.join(ROOT, 'umm-c', 'build', 'umm_bench')
        if not os.path.isfile(bench):
            self.skipTest('load generator not built (make -C umm-c bench)')
        sub = subprocess.Popen([bench, 'sub', '--port', str(self.port), '--mtype', '4243'],
                               stdout=subprocess.PIPE, text=True)
        try:
            sub.stdout.readline()                       # ready
            time.sleep(0.3)
            pub = self._agent(self.port, 'Pub')
            pub.send(4243, 1, [TLV(type_id=TLV_STRING, value=b'z' * 187000)])
            pub.send(4243, 1, [IntType().make_tlv(5)])
            pub.send(4243, 2, [])
            out, _ = sub.communicate(timeout=10)
            self.assertEqual(json.loads(out.splitlines()[-1])['received'], 1)
        finally:
            if sub.poll() is None:
                sub.kill()
            sub.wait()
            sub.stdout.close()


if __name__ == '__main__':
    unittest.main()
