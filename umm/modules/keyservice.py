"""
umm.modules.keyservice — umm_keys
=================================
Security stage 4: hands each identity the sealing keys it is entitled to,
so agents need no key files of their own.

An agent that has proved an identity (umm_link --auth, port 5310) asks:

    101 KeyRequest   in   Char [key name] ... (none = every key it may have)

and the key service answers, for each key:

    102 KeyGrant     out  AttId [requester] · Char [key name] · Raw [the key, boxed]
    103 KeyDenied    out  AttId [requester] · Char [key name] · Char [reason]
    104 KeyDone      out  AttId [requester] · Int [keys granted]

Who the requester is comes from the router (ListAgents facts: identity,
tier), never from the request.  Each key is boxed to the requester's own
identity key (umm.core.keybox: X25519 then XChaCha20-Poly1305), bound to
the key name, the identity and the requester's attach id, so although the
replies are published like any message only that agent can open its box.

Who may have which key is set in [keys] in umm.conf or umm.local.conf;
runumm compiles it for --grants:

    [keys]
    door  = hall-panel, ops          # these identities
    gauge = @authenticated           # any proven identity
    vault = @privileged              # any privileged identity

Keys are the files runumm key new made (keys/seal/NAME.key); identities'
public keys come from identities.conf.  Every grant and refusal is logged.
"""

from __future__ import annotations

import json
import logging
import os
import struct
import sys
import threading
from pathlib import Path
from typing import Dict, List, Optional, Set

from ..agent import UMMAgent, UMMConnectionError
from ..capability import (make_capability, register_capability_handler,
                          SubtypeSpec, TLVSpec)
from ..cli import standard_parser, parse_standard, apply_permanent
from ..core import keybox
from ..core.identity import load_identities
from ..core.messages import Channel, MType, UMMSubType
from ..core.seal import key_path, read_key, valid_name
from ..core.tlv import TLV, TLV_ATTID, TLV_INT, TLV_RAW, TLV_STRING, decode_all
from ..mixins import HeartbeatMixin, ShutdownMixin, VersionMixin

logger = logging.getLogger(__name__)

ST_REQUEST, ST_GRANT, ST_DENIED, ST_DONE = 101, 102, 103, 104
TIERS = {'@authenticated': 1, '@privileged': 2}
RANK = {'open': 0, 'authenticated': 1, 'privileged': 2}


def box_aad(name: str, identity: str, attach_id: int) -> bytes:
    """What a key box is bound to: the key, the identity, the connection."""
    return (b'UMM-KEYBOX\x00' + name.encode() + b'\x00' + identity.encode() + b'\x00' +
            struct.pack('!I', attach_id & 0xFFFFFFFF))


# ── grants ────────────────────────────────────────────────────────────────────

def parse_grants(items) -> Dict[str, List[str]]:
    """[keys] (key, value) pairs → key name → [identity or @tier]."""
    grants: Dict[str, List[str]] = {}
    for name, value in items:
        name = name.strip()
        if not valid_name(name):
            raise ValueError(f"[keys] {name!r}: not a valid key name")
        who = [w.strip() for w in value.replace(',', ' ').split() if w.strip()]
        for w in who:
            if w.startswith('@') and w not in TIERS:
                raise ValueError(f"[keys] {name}: {w!r} — use @authenticated or @privileged")
        if not who:
            raise ValueError(f"[keys] {name}: give the identities that may have it")
        grants[name] = who
    return grants


def compiled(grants: Dict[str, List[str]]) -> str:
    lines = ["# UMM key grants — compiled by runumm from [keys]; do not edit"]
    lines += [f"{name} {' '.join(who)}" for name, who in sorted(grants.items())]
    return '\n'.join(lines) + '\n'


def load_grants(path) -> Dict[str, List[str]]:
    grants: Dict[str, List[str]] = {}
    with open(path, encoding='utf-8') as f:
        for line in f:
            parts = line.split('#', 1)[0].split()
            if len(parts) >= 2:
                grants[parts[0]] = parts[1:]
    return grants


def entitled(grants: Dict[str, List[str]], name: str, identity: str, tier: str) -> bool:
    for who in grants.get(name, []):
        if who == identity or (who in TIERS and RANK.get(tier, 0) >= TIERS[who]):
            return True
    return False


def capability(mtype: int, name: str):
    req = TLVSpec(TLV_ATTID, 'requester', 'The agent the reply is for.')
    key = TLVSpec(TLV_STRING, 'key', 'The key name.')
    return make_capability(
        what='Keys', instance=name, mtype=mtype,
        description='Hands each proven identity the sealing keys it is entitled to, '
                    'boxed so only that agent can open them.',
        subtypes=[
            SubtypeSpec(ST_REQUEST, 'KeyRequest', 'Ask for keys (none named = all).', 'in',
                        input_tlvs=[key], response_subtype=ST_GRANT),
            SubtypeSpec(ST_GRANT, 'KeyGrant', 'A key, boxed to the requester.', 'out',
                        output_tlvs=[req, key, TLVSpec(TLV_RAW, 'box', 'The boxed key.')]),
            SubtypeSpec(ST_DENIED, 'KeyDenied', 'A key refused, and why.', 'out',
                        output_tlvs=[req, key, TLVSpec(TLV_STRING, 'reason', 'Why.')]),
            SubtypeSpec(ST_DONE, 'KeyDone', 'All replies to one request sent.', 'out',
                        output_tlvs=[req, TLVSpec(TLV_INT, 'granted', 'Keys granted.')]),
        ],
        author='Philip Braham',
    )


# ── the agent ─────────────────────────────────────────────────────────────────

class KeyService(VersionMixin, ShutdownMixin, HeartbeatMixin):

    def __init__(self, args) -> None:
        self.args = args
        self.mtype = args.type
        self.agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                              agent_mtype=self.mtype, reconnect=True)
        apply_permanent(self.agent, args)
        self._lists: List[list] = []
        self._cv = threading.Condition()

    def grants(self) -> Dict[str, List[str]]:
        return load_grants(self.args.grants) if self.args.grants else {}

    def start(self) -> None:
        a = self.agent
        a.connect()
        a.register_request(self.mtype, ST_REQUEST, self._on_request)
        a.register(int(MType.UMM), int(UMMSubType.LIST_AGENTS_RESPONSE), self._on_list,
                   channel=int(Channel.SERVICE))
        register_capability_handler(a, capability(self.mtype, self.args.name))
        self.register_version_handler(a, self.mtype)
        self.register_shutdown_handler(a, self.mtype)
        self.register_heartbeat_handler(a, self.mtype)
        g = self.grants()
        logger.info("umm_keys on mtype %d: %d key(s) granted to identities", self.mtype, len(g))
        print(f"umm_keys: {len(g)} key(s) in grants", flush=True)

    def run(self) -> None:
        self.agent.run()

    # who is asking — the router's word, not the request's
    def _on_list(self, msg) -> None:
        if msg.origin.id != 0:
            return
        try:
            doc = json.loads(decode_all(msg.tdata.value)[0].value.rstrip(b'\x00'))
        except Exception:
            return
        with self._cv:
            self._lists.append(doc.get('agents', []))
            self._cv.notify_all()

    def _facts(self, msg) -> Optional[dict]:
        if msg.origin.router != self.agent.attach_id.router:
            return None                              # from beyond a bridge: never
        with self._cv:
            n = len(self._lists)
            self.agent.send(int(MType.UMM), int(UMMSubType.LIST_AGENTS),
                            channel=int(Channel.SERVICE))
            if not self._cv.wait_for(lambda: len(self._lists) > n, timeout=5):
                return None
            agents = self._lists[-1]
            del self._lists[:-1]
        for a in agents:
            if a.get('attach_id') == msg.origin.id:
                return a.get('facts', {}) or {}
        return None

    def _on_request(self, msg) -> None:
        threading.Thread(target=self._answer, args=(msg,), daemon=True).start()

    def _answer(self, msg) -> None:
        aid = msg.origin.id
        att = TLV(type_id=TLV_ATTID, value=struct.pack('!II', msg.origin.router, aid))
        names = [t.value.rstrip(b'\x00').decode('utf-8', 'replace')
                 for t in decode_all(msg.tdata.value or b'') if t.type_id == TLV_STRING] \
            if msg.tdata.value else []
        facts = self._facts(msg) or {}
        identity, tier = facts.get('identity'), facts.get('tier', 'open')
        grants = self.grants()
        granted = 0

        def deny(name, why):
            logger.warning("KEY DENIED %s to attach %d (%s): %s", name, aid,
                           identity or 'no identity', why)
            self.agent.reply(msg, self.mtype, ST_DENIED, [att, _text(name), _text(why)])

        if not identity:
            for name in names or ['*']:
                deny(name, 'no proven identity — attach through the authenticated port')
        else:
            ident = load_identities(self.args.identities).get(identity)
            wanted = names or sorted(n for n in grants if entitled(grants, n, identity, tier))
            for name in wanted:
                if ident is None:
                    deny(name, f"identity '{identity}' is not in identities.conf")
                elif not entitled(grants, name, identity, tier):
                    deny(name, f"'{identity}' is not granted this key")
                else:
                    try:
                        key = read_key(key_path(name, self.args.key_dir))
                    except (OSError, ValueError):
                        deny(name, 'no such key here')
                        continue
                    box = keybox.seal_to(ident.public, key, box_aad(name, identity, aid))
                    self.agent.reply(msg, self.mtype, ST_GRANT,
                                     [att, _text(name), TLV(type_id=TLV_RAW, value=box)])
                    logger.info("KEY GRANTED %s to %s (attach %d)", name, identity, aid)
                    granted += 1
        self.agent.reply(msg, self.mtype, ST_DONE,
                         [att, TLV(type_id=TLV_INT, value=struct.pack('!i', granted))])


def _text(s: str) -> TLV:
    return TLV(type_id=TLV_STRING, value=s.encode('utf-8') + b'\x00')


def main(argv=None) -> int:
    p = standard_parser("Hand proven identities the sealing keys they are entitled to "
                        "(umm_keys).", default_type=int(MType.KEYS), default_name='umm_keys')
    p.add_argument('--grants', metavar='FILE',
                   help='Who may have which key: the compiled [keys] section (runumm passes it)')
    p.add_argument('--identities', default='identities.conf', metavar='FILE',
                   help="Identities' public keys (default: identities.conf)")
    p.add_argument('--key-dir', default=str(Path('keys') / 'seal'), metavar='DIR',
                   help='Where the sealing keys are (default: keys/seal)')
    args = parse_standard(p, argv)
    logger.setLevel(logging.INFO)
    svc = KeyService(args)
    try:
        svc.start()
    except UMMConnectionError as exc:
        print(f"umm_keys: {exc}", file=sys.stderr)
        return 1
    try:
        svc.run()
    except KeyboardInterrupt:
        pass
    return 0


def _main() -> None:
    sys.exit(main())


if __name__ == '__main__':
    _main()
