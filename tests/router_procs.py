"""
Run umm-c's router binary for tests, with the same helper methods as the
in-process Python router (_RouterThread in test_slow_subscriber.py).

Kept separate so any test module can import it without import cycles.
"""

from __future__ import annotations

import json
import os
import random
import socket
import subprocess
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
C_ROUTER = os.environ.get('UMM_C_ROUTER',
                          os.path.join(ROOT, 'umm-c', 'build', 'umm_router_bin'))


_given: set = set()


def free_port() -> int:
    """A port that is free, with the one after it (the Python router's plugin
    port), on every interface, as a router binds them.

    Picked from 20000-32765, below every system's range for outgoing
    connections (Linux from 32768, macOS and Windows from 49152).  Windows hands
    those out in order, so with a port from there a test polling its router on
    P would itself take P+1 before the router could bind its plugin port.
    Never the same port twice in one test run.
    """
    while True:
        p = random.randrange(20000, 32766, 2)
        if p in _given:
            continue
        try:
            for q in (p, p + 1):
                with socket.socket() as s:
                    s.bind(('', q))
        except OSError:
            continue
        _given.add(p)
        return p


def wait_until(pred, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


class CRouterProc:
    """Stands in for _RouterThread, running umm-c's router binary."""

    def __init__(self, checks: str = 'enforce', port: int = 0,
                 router_id: str = '', max_queue=None, write_timeout=None,
                 **_ignored) -> None:
        self.port = port or free_port()
        extra = ['--id', router_id] if router_id else []
        if max_queue is not None:
            extra += ['--max-queue', str(max_queue)]
        if write_timeout is not None:
            extra += ['--write-timeout', str(write_timeout)]
        self.log = tempfile.NamedTemporaryFile('w+', suffix='.log', delete=False)
        self.proc = subprocess.Popen(
            [C_ROUTER, '--port', str(self.port), '--host', '127.0.0.1',
             '--checks', checks] + extra,
            stdout=subprocess.DEVNULL, stderr=self.log)

    def start(self) -> None:
        def listening():
            try:
                with socket.create_connection(('127.0.0.1', self.port), 0.2):
                    return True
            except OSError:
                return False
        assert wait_until(listening, 5.0), "C router did not start"

    def stop(self) -> None:
        self.proc.kill()
        self.proc.wait()
        self.log.close()
        try:
            os.unlink(self.log.name)
        except OSError:
            pass

    def log_text(self) -> str:
        with open(self.log.name, encoding='utf-8', errors='replace') as f:
            return f.read()

    def attached_names(self):
        """Names of the online agents, asked of the router itself."""
        from umm.agent import UMMAgent
        from umm.core.messages import MType, UMMSubType
        from umm.core.tlv import decode_all
        box, ev = [], threading.Event()

        def on_resp(msg):
            for t in decode_all(msg.tdata.value):
                if t.type_id == 8:
                    box.append(json.loads(t.value.rstrip(b'\x00')))
                    ev.set()
        probe = UMMAgent(host='127.0.0.1', port=self.port, process_name='_probe')
        if not probe.connect():
            return []
        try:
            probe.register(int(MType.UMM), int(UMMSubType.LIST_AGENTS_RESPONSE), on_resp)
            probe.send(int(MType.UMM), int(UMMSubType.LIST_AGENTS))
            ev.wait(3.0)
        finally:
            probe.disconnect()
        if not box:
            return []
        return [a['name'] for a in box[0].get('agents', [])
                if a.get('online') and a['name'] not in ('_probe',)]

    def dropped(self, name: str) -> int:
        """Messages the router has dropped for a MONITOR agent (from its log)."""
        n = 0
        for line in self.log_text().splitlines():
            if f'({name})' in line and 'dropped' in line and 'not keeping up' in line:
                try:
                    n = max(n, int(line.split('—')[1].split()[0]))
                except (IndexError, ValueError):
                    n = max(n, 1)
        return n
