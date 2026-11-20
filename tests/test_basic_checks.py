"""
Basic message validation in the Python router.

These are not authentication: any agent may still attach and leave freely.
They stop malformed or impossible messages — ones that could only come from
a confused tool or a spoofing client — from reaching subscribers.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import os
import socket
import struct
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from umm.agent import UMMAgent                                    # noqa: E402
from umm.core.messages import (AttachId, Channel, MType, UMMSubType,  # noqa: E402
                               VersionId, FIXED_HEADER_SIZE, make_msg)
from umm.core.tlv import HEADER_SIZE, TLV, TLV_TERM               # noqa: E402
from umm.types.builtin import IntType                             # noqa: E402

from test_slow_subscriber import _RouterThread, _wait_until       # noqa: E402
from test_size_limits import (_AgentsMixin, _raw_client, _recv_exact,  # noqa: E402
                              _closed_by_peer)

MTYPE, SUBTYPE = 4242, 1


def _read_msg(s: socket.socket, timeout: float = 2.0):
    """Read one message from a raw socket; returns (mtype, subtype) or None."""
    s.settimeout(timeout)
    try:
        hdr = _recv_exact(s, FIXED_HEADER_SIZE + HEADER_SIZE)
    except (socket.timeout, ConnectionError):
        return None
    mtype, subtype = struct.unpack_from('!ii', hdr, 44)
    (tlv_len,) = struct.unpack_from('!I', hdr, FIXED_HEADER_SIZE + 12)
    _recv_exact(s, (tlv_len + 3) & ~3)
    return mtype, subtype


class BasicChecksTest(_AgentsMixin, unittest.TestCase):

    router_kwargs: dict = {}

    def setUp(self) -> None:
        super().setUp()
        self.rt = _RouterThread(**self.router_kwargs)
        self.rt.start()
        self.port = self.rt.port

    def tearDown(self) -> None:
        super().tearDown()
        self.rt.stop()

    # ── helpers ───────────────────────────────────────────────────────────────

    def _watch(self, mtype: int, subtype: int, channel: int = 1):
        got = []
        w = self._agent(self.port, f'Watch{mtype}.{subtype}.{channel}')
        w.register(mtype, subtype, lambda m: got.append(m), channel=channel)
        return got

    def _send_raw(self, agent: UMMAgent, msg) -> None:
        """Write a hand-built message on an attached agent's connection."""
        asyncio.run_coroutine_threadsafe(agent._write(msg), agent._loop).result(2)

    # ── tests ─────────────────────────────────────────────────────────────────

    def test_message_before_attach_is_rejected(self) -> None:
        got = self._watch(MTYPE, SUBTYPE)
        time.sleep(0.2)
        s = _raw_client(self.port)              # connected, never attached
        self.socks.append(s)
        s.sendall(make_msg(MTYPE, SUBTYPE, channel=1).encode())

        reply = _read_msg(s)
        self.assertEqual(reply, (int(MType.UMM), int(UMMSubType.SYS_ERROR)),
                         "sender was not told why its message was refused")
        time.sleep(0.3)
        self.assertEqual(got, [], "un-attached client's message was delivered")

    def test_router_stamps_origin(self) -> None:
        got = self._watch(MTYPE, SUBTYPE)
        pub = self._agent(self.port, 'Pub')
        time.sleep(0.2)
        msg = pub._make_msg(MTYPE, SUBTYPE)
        msg.origin = AttachId(router=pub.router_id, id=999)     # forged
        self._send_raw(pub, msg)
        self.assertTrue(_wait_until(lambda: len(got) == 1, 2.0))
        self.assertEqual(got[0].origin.id, pub.attach_id.id)

    def test_forged_lifecycle_event_is_rejected(self) -> None:
        """Lifecycle events on the app bus drive the supervisor and watchdog;
        only the router may publish them."""
        got = self._watch(int(MType.UMM), int(UMMSubType.AGENT_DETACHED))
        liar = self._agent(self.port, 'Liar')
        time.sleep(0.2)
        self._send_raw(liar, liar._make_msg(int(MType.UMM),
                                            int(UMMSubType.AGENT_DETACHED)))
        time.sleep(0.4)
        self.assertEqual(got, [])

    def test_reused_subtype_numbers_off_app_bus_still_flow(self) -> None:
        """Other protocols reuse subtype numbers on their own channels — e.g.
        a version reply is (UMM, 2) on META, the number of ATTACH_CONFIRM."""
        got = self._watch(int(MType.UMM), 2, channel=int(Channel.META))
        a = self._agent(self.port, 'Versioned')
        time.sleep(0.2)
        a.send(int(MType.UMM), 2, channel=int(Channel.META))
        self.assertTrue(_wait_until(lambda: len(got) == 1, 2.0))

    def test_bad_version_bytes_close_connection(self) -> None:
        s = _raw_client(self.port)
        self.socks.append(s)
        msg = make_msg(MTYPE, SUBTYPE)
        msg.version = VersionId(umm_ident=ord('X'))
        s.sendall(msg.encode())
        self.assertTrue(_closed_by_peer(s, 3.0))

    def test_heartbeat_ping_is_not_treated_as_attach(self) -> None:
        """The bridge pings with (UMM, 1) on the heartbeat channel; subtype 1
        is ATTACH on the app bus but an ordinary message elsewhere."""
        attached = self._watch(int(MType.UMM), int(UMMSubType.AGENT_ATTACHED))
        pings    = self._watch(int(MType.UMM), 1, channel=int(Channel.HEARTBEAT))
        bridge   = self._agent(self.port, 'Bridge')
        time.sleep(0.3)
        attached.clear()
        self._send_raw(bridge, bridge._make_msg(int(MType.UMM), 1,
                                                channel=int(Channel.HEARTBEAT)))
        self.assertTrue(_wait_until(lambda: len(pings) == 1, 2.0),
                        "ping was not delivered to its subscriber")
        time.sleep(0.2)
        self.assertEqual(attached, [], "ping was processed as a re-ATTACH")

    def test_second_attach_is_ignored(self) -> None:
        attached = self._watch(int(MType.UMM), int(UMMSubType.AGENT_ATTACHED))
        a = self._agent(self.port, 'Twice')
        time.sleep(0.3)
        attached.clear()
        a._loop.call_soon_threadsafe(
            lambda: a._loop.create_task(a._async_attach()))
        time.sleep(0.4)
        self.assertEqual(attached, [])

    def test_normal_agents_unaffected(self) -> None:
        self._assert_router_still_serves(self.port)


class WarnModeTest(BasicChecksTest):
    """--checks warn: violations are logged but still delivered."""

    router_kwargs = {'checks': 'warn'}

    def test_message_before_attach_is_rejected(self) -> None:
        got = self._watch(MTYPE, SUBTYPE)
        time.sleep(0.2)
        s = _raw_client(self.port)
        self.socks.append(s)
        s.sendall(make_msg(MTYPE, SUBTYPE, channel=1).encode())
        self.assertTrue(_wait_until(lambda: len(got) == 1, 2.0),
                        "warn mode should still deliver")

    # Behaviour that does not depend on the mode is inherited unchanged:
    # origin stamping, version check, heartbeat/attach handling.
    test_forged_lifecycle_event_is_rejected = None


if __name__ == '__main__':
    unittest.main()


# ── the same checks against the C router ─────────────────────────────────────
# The C router must behave identically on the wire.  Skipped unless built:
#     make -C umm-c

import subprocess                                                  # noqa: E402

from test_size_limits import C_ROUTER                              # noqa: E402
from test_slow_subscriber import _free_port                        # noqa: E402


class _CRouterProc:
    """Stands in for _RouterThread, running umm-c's router binary."""

    def __init__(self, checks: str = 'enforce', port: int = 0,
                 router_id: str = '') -> None:
        self.port = port or _free_port()
        extra = ['--id', router_id] if router_id else []
        self.proc = subprocess.Popen(
            [C_ROUTER, '--port', str(self.port), '--host', '127.0.0.1',
             '--checks', checks] + extra,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def start(self) -> None:
        def listening():
            try:
                with socket.create_connection(('127.0.0.1', self.port), 0.2):
                    return True
            except OSError:
                return False
        assert _wait_until(listening, 5.0), "C router did not start"

    def stop(self) -> None:
        self.proc.kill()
        self.proc.wait()


@unittest.skipUnless(os.path.isfile(C_ROUTER), "C router not built (make -C umm-c)")
class CRouterBasicChecksTest(BasicChecksTest):
    def setUp(self) -> None:
        _AgentsMixin.setUp(self)
        self.rt = _CRouterProc(self.router_kwargs.get('checks', 'enforce'))
        self.rt.start()
        self.port = self.rt.port


@unittest.skipUnless(os.path.isfile(C_ROUTER), "C router not built (make -C umm-c)")
class CRouterWarnModeTest(WarnModeTest):
    def setUp(self) -> None:
        CRouterBasicChecksTest.setUp(self)
