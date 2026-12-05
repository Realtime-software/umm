"""
Delivery through a match plugin (Char and CoOrd criteria): the same promises
as any other subscription.

- One sender's messages reach a receiver in the order they were sent, even
  when some match by a plugin and some do not (Volume 2, 1.3).
- Two agents may use the same registration id: the plugin must not mix up
  their criteria, and one agent leaving must not remove the other's.

Run against the Python router with its plugins, and against the C router.

    python3 -m unittest tests.test_plugin_match_delivery -v
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from umm.agent import UMMAgent                                    # noqa: E402
from umm.core.tlv import TLV, decode_all                          # noqa: E402
from umm.types.builtin import IntType                             # noqa: E402

from test_slow_subscriber import _RouterThread, _wait_until       # noqa: E402
from test_size_limits import C_ROUTER                             # noqa: E402
from test_basic_checks import _CRouterProc                        # noqa: E402

CHAR, COORD = 8, 13
MTYPE = 4610
INT = IntType()


def _char(text: str) -> bytes:
    return text.encode('utf-8') + b'\0'


def _n(msg) -> int:
    return INT.unpack([t for t in decode_all(msg.tdata.value) if t.type_id == 2][0].value)


class _Delivery:

    def make_router(self):
        raise NotImplementedError

    def setUp(self):
        import logging
        logging.getLogger('umm').setLevel(logging.CRITICAL)
        self.rt = self.make_router()
        self.rt.start()
        self.procs = []
        self.agents = []

    def tearDown(self):
        for a in self.agents:
            a.disconnect()
        for p in self.procs:
            p.terminate()
            p.wait(5)
        self.rt.stop()

    def agent(self, name: str) -> UMMAgent:
        a = UMMAgent(host='127.0.0.1', port=self.rt.port, process_name=name)
        self.assertTrue(a.connect())
        self.agents.append(a)
        return a

    def test_one_senders_order_is_kept(self):
        rx, tx = self.agent('OrderRx'), self.agent('OrderTx')
        got = []
        rx.register(MTYPE, 1, lambda m: got.append(_n(m)),
                    match_tlvs=[TLV(type_id=CHAR, value=_char('carol'))])
        rx.register(MTYPE, 2, lambda m: got.append(_n(m)))
        time.sleep(0.5)

        count = 200
        for k in range(count):              # alternately through the plugin and not
            if k % 2 == 0:
                tx.send(MTYPE, 1, [TLV(type_id=CHAR, value=_char('carol')), INT.make_tlv(k)])
            else:
                tx.send(MTYPE, 2, [INT.make_tlv(k)])
        self.assertTrue(_wait_until(lambda: len(got) >= count, 10), f"got {len(got)}")
        self.assertEqual(got, list(range(count)))

    def test_same_reg_id_in_two_agents(self):
        alice, carol, tx = self.agent('Alice'), self.agent('Carol'), self.agent('Tx')
        got = {'alice': [], 'carol': []}
        for who, a in (('alice', alice), ('carol', carol)):
            reg = a.register(MTYPE, 3, lambda m, who=who: got[who].append(_n(m)),
                             match_tlvs=[TLV(type_id=CHAR, value=_char(who))])
            self.assertEqual(reg, 1)           # each agent's first registration
        time.sleep(0.5)

        def send(n):
            tx.send(MTYPE, 3, [TLV(type_id=CHAR, value=_char('alice' if n % 2 else 'carol')),
                               INT.make_tlv(n)])

        for n in range(1, 5):
            send(n)
        self.assertTrue(_wait_until(lambda: len(got['alice']) + len(got['carol']) >= 4, 5))
        time.sleep(0.3)
        self.assertEqual(got, {'alice': [1, 3], 'carol': [2, 4]})

        carol.disconnect()                     # alice's subscription must survive
        self.agents.remove(carol)
        time.sleep(0.5)
        send(5)
        self.assertTrue(_wait_until(lambda: 5 in got['alice'], 5), got)


class PythonRouterWithPluginsTest(_Delivery, unittest.TestCase):

    def make_router(self):
        return _RouterThread(plugin_port=0)

    def setUp(self):
        super().setUp()
        env = dict(os.environ, PYTHONPATH=ROOT, UMM_ROUTER=f'127.0.0.1:{self.rt.port}')
        for mod in ('umm.plugins.string_match', 'umm.plugins.coord_match'):
            self.procs.append(subprocess.Popen([sys.executable, '-m', mod], env=env,
                                               stdout=subprocess.DEVNULL,
                                               stderr=subprocess.DEVNULL))
        self.assertTrue(_wait_until(lambda: {CHAR, COORD} <= set(self.rt.router._plugins), 10),
                        "match plugins did not connect")


@unittest.skipUnless(os.path.isfile(C_ROUTER), "C router not built (make -C umm-c)")
class CRouterTest(_Delivery, unittest.TestCase):

    def make_router(self):
        return _CRouterProc()


if __name__ == '__main__':
    unittest.main()
