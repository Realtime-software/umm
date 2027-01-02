"""
umm.modules.database
====================
Database agent — subscribes to UMM messages and writes rows to a relational
database, sends rows back when asked (Query), and deletes old ones (keep).

Supports multiple backends via a simple adapter interface:
  - sqlite   (built-in, zero install — default for demos)
  - postgres  (requires psycopg2:  pip install psycopg2-binary)
  - mysql     (requires mysql-connector-python)

Configuration is read from a .ini file (default: database.conf).

Quick start::

    python -m umm.modules.database --config database.conf

Or embed::

    from umm.modules.database import DatabaseModule
    db = DatabaseModule(config_file='database.conf', host='localhost')
    db.run()

Config file format — see database.conf for full annotated example::

    [database]
    backend  = sqlite
    path     = umm_data.db        # sqlite only
    # host   = localhost
    # port   = 5432
    # name   = ummdb
    # user   = umm
    # password = secret

    [table.sensor_readings]
    mtype    = 100
    subtype  = 1
    columns =
        Float  -> value_celsius  REAL
        UShort -> alarm          INTEGER

    # A number or a name in brackets says which field, when a message has
    # several of one type: its meta word, as everywhere else in UMM.  (Some
    # older publishers number their fields in the match word: that is found too.)
    [table.video]
    message  = Camera,Segment          # or mtype = 5510 and subtype = 109
    keep     = 7 days, 20 GB           # delete the oldest beyond either
    columns =
        Int[camera]  -> camera  INTEGER
        Int[seq]     -> seq     INTEGER
        Raw[1208]    -> video   BLOB

Reading rows back (mtype 8, or the agent's own)::

    Query (104)     Char[table], and any of UTime[from], UTime[to] (when the
                    row arrived; a small number is that many seconds ago),
                    Int[limit] rows (100), Bool[newest] true for the last ones,
                    Int[after-row] to go on from a row, Int[request] to know the
                    answer by; and any field of the recorded message, as a
                    test: Int[camera] 1, Int[seq] >= 500
    Row (106)       one for each: Int[request], Char[table], Int[row],
                    UTime[received], then the recorded message's fields
    QueryDone (105) after them: Int[request], Int[rows] sent, Bool[more]
    Failed (100)    Int[request], Char[text] why

Auto-columns added to every table:
    id           INTEGER  PRIMARY KEY AUTOINCREMENT (or serial/bigserial)
    received_at  DATETIME default current timestamp
    origin_site  INTEGER  router site portion of message origin
    origin_node  INTEGER  router node portion of message origin
    msg_id       INTEGER  message sequence number

TLV type names (case-insensitive):
    Raw, Int, UInt, Short, UShort, Float, Bool, Char, UTime,
    AttId, CoOrd, LogId, MsgRef, RouterId
    Plus any manufacturing types: Temperature, Pressure, ConveyorSpeed, …
    For types with multiple instances: TypeName[N] or TypeName[name]
    Omitting the brackets matches the first TLV of that type not already used.
"""

from __future__ import annotations

import configparser
import datetime
import logging
import queue
import re
import struct
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from ..agent import UMMAgent, UMMConnectionError
from ..capability import CapabilityMixin, make_capability, SubtypeSpec, TLVSpec
from ..core.messages import Channel, MType, UMMMsg, UMM_VERSION_STR, DEFAULT_PORT, AttachFlag
from ..core.registry import registry
from ..core.tlv import TLV, decode_all, TLV_INT, TLV_STRING, TLV_FLOAT, \
    TLV_BOOL, TLV_UINT, TLV_SHORT, TLV_USHORT, TLV_UTIME, TLV_COORD
from ..mixins import DebugMixin, VersionMixin, ShutdownMixin

logger = logging.getLogger(__name__)

MT_DATABASE = MType.DATABASE   # 8

# Standard agent subtypes (GetCapability/GetVersion/SetDebug/Shutdown handled
# by mixins; we only declare application subtypes here).
ST_RECORD_SAVED  = 101   # DB → bus: published after a successful INSERT
ST_RECORD_ERROR  = 102   # DB → bus: published when an INSERT fails
ST_SET_NOTIFY    = 103   # bus → DB: Bool(enable) — turn record notifications on/off
ST_FAILED        = 100   # DB → asker: a Query refused, and why
ST_QUERY         = 104   # bus → DB: send rows back
ST_QUERY_DONE    = 105   # DB → asker: that was the last of them
ST_ROW           = 106   # DB → asker: one row

# Query's own fields (names in project.conf); any other field in a Query is a test
META_TEXT = 11
(META_TABLE, META_FROM, META_TO, META_LIMIT, META_ROW, META_NEWEST, META_ROWS,
 META_MORE, META_RECEIVED, META_REQUEST, META_AFTER) = range(1230, 1241)
QUERY_ROWS  = 100               # rows sent when a Query gives no limit
QUERY_BYTES = 16 * 1024 * 1024  # and at most this much: the asker then goes on from there
KEEP_EVERY  = 10.0              # seconds between looks for rows to delete
KEEP_BATCH  = 500
CHECK_ROWS  = 10                # rows after which a column nothing has filled is reported

# ── TLV type-name → type_id mapping ──────────────────────────────────────────

_NAME_TO_ID: Dict[str, int] = {
    'raw':          1,
    'int':          2,
    'uint':         3,
    'short':        4,
    'ushort':       5,
    'float':        6,
    'bool':         7,
    'char':         8,
    'utime':        9,
    'metadata':    10,
    'msg':         11,
    'attid':       12,
    'coord':       13,
    'fname':       14,
    'logid':       15,
    'msgref':      16,
    'routerid':    17,
    # manufacturing types loaded from registry at runtime (see _build_name_map)
}

_SENTINEL_MWORD = -1   # means "match first TLV of this type, any mword"


def _build_name_map() -> None:
    """Merge registry-known types into _NAME_TO_ID at startup."""
    for handler in registry:
        name = getattr(handler, 'TYPE_NAME', None)
        tid  = getattr(handler, 'TYPE_ID',   None)
        if name and tid:
            _NAME_TO_ID[name.lower()] = tid


# ── column spec ───────────────────────────────────────────────────────────────

@dataclass
class ColumnSpec:
    """One TLV → SQL column mapping parsed from the config file."""
    tlv_type_id: int          # TLV type_id to look for
    tlv_mword:   int          # mword to match; _SENTINEL_MWORD = any
    col_name:    str          # SQL column name
    sql_type:    str          # SQL type string (TEXT, INTEGER, REAL, …)
    field:       str = ''     # as the config file writes it, e.g. Raw[video]

    def matches(self, tlv: TLV) -> bool:
        if tlv.type_id != self.tlv_type_id:
            return False
        if self.tlv_mword == _SENTINEL_MWORD:
            return True
        # the meta word says what a field is; publishers older than meta
        # words number their fields in the match word instead
        return self.tlv_mword in (tlv.meta or tlv.match, tlv.match)


# ── table spec ────────────────────────────────────────────────────────────────

@dataclass
class TableSpec:
    """Everything needed to handle one (mtype, subtype) → table mapping."""
    table_name: str
    mtype:      int
    subtype:    int           # 0 = all subtypes
    columns:    List[ColumnSpec] = field(default_factory=list)
    keep_secs:  Optional[float] = None    # keep: the oldest rows beyond any
    keep_bytes: Optional[int]   = None    # of these are deleted
    keep_rows:  Optional[int]   = None
    index:      List[str] = field(default_factory=list)

    def set_keep(self, text: str) -> None:
        """keep = 7 days, 20 GB, 100000 rows (any of them)"""
        for part in (x.strip() for x in text.split(',')):
            m = re.fullmatch(r'(\d+(?:\.\d+)?)\s*([A-Za-z]+)', part)
            unit = m.group(2).lower().rstrip('s') if m else ''
            n = float(m.group(1)) if m else 0
            if unit in _KEEP_TIMES and n > 0:
                self.keep_secs = n * _KEEP_TIMES[unit]
            elif unit in _KEEP_SIZES and n > 0:
                self.keep_bytes = int(n * _KEEP_SIZES[unit])
            elif unit == 'row' and n >= 1:
                self.keep_rows = int(n)
            else:
                # not guessed at: this deletes things
                raise ValueError(f"[table.{self.table_name}] keep = {text}: cannot read {part!r}; "
                                 f"write it as 7 days, 12 hours, 500 MB, 20 GB or 100000 rows")

    @property
    def keeps(self) -> bool:
        return bool(self.keep_secs or self.keep_bytes or self.keep_rows)


_KEEP_TIMES = {'minute': 60, 'hour': 3600, 'day': 86400, 'week': 7 * 86400}
_KEEP_SIZES = {'kb': 1000, 'mb': 1000 ** 2, 'gb': 1000 ** 3, 'tb': 1000 ** 4}


def _names():
    """The send tool, with the names files read: for names in the config."""
    from ..tools import send
    if not _names.ready:
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            send._setup_names()
        _names.ready = True
    return send


_names.ready = False


# ── config parser ─────────────────────────────────────────────────────────────

class DatabaseConfig:
    """Parses database.conf into backend settings and TableSpec objects."""

    def __init__(self, path: str) -> None:
        self.path     = path
        self.backend  = 'sqlite'
        self.db_path  = 'umm_data.db'   # sqlite
        self.create   = False           # make missing tables each time it starts
        self.host     = 'localhost'
        self.port     = 5432
        self.name     = 'ummdb'
        self.user     = ''
        self.password = ''
        self.tables:  List[TableSpec] = []
        self._parse()

    # ── TLV type spec parser ─────────────────────────────────────────────────
    #   Char[2]  -> col_name  SQL_TYPE
    #   Float    -> col_name  REAL
    _COL_RE = re.compile(
        r'^\s*'
        r'(?P<type>\w+)'            # type name
        r'(?:\[(?P<mword>[\w-]+)\])?'  # optional [number or name]
        r'\s*->\s*'
        r'(?P<col>\w+)'             # column name
        r'\s+'
        r'(?P<sql>\w+(?:\s+\w+)*)'  # SQL type (may be two words: NOT NULL etc.)
        r'\s*(?:#.*)?$'             # optional comment
    )

    def _parse_column(self, line: str) -> Optional[ColumnSpec]:
        m = self._COL_RE.match(line)
        if not m:
            return None
        type_name = m.group('type').lower()
        mword_str = m.group('mword')
        col_name  = m.group('col')
        sql_type  = m.group('sql').strip()

        type_id = _NAME_TO_ID.get(type_name)
        if type_id is None:
            # Try registry by exact name
            handler = registry.get_by_name(m.group('type'))
            if handler:
                type_id = handler.TYPE_ID
            else:
                logger.warning("Unknown TLV type name %r in config — column %r skipped",
                               m.group('type'), col_name)
                return None

        if mword_str is None:
            mword = _SENTINEL_MWORD
        elif mword_str.isdigit():
            mword = int(mword_str)
        else:
            registry_ = _names().meta_registry
            mword = next((n for n, name in registry_.entries_for_type(type_id)
                          if name.lower() == mword_str.lower()), None)
            if mword is None:
                raise ValueError(f"column {col_name}: no {m.group('type')} field is called "
                                 f"{mword_str!r}; use its number")
        return ColumnSpec(tlv_type_id=type_id, tlv_mword=mword,
                          col_name=col_name, sql_type=sql_type,
                          field=m.group('type') + (f'[{mword_str}]' if mword_str else ''))

    def _parse(self) -> None:
        cfg = configparser.ConfigParser(
            allow_no_value=True,
            comment_prefixes=('#', ';'),
            inline_comment_prefixes=('#',),
        )
        cfg.read(self.path)

        if 'database' in cfg:
            db = cfg['database']
            self.backend  = db.get('backend',  'sqlite').lower().strip()
            self.db_path  = db.get('path',     'umm_data.db')
            self.create   = db.getboolean('create_tables', False)
            self.host     = db.get('host',     'localhost')
            self.port     = db.getint('port',  5432)
            self.name     = db.get('name',     'ummdb')
            self.user     = db.get('user',     '')
            self.password = db.get('password', '')

        for section in cfg.sections():
            if not section.startswith('table.'):
                continue
            table_name = section[len('table.'):]
            sec = cfg[section]

            try:
                if sec.get('message'):               # Camera,Segment
                    import contextlib
                    import io
                    with contextlib.redirect_stdout(io.StringIO()):
                        mtype, subtype = _names().parse_message(sec['message'].strip())[:2]
                else:
                    mtype   = int(sec.get('mtype',   '0'))
                    subtype = int(sec.get('subtype', '0'))
            except ValueError as exc:
                logger.error("Config error in [%s]: %s", section, exc)
                continue

            # columns is a multi-line value; each non-blank line is one mapping
            raw_cols = sec.get('columns', '')
            columns: List[ColumnSpec] = []
            for line in raw_cols.splitlines():
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                spec = self._parse_column(line)
                if spec:
                    columns.append(spec)

            if not columns:
                logger.warning("[%s] has no valid column mappings — skipped", section)
                continue

            spec = TableSpec(
                table_name=table_name,
                mtype=mtype,
                subtype=subtype,
                columns=columns,
            )
            if sec.get('keep'):
                spec.set_keep(sec['keep'])
            spec.index = [c.strip() for c in (sec.get('index') or '').split(',') if c.strip()]
            unknown = set(spec.index) - {c.col_name for c in columns}
            if unknown:
                raise ValueError(f"[{section}] index: no column called {', '.join(sorted(unknown))}")
            self.tables.append(spec)

        logger.info("Config loaded: backend=%s, %d table(s)", self.backend, len(self.tables))


# ── database backends ─────────────────────────────────────────────────────────

class _BackendBase:
    """Minimal interface all backends must implement."""

    MARK  = '%s'             # a value's place in a statement (written ? here)
    BYTES = 'OCTET_LENGTH({})'   # how many bytes a text or binary column holds

    def quoted(self, name: str) -> str:
        return name

    def ensure_index(self, spec: 'TableSpec') -> None:
        """index = camera, number: makes a Query that tests those columns quick."""
        self.change(f"CREATE INDEX IF NOT EXISTS {spec.table_name}_index ON "
                    f"{spec.table_name} ({', '.join(spec.index)})")

    def rows(self, sql: str, values: List[Any] = ()) -> List[tuple]:
        """The rows a SELECT gives."""
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute(sql.replace('?', self.MARK), tuple(values))
                return cur.fetchall()
            finally:
                cur.close()
                self._conn.rollback()        # ends the read; nothing was changed

    def change(self, sql: str, values: List[Any] = ()) -> None:
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute(sql.replace('?', self.MARK), tuple(values))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            finally:
                cur.close()

    def connect(self) -> None:
        raise NotImplementedError

    def ensure_table(self, spec: TableSpec) -> None:
        """CREATE TABLE IF NOT EXISTS with auto-columns + mapped columns."""
        raise NotImplementedError

    def insert(self, table_name: str,
               cols: List[str], values: List[Any]) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass


class _SQLiteBackend(_BackendBase):

    MARK  = '?'
    BYTES = 'LENGTH(CAST({} AS BLOB))'

    def __init__(self, path: str) -> None:
        self._path = path
        self._conn = None
        self._lock = threading.Lock()

    def connect(self) -> None:
        import os
        import sqlite3
        if self._path.startswith('~'):              # a folder in the home folder is made
            self._path = os.path.expanduser(self._path)
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        logger.info("SQLite connected: %s", self._path)

    def ensure_table(self, spec: TableSpec) -> None:
        col_defs = [
            "id          INTEGER PRIMARY KEY AUTOINCREMENT",
            "received_at TEXT    NOT NULL",
            "origin_site INTEGER NOT NULL DEFAULT 0",
            "origin_node INTEGER NOT NULL DEFAULT 0",
            "msg_id      INTEGER NOT NULL DEFAULT 0",
        ]
        for c in spec.columns:
            col_defs.append(f"{c.col_name}  {c.sql_type}")
        ddl = (f"CREATE TABLE IF NOT EXISTS {spec.table_name} "
               f"({', '.join(col_defs)})")
        with self._lock:
            self._conn.execute(ddl)
            self._conn.commit()
        logger.info("Table ready: %s", spec.table_name)

    def insert(self, table_name: str,
               cols: List[str], values: List[Any]) -> None:
        placeholders = ', '.join('?' for _ in cols)
        sql = (f"INSERT INTO {table_name} ({', '.join(cols)}) "
               f"VALUES ({placeholders})")
        with self._lock:
            self._conn.execute(sql, values)
            self._conn.commit()

    def close(self) -> None:
        if self._conn:
            self._conn.close()


class _PostgresBackend(_BackendBase):

    def __init__(self, host: str, port: int, name: str,
                 user: str, password: str) -> None:
        self._host = host; self._port = port; self._name = name
        self._user = user; self._password = password
        self._conn = None
        self._lock = threading.Lock()

    def connect(self) -> None:
        try:
            import psycopg2
        except ImportError:
            raise RuntimeError(
                "psycopg2 is required for the postgres backend. "
                "Install it with:  ./runumm setup all  (or: pip install psycopg2-binary)")
        self._conn = psycopg2.connect(
            host=self._host, port=self._port, dbname=self._name,
            user=self._user, password=self._password)
        self._conn.autocommit = False
        logger.info("PostgreSQL connected: %s@%s:%d/%s",
                    self._user, self._host, self._port, self._name)

    def ensure_table(self, spec: TableSpec) -> None:
        col_defs = [
            "id          BIGSERIAL PRIMARY KEY",
            "received_at TIMESTAMP NOT NULL",
            "origin_site INTEGER   NOT NULL DEFAULT 0",
            "origin_node INTEGER   NOT NULL DEFAULT 0",
            "msg_id      INTEGER   NOT NULL DEFAULT 0",
        ]
        for c in spec.columns:
            col_defs.append(f"{c.col_name}  {c.sql_type}")
        ddl = (f"CREATE TABLE IF NOT EXISTS {spec.table_name} "
               f"({', '.join(col_defs)})")
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(ddl)
            self._conn.commit()
        logger.info("Table ready: %s", spec.table_name)

    def insert(self, table_name: str,
               cols: List[str], values: List[Any]) -> None:
        placeholders = ', '.join('%s' for _ in cols)
        sql = (f"INSERT INTO {table_name} ({', '.join(cols)}) "
               f"VALUES ({placeholders})")
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(sql, values)
            self._conn.commit()

    def close(self) -> None:
        if self._conn:
            self._conn.close()


class _MySQLBackend(_BackendBase):

    def quoted(self, name: str) -> str:
        return f'`{name}`'

    def ensure_index(self, spec: 'TableSpec') -> None:
        try:                                        # MySQL has no IF NOT EXISTS here
            self.change(f"CREATE INDEX {spec.table_name}_index ON {self.quoted(spec.table_name)} "
                        f"({', '.join(self.quoted(c) for c in spec.index)})")
        except Exception as exc:
            if getattr(exc, 'errno', None) != 1061:         # it is there already
                raise

    def __init__(self, host: str, port: int, name: str,
                 user: str, password: str) -> None:
        self._host = host; self._port = port; self._name = name
        self._user = user; self._password = password
        self._conn = None
        self._lock = threading.Lock()

    def connect(self) -> None:
        try:
            import mysql.connector
        except ImportError:
            raise RuntimeError(
                "mysql-connector-python is required for the mysql backend. "
                "Install it with:  ./runumm setup all  (or: pip install mysql-connector-python)")
        self._conn = mysql.connector.connect(
            host=self._host, port=self._port, database=self._name,
            user=self._user, password=self._password)
        logger.info("MySQL connected: %s@%s:%d/%s",
                    self._user, self._host, self._port, self._name)

    def ensure_table(self, spec: TableSpec) -> None:
        col_defs = [
            "id          BIGINT AUTO_INCREMENT PRIMARY KEY",
            "received_at DATETIME NOT NULL",
            "origin_site INT      NOT NULL DEFAULT 0",
            "origin_node INT      NOT NULL DEFAULT 0",
            "msg_id      INT      NOT NULL DEFAULT 0",
        ]
        for c in spec.columns:
            col_defs.append(f"`{c.col_name}`  {c.sql_type}")
        ddl = (f"CREATE TABLE IF NOT EXISTS `{spec.table_name}` "
               f"({', '.join(col_defs)})")
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(ddl)
            self._conn.commit()
        logger.info("Table ready: %s", spec.table_name)

    def insert(self, table_name: str,
               cols: List[str], values: List[Any]) -> None:
        placeholders = ', '.join('%s' for _ in cols)
        col_list = ', '.join(f'`{c}`' for c in cols)
        sql = (f"INSERT INTO `{table_name}` ({col_list}) "
               f"VALUES ({placeholders})")
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(sql, values)
            self._conn.commit()

    def close(self) -> None:
        if self._conn:
            self._conn.close()


def _make_backend(cfg: DatabaseConfig) -> _BackendBase:
    if cfg.backend == 'sqlite':
        return _SQLiteBackend(cfg.db_path)
    elif cfg.backend in ('postgres', 'postgresql'):
        return _PostgresBackend(cfg.host, cfg.port, cfg.name,
                                cfg.user, cfg.password)
    elif cfg.backend == 'mysql':
        return _MySQLBackend(cfg.host, cfg.port, cfg.name,
                             cfg.user, cfg.password)
    else:
        raise ValueError(f"Unknown database backend: {cfg.backend!r}. "
                         f"Supported: sqlite, postgres, mysql")


# ── TLV value extraction ──────────────────────────────────────────────────────

def _extract_value(tlv: TLV) -> Any:
    """
    Decode a TLV's raw bytes into a Python value suitable for SQL insertion.

    Falls back to the registry handler's unpack() if available, otherwise
    returns the raw bytes as a hex string so nothing is silently dropped.
    """
    tid = tlv.type_id
    val = tlv.value

    # Fast path for common built-in types
    try:
        if tid == 2:   return struct.unpack('!i', val)[0]          # Int
        if tid == 3:   return struct.unpack('!I', val)[0]          # UInt
        if tid == 4:   return struct.unpack('!h', val)[0]          # Short
        if tid == 5:   return struct.unpack('!H', val)[0]          # UShort
        if tid == 6:   return struct.unpack('!d', val)[0]          # Float
        if tid == 7:   return bool(struct.unpack('!I', val)[0])    # Bool
        if tid == 8:   return val.rstrip(b'\x00').decode('utf-8', errors='replace')  # Char
        if tid == 9:                                                # UTime
            if len(val) >= 8:
                secs, ms = struct.unpack_from('!IH', val)
                return _utc_text(secs + ms / 1000.0)
    except struct.error:
        pass

    # Try registry handler
    handler = registry.get_by_id(tid)
    if handler:
        try:
            return handler.unpack(val)
        except Exception:
            pass

    # Last resort: hex string
    return val.hex()


def _utc_text(ts: float) -> str:
    """A time as the UTime columns hold it: UTC, with no zone written."""
    return (datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=round(ts, 3))).isoformat()


def _timestamp(value: Any) -> float:
    """A time read from the database, as seconds since 1970."""
    if not isinstance(value, datetime.datetime):
        value = datetime.datetime.fromisoformat(str(value))
    if value.tzinfo is None:
        value = value.replace(tzinfo=datetime.timezone.utc)
    return value.timestamp()


def _make_tlv(type_id: int, value: Any, meta: int = 0) -> TLV:
    """The field a column's value came from: _extract_value the other way."""
    if isinstance(value, (memoryview, bytearray)):
        value = bytes(value)
    if type_id == TLV_UTIME:
        value = _timestamp(value)
    elif type_id == TLV_BOOL:
        value = bool(value)
    elif type_id == TLV_STRING:
        value = str(value)
    return TLV(type_id=type_id, value=registry.get_by_id(type_id).pack(value), meta=meta)


# ── main module ───────────────────────────────────────────────────────────────

class DatabaseModule(DebugMixin, VersionMixin, ShutdownMixin, CapabilityMixin):
    """
    UMM Database agent.

    Subscribes to messages as configured, extracts TLV values, and inserts
    rows into the configured SQL database.
    """

    AGENT_VERSION = "1.0.0"
    GROUP_VERSION = "1.0.0"
    BUILD         = "dev"

    CAPABILITY = make_capability(
        what        = 'Database',
        mtype       = MT_DATABASE,
        description = 'Writes the messages it is told to into a SQL database, sends rows back '
                      'when asked (Query), and deletes old ones.',
        subtypes    = [
            SubtypeSpec(subtype=101, name='RecordSaved', direction='out',
                        description='Published after a successful INSERT. '
                                    'Char(table_name) Int(mtype) Int(subtype). '
                                    'Only sent when notifications enabled (--notify or ST_SET_NOTIFY).'),
            SubtypeSpec(subtype=102, name='RecordError', direction='out',
                        description='Published when an INSERT fails. '
                                    'Char(table_name) Char(error_message). '
                                    'Always sent regardless of notify flag.'),
            SubtypeSpec(subtype=103, name='SetNotify', direction='in',
                        description='Enable/disable RecordSaved notifications. '
                                    'Bool(1=enable, 0=disable). '
                                    'Persists until changed or agent restarts.'),
            SubtypeSpec(subtype=ST_QUERY, name='Query', direction='in',
                        description='Send rows back: a Row for each, then QueryDone. Any field of '
                                    'the recorded message may be added as a test, such as '
                                    'Int[seq] >= 500.',
                        input_tlvs=[
                            TLVSpec(TLV_STRING, 'table', 'The table, as the config file names it.',
                                    meta=META_TABLE),
                            TLVSpec(TLV_UTIME, 'from', 'Rows that arrived at or after this; a '
                                    'small number is that many seconds ago.', required=False,
                                    meta=META_FROM),
                            TLVSpec(TLV_UTIME, 'to', 'Rows that arrived before this.',
                                    required=False, meta=META_TO),
                            TLVSpec(TLV_INT, 'limit', f'The most rows to send ({QUERY_ROWS}).',
                                    required=False, meta=META_LIMIT),
                            TLVSpec(TLV_BOOL, 'newest', 'true: the last rows, not the first.',
                                    required=False, meta=META_NEWEST),
                            TLVSpec(TLV_INT, 'after-row', 'Go on after this row number.',
                                    required=False, meta=META_AFTER),
                            TLVSpec(TLV_INT, 'request', 'Sent back in the answer.',
                                    required=False, meta=META_REQUEST)],
                        response_subtype=ST_QUERY_DONE),
            SubtypeSpec(subtype=ST_QUERY_DONE, name='QueryDone', direction='out',
                        description='All the rows of a Query have been sent. more: there were '
                                    'others; ask again with after-row.',
                        output_tlvs=[TLVSpec(TLV_INT, 'request', 'The Query\'s.', meta=META_REQUEST),
                                     TLVSpec(TLV_INT, 'rows', 'How many were sent.', meta=META_ROWS),
                                     TLVSpec(TLV_BOOL, 'more', 'There are more.', meta=META_MORE)],
                        responds_to=ST_QUERY),
            SubtypeSpec(subtype=ST_ROW, name='Row', direction='out',
                        description='One row, oldest first: then the recorded message\'s own fields.',
                        output_tlvs=[TLVSpec(TLV_INT, 'request', 'The Query\'s.', meta=META_REQUEST),
                                     TLVSpec(TLV_STRING, 'table', 'Its table.', meta=META_TABLE),
                                     TLVSpec(TLV_INT, 'row', 'Its number.', meta=META_ROW),
                                     TLVSpec(TLV_UTIME, 'received', 'When it arrived.',
                                             meta=META_RECEIVED)]),
            SubtypeSpec(subtype=ST_FAILED, name='Failed', direction='out',
                        description='A Query was refused.',
                        output_tlvs=[TLVSpec(TLV_INT, 'request', 'The Query\'s.', meta=META_REQUEST),
                                     TLVSpec(TLV_STRING, 'text', 'Why.', meta=META_TEXT)]),
        ],
        author = 'Philip Braham',
        notes  = 'Configure subscriptions and column mappings in database.conf.',
    )

    def __init__(self,
                 config_file: str = 'database.conf',
                 host:        str = 'localhost',
                 port:        int = DEFAULT_PORT,
                 process_name: str = 'Database',
                 create_tables: bool = False,
                 notify: bool = False,
                 agent_type: int = None) -> None:
        # Allow overriding the agent mtype for a project-scoped instance
        # (e.g. a tank-project database on 5008 instead of the default 8).
        global MT_DATABASE
        if agent_type is not None:
            MT_DATABASE = agent_type
        self.host          = host
        self.port          = port
        self.process_name  = process_name
        self.create_tables = create_tables
        self._notify       = notify   # publish RecordSaved/RecordError to bus

        _build_name_map()
        self._config  = DatabaseConfig(config_file)
        self._backend = _make_backend(self._config)
        self._client  = UMMAgent(host=host, port=port,
                                  process_name  = process_name,
                                  agent_mtype   = MT_DATABASE,
                                  flags         = AttachFlag.NORMAL)
        # Map table_name → TableSpec for quick lookup in callbacks
        self._table_map: Dict[str, TableSpec] = {}
        self._queries: 'queue.Queue' = queue.Queue()
        self._used: Dict[str, List[int]] = {}      # table with keep → [rows, bytes] now
        self._used_lock = threading.Lock()
        self._unfilled: Dict[str, list] = {}       # table → [rows seen, columns never filled]

    # ── lifecycle ─────────────────────────────────────────────────────────────

    def run(self) -> None:
        """Connect to the router and start recording.

        With --create-tables the agent is a one-shot setup run: it creates
        any missing tables and returns, without joining the router, so it
        never records alongside the runtime database agent.
        """
        self._backend.connect()

        if self.create_tables:
            self.make_tables()
            return
        if self._config.create:
            for spec in self._config.tables:
                self._make_table(spec)

        if not self._client.connect():
            raise RuntimeError("Database agent: could not connect to router")

        # Standard handlers (capability/version/debug/shutdown).
        # If this instance uses a non-default mtype (agent_type was
        # overridden, e.g. type=1008 in umm.conf), patch the capability
        # descriptor so the content-match subscription uses the correct
        # mtype — same treatment as timer.py.
        from dataclasses import replace as _replace
        cap = self.CAPABILITY
        if int(MT_DATABASE) != int(MType.DATABASE):
            cap = _replace(cap, mtype=int(MT_DATABASE))
        self.CAPABILITY = cap
        self.register_capability_handler(self._client,
                                         instance=self.process_name)
        self.register_version_handler(self._client, MT_DATABASE)
        self.register_debug_handler(self._client, MT_DATABASE,
                                    debug=getattr(self, '_debug_flag', False))
        self.register_shutdown_handler(self._client, MT_DATABASE)

        # SetNotify handler — allows runtime toggle of RecordSaved notifications
        self._client.register_request(     # on the app bus and SERVICE
            mtype    = MT_DATABASE,
            subtype  = ST_SET_NOTIFY,
            callback = self._on_set_notify,
        )
        self._client.register_request(
            mtype    = MT_DATABASE,
            subtype  = ST_QUERY,
            callback = self._queries.put,
        )
        threading.Thread(target=self._answer_queries, daemon=True, name='db-query').start()
        if any(spec.keeps for spec in self._config.tables):
            threading.Thread(target=self._keep_loop, daemon=True, name='db-keep').start()
        logger.info("Notifications %s (use --notify to enable at startup, "
                    "or send SetNotify(103) to toggle)",
                    "ON" if self._notify else "OFF")

        if not self._config.tables:
            logger.warning("No table mappings configured — agent will run but record nothing.")

        for spec in self._config.tables:
            self._table_map[spec.table_name] = spec

        for spec in self._config.tables:
            # Register the subscription for this (mtype, subtype)
            # on the app bus, and on the channel that video has to itself
            handler = self._make_handler(spec)
            for channel in (Channel.APP, Channel.VIDEO):
                self._client.register(
                    mtype    = spec.mtype,
                    subtype  = spec.subtype if spec.subtype != 0 else 0,
                    callback = handler,
                    channel  = int(channel),
                )
            self.log_info("Subscribed: mtype=%d subtype=%d → table=%s (%d columns)",
                          spec.mtype, spec.subtype, spec.table_name, len(spec.columns))

        logger.info("Database agent running (backend=%s)", self._config.backend)
        self._client.run()

    def _make_table(self, spec: TableSpec) -> None:
        self._backend.ensure_table(spec)
        if spec.index:
            self._backend.ensure_index(spec)

    def make_tables(self) -> int:
        """CREATE TABLE IF NOT EXISTS for each mapping, then close.
        Returns the number of tables that could not be created."""
        failed = 0
        try:
            for spec in self._config.tables:
                try:
                    self._make_table(spec)
                    print(f"Table ready: {spec.table_name}")
                except Exception as exc:
                    failed += 1
                    print(f"Could not create table {spec.table_name}: {exc}",
                          file=sys.stderr)
        finally:
            self._backend.close()
        print(f"{len(self._config.tables) - failed} table(s) ready"
              + (f", {failed} failed" if failed else "") + "; setup done.")
        self.setup_failed = failed
        return failed

    def _on_reconnect(self) -> None:
        """The agent framework has renewed every subscription by now; to
        register again here would record each message twice."""
        logger.info("Database agent reconnected (%d table(s))", len(self._config.tables))

    def _on_shutdown_request(self) -> None:
        """Flush and close DB connection before exiting."""
        logger.info("Database agent shutting down — closing connection")
        try:
            self._backend.close()
        except Exception:
            pass
        super()._on_shutdown_request()

    # ── notify toggle ─────────────────────────────────────────────────────────

    def _on_set_notify(self, msg: UMMMsg) -> None:
        """Handle SetNotify(103) — Bool(1=enable, 0=disable)."""
        enabled = False
        if msg.tdata and msg.tdata.value:
            try:
                tlvs = decode_all(msg.tdata.value)
                for tlv in tlvs:
                    if tlv.type_id == TLV_BOOL and tlv.value:
                        enabled = any(tlv.value)    # 4 bytes, or 1 from older C agents
                        break
                    # Also accept Int as convenience
                    if tlv.type_id == TLV_INT and len(tlv.value) >= 4:
                        enabled = bool(struct.unpack('!i', tlv.value[:4])[0])
                        break
            except Exception as exc:
                logger.warning("SetNotify: could not parse Bool TLV: %s", exc)
                return
        self._notify = enabled
        logger.info("Notifications %s via SetNotify message", "ON" if enabled else "OFF")
        self.log_info("Database notifications %s", "enabled" if enabled else "disabled")

    # ── message handler factory ───────────────────────────────────────────────

    def _make_handler(self, spec: TableSpec):
        """Return a callback closure bound to *spec*."""
        def _on_message(msg: UMMMsg) -> None:
            self._record(msg, spec)
        _on_message.__name__ = f'_on_{spec.table_name}'
        return _on_message

    # ── row builder ───────────────────────────────────────────────────────────

    def _record(self, msg: UMMMsg, spec: TableSpec) -> None:
        """Extract TLV values from *msg* and INSERT a row."""

        # Auto-columns
        now         = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='milliseconds')
        origin_site = msg.origin.router if hasattr(msg, 'origin') else 0
        origin_node = msg.origin.id     if hasattr(msg, 'origin') else 0
        msg_id      = getattr(msg, 'msg_id', 0) or 0

        cols:   List[str] = ['received_at', 'origin_site', 'origin_node', 'msg_id']
        values: List[Any] = [now, origin_site, origin_node, msg_id]

        # Decode the TLV payload
        raw_tlvs: List[TLV] = []
        if msg.tdata and msg.tdata.value:
            try:
                raw_tlvs = decode_all(msg.tdata.value)
            except Exception as exc:
                logger.warning("TLV decode error for table %s: %s", spec.table_name, exc)

        # For each column spec, find the matching TLV.
        # TLVs with a sentinel mword are matched positionally against the
        # remaining unmatched TLVs of that type_id.
        # TLVs with an explicit mword are matched by (type_id, mword) exactly.
        used: set = set()   # indices of TLVs already consumed

        # First pass: exact mword matches (avoids stealing from positional)
        exact_matches: Dict[int, TLV] = {}   # col_index → tlv
        for ci, col in enumerate(spec.columns):
            if col.tlv_mword == _SENTINEL_MWORD:
                continue
            for ti, tlv in enumerate(raw_tlvs):
                if ti not in used and col.matches(tlv):
                    exact_matches[ci] = tlv
                    used.add(ti)
                    break

        # Second pass: positional matches for sentinel-mword columns
        positional_matches: Dict[int, TLV] = {}
        for ci, col in enumerate(spec.columns):
            if col.tlv_mword != _SENTINEL_MWORD:
                continue
            for ti, tlv in enumerate(raw_tlvs):
                if ti not in used and tlv.type_id == col.tlv_type_id:
                    positional_matches[ci] = tlv
                    used.add(ti)
                    break

        # Build the column/value lists in config order
        for ci, col in enumerate(spec.columns):
            tlv = exact_matches.get(ci) or positional_matches.get(ci)
            if tlv is not None:
                cols.append(col.col_name)
                values.append(_extract_value(tlv))
            else:
                # Column not present in this message — insert NULL
                cols.append(col.col_name)
                values.append(None)
                self.log_debug("No TLV for column %s.%s in mtype=%d subtype=%d",
                              spec.table_name, col.col_name, msg.mtype, msg.subtype)

        # Write to database
        insert_ok  = False
        insert_exc = None
        try:
            self._backend.insert(spec.table_name, cols, values)
            insert_ok = True
            used = self._used.get(spec.table_name)
            if used is not None:
                with self._used_lock:
                    used[0] += 1
                    used[1] += self._size_of(spec, values[4:])
            self._check_filled(spec, values[4:], raw_tlvs)
            self.log_debug("Saved row to %s (mtype=%d subtype=%d)",
                          spec.table_name, msg.mtype, msg.subtype)
        except Exception as exc:
            insert_exc = exc
            logger.error("Insert failed for table %s: %s", spec.table_name, exc)

        # Publish result outside the insert try/except, and fire-and-forget
        # (no .result() wait) — we are inside a callback running on the agent's
        # event loop thread, so blocking send() would deadlock.
        def _notify(subtype: int, tlvs: list) -> None:
            try:
                import asyncio as _asyncio
                loop = self._client._loop
                if loop and loop.is_running():
                    loop.call_soon_threadsafe(
                        lambda: loop.create_task(
                            self._client._async_send(MT_DATABASE, subtype, tlvs, 0)
                        )
                    )
            except Exception:
                pass

        if insert_ok:
            if self._notify:
                _notify(ST_RECORD_SAVED, [
                    TLV(type_id=TLV_STRING, value=spec.table_name.encode() + b'\x00'),
                    TLV(type_id=TLV_INT,    value=struct.pack('!i', msg.mtype)),
                    TLV(type_id=TLV_INT,    value=struct.pack('!i', msg.subtype)),
                ])
        else:
            # Errors always notify regardless of the flag — silent failures are worse
            _notify(ST_RECORD_ERROR, [
                TLV(type_id=TLV_STRING, value=spec.table_name.encode() + b'\x00'),
                TLV(type_id=TLV_STRING, value=str(insert_exc).encode() + b'\x00'),
            ])


    def _check_filled(self, spec: TableSpec, values: List[Any], tlvs: List[TLV]) -> None:
        """Say, once, when columns have stayed empty: most likely the config
        file names a field the message does not have."""
        state = self._unfilled.setdefault(spec.table_name, [0, list(spec.columns)])
        if state[1] is None:
            return
        state[0] += 1
        by_col = {id(c): v for c, v in zip(spec.columns, values)}
        state[1] = [c for c in state[1] if by_col[id(c)] is None]
        if state[0] < CHECK_ROWS and state[1]:
            return
        never, state[1] = state[1], None
        # a table of every subtype has columns only some of them fill
        if never and (spec.subtype != 0 or len(never) == len(spec.columns)):
            has = ', '.join(self._field_text(t) for t in tlvs) or 'no fields'
            logger.warning("table %s: nothing has filled %s in %d rows. The message has: %s",
                           spec.table_name,
                           ', '.join(f'{c.col_name} ({c.field})' for c in never), state[0], has)

    @staticmethod
    def _field_text(tlv: TLV) -> str:
        handler = registry.get_by_id(tlv.type_id)
        name = getattr(handler, 'TYPE_NAME', None) or str(tlv.type_id)
        n = tlv.meta or tlv.match
        return f'{name}[{n}]' if n else name

    # ── Query: rows back as messages ──────────────────────────────────────────

    def _answer_queries(self) -> None:
        while True:
            msg = self._queries.get()
            request = None
            try:
                tlvs = decode_all(msg.tdata.value) if msg.tdata and msg.tdata.value else []
                request = next((_extract_value(t) for t in tlvs
                                if (t.type_id, t.meta) == (TLV_INT, META_REQUEST)), None)
                self._query(msg, tlvs, request)
            except Exception as exc:
                if not isinstance(exc, ValueError):
                    logger.error("Query failed: %s", exc)
                try:
                    self._client.reply(msg, MT_DATABASE, ST_FAILED, self._echo(request) + [
                        _make_tlv(TLV_STRING, str(exc), META_TEXT)])
                except Exception as exc2:
                    logger.error("Query not answered: %s", exc2)

    @staticmethod
    def _echo(request: Optional[int]) -> List[TLV]:
        return [] if request is None else [_make_tlv(TLV_INT, request, META_REQUEST)]

    def _query(self, msg: UMMMsg, tlvs: List[TLV], request: Optional[int]) -> None:
        own = {(TLV_STRING, META_TABLE): 'table', (TLV_UTIME, META_FROM): 'from',
               (TLV_UTIME, META_TO): 'to', (TLV_INT, META_LIMIT): 'limit',
               (TLV_BOOL, META_NEWEST): 'newest', (TLV_INT, META_AFTER): 'after',
               (TLV_INT, META_REQUEST): 'request'}
        ask, tests = {}, []
        for t in tlvs:
            key = own.get((t.type_id, t.meta))
            if key in ('from', 'to'):
                when = registry.get_by_id(TLV_UTIME).unpack(t.value)
                ask[key] = when if when >= 1_000_000_000 else time.time() - when
            elif key:
                ask[key] = _extract_value(t)
            else:
                tests.append(t)
        spec = self._table_map.get(ask.get('table', ''))
        if spec is None:
            raise ValueError(f"there is no table called {ask.get('table', '')!r} here; there is "
                             + ', '.join(sorted(self._table_map)))
        limit = ask.get('limit', QUERY_ROWS)
        if limit < 1:
            raise ValueError('limit is at least 1')
        db, where, values = self._backend, [], []
        for word, op in (('from', '>='), ('to', '<')):
            if word in ask:
                where.append(f'received_at {op} ?')
                values.append(self._when(ask[word]))
        if 'after' in ask:
            where.append('id > ?')
            values.append(ask['after'])
        for t in tests:
            col = next((c for c in spec.columns if c.tlv_type_id == t.type_id
                        and (c.tlv_mword == t.meta or (c.tlv_mword, t.meta) == (_SENTINEL_MWORD, 0))),
                       None)
            op = _SQL_OPS.get(t.match)
            if col is None or op is None:
                raise ValueError(f'{spec.table_name} has no column for '
                                 f'{self._field_text(TLV(t.type_id, meta=t.meta))}' if col is None
                                 else f'{col.col_name}: only = != > < >= <= can be used here')
            where.append(f'{db.quoted(col.col_name)} {op} ?')
            values.append(_extract_value(t))
        table = db.quoted(spec.table_name)
        newest = ask.get('newest', False)
        ids = [r[0] for r in db.rows(
            f"SELECT id FROM {table}{' WHERE ' + ' AND '.join(where) if where else ''} "
            f"ORDER BY id{' DESC' if newest else ''} LIMIT {int(limit) + 1}", values)]
        more = len(ids) > limit
        ids = ids[:limit]
        if newest:
            ids.reverse()
        cols = ', '.join(['id', 'received_at'] + [db.quoted(c.col_name) for c in spec.columns])
        sent = size = 0
        for row_id in ids:                  # one at a time: a row may hold a second of video
            if size >= QUERY_BYTES:
                more = True
                break
            found = db.rows(f'SELECT {cols} FROM {table} WHERE id = ?', [row_id])
            if not found:                   # deleted since
                continue
            row = found[0]
            out = self._echo(request) + [
                _make_tlv(TLV_STRING, spec.table_name, META_TABLE),
                _make_tlv(TLV_INT, row[0], META_ROW),
                _make_tlv(TLV_UTIME, row[1], META_RECEIVED)]
            out += [_make_tlv(c.tlv_type_id, v, max(c.tlv_mword, 0))
                    for c, v in zip(spec.columns, row[2:]) if v is not None]
            self._client.reply(msg, MT_DATABASE, ST_ROW, out)
            sent += 1
            size += sum(len(t.value) for t in out)
        self._client.reply(msg, MT_DATABASE, ST_QUERY_DONE, self._echo(request) + [
            _make_tlv(TLV_INT, sent, META_ROWS), _make_tlv(TLV_BOOL, more, META_MORE)])

    def _when(self, ts: float) -> Any:
        """A time to compare with received_at, as this database holds it."""
        when = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
        if isinstance(self._backend, _SQLiteBackend):
            return when.isoformat(timespec='milliseconds')
        return when.replace(tzinfo=None)

    # ── keep: delete the oldest rows ──────────────────────────────────────────

    @staticmethod
    def _size_of(spec: TableSpec, values: List[Any]) -> int:
        """About how much a row takes: _size_sql works it out the same way."""
        return 60 + sum(8 if c.tlv_type_id not in _SIZED else 0 if v is None else
                        len(v.encode() if isinstance(v, str) else v)
                        for c, v in zip(spec.columns, values))

    def _size_sql(self, spec: TableSpec) -> str:
        db = self._backend
        # SQLite knows a BLOB's length without reading it
        blob = 'LENGTH({})' if isinstance(db, _SQLiteBackend) else db.BYTES
        parts = [f"COALESCE({(blob if c.tlv_type_id == 1 else db.BYTES).format(db.quoted(c.col_name))}, 0)"
                 for c in spec.columns if c.tlv_type_id in _SIZED]
        return ' + '.join([str(60 + 8 * (len(spec.columns) - len(parts)))] + parts)

    def _keep_loop(self) -> None:
        specs = [s for s in self._config.tables if s.keeps]
        while True:
            for spec in specs:
                try:
                    self.delete_old(spec)
                except Exception as exc:
                    logger.warning("table %s: old rows not deleted: %s", spec.table_name, exc)
            time.sleep(KEEP_EVERY)

    def delete_old(self, spec: TableSpec) -> int:
        """Delete the oldest rows beyond the table's keep; how many went."""
        db, table, size = self._backend, self._backend.quoted(spec.table_name), self._size_sql(spec)
        if spec.table_name not in self._used:
            n, total = db.rows(f'SELECT COUNT(*), SUM({size}) FROM {table}')[0]
            self._used[spec.table_name] = [int(n), int(total or 0)]
        used, gone = self._used[spec.table_name], 0
        while True:
            oldest = db.rows(f'SELECT id, received_at, {size} FROM {table} '
                             f'ORDER BY id LIMIT {KEEP_BATCH}')
            now, last, n, total = time.time(), None, 0, 0
            for row_id, received, row_size in oldest:
                if not ((spec.keep_secs and now - _timestamp(received) > spec.keep_secs)
                        or (spec.keep_rows and used[0] - n > spec.keep_rows)
                        or (spec.keep_bytes and used[1] - total > spec.keep_bytes)):
                    break
                last, n, total = row_id, n + 1, total + int(row_size)
            if last is None:
                break
            db.change(f'DELETE FROM {table} WHERE id <= ?', [last])
            with self._used_lock:
                used[0] -= n
                used[1] -= total
            gone += n
            if n < len(oldest):
                break
        if gone:
            logger.info("table %s: %d old rows deleted", spec.table_name, gone)
        return gone


_SIZED = (1, TLV_STRING)        # Raw and Char: what makes one row bigger than another
_SQL_OPS = {0: '=', 1: '<>', 2: '>', 3: '<', 4: '>=', 5: '<=', 9: '<', 10: '>'}   # MatchOp


# ── CLI entry point ───────────────────────────────────────────────────────────

def _main() -> None:
    import argparse
    logging.basicConfig(
        level=logging.WARNING,
        format='%(asctime)s %(levelname)-7s %(name)s: %(message)s',
    )
    from umm.cli import standard_parser, parse_standard, apply_permanent
    p = standard_parser('UMM Database agent', default_type=None, default_name='Database')
    p.add_argument('--config',  default='database.conf',
                   help='Config file (default: database.conf)')
    p.add_argument('--create-tables', action='store_true', dest='create_tables',
                   help='Create any missing tables (CREATE TABLE IF NOT EXISTS), '
                        'then exit without joining the router')
    p.add_argument('--notify', action='store_true', default=False,
                   help='Publish RecordSaved(101) to the bus after each successful INSERT. '
                        'Off by default — can also be toggled at runtime via SetNotify(103).')
    args = parse_standard(p)

    if args.version:
        print(UMM_VERSION_STR)
        return

    svc = DatabaseModule(
        config_file   = args.config,
        host          = args.host,
        port          = args.port,
        process_name  = args.name,
        create_tables = args.create_tables,
        notify        = args.notify,
        agent_type    = args.type,
    )
    svc._debug_flag = args.debug
    if args.permanent:
        apply_permanent(svc._client, args)
        svc._client.on_reconnect = svc._on_reconnect
    try:
        svc.run()
    except KeyboardInterrupt:
        print("\nDatabase agent stopped.")
    if getattr(svc, 'setup_failed', 0):
        sys.exit(1)


if __name__ == '__main__':
    try:
        _main()
    except UMMConnectionError as e:
        print(f"\nERROR: {e}", file=sys.stderr)
        sys.exit(1)
    except (ValueError, RuntimeError) as e:
        print(f"\nERROR: {e}", file=sys.stderr)
        sys.exit(1)