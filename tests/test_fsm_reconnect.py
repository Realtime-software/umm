"""
A state machine goes on as before when the router has been restarted: it acts
once on each message, in both ways of subscribing, does not gather
subscriptions, and does not take a new message for a repeat of an old one.

    python3 -m unittest tests.test_fsm_reconnect -v
"""

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
from router_procs import free_port, wait_until  # noqa: E402
from umm.agent import UMMAgent  # noqa: E402
from umm.modules import fsm  # noqa: E402

# 101 turns it over, and it says which way; 102 in ON is answered, and it stays
FSM = """
{subs}
STATE OFF
    NEXT_STATE ON
        RCV_MSG 7600,101
        SND_MSG 7600,201
STATE ON
    NEXT_STATE OFF
        RCV_MSG 7600,101
        SND_MSG 7600,202
    NEXT_STATE ON
        RCV_MSG 7600,102
        SND_MSG 7600,203
"""


class Reconnect(unittest.TestCase):

    def start(self, *a):
        env = dict(os.environ, UMM_RESTRICTED_MODE='OPEN')
        env.pop('UMM_ROUTER', None)
        p = subprocess.Popen([sys.executable, '-m', *a, '--port', str(self.port)], cwd=ROOT, env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (p.kill(), p.wait()))
        return p

    def agent(self):
        a = UMMAgent(host='localhost', port=self.port, process_name='Test', agent_mtype=7600)

        def connected():
            try:
                return a.connect()
            except Exception:                # the router is still starting
                return False
        self.assertTrue(wait_until(connected, 10))
        self.addCleanup(a.disconnect)
        self.got = got = []
        a.register(7600, 0, lambda m: got.append(m.subtype) if m.subtype > 200 else None)
        return a

    def said(self, a, subtype):
        """What the state machine sends for one message, with time for a second."""
        del self.got[:]
        a.send(7600, subtype)
        wait_until(lambda: self.got, 3)
        time.sleep(0.4)
        return list(self.got)

    def check(self, a):
        self.assertEqual(self.said(a, 101), [201])
        self.assertEqual(self.said(a, 102), [203])
        self.assertEqual(self.said(a, 101), [202])
        self.assertEqual(self.said(a, 102), [])          # OFF: not for it

    def run_with(self, subs):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / 't.fsm'
            f.write_text(FSM.format(subs=subs))
            self.port = free_port()
            router = self.start('umm.router')
            a = self.agent()
            self.start('umm.modules.fsm', '--config', str(f), '--permanent')
            time.sleep(2)
            self.check(a)
            for _ in range(2):                           # it must not grow, either
                router.terminate()
                router.wait(10)
                router = self.start('umm.router')
                a = self.agent()
                time.sleep(6.5)                          # it tries again every 5 seconds
                self.check(a)

    def test_all_subscribed_at_once(self):
        self.run_with('')

    def test_subscribed_state_by_state(self):
        self.run_with('SUBSCRIPTIONS per-state')

    def test_subscriptions_and_message_numbers(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / 't.fsm'
            f.write_text(FSM.format(subs=''))
            self.port = free_port()
            router = self.start('umm.router')
            self.agent().disconnect()                    # it is up
            m = fsm.FSMModule(str(f), host='localhost', port=self.port)
            m._client.reconnect, m._client.reconnect_delay = True, 0.5
            threading.Thread(target=m.run, daemon=True).start()
            self.addCleanup(setattr, m._client, 'reconnect', False)
            time.sleep(1.5)
            count = len(m._client._registrations)
            for want in (201, 202, 201):
                # each time the first message of the first agent: the same numbers
                a = self.agent()
                time.sleep(1)
                self.assertEqual(self.said(a, 101), [want])
                self.assertEqual(len(m._client._registrations), count)
                a.disconnect()
                router.terminate()
                router.wait(10)
                router = self.start('umm.router')
                self.assertTrue(wait_until(lambda: m._client._connected, 10))
                time.sleep(1)


if __name__ == '__main__':
    unittest.main()
