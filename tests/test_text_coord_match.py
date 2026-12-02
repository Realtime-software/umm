"""
Text (Char) and coordinate (CoOrd) matching: the C router must give the same
answers as the Python router with its match plugins.

    python3 -m unittest discover -s tests -v

The expected result of every case comes from the plugins' own functions
(umm/plugins/string_match.py and coord_match.py), so both routers are held
to the same reference.  Text cases are ASCII: the Python plugins lower-case
full Unicode, the C router ASCII only.
"""

from __future__ import annotations

import os
import struct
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
from umm.plugins.string_match import _eval_string_op              # noqa: E402
from umm.plugins.coord_match import _eval_coord_op                # noqa: E402
from umm.types.builtin import IntType                             # noqa: E402

from test_slow_subscriber import _RouterThread, _wait_until       # noqa: E402
from test_size_limits import C_ROUTER                             # noqa: E402
from test_basic_checks import _CRouterProc                        # noqa: E402

CHAR, COORD = 8, 13
MTYPE = 4600

NAMES = ['Pump', 'pump', 'PUMP', 'Pump-2', 'Robert', 'Rupert', 'Rubin', 'Ashcraft',
         'Ashcroft', 'Tymczak', 'Tymchak', 'Pfister', 'Lloyd', 'a[b', 'x*y', '', 'Honeyman',
         'the Government said', "Men's jobs", 'for men.', 'MEN', 'women and men', 'a moment',
         'Prime Minister Smith', 'prime  minister', 'men\u2019s and women\u2014all', 'caf\u00e9 men']

TEXT_CASES = [  # (match word, subscription text)
    (0, 'Pump'), (1, 'Pump'), (2, 'pump'), (3, 'PUMP'),
    (4, 'Pump'),                                  # unknown for text: never matches
    (5, 'pu*'), (6, 'UMP'), (7, 'pu*p'), (7, 'p?mp'), (7, '[pq]ump'), (7, '[!p]ump'),
    (7, '*-[0-9]'), (7, 'a[b'), (7, 'x*y'), (7, '*'), (7, '[]x]*'),
    (8, 'Robert'), (8, 'Ashcraft'), (8, 'Tymczak'), (8, 'Pfister'), (8, 'Lloyd'),
    (8, ''), (8, 'Honeyman'),
    (18, 'men'), (18, 'Men'), (18, ' men '), (18, 'pump'), (18, 'prime minister'),
    (18, 'women'), (18, 'Pump-2'), (18, '-2'), (18, ''), (18, 'caf\u00e9'),
]

POINTS = [(0.0, 0.0), (3.0, 4.0), (4.0, 4.0), (1.0, 2.0), (-1.0, -1.0),
          (0.5, 0.5, 0.0), (0.0, 0.0, 6.0), (3.0, 4.0, 0.0), (2.0, 2.0)]

COORD_CASES = [  # (match word, subscription values)
    (0, (1.0, 2.0)), (1, (1.0, 2.0)), (0, (0.5, 0.5, 0.0)),
    (11, (0.0, 0.0, 5.0)),                        # within 2D circle (edge inclusive)
    (12, (0.0, 0.0, 0.0, 5.0)),                   # within sphere
    (13, (2.0, 2.0, -1.0, -1.0)),                 # box, corners given in any order
    (11, (0.0, 0.0)),                             # malformed: too few values
    (9, (0.0, 0.0, 1.0)),                         # unknown word: never matches
]


def _char(s: str) -> bytes:
    return s.encode() + b'\x00'


def _coord(values) -> bytes:
    return struct.pack(f'!{len(values)}d', *values)


def expected():
    """case index → set of message indexes that should be delivered."""
    exp = {}
    for i, (op, sub) in enumerate(TEXT_CASES):
        exp[('t', i)] = {j for j, n in enumerate(NAMES) if _eval_string_op(n, sub, op)}
    for i, (op, sub) in enumerate(COORD_CASES):
        exp[('c', i)] = {j for j, p in enumerate(POINTS) if _eval_coord_op(p, sub, op)}
    return exp


class _MatchParity:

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

    def test_same_answers_as_the_python_plugins(self):
        sub = UMMAgent(host='127.0.0.1', port=self.rt.port, process_name='MatchSub')
        pub = UMMAgent(host='127.0.0.1', port=self.rt.port, process_name='MatchPub')
        self.assertTrue(sub.connect() and pub.connect())
        self.agents += [sub, pub]

        got = {}

        def recorder(key):
            def cb(msg):
                tlvs = decode_all(msg.tdata.value)
                got.setdefault(key, set()).add(IntType().unpack(tlvs[1].value))
            return cb

        for i, (op, text) in enumerate(TEXT_CASES):
            sub.register(MTYPE, 1 + i, recorder(('t', i)),
                         match_tlvs=[TLV(type_id=CHAR, value=_char(text), match=op)])
        for i, (op, vals) in enumerate(COORD_CASES):
            sub.register(MTYPE, 100 + i, recorder(('c', i)),
                         match_tlvs=[TLV(type_id=COORD, value=_coord(vals), match=op)])
        time.sleep(0.5)

        sent = 0
        for i in range(len(TEXT_CASES)):
            for j, name in enumerate(NAMES):
                pub.send(MTYPE, 1 + i, [TLV(type_id=CHAR, value=_char(name)),
                                        IntType().make_tlv(j)])
                sent += 1
        for i in range(len(COORD_CASES)):
            for j, p in enumerate(POINTS):
                pub.send(MTYPE, 100 + i, [TLV(type_id=COORD, value=_coord(p)),
                                          IntType().make_tlv(j)])
                sent += 1

        exp = expected()
        total = sum(len(v) for v in exp.values())
        _wait_until(lambda: sum(len(v) for v in got.values()) >= total, 10)
        time.sleep(0.5)
        for key, want in exp.items():
            kind, i = key
            op, sub_value = (TEXT_CASES if kind == 't' else COORD_CASES)[i]
            items = NAMES if kind == 't' else POINTS
            with self.subTest(case=f"{'text' if kind == 't' else 'coord'} op={op} sub={sub_value!r}"):
                self.assertEqual(sorted(items[j] for j in got.get(key, set())),
                                 sorted(items[j] for j in want))


class PythonRouterWithPluginsTest(_MatchParity, unittest.TestCase):
    """The reference behaviour: Python router plus its two match plugins."""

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
class CRouterMatchTest(_MatchParity, unittest.TestCase):
    """The C router matches text and coordinates itself, with no plugins."""

    def make_router(self):
        return _CRouterProc()


class PluginPositionsTest(unittest.TestCase):
    """The string-match plugin: 'ignore' skips a field, and a named field is
    found by its meta word wherever it is."""

    def test_ignore_and_named_fields(self):
        from umm.plugins.string_match import StringMatchPlugin
        from umm.plugins._base import MWORD_IGNORE_MATCH
        p = StringMatchPlugin.__new__(StringMatchPlugin)
        item = [(CHAR, 0, 0, b'bbc\x00'), (CHAR, 0, 0, b'A storm hits the coast\x00'),
                (CHAR, 0, 11, b'nothing here\x00')]
        crit = lambda *c: [(CHAR, m, meta, v) for m, meta, v in c]
        self.assertTrue(p._match_all(crit((MWORD_IGNORE_MATCH, 0, ''), (18, 0, 'storm')), item))
        self.assertFalse(p._match_all(crit((MWORD_IGNORE_MATCH, 0, ''), (18, 0, 'brains')), item))
        self.assertFalse(p._match_all(crit((18, 0, 'storm')), item))        # the first field is bbc
        self.assertTrue(p._match_all(crit((18, 11, 'nothing')), item))      # by its meta word
        self.assertFalse(p._match_all(crit((18, 11, 'storm')), item))


if __name__ == '__main__':
    unittest.main()
