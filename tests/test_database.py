"""
The database agent (umm/modules/database.py), with SQLite.

    python3 -m unittest tests.test_database -v

- A column's [number] is a field's meta word, or its match word from older
  publishers; a name does as well.  A column nothing fills is reported.
- Query sends rows back with the fields as they were recorded, between two
  times, matching fields' values, in pages; what it cannot do is refused.
- keep deletes the oldest rows by age, number and size, and only with keep.
- A permanent agent records once after the router comes back.
"""

import logging
import os
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
from router_procs import free_port, wait_until  # noqa: E402
from umm.agent import UMMAgent  # noqa: E402
from umm.core.registry import registry  # noqa: E402
from umm.core.tlv import TLV, decode_all  # noqa: E402
from umm.modules import database as D  # noqa: E402

INT, CHAR, RAW, BOOL, UTIME, FLOAT = 2, 8, 1, 7, 9, 6
SEG = 7510


def f(type_id, value, meta=0, match=0):
    return TLV(type_id=type_id, value=registry.get_by_id(type_id).pack(value), meta=meta, match=match)


def val(t):
    return registry.get_by_id(t.type_id).unpack(t.value)


CONF = """
[database]
backend = sqlite
path = {path}
[table.segments]
mtype = 7510
subtype = 109
{keep}
columns =
    Int[camera] -> camera INTEGER
    Int[1100]   -> seq    INTEGER
    Bool        -> good   INTEGER
    UTime[1300] -> made   TEXT
    Float       -> level  REAL
    Char[text]  -> note   TEXT
    Raw[video]  -> video  BLOB
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def module(self, conf=CONF, keep=''):
        path = self.dir / 'db.conf'
        path.write_text(conf.format(path=self.dir / 'x.db', keep=keep))
        db = D.DatabaseModule(config_file=str(path))
        db._backend.connect()
        self.addCleanup(db._backend.close)
        for spec in db._config.tables:
            db._backend.ensure_table(spec)
            db._table_map[spec.table_name] = spec
        return db

    @staticmethod
    def record(db, tlvs, table='segments'):
        msg = SimpleNamespace(tdata=SimpleNamespace(value=b''.join(t.encode() for t in tlvs)), msg_id=1,
                              mtype=SEG, subtype=109, origin=SimpleNamespace(router=257, id=3))
        db._record(msg, db._table_map[table])


class Recording(Base):
    def test_fields_by_meta_match_and_name(self):
        db = self.module(CONF + """
[table.old]
message = Camera,Segment
columns =
    Int[1] -> bin INTEGER
    Int[0] -> code INTEGER
    Int    -> other INTEGER
""")
        old = db._table_map['old']
        self.assertEqual((old.mtype, old.subtype), (5510, 109))
        self.record(db, [f(INT, 5, 1100), f(INT, 2, 1205), f(RAW, b'\x00\xff', 1208), f(CHAR, 'hi', 11)])
        self.record(db, [f(INT, 7, match=2), f(INT, 5, match=1), f(INT, 6, match=0)], 'old')
        self.assertEqual(db._backend.rows('SELECT camera, seq, good, note, video FROM segments'),
                         [(2, 5, None, 'hi', b'\x00\xff')])
        self.assertEqual(db._backend.rows('SELECT bin, code, other FROM old'), [(5, 6, 7)])

    def test_time_keeps_its_milliseconds(self):
        self.assertEqual(D._extract_value(f(UTIME, 1_700_000_000.5)), '2023-11-14T22:13:20.500000')

    def test_config_refused(self):
        for bad in ('keep = 7', 'keep = 5 parsecs', 'keep = 0 days', 'keep = 1 GB; 7 days'):
            with self.assertRaisesRegex(ValueError, 'cannot read'):
                self.module(keep=bad)
        with self.assertRaisesRegex(ValueError, 'no Raw field is called'):
            self.module(CONF.replace('Raw[video]', 'Raw[no-such]'))

    def test_a_column_nothing_fills(self):
        db = self.module()
        with self.assertLogs(D.logger, logging.WARNING) as log:
            for i in range(25):
                self.record(db, [f(INT, i, 1100), f(INT, 1, 1205), f(BOOL, True), f(UTIME, 1e9, 1300),
                                 f(FLOAT, 0.5), f(CHAR, '', 11), f(RAW, b'x', 1105)])
        self.assertEqual(len(log.output), 1)
        self.assertIn('nothing has filled video (Raw[video]) in 10 rows', log.output[0])
        self.assertIn('Raw[1105]', log.output[0])


class Keep(Base):
    def rows(self, db):
        return [r[0] for r in db._backend.rows('SELECT seq FROM segments ORDER BY id')]

    def fill(self, db, n, size=1000, start=0):
        for i in range(start, start + n):
            self.record(db, [f(INT, i, 1100), f(RAW, bytes(size), 1208)])

    def test_rows_and_size(self):
        db = self.module(keep='keep = 1200 rows')
        self.fill(db, 2500, 10)
        spec = db._table_map['segments']
        self.assertEqual(db.delete_old(spec), 1300)          # more than one batch
        self.assertEqual(self.rows(db), list(range(1300, 2500)))
        self.fill(db, 5, start=2500)                         # now counted as they come
        self.assertEqual(db.delete_old(spec), 5)
        spec.keep_rows, spec.keep_bytes = None, 100_000
        db._used.clear()
        self.fill(db, 200, 1000, start=3000)
        db.delete_old(spec)
        left = self.rows(db)
        self.assertEqual(left[-1], 3199)
        self.assertTrue(80 <= len(left) <= 100, len(left))
        # what is counted is what the database says
        size = db._size_sql(spec)
        self.assertEqual(db._used['segments'][1],
                         db._backend.rows(f'SELECT SUM({size}) FROM segments')[0][0])

    def test_age(self):
        db = self.module(keep='keep = 1 hour, 1 TB')
        self.fill(db, 6)
        db._backend.change('UPDATE segments SET received_at = ? WHERE seq < 4', [db._when(time.time() - 3700)])
        self.assertEqual(db.delete_old(db._table_map['segments']), 4)
        self.assertEqual(self.rows(db), [4, 5])


class OnTheBus(Base):
    def start(self, *a):
        env = dict(os.environ, UMM_RESTRICTED_MODE='OPEN')
        env.pop('UMM_ROUTER', None)
        p = subprocess.Popen([sys.executable, '-m', *a, '--port', str(self.port)], cwd=ROOT, env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (p.kill(), p.wait()))
        return p

    def agent(self):
        a = UMMAgent(host='localhost', port=self.port, process_name='Test', agent_mtype=SEG)

        def connected():
            try:
                return a.connect()
            except Exception:            # the router is still starting
                return False
        self.assertTrue(wait_until(connected, 10))
        self.addCleanup(a.disconnect)
        return a

    def setUp(self):
        super().setUp()
        self.port = free_port()
        self.conf = self.dir / 'db.conf'
        self.conf.write_text(CONF.format(path=self.dir / 'x.db', keep=''))
        subprocess.run([sys.executable, '-m', 'umm.modules.database', '--config', str(self.conf),
                        '--create-tables'], cwd=ROOT, check=True, stdout=subprocess.DEVNULL, timeout=30)
        self.router = self.start('umm.router')
        time.sleep(1)

    def ask(self, a, *tlvs, want=105):
        del self.got[:]
        a.send(8, 104, [f(CHAR, 'segments', 1230), f(INT, 77, 1239), *tlvs], channel=1)
        self.assertTrue(wait_until(lambda: any(s in (100, 105) for s, _ in self.got), 10))
        last = self.got[-1]
        self.assertEqual(last[0], want, last)
        self.assertEqual(last[1][1239], 77)
        return [m for s, m in self.got if s == 106], last[1]

    def listen(self, a):
        self.got = []
        a.register(8, 0, lambda m: self.got.append(
            (m.subtype, {t.meta: val(t) for t in decode_all(m.tdata.value)})), channel=0)

    def test_query(self):
        self.start('umm.modules.database', '--config', str(self.conf))
        a = self.agent()
        self.listen(a)
        video = os.urandom(200_000)

        def ready():
            a.send(8, 104, [f(CHAR, 'segments', 1230)])
            return wait_until(lambda: self.got, 0.5)
        self.assertTrue(wait_until(ready, 15))
        began = time.time()
        for i in range(30):
            a.send(SEG, 109, [f(INT, i, 1100), f(INT, i % 2, 1205), f(BOOL, i > 3), f(UTIME, 1.7e9 + i / 4, 1300),
                              f(FLOAT, i / 8), f(CHAR, f'caf\u00e9 {i}', 11), f(RAW, video, 1208)])
        self.assertTrue(wait_until(lambda: self.ask(a, f(INT, 1, 1233), f(INT, 29, 1100))[0], 10))
        # the fields come back as they went in, oldest first
        rows, end = self.ask(a, f(INT, 3, 1233))
        self.assertEqual((end[1236], end[1237]), (3, True))
        self.assertEqual([m[1100] for m in rows], [0, 1, 2])
        self.assertEqual((rows[1][0], rows[1][11], rows[1][1300]), (0.125, 'caf\u00e9 1', 1.7e9 + 0.25))
        self.assertEqual((rows[1][1208], rows[1][1230], rows[1][1234]), (video, 'segments', 2))
        self.assertAlmostEqual(rows[1][1238], began, delta=10)
        # on from there; the last ones; tests on fields; times
        rows, end = self.ask(a, f(INT, 100, 1233), f(INT, rows[-1][1234], 1240))
        self.assertEqual(([m[1100] for m in rows], end[1237]), (list(range(3, 30)), False))
        rows, end = self.ask(a, f(INT, 2, 1233), f(BOOL, True, 1235))
        self.assertEqual([m[1100] for m in rows], [28, 29])
        rows, _ = self.ask(a, f(INT, 1, 1205), f(INT, 24, 1100, match=4))
        self.assertEqual([m[1100] for m in rows], [25, 27, 29])
        self.assertEqual(len(self.ask(a, f(UTIME, 60, 1231))[0]), 30)            # the last minute
        self.assertEqual(self.ask(a, f(UTIME, 60, 1232))[0], [])
        self.assertEqual(self.ask(a, f(UTIME, began + 3600, 1231))[0], [])
        # refused
        for more, why in ((f(INT, 1, 999), 'no column for Int\\[999\\]'), (f(INT, 0, 1233), 'at least 1'),
                          (f(INT, 1, 1100, match=6), 'only = ')):
            self.assertRegex(self.ask(a, more, want=100)[1][11], why)
        self.assertRegex(self.ask(a, f(CHAR, 'x; DROP TABLE segments', 1230), want=100)[1][11], 'no table called')

    def test_a_big_answer_comes_in_parts(self):
        self.start('umm.modules.database', '--config', str(self.conf))
        a = self.agent()
        self.listen(a)
        self.assertTrue(wait_until(lambda: (a.send(8, 104, [f(CHAR, 'segments', 1230)]),
                                            wait_until(lambda: self.got, 0.5))[1], 15))
        for i in range(60):
            a.send(SEG, 109, [f(INT, i, 1100), f(RAW, bytes(400_000), 1208)])
        self.assertTrue(wait_until(lambda: self.ask(a, f(INT, 59, 1100))[0], 15))
        seen, after = [], 0
        for _ in range(5):
            rows, end = self.ask(a, f(INT, 1000, 1233), f(INT, after, 1240))
            seen += [m[1100] for m in rows]
            after = rows[-1][1234]
            if not end[1237]:
                break
        self.assertEqual(seen, list(range(60)))
        self.assertLess(len(rows), 60)

    def test_once_each_after_the_router_comes_back(self):
        import sqlite3
        self.start('umm.modules.database', '--config', str(self.conf), '--permanent')
        time.sleep(1.5)

        def seqs():
            q = sqlite3.connect(self.dir / 'x.db')
            try:
                return [r[0] for r in q.execute('SELECT seq FROM segments ORDER BY id')]
            finally:
                q.close()

        def send_until(seq):
            a = self.agent()
            return wait_until(lambda: (a.send(SEG, 109, [f(INT, seq, 1100)]), time.sleep(0.5),
                                       seq in seqs())[-1], 20)
        self.assertTrue(send_until(1))
        self.router.terminate()
        self.router.wait(10)
        self.router = self.start('umm.router')
        self.assertTrue(send_until(2))
        a = self.agent()
        a.send(SEG, 109, [f(INT, 3, 1100)])
        self.assertTrue(wait_until(lambda: 3 in seqs(), 5))
        time.sleep(0.5)
        self.assertEqual(seqs().count(3), 1)


if __name__ == '__main__':
    unittest.main()
