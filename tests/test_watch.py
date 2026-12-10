"""
tests/test_watch.py - the supervisor watching agents it does not start

The bookkeeping (umm.modules.watch) alone, then the supervisor on a real
router watching the ESP32 switch's Mac build (a C agent answering the
heartbeat with umm_agent_answer_heartbeat): AgentLost when it stops
answering, AgentBack when it answers again.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from umm.modules.watch import Watcher  # noqa: E402


class WatcherTest(unittest.TestCase):

    def test_lost_when_it_stops_answering_and_back_when_it_answers(self):
        w = Watcher()
        w.watch('EspSwitch', 10, now=0)
        self.assertEqual(w.attached('espswitch', 7, now=1), [])      # any case
        ping, ev = w.tick(now=11)
        self.assertTrue(ping)
        self.assertEqual(ev, [])
        self.assertEqual(w.pong(7, now=12), [])
        _, ev = w.tick(now=31)
        self.assertEqual(ev, [])                                      # answered at 12
        _, ev = w.tick(now=33)
        self.assertEqual(ev[0][:2], ('lost', 'EspSwitch'))
        self.assertIn('no answer to the heartbeat', ev[0][2])
        self.assertEqual(w.tick(now=40)[1], [])                       # said once
        self.assertEqual(w.pong(7, now=41), [('back', 'EspSwitch', '')])

    def test_lost_on_disconnect_and_back_on_attach(self):
        w = Watcher()
        w.watch('EspSwitch', 30, now=0)
        w.attached('EspSwitch', 7, now=1)
        self.assertEqual(w.detached(7, now=5), [('lost', 'EspSwitch', 'disconnected')])
        self.assertEqual(w.tick(now=200)[1], [])
        self.assertEqual(w.attached('EspSwitch', 9, now=210), [('back', 'EspSwitch', '')])

    def test_lost_if_it_never_connects(self):
        w = Watcher()
        w.watch('EspSwitch', 30, now=0)
        self.assertFalse(w.tick(now=10)[0])                           # nothing to ping
        self.assertEqual(w.tick(now=59)[1], [])
        ev = w.tick(now=61)[1]
        self.assertEqual(ev[0][:2], ('lost', 'EspSwitch'))
        self.assertIn('not connected', ev[0][2])

    def test_other_agents_and_unwatch(self):
        w = Watcher()
        w.watch('EspSwitch', 1, now=0)                                # at least 5 s
        self.assertEqual(w.state()[0]['secs'], 5)
        self.assertEqual(w.attached('Other', 3, now=1), [])
        self.assertEqual(w.detached(3, now=2), [])
        self.assertTrue(w.unwatch('espswitch'))
        self.assertEqual(w.tick(now=100), (False, []))


def _free_port() -> int:
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


ESP_HOST = ROOT / 'examples' / 'esp32' / 'host' / 'esp_switch'


@unittest.skipUnless(ESP_HOST.exists(), 'build examples/esp32/host first (make -C examples/esp32/host)')
class SupervisorWatchTest(unittest.TestCase):
    """A real router, the supervisor, and the ESP32 switch's Mac build."""

    def setUp(self):
        from umm.agent import UMMAgent
        self.port = _free_port()
        self.procs = []
        env = dict(os.environ, PYTHONPATH=str(ROOT), UMM_RESTRICTED_MODE='OPEN')
        self.env = env
        self.procs.append(subprocess.Popen(
            [sys.executable, '-m', 'umm.router', '--port', str(self.port)],
            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        time.sleep(1.5)
        conf = Path(self.tmp()) / 'supervisor.conf'
        conf.write_text('# nothing to start\n')
        self.procs.append(subprocess.Popen(
            [sys.executable, '-m', 'umm.modules.supervisor', '--router', 'localhost',
             '--port', str(self.port), '--config', str(conf)],
            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        time.sleep(2)
        self.events = []
        a = self.agent = UMMAgent(host='localhost', port=self.port, process_name='watch-test')
        a.connect()
        from umm.core.tlv import decode_all
        def on(msg):
            texts = [t.value.rstrip(b'\x00').decode() for t in decode_all(msg.tdata.value) if t.type_id == 8]
            self.events.append((msg.subtype, texts))
        a.register(mtype=12, subtype=-104, callback=on)
        a.register(mtype=12, subtype=-105, callback=on)
        import threading
        threading.Thread(target=a.run, daemon=True).start()
        time.sleep(0.5)

    def tmp(self):
        import tempfile
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__('shutil').rmtree(d, ignore_errors=True))
        return d

    def tearDown(self):
        try:
            self.agent.disconnect()
        except Exception:
            pass
        for p in reversed(self.procs):
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()

    def wait_for(self, subtype, timeout):
        end = time.time() + timeout
        while time.time() < end:
            for st, texts in self.events:
                if st == subtype:
                    return texts
            time.sleep(0.2)
        self.fail(f'no {subtype} within {timeout} s: {self.events}')

    def test_lost_when_stopped_answering_then_back(self):
        esp = subprocess.Popen([str(ESP_HOST), '--router', 'localhost', '--port', str(self.port)],
                               cwd=ROOT, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(esp)
        time.sleep(1.5)
        self.agent.send(12, 108, tlvs=_tlvs('EspSwitch', 5))
        time.sleep(7)
        self.assertEqual(self.events, [])                 # it answers: nothing to say
        esp.send_signal(signal.SIGSTOP)                   # connected, but answers nothing
        try:
            lost = self.wait_for(-104, 20)
            self.assertEqual(lost[0], 'EspSwitch')
            self.assertIn('no answer to the heartbeat', lost[1])
        finally:
            esp.send_signal(signal.SIGCONT)
        back = self.wait_for(-105, 15)
        self.assertEqual(back, ['EspSwitch'])


def _tlvs(name, secs):
    import struct
    from umm.core.tlv import TLV, TLV_INT, TLV_STRING
    return [TLV(type_id=TLV_STRING, value=name.encode() + b'\x00'),
            TLV(type_id=TLV_INT, value=struct.pack('!i', secs))]


if __name__ == '__main__':
    unittest.main()
