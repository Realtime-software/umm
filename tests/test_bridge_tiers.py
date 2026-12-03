"""
Security stage 3: bridges carry the original sender's tier.

    python3 -m unittest tests.test_bridge_tiers -v

Router A has an open agent and one proven as 'panel' (authenticated).  Router
B (Python or C) restricts 700,1 to authenticated and 700,2 to privileged.  An
agent on B subscribes to both from across the bridge.

- Bridge with a privileged identity at B: panel's 700,1 arrives; the open
  agent's does not; nobody's 700,2 does (panel is only authenticated, and the
  bridge cannot lend its own tier).
- Bridge with no identity at B: nothing restricted arrives — what it brings
  counts as open.
- The routers: a declared relay tier only ever lowers the connection's own.
"""

from __future__ import annotations

import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from umm.agent import UMMAgent                                   # noqa: E402
from umm.core import ed25519, identity as I                      # noqa: E402
from umm.core.messages import relay_tier, with_relay_tier       # noqa: E402
from umm.core.tlv import decode_all, split_source_router                              # noqa: E402

from test_ruby_agent import free_port, wait_listening            # noqa: E402

C_ROUTER = ROOT / 'umm-c' / 'build' / 'umm_router_bin'
MT = 700


class FlagsTest(unittest.TestCase):

    def test_round_trip(self):
        for t in ('open', 'authenticated', 'privileged'):
            self.assertEqual(relay_tier(with_relay_tier(0x12, t)), t)
            self.assertEqual(with_relay_tier(0x12, t) & 0xFF, 0x12)
        self.assertIsNone(relay_tier(0x12))


class _BridgeTest:
    router_b: list = []
    bridge_identity = True
    bridge_extra: list = []

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='ummbt'))
        self.procs, self.agents = [], []
        # identities: A knows the panel; B knows the bridge
        self.conf_a, self.conf_b = self.dir / 'ids-a.conf', self.dir / 'ids-b.conf'
        self.panel = ed25519.new_seed()
        I.add_identity(self.conf_a, I.Identity('panel', ed25519.public_key(self.panel)))
        bridge_seed = ed25519.new_seed()
        I.write_key(self.dir / 'bridge.key', bridge_seed)
        I.add_identity(self.conf_b, I.Identity('bridge', ed25519.public_key(bridge_seed),
                                               'privileged'))
        perm = self.dir / 'perm-b'
        perm.write_text(f'default open\n{MT} 1 1 authenticated\n{MT} 2 2 privileged\n')

        # each port chosen once the one before is taken (the Python router
        # also takes the port above its own)
        lka, lkb = str(self.dir / 'la'), str(self.dir / 'lb')
        self.pa = free_port()
        self.spawn([sys.executable, '-m', 'umm.router', '--port', str(self.pa), '--id', '1.1',
                    '--link-dir', lka])
        self.assertTrue(wait_listening(self.pa))
        self.pb = free_port()
        self.spawn(self.router_b + ['--port', str(self.pb), '--id', '1.2', '--link-dir', lkb,
                                    '--permissions', str(perm)])
        self.assertTrue(wait_listening(self.pb))
        self.la = self.lb = None
        for side, router, lk, conf in (('a', self.pa, lka, self.conf_a),
                                       ('b', self.pb, lkb, self.conf_b)):
            port = free_port()
            setattr(self, 'l' + side, port)
            self.spawn([sys.executable, '-m', 'umm.modules.link', '--router',
                        f'127.0.0.1:{router}', '--link-dir', lk, '--listen',
                        f'tcp:{port}@127.0.0.1', '--auth', '--identities', str(conf)])
            self.assertTrue(wait_listening(port))
        bridge = [sys.executable, '-m', 'umm.modules.bridge', '--router-a',
                  f'127.0.0.1:{self.pa}']
        if self.bridge_identity:
            bridge += ['--router-b', f'127.0.0.1:{self.lb}', '--identity-b', 'bridge',
                       '--key-file-b', str(self.dir / 'bridge.key')]
        else:
            bridge += ['--router-b', f'127.0.0.1:{self.pb}']
        self.spawn(bridge + self.bridge_extra)

        self.got, self.denied = [], []
        rx = self.agent(self.pb, 'Receiver')
        for st in (1, 2):
            rx.register(MT, st, lambda m: self.got.append(self.who(m)), channel=7)
        rx.register(1, 118, lambda m: self.denied.append(
            struct.unpack('!i', decode_all(m.tdata.value)[2].value)[0]))
        time.sleep(2)                         # the bridge connects
        # forward A's MT,1 and MT,2 to B: asked on A, outgoing
        from umm.core.meta import BOOL_META_OUTGOING
        from umm.core.tlv import TLV, TLV_INT
        asker = self.agent(self.pa, 'Asker')
        for st in (1, 2):
            asker.send(11, 101, [TLV(type_id=TLV_INT, value=struct.pack('!i', MT)),
                                 TLV(type_id=TLV_INT, value=struct.pack('!i', st)),
                                 TLV(type_id=7, value=b'\x00\x00\x00\x01', meta=BOOL_META_OUTGOING)])
        time.sleep(1.5)                       # the bridge subscribes

    def spawn(self, cmd):
        self.procs.append(subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL))

    def agent(self, port, name, ident=None, seed=None):
        a = UMMAgent(host='127.0.0.1', port=port, process_name=name)
        if ident:
            a.use_identity(ident, key=seed)
        self.agents.append(a)
        a.connect()
        return a

    @staticmethod
    def who(m):
        tl = split_source_router(decode_all(m.tdata.value))[0]
        return (m.subtype, tl[0].value.rstrip(b'\0').decode() if tl else '')

    def tearDown(self):
        for a in self.agents:
            try:
                a.disconnect()
            except Exception:
                pass
        for p in self.procs:
            p.kill()
            p.wait()

    def send_all(self):
        from umm.core.tlv import TLV, TLV_STRING
        anon = self.agent(self.pa, 'Anon')
        panel = self.agent(self.la, 'Panel', 'panel', self.panel)
        time.sleep(0.8)                        # the bridge learns panel's tier
        for a, name in ((anon, 'anon'), (panel, 'panel')):
            for st in (1, 2):
                a.send(MT, st, [TLV(type_id=TLV_STRING, value=name.encode() + b'\0')])
        time.sleep(1.5)
        return sorted(self.got)


class _WithIdentity(_BridgeTest):
    def test_tiers_cross_the_bridge(self):
        self.assertEqual(self.send_all(), [(1, 'panel')])
        self.assertEqual(sorted(self.denied), [1, 2, 2])     # anon 700,1; both 700,2


class _OpenA(_BridgeTest):
    # Router A in Open mode: it checks nobody, so even an identity proven
    # there (panel's) means nothing on the far side
    bridge_extra = ['--open-a']

    def test_open_router_raises_no_tier(self):
        self.assertEqual(self.send_all(), [])
        self.assertEqual(sorted(self.denied), [1, 1, 2, 2])


class _WithoutIdentity(_BridgeTest):
    bridge_identity = False

    def test_open_bridge_passes_nothing_restricted(self):
        self.assertEqual(self.send_all(), [])
        self.assertEqual(sorted(self.denied), [1, 1, 2, 2])


class PythonRouterBridgeTest(_WithIdentity, unittest.TestCase):
    router_b = [sys.executable, '-m', 'umm.router']


class PythonRouterOpenBridgeTest(_WithoutIdentity, unittest.TestCase):
    router_b = [sys.executable, '-m', 'umm.router']


class PythonRouterOpenATest(_OpenA, unittest.TestCase):
    router_b = [sys.executable, '-m', 'umm.router']


@unittest.skipUnless(C_ROUTER.exists(), "C router not built (make -C umm-c)")
class CRouterBridgeTest(_WithIdentity, unittest.TestCase):
    router_b = [str(C_ROUTER)]


if __name__ == '__main__':
    unittest.main()
