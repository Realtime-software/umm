"""
Slow-subscriber isolation tests for the router.

A subscriber that stops reading its socket (a callback that blocks, an agent
paused in a debugger, a terminal that has stopped scrolling) must not hold up
the publisher or any other subscriber.

Runs with the standard library only:

    python3 -m unittest discover -s tests -v

(pytest also collects these if it is installed.)
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from umm.agent import UMMAgent                     # noqa: E402
from umm.core.messages import AttachFlag           # noqa: E402
from umm.core.tlv import TLV, TLV_STRING           # noqa: E402
from umm.router import UMMRouter, EAS_INUSE, EAS_OFFLINE   # noqa: E402

MTYPE    = 4242
SUBTYPE  = 1
PAYLOAD  = TLV(type_id=TLV_STRING, value=b'x' * 4000 + b'\x00')   # ~4 KB
N_MSGS   = 1500                                                  # ~6 MB total


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def _wait_until(pred, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


class _RouterThread:
    """Runs a UMMRouter on its own event loop in a background thread."""

    def __init__(self, port: int = 0, **router_kwargs) -> None:
        self.port   = port or _free_port()
        router_kwargs.setdefault('plugin_port', -1)      # no plugins unless asked
        self.router = UMMRouter(port=self.port, host='127.0.0.1', **router_kwargs)
        self.loop   = asyncio.new_event_loop()
        self._task  = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self._task = self.loop.create_task(self.router.serve())
        try:
            self.loop.run_until_complete(self._task)
        except (asyncio.CancelledError, Exception):
            pass

    def start(self) -> None:
        self.thread.start()
        ok = _wait_until(self._listening, 5.0)
        assert ok, "router did not start"

    def _listening(self) -> bool:
        try:
            with socket.create_connection(('127.0.0.1', self.port), timeout=0.2):
                return True
        except OSError:
            return False

    def stop(self) -> None:
        def _cancel():
            self.router.stop()
            # Like a router process exiting: drop every client connection
            # (UMMRouter.stop() only stops listening).
            for info in self.router._attaches.values():
                if info.writer is not None:
                    info.writer.transport.abort()
            if self._task:
                self._task.cancel()
        self.loop.call_soon_threadsafe(_cancel)
        self.thread.join(timeout=5.0)
        if not self.thread.is_alive():
            self.loop.close()

    def attached_names(self):
        """Process names of the clients currently attached (thread-safe read)."""
        fut = asyncio.run_coroutine_threadsafe(self._names(), self.loop)
        return fut.result(timeout=2.0)

    async def _names(self):
        return [i.login.process_name
                for i in self.router._attaches.values()
                if (i.status & EAS_INUSE) and i.login
                and not (i.status & EAS_OFFLINE)]

    def dropped(self, name: str) -> int:
        """Messages dropped so far for the named client's live connection."""
        async def _get():
            for i in self.router._attaches.values():
                if i.login and i.login.process_name == name and i.out_conn:
                    return i.out_conn.dropped
            return 0
        return asyncio.run_coroutine_threadsafe(_get(), self.loop).result(2.0)


class SlowSubscriberTest(unittest.TestCase):

    def make_router(self, **kw):
        return _RouterThread(**kw)

    def setUp(self) -> None:
        logging.getLogger('umm').setLevel(logging.CRITICAL)
        self.agents   = []
        self.unblock  = threading.Event()
        self.rt       = None

    def tearDown(self) -> None:
        self.unblock.set()
        for a in self.agents:
            try:
                a.disconnect()
            except Exception:
                pass
        if self.rt:
            self.rt.stop()

    # ── helpers ───────────────────────────────────────────────────────────────

    def _agent(self, name: str, flags: int = AttachFlag.NORMAL) -> UMMAgent:
        a = UMMAgent(host='127.0.0.1', port=self.rt.port,
                     process_name=name, flags=flags)
        self.assertTrue(a.connect(), f"{name} failed to attach")
        self.agents.append(a)
        return a

    def _stuck_subscriber(self, name: str, flags: int = AttachFlag.NORMAL):
        """A subscriber whose callback blocks forever on the first message.

        Plain callbacks run on the agent's event-loop thread, so while the
        callback is blocked the agent reads nothing from its socket — exactly
        what a hung or paused agent looks like to the router.
        """
        a = self._agent(name, flags)
        a.register(MTYPE, SUBTYPE, lambda msg: self.unblock.wait(60))
        return a

    def _counting_subscriber(self, name: str):
        a = self._agent(name)
        counter = {'n': 0}

        def _cb(msg):
            counter['n'] += 1
        a.register(MTYPE, SUBTYPE, _cb)
        return a, counter

    def _publish(self, publisher: UMMAgent, n: int) -> threading.Thread:
        """Publish *n* messages from a background thread; returns the thread."""
        result = {'sent': 0, 'error': None}

        def _run():
            try:
                for _ in range(n):
                    publisher.send(MTYPE, SUBTYPE, [PAYLOAD])
                    result['sent'] += 1
            except Exception as exc:          # send() times out if blocked
                result['error'] = exc
        t = threading.Thread(target=_run, daemon=True)
        t.result = result
        t.start()
        return t

    # ── tests ─────────────────────────────────────────────────────────────────

    def test_stuck_subscriber_does_not_block_others(self) -> None:
        """A stuck subscriber must not stall the publisher or other subscribers."""
        self.rt = self.make_router()
        self.rt.start()

        self._stuck_subscriber('Stuck')             # registered first
        _, fast = self._counting_subscriber('Fast')
        publisher = self._agent('Publisher')
        time.sleep(0.2)                              # let registrations land

        pub = self._publish(publisher, N_MSGS)
        pub.join(timeout=20.0)

        self.assertIsNone(pub.result['error'],
                          f"publisher blocked: {pub.result['error']!r}")
        self.assertEqual(pub.result['sent'], N_MSGS)
        self.assertTrue(_wait_until(lambda: fast['n'] == N_MSGS, 10.0),
                        f"fast subscriber got {fast['n']}/{N_MSGS} messages")

    def test_overflowing_subscriber_is_disconnected(self) -> None:
        """A normal agent whose outbound queue overflows is disconnected."""
        self.rt = self.make_router(max_queue=200)
        self.rt.start()

        self._stuck_subscriber('Stuck')
        publisher = self._agent('Publisher')
        time.sleep(0.2)

        pub = self._publish(publisher, N_MSGS)
        pub.join(timeout=20.0)
        self.assertIsNone(pub.result['error'])

        self.assertTrue(
            _wait_until(lambda: 'Stuck' not in self.rt.attached_names(), 5.0),
            "stuck subscriber was not disconnected")
        self.assertIn('Publisher', self.rt.attached_names())

    def test_overflowing_monitor_drops_oldest_and_stays(self) -> None:
        """A MONITOR agent that falls behind loses old messages but stays attached."""
        self.rt = self.make_router(max_queue=200)
        self.rt.start()

        self._stuck_subscriber('Monitor', flags=AttachFlag.MONITOR)
        publisher = self._agent('Publisher')
        time.sleep(0.2)

        pub = self._publish(publisher, N_MSGS)
        pub.join(timeout=20.0)
        self.assertIsNone(pub.result['error'])

        self.assertIn('Monitor', self.rt.attached_names())
        self.assertGreater(self.rt.dropped('Monitor'), 0,
                           "monitor never overflowed — test is not exercising "
                           "the drop-oldest path")

    def test_permanent_agent_gets_offline_backlog_on_reattach(self) -> None:
        """Messages published while a permanent agent is away are delivered,
        in order, when it re-attaches under the same process name."""
        self.rt = self.make_router()
        self.rt.start()

        perm_flags = AttachFlag.PERM_KEEP_CONN
        first = self._agent('Keeper', perm_flags)
        first.register(MTYPE, SUBTYPE, lambda msg: None)
        publisher = self._agent('Publisher')
        time.sleep(0.2)

        # Drop the connection abruptly (no DETACH) — like a crash.
        first.reconnect = False
        first._loop.call_soon_threadsafe(first._writer.transport.abort)
        self.assertTrue(
            _wait_until(lambda: 'Keeper' not in self.rt.attached_names(), 5.0))

        from umm.types.builtin import IntType
        for i in range(5):
            publisher.send(MTYPE, SUBTYPE, [IntType().make_tlv(i)])

        received = []

        class _Recorder(UMMAgent):
            # Queued messages arrive straight after ATTACH_CONFIRM, before
            # register() runs, so record at the wire level.
            async def _handle_incoming(self, msg):
                if msg.mtype == MTYPE:
                    received.append(msg)
                await super()._handle_incoming(msg)

        second = _Recorder(host='127.0.0.1', port=self.rt.port,
                           process_name='Keeper', flags=perm_flags)
        self.assertTrue(second.connect())
        self.agents.append(second)

        self.assertTrue(_wait_until(lambda: len(received) == 5, 5.0),
                        f"got {len(received)}/5 queued messages")
        from umm.core.tlv import decode_all
        values = [IntType().unpack(decode_all(m.tdata.value)[0].value)
                  for m in received]
        self.assertEqual(values, [0, 1, 2, 3, 4])

        # Live traffic after the backlog still reaches the re-attached agent.
        publisher.send(MTYPE, SUBTYPE, [IntType().make_tlv(99)])
        self.assertTrue(_wait_until(lambda: len(received) == 6, 5.0))

    def test_half_sent_message_does_not_stall_others(self) -> None:
        """A client that stops part-way through sending a message must not
        hold up anyone else."""
        import socket as _socket
        from umm.core.messages import make_msg
        self.rt = self.make_router()
        self.rt.start()

        _, fast = self._counting_subscriber('Fast')
        publisher = self._agent('Publisher')
        stuck = _socket.create_connection(('127.0.0.1', self.rt.port))
        try:
            stuck.sendall(make_msg(MTYPE, SUBTYPE).encode()[:30])   # half a header
            time.sleep(0.3)
            for _ in range(20):
                publisher.send(MTYPE, SUBTYPE, [PAYLOAD])
            self.assertTrue(_wait_until(lambda: fast['n'] == 20, 5.0),
                            f"router stalled behind a half-sent message: "
                            f"{fast['n']}/20 delivered")
        finally:
            stuck.close()

    def test_write_timeout_disconnects_hung_subscriber(self) -> None:
        """A subscriber that reads nothing for write_timeout seconds is dropped,
        even when traffic is too light to fill its queue."""
        self.rt = self.make_router(write_timeout=1.0)
        self.rt.start()

        self._stuck_subscriber('Stuck')
        publisher = self._agent('Publisher')
        time.sleep(0.2)

        # Enough to fill the socket buffers but not the queue (10000).  Linux
        # grows a loopback connection's buffers to ~9 MB (macOS ~256 KB), and
        # until they fill the router is never kept waiting, so ~16 MB.
        pub = self._publish(publisher, 4000)
        pub.join(timeout=20.0)
        self.assertIsNone(pub.result['error'])

        self.assertTrue(
            _wait_until(lambda: 'Stuck' not in self.rt.attached_names(), 5.0),
            "hung subscriber was not disconnected by the write timeout")



# ── the same tests against the C router ──────────────────────────────────────

from router_procs import C_ROUTER, CRouterProc                     # noqa: E402


@unittest.skipUnless(os.path.isfile(C_ROUTER), "C router not built (make -C umm-c)")
class CRouterSlowSubscriberTest(SlowSubscriberTest):
    def make_router(self, **kw):
        return CRouterProc(**kw)


if __name__ == '__main__':
    unittest.main()
