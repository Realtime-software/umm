"""
Security stage 3: password identities and the console login.

    python3 -m unittest tests.test_console_login -v

- The console's JavaScript (umm_gui/umm_crypto.js) gives the same keys and
  proofs as Python — run with macOS's JavaScriptCore when it is there.
- runumm identity new NAME --password: kind = password, an installation
  salt, identities.conf owner-only.
- An agent with a password attaches through umm_link --auth; a wrong one is
  refused, with the reason.
- The console: a login (the test plays the browser: it answers the
  challenge) gives the session the identity, keeping its subscriptions; a
  wrong password is refused; a console reached from another machine is
  watch-only until it logs in, and can never move the server to another router.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.agent import UMMAgent, UMMConnectionError               # noqa: E402
from umm.core import identity as I                               # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402

JSC = Path('/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc')
PASSWORD = 'pässwörd horse 7'


def lan_address():
    """A non-loopback address of this machine that it can connect to itself
    on (a VPN's address may not be), or None."""
    candidates = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('192.0.2.1', 9))           # no packet is sent
        candidates.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        candidates += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    try:
        out = subprocess.run(['ifconfig'], capture_output=True, text=True, timeout=5).stdout
        candidates += [w.split()[1] for w in out.split('inet ')[1:]]
    except Exception:
        pass
    for ip in dict.fromkeys(candidates):
        if ip.startswith('127.') or ':' in ip:
            continue
        srv = socket.socket()
        try:
            srv.bind((ip, 0))
            srv.listen(1)
            c = socket.create_connection((ip, srv.getsockname()[1]), timeout=1)
            c.close()
            return ip
        except OSError:
            continue
        finally:
            srv.close()
    return None


@unittest.skipUnless(JSC.exists(), "no JavaScriptCore (macOS) to run the console's JavaScript")
class BrowserCryptoTest(unittest.TestCase):

    def test_same_proof_as_python(self):
        salt, ch = os.urandom(16), os.urandom(32)
        script = Path(tempfile.mkdtemp()) / 'check.js'
        script.write_text(
            "var C=this.UMMCrypto;"
            f"print(C.hex(C.passwordProof({json.dumps(PASSWORD)},"
            f"C.fromB64('{base64.b64encode(salt).decode()}'),"
            f"C.fromB64('{base64.b64encode(ch).decode()}'),65538,42,'phil')));")
        out = subprocess.run([str(JSC), str(ROOT / 'umm_gui' / 'umm_crypto.js'), str(script)],
                             capture_output=True, text=True, timeout=60).stdout.strip()
        want = I.make_proof(I.password_seed(PASSWORD, salt, 'phil'), ch, 65538, 42, 'phil')
        self.assertEqual(out, want.hex())


class PasswordIdentityTest(unittest.TestCase):

    def test_runumm_new_password(self):
        import umm_ctl
        d = Path(tempfile.mkdtemp())
        (d / 'umm.conf').write_text('[settings]\nport = 5300\n')
        cfg = umm_ctl.parse_config(d / 'umm.conf')
        old = sys.stdin
        try:
            sys.stdin = io.StringIO('short\n')
            self.assertEqual(umm_ctl.cmd_identity(cfg, 'new', ['phil', '--password']), 2)
            sys.stdin = io.StringIO(PASSWORD + '\n')
            self.assertEqual(umm_ctl.cmd_identity(cfg, 'new', ['phil', '--password',
                                                               '--tier', 'privileged']), 0)
        finally:
            sys.stdin = old
        conf = d / 'identities.conf'
        ident = I.load_identities(conf)['phil']
        self.assertEqual((ident.kind, ident.tier), ('password', 'privileged'))
        from umm.core.private import others_can       # file modes, or the access list on Windows
        self.assertEqual(others_can(conf), '')
        salt = I.install_salt(conf)
        self.assertEqual(len(salt), 16)
        from umm.core import ed25519
        self.assertEqual(ed25519.public_key(I.password_seed(PASSWORD, salt, 'phil')),
                         ident.public)
        self.assertFalse((d / 'keys' / 'phil.key').exists())


class _System:
    """A router, umm_link --auth, and identities.conf with a password identity."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='ummcl'))
        self.conf = self.dir / 'identities.conf'
        I.password_identity(self.conf, 'phil', PASSWORD, 'privileged')
        self.port, self.procs, self.agents = free_port(), [], []
        lk = str(self.dir / 'lk')
        self.spawn([sys.executable, '-m', 'umm.router', '--port', str(self.port),
                    '--link-dir', lk])
        self.assertTrue(wait_listening(self.port))
        self.lport = free_port()
        self.spawn([sys.executable, '-m', 'umm.modules.link', '--router',
                    f'127.0.0.1:{self.port}', '--link-dir', lk, '--listen',
                    f'tcp:{self.lport}', '--auth', '--identities', str(self.conf)])
        self.assertTrue(wait_listening(self.lport))

    def spawn(self, cmd):
        self.procs.append(subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL))

    def tearDown(self):
        for a in self.agents:
            try:
                a.disconnect()
            except Exception:
                pass
        for p in self.procs:
            p.kill()
            p.wait()


class PasswordAgentTest(_System, unittest.TestCase):

    def agent(self, password):
        a = UMMAgent(host='127.0.0.1', port=self.lport, process_name='Phil')
        a.use_identity('phil', password=password)
        self.agents.append(a)
        a.connect()
        return a

    def test_right_and_wrong_password(self):
        self.assertTrue(self.agent(PASSWORD).connected if hasattr(UMMAgent, 'connected')
                        else True)
        with self.assertRaises(UMMConnectionError) as cm:
            self.agent('not the password')
        self.assertIn('proof does not match', str(cm.exception))


class ConsoleLoginTest(_System, unittest.TestCase):

    def setUp(self):
        super().setUp()
        self.gport = free_port()
        log = open(os.environ.get('UMM_TEST_GUI_LOG', os.devnull), 'w')
        self.procs.append(subprocess.Popen(
            [sys.executable, str(ROOT / 'umm_gui' / 'server.py'), '--router', '127.0.0.1',
             '--port', str(self.port), '--gui-port', str(self.gport), '--gui-host', 'all',
             '--auth-port', str(self.lport)], cwd=ROOT, stdout=log, stderr=log))
        self.assertTrue(wait_listening(self.gport))

    def run_client(self, host, steps):
        return asyncio.run(self._client(host, steps))

    async def _client(self, host, steps):
        import websockets
        out = []
        async with websockets.connect(f'ws://{host}:{self.gport}',
                                      origin=f'http://{host}:{self.gport}') as ws:
            async def recv_until(kind, secs=15):
                end = time.time() + secs
                while time.time() < end:
                    m = json.loads(await asyncio.wait_for(ws.recv(), end - time.time()))
                    if m.get('type') == kind:
                        return m
                raise AssertionError(f"no {kind}")
            out.append(await recv_until('status'))
            for step in steps:
                out.append(await step(ws, recv_until))
        return out

    @staticmethod
    def login(password):
        async def step(ws, recv_until):
            await ws.send(json.dumps({'action': 'login', 'name': 'phil'}))
            ch = await recv_until('login_challenge')
            proof = I.make_proof(I.password_seed(password, base64.b64decode(ch['salt']),
                                                 ch['name']),
                                 base64.b64decode(ch['challenge']), ch['router_id'],
                                 ch['attach_id'], ch['name'])
            await ws.send(json.dumps({'action': 'login_proof',
                                      'proof': base64.b64encode(proof).decode()}))
            return await recv_until('login_result')
        return step

    @staticmethod
    def command(cmd, expect):
        async def step(ws, recv_until):
            await ws.send(json.dumps(cmd))
            return await recv_until(expect, 5)
        return step

    @staticmethod
    def status_where(pred):
        async def step(ws, recv_until):
            while True:
                st = await recv_until('status')
                if pred(st):
                    return st
        return step

    def router_facts(self, name):
        from umm.core.tlv import decode_all
        lists = []
        w = UMMAgent(host='127.0.0.1', port=self.port, process_name='W')
        self.agents.append(w)
        w.connect()
        w.register(1, 111, lambda m: lists.append(
            json.loads(decode_all(m.tdata.value)[0].value.rstrip(b'\x00'))))
        time.sleep(0.3)
        w.send(1, 110)
        end = time.time() + 3
        while not lists and time.time() < end:
            time.sleep(0.05)
        return {a['name']: a.get('facts', {}) for a in lists[-1]['agents']}.get(name)

    def test_login_keeps_subscriptions_then_logout(self):
        out = self.run_client('127.0.0.1', [
            self.command({'action': 'register', 'mtype': 700, 'subtype': 1, 'channel': 1},
                         'registered'),
            self.login(PASSWORD),
            self.status_where(lambda st: st.get('identity') == 'phil'),
            self.command({'action': 'logout'}, 'status')])
        self.assertFalse(out[0]['watch_only'])               # this machine
        self.assertTrue(out[2]['ok'], out[2])
        self.assertEqual([(r['mtype'], r['subtype']) for r in out[3]['registrations']],
                         [(700, 1)])
        self.assertIsNone(out[4]['identity'])
        self.assertEqual([(r['mtype'], r['subtype']) for r in out[4]['registrations']],
                         [(700, 1)])

    def test_router_knows_the_login(self):
        async def check(ws, recv_until):
            return await asyncio.get_event_loop().run_in_executor(
                None, self.router_facts, 'UMMGui#1@phil')
        out = self.run_client('127.0.0.1', [
            self.login(PASSWORD), self.status_where(lambda st: st.get('identity')), check])
        self.assertEqual((out[3].get('identity'), out[3].get('tier')), ('phil', 'privileged'))

    def test_wrong_password(self):
        out = self.run_client('127.0.0.1', [self.login('wrong password!')])
        self.assertFalse(out[1]['ok'])
        self.assertIn('proof does not match', out[1]['msg'])

    def test_remote_is_watch_only_until_login(self):
        ip = lan_address()
        if not ip:
            self.skipTest("no network address to reach the console from")
        send = {'action': 'send', 'mtype': 700, 'subtype': 1}
        out = self.run_client(ip, [
            self.command(send, 'error'),
            self.command({'action': 'connect', 'host': 'elsewhere', 'port': 1}, 'error'),
            self.login(PASSWORD),
            self.command(send, 'sent'),
            self.command({'action': 'connect', 'host': 'elsewhere', 'port': 1}, 'error')])
        self.assertTrue(out[0]['watch_only'])
        self.assertIn('log in', out[1]['msg'])
        self.assertIn('own machine', out[2]['msg'])
        self.assertTrue(out[3]['ok'], out[3])
        self.assertEqual(out[4]['type'], 'sent')
        self.assertIn('own machine', out[5]['msg'])


if __name__ == '__main__':
    unittest.main()
