"""
umm.core.permissions — who may send what
========================================
Security stage 3.  Three tiers, lowest first:

    open           anyone, including anonymous agents on the TCP port
    authenticated  an agent that proved an identity (umm_link --auth)
    privileged     an identity listed with tier = privileged

A sender's tier is its ``tier`` fact (set by a link plug-in after a proof);
anything else is ``open``.  The router refuses a message whose (mtype,
subtype) needs a higher tier than the sender has.  ATTACH, DETACH, REGISTER
and UNREGISTER are never refused, so anyone may still attach and subscribe.

The protected channel (Channel.PROTECTED, 9) is the one place where listening
is refused too.  ``protected = NAME, NAME`` lists the identities that may send
and subscribe there; nobody else may, and with no list nobody at all.

Written in umm.conf (or umm.local.conf, to tighten one machine) as
``mtype,subtype`` — the way UMM writes messages everywhere else:

    [permissions]
    default         = open              # anything not listed
    4325383,101-102 = authenticated     # a subtype range
    1,59            = privileged        # SystemShutdown
    12              = privileged        # every subtype of mtype 12
    protected       = camera, viewer    # identities allowed on channel 9
    0x00420007,101  = authenticated     # hex is fine

The most specific rule wins: a single subtype over a range over a whole
mtype.  runumm compiles the section into a plain file for the router
(``--permissions FILE``), one rule per line — the form both routers read:

    default open
    4325383 101 102 authenticated
    12 0 4294967295 privileged
    protected camera
    protected viewer
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

TIERS = ('open', 'authenticated', 'privileged')
RANK = {t: i for i, t in enumerate(TIERS)}
ALL_SUBTYPES = (0, 0xFFFFFFFF)

# Never refused: anyone may attach, leave and subscribe (except to the
# protected channel, which the router checks by itself).  (mtype 1 = UMM; ATTACH, DETACH, REGISTER, UNREGISTER)
EXEMPT = {(1, 1), (1, 3), (1, 4), (1, 5)}


@dataclass
class Rule:
    mtype: int
    lo:    int
    hi:    int
    tier:  str

    @property
    def width(self) -> int:
        return self.hi - self.lo


@dataclass
class Permissions:
    default: str = 'open'
    rules:   List[Rule] = field(default_factory=list)
    protected: List[str] = field(default_factory=list)   # identities allowed on channel 9

    @property
    def active(self) -> bool:
        """False when nothing is restricted (no rules, default open).
        The protected channel's list is apart from this: it is always guarded."""
        return bool(self.rules) or self.default != 'open'

    def required(self, mtype: int, subtype: int) -> str:
        """The tier needed to send (mtype, subtype)."""
        if (mtype, subtype) in EXEMPT:
            return 'open'
        best: Optional[Rule] = None
        for r in self.rules:
            if r.mtype == mtype and r.lo <= (subtype & 0xFFFFFFFF) <= r.hi:
                if best is None or r.width < best.width:
                    best = r
        return best.tier if best else self.default

    def allows(self, tier: Optional[str], mtype: int, subtype: int) -> bool:
        return RANK.get(tier or 'open', 0) >= RANK[self.required(mtype, subtype)]

    # ── the compiled form ─────────────────────────────────────────────────────

    def compiled(self) -> str:
        lines = ["# UMM permissions — compiled by runumm from [permissions]; do not edit",
                 f"default {self.default}"]
        lines += [f"{r.mtype} {r.lo} {r.hi} {r.tier}" for r in self.rules]
        lines += [f"protected {name}" for name in self.protected]
        return '\n'.join(lines) + '\n'

    @classmethod
    def load(cls, path) -> 'Permissions':
        """Read the compiled form."""
        p = cls()
        with open(path, encoding='utf-8') as f:
            for n, line in enumerate(f, 1):
                parts = line.split('#', 1)[0].split()
                if not parts:
                    continue
                if parts[0] == 'default' and len(parts) == 2:
                    p.default = _tier(parts[1], f"line {n}")
                elif parts[0] == 'protected' and len(parts) == 2:
                    p.protected.append(parts[1])
                elif len(parts) == 4:
                    p.rules.append(Rule(int(parts[0]), int(parts[1]), int(parts[2]),
                                        _tier(parts[3], f"line {n}")))
                else:
                    raise ValueError(f"{path}: line {n}: expected 'MTYPE LO HI TIER'")
        return p


def _tier(text: str, where: str) -> str:
    t = text.strip().lower()
    if t not in RANK:
        raise ValueError(f"{where}: tier must be one of {', '.join(TIERS)}, not {text!r}")
    return t


def _int(text: str) -> int:
    return int(text.strip(), 0)


def parse_section(items: Iterable[Tuple[str, str]]) -> Permissions:
    """Build Permissions from the [permissions] section's (key, value) pairs."""
    p = Permissions()
    for key, value in items:
        key = key.strip()
        if key == 'protected':
            from .identity import valid_name
            for name in value.replace(',', ' ').split():
                if not valid_name(name):
                    raise ValueError(f"[permissions] protected: {name!r} is not an identity's name")
                if name not in p.protected:
                    p.protected.append(name)
            continue
        tier = _tier(value, f"[permissions] {key}")
        if key == 'default':
            p.default = tier
            continue
        mt, sep, sub = key.partition(',')
        try:
            mtype = _int(mt)
            if not sep:
                lo, hi = ALL_SUBTYPES
            elif '-' in sub.strip()[1:]:
                a, _, b = sub.strip().partition('-') if not sub.strip().startswith('-') \
                    else ('', '', '')
                lo, hi = _int(a), _int(b)
            else:
                lo = hi = _int(sub)
        except ValueError:
            raise ValueError(f"[permissions] {key!r}: expected MTYPE, MTYPE,SUBTYPE "
                             f"or MTYPE,FROM-TO")
        if lo > hi:
            raise ValueError(f"[permissions] {key!r}: the range runs backwards")
        p.rules.append(Rule(mtype, lo & 0xFFFFFFFF, hi & 0xFFFFFFFF, tier))
    return p


def who_text(entry: dict) -> str:
    """How a ListAgents entry is trusted, for people: ``ops (privileged)``
    for a proven identity, else the connection's tier.  The router's own
    entry (no ``via``) gives ''.  As the routers' own rule: a link plug-in
    on the link control socket is privileged; a connection without a tier
    fact is open."""
    via = entry.get('via')
    if not via:
        return ''
    facts = entry.get('facts') or {}
    tier = 'privileged' if via == 'link-control' else (facts.get('tier') or 'open')
    ident = facts.get('identity')
    return f"{ident} ({tier})" if ident else tier
