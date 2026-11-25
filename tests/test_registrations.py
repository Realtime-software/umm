"""
Each registration is a subscription of its own.

    python3 -m unittest tests.test_registrations -v

Two parts of one agent may subscribe to the same messages with the same
criteria: each registration gets its own copy, so neither silently loses out
(the supervisor's startup messages once did).  Only a REGISTER that repeats a
registration number the agent already holds is a re-send — ignored if
unchanged, replacing the old one if its criteria differ.  On the Python and C
routers (skipped unless built).
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.agent import UMMAgent                                   # noqa: E402
from umm.core.messages import AttachFlag                         # noqa: E402
from umm.types._base import MatchOp                              # noqa: E402
from umm.types.builtin import IntType                            # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402

C_ROUTER = ROOT / 'umm-c' / 'build' / 'umm_router_bin'
MT = 9500


def _i(n):
    return IntType().make_tlv(n)


def _gt(n):
    return IntType().make_subscription_tlv(n, MatchOp.GT)


def _wait(cond, secs=3.0):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


class _Tests:
    router_cmd: list = []

    def setUp(self):
        self.port = free_port()
        self.router = subprocess.Popen(self.router_cmd + ['--port', str(self.port)], cwd=ROOT,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertTrue(wait_listening(self.port), "router did not start")
        self.agents = []

    def tearDown(self):
        for a in self.agents:
            try:
                a.disconnect()
            except Exception:
                pass
        self.router.kill()
        self.router.wait()

    def agent(self, name, **kw):
        a = UMMAgent(host='127.0.0.1', port=self.port, process_name=name, **kw)
        a.connect()
        self.agents.append(a)
        return a

    def resend(self, a, reg_id, match=None):
        """Send REGISTER again for reg_id, optionally with new criteria."""
        reg = a._registrations[reg_id]
        if match is not None:
            reg.match_tlvs = match
        asyncio.run_coroutine_threadsafe(a._write(a._make_register_msg(reg)), a._loop).result(3)

    def test_two_parts_of_one_agent_each_get_it(self):
        a = self.agent('TwoParts')
        one, two = [], []
        a.register(MT, 1, one.append)
        a.register(MT, 1, two.append)            # same mtype, subtype, channel, criteria
        time.sleep(0.4)
        self.agent('Pub').send(MT, 1, [_i(5)])
        self.assertTrue(_wait(lambda: one and two), f"one={len(one)} two={len(two)}")
        time.sleep(0.4)
        self.assertEqual((len(one), len(two)), (1, 1))

    def test_unsubscribing_one_leaves_the_other(self):
        a = self.agent('TwoParts')
        one, two = [], []
        r1 = a.register(MT, 1, one.append)
        a.register(MT, 1, two.append)
        time.sleep(0.3)
        a.unregister(r1)
        time.sleep(0.3)
        self.agent('Pub').send(MT, 1, [_i(5)])
        self.assertTrue(_wait(lambda: two))
        time.sleep(0.3)
        self.assertEqual((len(one), len(two)), (0, 1))

    def test_resent_registration_is_not_doubled(self):
        a = self.agent('Resender')
        got = []
        rid = a.register(MT, 1, got.append)
        time.sleep(0.3)
        self.resend(a, rid)
        self.resend(a, rid)
        time.sleep(0.3)
        self.agent('Pub').send(MT, 1, [_i(5)])
        self.assertTrue(_wait(lambda: got))
        time.sleep(0.4)
        self.assertEqual(len(got), 1)

    def test_same_number_new_criteria_replaces(self):
        a = self.agent('Changer')
        got = []
        rid = a.register(MT, 1, got.append, match_tlvs=[_gt(10)])
        time.sleep(0.3)
        self.resend(a, rid, match=[_gt(100)])     # now only > 100
        time.sleep(0.3)
        pub = self.agent('Pub')
        pub.send(MT, 1, [_i(50)])
        pub.send(MT, 1, [_i(500)])
        self.assertTrue(_wait(lambda: got))
        time.sleep(0.4)
        from umm.core.tlv import decode_all
        self.assertEqual([IntType().unpack(decode_all(m.tdata.value)[0].value) for m in got], [500])

    def test_permanent_agent_reconnecting_gets_one_copy(self):
        a = self.agent('Keeper', flags=int(AttachFlag.PERM_KEEP_CONN))
        got = []
        a.register(MT, 1, got.append)
        time.sleep(0.3)
        a.disconnect()
        self.agents.remove(a)
        time.sleep(0.3)
        b = self.agent('Keeper', flags=int(AttachFlag.PERM_KEEP_CONN))
        b.register(MT, 1, got.append)            # re-registers as on reconnect
        time.sleep(0.4)
        self.agent('Pub').send(MT, 1, [_i(5)])
        self.assertTrue(_wait(lambda: got))
        time.sleep(0.4)
        self.assertEqual(len(got), 1)


class PythonRouterTest(_Tests, unittest.TestCase):
    router_cmd = [sys.executable, '-m', 'umm.router']


@unittest.skipUnless(C_ROUTER.exists(), "C router not built (make -C umm-c)")
class CRouterTest(_Tests, unittest.TestCase):
    router_cmd = [str(C_ROUTER)]


if __name__ == '__main__':
    unittest.main()
