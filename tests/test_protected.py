"""
The protected channel (9): only identities on the protected line of
[permissions] may send or subscribe there.

    python3 -m unittest tests.test_protected -v

- the rules: the protected line, compiled and read back; runumm passes it to
  the router, and not in Open mode.
- End to end, on the Python and C routers, through umm_link --auth: a listed
  agent sends to a listed agent; an agent that is not listed, or has no
  identity, can do neither, even if its library does not check; a
  subscription on ALL hears nothing; with no list nobody is allowed.
- Older versions: an agent refuses to send there through a router of UMM 1.4.
- A permanent agent's place goes only to the same identity.
- The C, Ruby and Rust libraries make the same checks.
"""

from __future__ import annotations

import shutil
import socket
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

from umm.agent import UMMAgent, UMMProtectedError                # noqa: E402
from umm.core import ed25519, identity as I                      # noqa: E402
from umm.core.messages import AttachFlag, Channel        # noqa: E402
from umm.core.permissions import Permissions, parse_section      # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402

C_ROUTER = ROOT / 'umm-c' / 'build' / 'umm_router_bin'
CARGO = shutil.which('cargo') or next(
    (str(p) for p in [Path.home() / '.cargo' / 'bin' / 'cargo'] if p.exists()), None)
MT, P = 700, int(Channel.PROTECTED)


def wait_for(test, seconds=5.0):
    end = time.time() + seconds
    while time.time() < end:
        if test():
            return True
        time.sleep(0.02)
    return bool(test())


class RulesTest(unittest.TestCase):

    def test_line(self):
        p = parse_section([('protected', 'camera, viewer  camera'), ('700', 'authenticated')])
        self.assertEqual(p.protected, ['camera', 'viewer'])
        f = Path(tempfile.mkdtemp()) / 'permissions'
        f.write_text(p.compiled(), encoding='utf-8')
        q = Permissions.load(f)
        self.assertEqual(q.protected, ['camera', 'viewer'])
        self.assertEqual(q.required(700, 1), 'authenticated')

    def test_apart_from_the_tiers(self):
        # the list alone restricts nothing else
        self.assertFalse(parse_section([('protected', 'camera')]).active)

    def test_bad_name(self):
        with self.assertRaises(ValueError):
            parse_section([('protected', 'front/door')])

    def _cfg(self, mode):
        import umm_ctl
        d = Path(tempfile.mkdtemp())
        (d / 'umm.conf').write_text('[settings]\nport = 5300\n\n[permissions]\nprotected = camera\n')
        cfg = umm_ctl.parse_config(d / 'umm.conf')
        cfg.mode = mode
        return cfg, umm_ctl.ProcessManager(cfg)

    def test_runumm(self):
        agent = type('A', (), {'options': ''})()
        cfg, pm = self._cfg('restricted')
        args = pm._permissions_args(agent)
        self.assertEqual(Permissions.load(args[1]).protected, ['camera'])
        self.assertTrue([i for i in cfg.validate() if 'protected' in i and "'camera'" in i])
        cfg, pm = self._cfg('open')
        self.assertEqual(pm._permissions_args(agent), [])
        self.assertIn('[permissions]', cfg.ignored_in_open())

    def test_bridge_never_copies_there(self):
        from umm.modules.bridge import channel_ok
        self.assertTrue(channel_ok(8))
        self.assertFalse(channel_ok(P))


class _System:
    router_cmd: list = []
    RULES = 'default open\nprotected camera\nprotected viewer\n'

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='ummprot'))
        perm = self.dir / 'permissions'
        perm.write_text(self.RULES)
        self.conf = self.dir / 'identities.conf'
        self.seeds = {}
        for name in ('camera', 'viewer', 'lamp'):
            self.seeds[name] = ed25519.new_seed()
            I.add_identity(self.conf, I.Identity(name, ed25519.public_key(self.seeds[name]),
                                                 'authenticated'))
        self.port, self.agents, self.procs = free_port(), [], []
        link_dir = str(self.dir / 'lk')
        self.start(self.router_cmd + ['--port', str(self.port), '--link-dir', link_dir]
                   + (['--permissions', str(perm)] if self.RULES else []), self.port)
        self.lport = free_port()
        self.start([sys.executable, '-m', 'umm.modules.link', '--router',
                    f'127.0.0.1:{self.port}', '--link-dir', link_dir,
                    '--listen', f'tcp:{self.lport}@127.0.0.1', '--auth',
                    '--identities', str(self.conf)], self.lport)
        time.sleep(0.4)

    def start(self, cmd, port):
        p = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        self.assertTrue(wait_listening(port))

    def tearDown(self):
        for a in self.agents:
            try:
                a.disconnect()
            except Exception:
                pass
        for p in self.procs:
            p.kill()
            p.wait()
        shutil.rmtree(self.dir, ignore_errors=True)

    def agent(self, name, ident=None, **kw):
        a = UMMAgent(host='127.0.0.1', port=self.lport if ident else self.port,
                     process_name=name, **kw)
        if ident:
            a.use_identity(ident, key=self.seeds[ident])
        self.agents.append(a)
        a.connect()
        return a

    def listen(self, a, channel):
        got = []
        a.register(MT, 0, lambda m: got.append((m.subtype, m.channel)), channel=channel)
        return got

    @staticmethod
    def unchecked(a):
        """As a program that ignores the rules, or an older library, would be."""
        a._check_protected = lambda channel: None
        return a


class _ProtectedTest(_System):

    def test_listed_agents_only(self):
        camera, viewer = self.agent('Camera', 'camera'), self.agent('Viewer', 'viewer')
        anon, lamp = self.agent('Anon'), self.agent('Lamp', 'lamp')
        self.assertTrue(camera.protected)
        self.assertEqual(camera.protected_why, '')
        self.assertIn('not proved an identity', anon.protected_why)
        self.assertIn('lamp is not on the protected line', lamp.protected_why)
        for a in (anon, lamp):
            with self.assertRaises(UMMProtectedError):
                a.send(MT, 1, channel=P)
            with self.assertRaises(UMMProtectedError):
                a.register(MT, 0, print, channel=P)

        denied = []
        monitor = self.agent('Monitor')
        monitor.register(1, 118, denied.append)
        everything = self.listen(monitor, 0)
        seen = self.listen(viewer, P)
        sneaks = [self.listen(self.unchecked(a), P) for a in (anon, lamp)]
        self.assertTrue(wait_for(lambda: len(denied) == 2))     # both subscriptions refused
        anon.send(MT, 66, channel=P)                            # and a made-up picture
        lamp.send(MT, 67, channel=P)
        camera.send(MT, 1, channel=P)
        camera.send(MT, 2)                                      # the app bus, as ever
        self.assertTrue(wait_for(lambda: seen and (2, 1) in everything and len(denied) == 4))
        time.sleep(0.3)
        self.assertEqual(seen, [(1, P)])
        self.assertEqual(everything, [(2, 1)])                  # ALL leaves it out
        self.assertEqual(sneaks, [[], []])
        self.assertTrue(any('protected' in d for d in anon.denials))

    def test_answer_cannot_be_forged(self):
        anon, lamp = self.agent('Anon'), self.agent('Lamp', 'lamp')
        errors = self.listen(lamp, 1)
        anon.send(1, 60)                                        # the router's to send
        time.sleep(0.4)
        self.assertFalse(lamp.protected)
        self.assertEqual(errors, [])

    def test_place_kept_for_its_identity(self):
        flags = AttachFlag.PERM_KEEP_CONN
        viewer = self.agent('Viewer', 'viewer', flags=flags)
        self.listen(viewer, P)
        time.sleep(0.2)
        old = viewer.attach_id.id
        viewer._loop.call_soon_threadsafe(viewer._writer.close)      # the connection drops
        time.sleep(0.5)
        # the same name without the identity does not get its place...
        thief = self.unchecked(self.agent('Viewer', flags=flags))
        self.assertFalse(thief.protected)
        got = self.listen(thief, P)
        camera = self.agent('Camera', 'camera')
        camera.send(MT, 1, channel=P)
        time.sleep(0.5)
        self.assertEqual(got, [])
        # ...and the identity does, with what it missed
        again = UMMAgent(host='127.0.0.1', port=self.lport, process_name='Viewer', flags=flags)
        again.use_identity('viewer', key=self.seeds['viewer'])
        self.agents.append(again)
        again.connect()
        self.assertTrue(again.protected)
        self.assertTrue(wait_for(lambda: self._name_of(old) == 'online'))

    def _name_of(self, attach):
        import json
        from umm.core.tlv import decode_all
        asker, got = self.agent('Asker'), []
        asker.register(1, 111, got.append)
        asker.send(1, 110)
        wait_for(lambda: got)
        doc = json.loads(decode_all(got[0].tdata.value)[0].value.rstrip(b'\0'))
        asker.disconnect()
        for a in doc['agents']:
            if str(a.get('attach_id')).split('.')[-1] == str(attach):
                facts = a.get('facts') or {}
                return 'online' if facts.get('identity') == 'viewer' else 'other'
        return 'gone'


class _NoListTest(_System):
    """No [permissions] file, as in Open mode: an identity is not enough."""
    RULES = ''

    def test_nobody(self):
        camera = self.agent('Camera', 'camera')
        self.assertFalse(camera.protected)
        self.assertIn('nobody', camera.protected_why)
        got = self.listen(self.unchecked(self.agent('Anon')), P)
        everything = self.listen(self.agent('Monitor'), 0)
        self.unchecked(camera).send(MT, 1, channel=P)
        camera.send(MT, 2)
        self.assertTrue(wait_for(lambda: everything))
        self.assertEqual((got, everything), ([], [(2, 1)]))


class _OldRouter:
    """A relay that makes the router's messages say UMM 1.4, as an older
    router's would, and takes its answer about the protected channel out."""

    def __init__(self, port, strip=True):
        self.srv = socket.create_server(('127.0.0.1', 0))
        self.port, self.to, self.strip = self.srv.getsockname()[1], port, strip
        self.sent = b''
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                dev, _ = self.srv.accept()
            except OSError:
                return
            r = socket.create_connection(('127.0.0.1', self.to))
            threading.Thread(target=self._out, args=(r, dev), daemon=True).start()
            threading.Thread(target=self._in, args=(dev, r), daemon=True).start()

    def _in(self, dev, r):
        try:
            while data := dev.recv(65536):
                self.sent += data
                r.sendall(data)
        except OSError:
            pass
        r.close()

    def _out(self, r, dev):
        f = r.makefile('rb')
        try:
            while head := f.read(72):
                n = int.from_bytes(head[68:72], 'big')
                body = f.read(n + -n % 4)
                head = head[:2] + bytes([1, 4]) + head[4:]
                if self.strip:
                    body = body.replace(b'protected=', b'something=')
                dev.sendall(head + body)
        except OSError:
            pass
        dev.close()


class _OldVersionTest(_System):

    def test_old_router(self):
        # the identity is good and the real router would say yes
        for strip in (True, False):
            old = _OldRouter(self.lport, strip)
            a = UMMAgent(host='127.0.0.1', port=old.port, process_name='Camera')
            a.use_identity('camera', key=self.seeds['camera'])
            self.agents.append(a)
            a.connect()
            self.assertIn('this router is UMM 1.4', a.protected_why)
            before = len(old.sent)
            with self.assertRaises(UMMProtectedError):
                a.send(MT, 1, channel=P)
            time.sleep(0.2)
            self.assertEqual(len(old.sent), before)          # nothing left the agent
            a.send(MT, 2)                                    # everything else works
            old.srv.close()

    def test_old_agent(self):
        # a 1.4 agent attaches and works: only the minor version differs
        from umm.core import messages
        anon = self.agent('Old')
        got = self.listen(self.agent('Monitor'), 1)
        make = anon._make_msg

        def old(*a, **k):
            m = make(*a, **k)
            m.version = messages.VersionId(major=1, minor=4)
            return m
        anon._make_msg = old
        anon.send(MT, 3)
        self.assertTrue(wait_for(lambda: got == [(3, 1)]))


class _LibrariesTest(_System):

    def run_ok(self, cmd, **kw):
        p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=60, **kw)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    @unittest.skipUnless(shutil.which('ruby'), 'no ruby')
    def test_ruby(self):
        seen = self.listen(self.agent('Viewer', 'viewer'), P)
        script = '''
          require './umm-ruby/umm'
          port, old, who, hex = ARGV
          o = who == '-' ? {} : { identity: who, key: [hex].pack('H*') }
          a = UMM::Agent.new(host: '127.0.0.1', port: port.to_i, name: 'Ruby', **o).connect
          begin
            a.publish(%d, 5, [], channel: UMM::CH_PROTECTED)
            puts "sent #{a.protected?}"
          rescue UMM::Error => e
            puts "refused #{a.protected?} #{e.message}"
          end
          a.close
        ''' % MT
        go = lambda port, who: self.run_ok(                                 # noqa: E731
            ['ruby', '-e', script, str(port), '', who, self.seeds.get(who, b'').hex()])
        self.assertIn('sent true', go(self.lport, 'camera'))
        self.assertTrue(wait_for(lambda: seen == [(5, P)]))
        self.assertIn('refused false', go(self.lport, 'lamp'))
        self.assertIn('not proved', go(self.port, '-'))
        self.assertIn('UMM 1.4', go(_OldRouter(self.lport).port, 'camera'))

    @unittest.skipUnless(shutil.which('cc') and (C_ROUTER.parent / 'libumm.a').exists(), 'no C')
    def test_c(self):
        seen = self.listen(self.agent('Viewer', 'viewer'), P)
        src = self.dir / 'p.c'
        src.write_text('''
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "umm_agent.h"
int main(int c, char **v) {
    (void)c;
    UMMAgent *a = umm_agent_create("C", 0);
    if (strcmp(v[2], "-") && !umm_agent_use_identity(a, v[2], v[3])) return 3;
    if (!umm_agent_connect_tcp(a, "127.0.0.1", (uint16_t)atoi(v[1]))) return 4;
    bool ok = umm_agent_send(a, %d, 6, CHAN_PROTECTED, 0, NULL, 0);
    printf("%%s %%d %%s\\n", ok ? "sent" : "refused", umm_agent_protected(a),
           ok ? "" : umm_agent_last_error(a));
    if (!ok && umm_agent_register(a, %d, 0, CHAN_PROTECTED, NULL, NULL, NULL, 0)) return 5;
    umm_agent_disconnect(a);
    return 0;
}''' % (MT, MT))
        exe = self.dir / 'p'
        self.run_ok(['cc', '-Wall', '-Werror', '-Iumm-c/include', str(src),
                     'umm-c/build/libumm.a', '-lm', '-lpthread', '-o', str(exe)])
        go = lambda port, who: self.run_ok(                                 # noqa: E731
            [str(exe), str(port), who, str(self.key_path(who))])
        self.assertIn('sent 1', go(self.lport, 'camera'))
        self.assertTrue(wait_for(lambda: seen == [(6, P)]))
        self.assertIn('refused 0', go(self.lport, 'lamp'))
        self.assertIn('not proved', go(self.port, '-'))
        self.assertIn('UMM 1.4', go(_OldRouter(self.lport).port, 'camera'))

    def key_path(self, who):
        f = self.dir / f'{who}.key'
        if who in self.seeds and not f.exists():
            f.write_text(I.encode_key(self.seeds[who]) + '\n')
            f.chmod(0o600)
        return f

    @unittest.skipUnless(CARGO, 'no cargo')
    def test_rust(self):
        seen = self.listen(self.agent('Viewer', 'viewer'), P)
        crate = self.dir / 'crate'
        (crate / 'src').mkdir(parents=True)
        (crate / 'Cargo.toml').write_text(
            '[package]\nname = "p"\nversion = "0.1.0"\nedition = "2021"\n'
            f'[dependencies]\numm = {{ path = "{(ROOT / "umm-rust").as_posix()}" }}\n')
        (crate / 'src' / 'main.rs').write_text('''
use umm::{read_key, Agent, CH_PROTECTED};
fn main() {
    let v: Vec<String> = std::env::args().collect();
    let id = (v[2] != "-").then(|| (v[2].as_str(), read_key(&v[3]).unwrap()));
    let a = Agent::connect_as("127.0.0.1", v[1].parse().unwrap(), "Rust", 0, id).unwrap();
    let b = a.bus();
    match b.publish_on(CH_PROTECTED, %d, 7, &[]) {
        Ok(()) => println!("sent {}", b.protected()),
        Err(e) => println!("refused {} {e}", b.protected()),
    }
}''' % MT)
        self.run_ok([CARGO, 'build', '--offline', '--manifest-path', str(crate / 'Cargo.toml')])
        exe = crate / 'target' / 'debug' / ('p.exe' if sys.platform == 'win32' else 'p')
        go = lambda port, who: self.run_ok(                                 # noqa: E731
            [str(exe), str(port), who, str(self.key_path(who))])
        self.assertIn('sent true', go(self.lport, 'camera'))
        self.assertTrue(wait_for(lambda: seen == [(7, P)]))
        self.assertIn('refused false', go(self.lport, 'lamp'))
        self.assertIn('not proved', go(self.port, '-'))
        self.assertIn('UMM 1.4', go(_OldRouter(self.lport).port, 'camera'))


PY = [sys.executable, '-m', 'umm.router']
CR = [str(C_ROUTER)]
for _base in (_ProtectedTest, _NoListTest, _OldVersionTest, _LibrariesTest):
    _n = _base.__name__.strip('_')
    globals()['Python' + _n] = type('Python' + _n, (_base, unittest.TestCase), {'router_cmd': PY})
    globals()['C' + _n] = unittest.skipUnless(C_ROUTER.exists(), 'C router not built (make -C umm-c)')(
        type('C' + _n, (_base, unittest.TestCase), {'router_cmd': CR}))
del _base, _n


if __name__ == '__main__':
    unittest.main()
