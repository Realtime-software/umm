"""
media/camera/files.py
=====================
Recording Files Agent - keeps the camera recorder's recordings as ordinary MP4
files, one each, which any player opens:

    umm/Recordings/2026-12-27/camera-1 10-14-06 movement in door.mp4

It takes the place of the database agent (umm/modules/database.py with
camera_database.conf), or runs beside it: it hears the same messages from the
recorder, and answers the same Query messages from the recording viewer, so neither
knows which of them it is talking to.

mtype = 5517  (RecordingFiles)

Receives:
    5514,106 Recording, 5514,108 Segment, 5514,107 Recorded: the recorder's
    5515,104 Query      Char[table] segments, recordings or finished, Int[limit],
                        Bool[newest], Int[request], and tests: Int[index] the
                        camera, Int[number], Int[position-ms]
    101  Settings   [Char[folder] "~/umm/Recordings"] [Int[days] 7]
                    [Int[gb] 10]: the oldest are deleted, for good, beyond
                    either; 0 is no limit.  [Int[always-gb] 20] is for cameras that
                    are always recorded (Char[cause] "always"), in place of
                    Int[gb], so they never push out the others.  Nothing is deleted until it has
                    been given Settings, so a missing one costs no recordings
    102  FilesStatus          the answer is FilesState
Sends:
    5515,106 Row and 5515,105 QueryDone, 5515,100 Failed: the answers
    5515,102 RecordError      a recording could not be written: why
    103  FilesState  JSON: settings, recordings, bytes, oldest, always (bytes,
                    recordings, and hours: how long they are kept, about), note

A file holds everything there is to know about its recording, so there is no
index to lose: files can be copied, renamed, moved to another computer and put
back.  Beside the MP4's own boxes (its start-up part, then a fragment for each
Segment) there are "free" boxes, which players skip, with UMM1 in them: one at
the start about the recording, one before each fragment about it, and one at
the end.  Each Segment is on the disk before the next comes, so after a power
cut the file plays up to there.  The times in a file start at 0, as players
expect; each fragment's own are kept, and put back when it is asked for, so
what is sent back is byte for byte what the recorder sent.

A recording that came encrypted (encryption.py) is kept as it came, in a file
ending .ummv with the same boxes of ours, and beside them a page that opens
them without UMM.  The recording viewer plays it, given
the password; this agent cannot.  When, which camera and what set it off can
be read by anybody, as they can in the file's name.

It deletes only files with its own box in them.

    python3 -m media.camera.files
"""

from __future__ import annotations

import json
import os
import queue
import re
import signal
import struct
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent, reply_channel
from umm.capability import register_capability_handler
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.core.meta import INT_META_INDEX, UTIME_META_START
from umm.core.tlv import decode_all
from umm.modules import database as db
from umm.types.builtin import BoolType, JsonType
from media.camera.locked import NAME as LOCKED, OPENER, is_locked, opener
from media.camera.common import (
    hear_video, fields, INT, CHAR, RAW, UTIME, MT_RECORDER, MT_DATABASE, MT_FILES, RECORDING, RECORDED,
    REC_SEGMENT, FILES_SETTINGS, FILES_STATUS, FILES_STATE, META_GB, META_ALWAYS_GB, META_DURATION, META_WIDTH,
    META_HEIGHT, META_MIME, META_INIT, META_VIDEO, META_AREA, META_POSITION, META_KB,
    META_ENCRYPTED, mp4_scales, mp4_times)
from media.radio.common import META_CAUSE, META_WHY, META_NUMBER, META_FOLDER, META_DAYS

BOOL, JSON = BoolType(), JsonType()
DEFAULTS = {'folder': '~/umm/Recordings', 'days': 7, 'gb': 10, 'always_gb': 20}
ENDINGS = ('.mp4', '.ummv')             # ordinary, and encrypted
QUIET = 15.0            # a recording with nothing new for this long is not going on
LOOK_EVERY = 10.0       # seconds between looks for files that came or went, and old ones
MARK, HEAD, PIECE, TAIL = b'UMM1', b'H', b'P', b'E'
HEAD_SIZE, TAIL_SIZE = 1024, 256        # fixed: the first is written again, the last is
                                        # looked for from the end
PIECE_FORM = '!qidIB'                   # position, duration, start, bytes, how many times
PIECE_SIZE = 13 + struct.calcsize(PIECE_FORM) + 4 * 8


def our_box(kind: bytes, content: bytes, size: int) -> bytes:
    """A free box of *size* bytes, which players skip."""
    body = MARK + kind + content
    if len(body) > size - 8:
        raise ValueError('too much to say in a box')
    return struct.pack('!I', size) + b'free' + body.ljust(size - 8, b'\0')


def our_content(data: bytes, kind: bytes):
    """What a box of ours holds, or None if *data* does not start with one."""
    if data[4:8] == b'free' and data[8:13] == MARK + kind:
        return data[13:]
    return None


def json_of(content: bytes) -> dict:
    return json.loads(content.rstrip(b'\0'))


def clean(text: str) -> str:
    """Words that can be part of a file's name on any system."""
    return re.sub(r'\s+', ' ', re.sub(r'[<>:"/\\|?*\x00-\x1f]', ' ', text)).strip(' .')[:60]


class Piece:
    """One Segment in a file."""
    __slots__ = ('position', 'duration', 'start', 'size', 'times', 'at')

    def __init__(self, position, duration, start, size, times, at):
        self.position, self.duration, self.start = position, duration, start
        self.size, self.times, self.at = size, times, at        # at: where its fragment starts


class File:
    """One recording's file."""

    def __init__(self, path: Path, head: dict, init_size: int) -> None:
        self.path, self.head, self.init_size = path, head, init_size
        self.end = None                # how it ended, once it has
        self.pieces = None             # read when they are first asked for
        self.size = 0                  # bytes that are whole

    @property
    def encrypted(self) -> bool:
        return self.path.suffix == '.ummv'

    @property
    def key(self) -> tuple:
        return self.head['camera'], self.head['number']

    @classmethod
    def create(cls, folder: Path, head: dict, init: bytes) -> 'File':
        t = time.localtime(head['start'])
        name = f"camera-{head['camera']} {time.strftime('%H-%M-%S', t)}"
        what = clean(head['cause'] + (f" in {head['area']}" if head['area'] not in ('', 'picture', head['cause'])
                                      else ''))
        day = folder / time.strftime('%Y-%m-%d', t)
        day.mkdir(parents=True, exist_ok=True)
        ending = ENDINGS[is_locked(init)]
        path = day / f"{name}{' ' + what if what else ''}{ending}"
        n = 2
        while path.exists():           # another recording's: the clock went back
            path, n = day / f"{name} ({n}){ending}", n + 1
        f = cls(path, head, len(init))
        f.pieces = []
        f.write(0, init + our_box(HEAD, json.dumps(head).encode(), HEAD_SIZE))
        return f

    @classmethod
    def read(cls, path: Path):
        """What is in a file, or None if it is not one of ours."""
        with open(path, 'rb') as fh:
            total, at = os.fstat(fh.fileno()).st_size, 0
            for _ in range(4):                      # ftyp, moov, and then ours
                fh.seek(at)
                box = fh.read(HEAD_SIZE)
                if len(box) < 8:
                    return None
                content = our_content(box, HEAD)
                if content is not None:
                    f = cls(path, json_of(content), at)
                    break
                size = int.from_bytes(box[:4], 'big')
                if size < 8 or box[4:8] not in (b'ftyp', b'moov', LOCKED):
                    return None
                at += size
            else:
                return None
            f.size = total
            if total >= at + HEAD_SIZE + TAIL_SIZE:
                fh.seek(total - TAIL_SIZE)
                content = our_content(fh.read(TAIL_SIZE), TAIL)
                if content is not None:
                    f.end = json_of(content)
        if f.end is None:
            f.look()                                # it was cut short: how far does it go?
        return f

    def look(self) -> list:
        """The file's pieces, whole ones only."""
        if self.pieces is None:
            found, at = [], self.init_size + HEAD_SIZE
            with open(self.path, 'rb') as fh:
                total = os.fstat(fh.fileno()).st_size
                while True:
                    fh.seek(at)
                    content = our_content(fh.read(PIECE_SIZE), PIECE)
                    if content is None:
                        break
                    n = struct.calcsize(PIECE_FORM)
                    position, duration, start, size, count = struct.unpack(PIECE_FORM, content[:n])
                    if at + PIECE_SIZE + size > total:
                        break
                    found.append(Piece(position, duration, start, size,
                                       struct.unpack(f'!{count}Q', content[n:n + 8 * count]), at + PIECE_SIZE))
                    at += PIECE_SIZE + size
            self.pieces = found
            if self.end is None:
                self.size = at
        return self.pieces

    def write(self, at: int, data: bytes) -> None:
        """Put data on the disk at a place; the file ends there."""
        with open(self.path, 'r+b' if self.path.exists() else 'w+b') as fh:
            try:
                fh.seek(at)
                fh.write(data)
                fh.truncate()
                fh.flush()
                os.fsync(fh.fileno())
            except OSError:
                try:
                    fh.truncate(at)                 # no half of it
                except OSError:
                    pass
                raise
        self.size = at + len(data)

    def add(self, position: int, duration: int, start: float, init: bytes, video: bytes) -> None:
        pieces = self.look()
        if pieces and position <= pieces[-1].position:
            return                                  # it has it
        if is_locked(video) != self.encrypted:
            raise ValueError('a recording is encrypted or it is not: this piece differs from the rest')
        scales, times = mp4_scales(init), mp4_times(video)
        values = [int.from_bytes(video[i:i + n], 'big') for _, i, n in times]
        if 'zero' not in self.head:                 # the picture's time where the file starts
            zero = next((v / scales[t][0] for (t, _, _), v in zip(times, values)
                         if scales.get(t, (0, False))[1]), 0.0)
            self.head['zero'] = zero
            self.rewrite_head()
        moved = bytearray(video)
        for (track, i, n), v in zip(times, values):
            v -= round(self.head['zero'] * scales.get(track, (0,))[0])
            moved[i:i + n] = max(0, v).to_bytes(n, 'big')
        box = our_box(PIECE, struct.pack(PIECE_FORM, position, duration, start, len(video), len(values))
                      + struct.pack(f'!{len(values)}Q', *values), PIECE_SIZE)
        # one that comes after Recorded (it went by way of the encryption agent)
        # goes before what was written at the end, which is written again
        end, at = self.end, self.size - (TAIL_SIZE if self.end is not None else 0)
        self.write(at, box + bytes(moved))
        self.end = None
        pieces.append(Piece(position, duration, start, len(video), values, at + PIECE_SIZE))
        if end is not None:
            self.finish(end)

    def rewrite_head(self) -> None:
        with open(self.path, 'r+b') as fh:
            fh.seek(self.init_size)
            fh.write(our_box(HEAD, json.dumps(self.head).encode(), HEAD_SIZE))

    def finish(self, end: dict) -> None:
        if self.end is None:
            self.look()
            self.write(self.size, our_box(TAIL, json.dumps(end).encode(), TAIL_SIZE))
            self.end = end

    def init(self) -> bytes:
        with open(self.path, 'rb') as fh:
            return fh.read(self.init_size)

    def video(self, piece: Piece) -> bytes:
        """A piece's fragment, as the recorder sent it."""
        with open(self.path, 'rb') as fh:
            fh.seek(piece.at)
            data = bytearray(fh.read(piece.size))
        for (_, i, n), v in zip(mp4_times(bytes(data)), piece.times):
            data[i:i + n] = v.to_bytes(n, 'big')
        return bytes(data)

    def length(self) -> int:
        p = self.look()
        return p[-1].position + p[-1].duration if p else 0


class Files:
    """The folder: what is in it, saving to it, and answering questions."""

    def __init__(self, agent, mtype: int, quiet: bool = False, worker: bool = True) -> None:
        self.agent, self.mtype, self.quiet = agent, mtype, quiet
        self.settings, self.told = dict(DEFAULTS), False
        self.files = {}                # (camera, number) -> File
        self.begun = {}                # (camera, number) -> what Recording said, until a Segment comes
        self.not_ours = {}             # path -> when it was changed: do not read it again
        self.note = ''
        self.q = queue.Queue()
        self.look()
        if worker:
            threading.Thread(target=self.work, daemon=True).start()

    @property
    def folder(self) -> Path:
        return Path(self.settings['folder']).expanduser()

    def say(self, text: str) -> None:
        if not self.quiet:
            print(f"[FILES] {text}", flush=True)

    # One thread does everything, in the order it came, so a question asked
    # after a Segment finds it, and nothing reads a file being written.
    def put(self, what, msg) -> None:
        self.q.put((what, msg))

    def work(self) -> None:
        nxt = time.monotonic() + LOOK_EVERY
        while True:
            try:
                what, msg = self.q.get(timeout=max(0.05, nxt - time.monotonic()))
            except queue.Empty:
                what = msg = None
            try:
                if what is not None:
                    what(msg)
                if time.monotonic() >= nxt:
                    nxt = time.monotonic() + LOOK_EVERY
                    self.look()
                    self.delete_old()
            except Exception as exc:
                self.trouble(f'{type(exc).__name__}: {exc}')
            finally:
                if what is not None:
                    self.q.task_done()

    def trouble(self, why: str) -> None:
        if why != self.note:
            self.note = why
            print(f"[FILES] {why}", flush=True)
            self.send_state()

    # ── what is in the folder ─────────────────────────────────────────────────

    def look(self) -> None:
        """Find files that have been put there, and miss those that have gone."""
        known = {f.path: f for f in self.files.values()}
        seen = set()
        for path in sorted(p for e in ENDINGS for p in self.folder.glob('*/*' + e)) if self.folder.is_dir() else []:
            seen.add(path)
            if path in known:
                continue
            try:
                stamp = path.stat().st_mtime
                if self.not_ours.get(path) == stamp:
                    continue
                f = File.read(path)
            except (OSError, ValueError, KeyError, struct.error):
                f = None
            if f is None or f.key in self.files and self.files[f.key].path.exists():
                self.not_ours[path] = stamp         # another's, or a copy of one it has
            else:
                self.files[f.key] = f
        for path, f in known.items():
            if path not in seen and self.files.get(f.key) is f:
                del self.files[f.key]
        self.not_ours = {p: t for p, t in self.not_ours.items() if p in seen}

    def in_order(self) -> list:
        return sorted(self.files.values(), key=lambda f: (f.head['start'], f.key))

    def delete_old(self) -> int:
        """Delete the oldest beyond the settings, but never one being recorded."""
        if not self.told:
            return 0
        days, gone = self.settings['days'], 0
        for always, limit in ((False, 'gb'), (True, 'always_gb')):
            files = [f for f in self.in_order() if self.is_always(f) == always]
            used, most = sum(f.size for f in files), self.settings[limit] * 1e9
            for f in files:
                if not (days and f.head['start'] < time.time() - days * 86400 or most and used > most):
                    break
                if f.end is None and f is files[-1]:
                    break
                if f.end is None and time.time() - f.path.stat().st_mtime < 60:
                    continue
                f.path.unlink()
                del self.files[f.key]
                used, gone = used - f.size, gone + 1
                try:
                    f.path.parent.rmdir()           # the day's, if that was its last
                except OSError:
                    pass
        if gone:
            self.say(f"{gone} old recording{'s' if gone > 1 else ''} deleted")
            self.send_state()
        return gone

    @staticmethod
    def is_always(file: File) -> bool:
        return file.head.get('cause') == 'always'

    def always(self, files: list) -> dict:
        """What there is of cameras that are always recorded, and for how many
        hours it is kept, going by what they have sent in the last day."""
        mine = [f for f in files if self.is_always(f)]
        rate, last = 0.0, {}
        for f in reversed(mine):                    # each camera's last few
            if len(last.setdefault(f.key[0], [])) < 3 and f.head['start'] > time.time() - 86400:
                last[f.key[0]].append(f)
        for some in last.values():
            ms = sum(f.end['duration'] if f.end else f.length() for f in some)
            rate += sum(f.size for f in some) / (ms / 1000) if ms > 5000 else 0
        most = [self.settings['always_gb'] * 1e9 / rate / 3600] if rate and self.settings['always_gb'] else []
        most += [self.settings['days'] * 24] if self.settings['days'] else []
        return {'recordings': len(mine), 'bytes': sum(f.size for f in mine),
                'hours': round(min(most), 1) if rate and most else None}

    # ── saving ────────────────────────────────────────────────────────────────

    def on_recording(self, msg) -> None:
        f = fields(msg)
        head = {'camera': f.get(('Int', INT_META_INDEX), 0), 'number': f.get(('Int', META_NUMBER), 0),
                'start': f.get(('UTime', UTIME_META_START), 0.0),
                'cause': f.get(('Char', META_CAUSE), '')[:60], 'area': f.get(('Char', META_AREA), '')[:100]}
        if (head['camera'], head['number']) not in self.files:
            if len(self.begun) > 100:
                self.begun.clear()
            self.begun[head['camera'], head['number']] = head

    def on_segment(self, msg) -> None:
        f = fields(msg)
        key = f.get(('Int', INT_META_INDEX), 0), f.get(('Int', META_NUMBER), 0)
        init, video = f.get(('Raw', META_INIT)), f.get(('Raw', META_VIDEO))
        if not init or not video:
            return
        position, start = f.get(('Int', META_POSITION), 0), f.get(('UTime', UTIME_META_START), 0.0)
        try:
            file = self.files.get(key)
            if file is not None and not file.path.exists():
                del self.files[key]                 # someone took it away
                file = None
            if file is None:
                head = self.begun.pop(key, None) or {      # it missed the beginning
                    'camera': key[0], 'number': key[1], 'start': start - position / 1000,
                    'cause': '', 'area': ''}
                head.update(width=f.get(('Int', META_WIDTH), 0), height=f.get(('Int', META_HEIGHT), 0),
                            mime=f.get(('Char', META_MIME), ''))
                file = self.files[key] = File.create(self.folder, head, init)
                self.say(f"camera {key[0]}: {file.path.name}")
                if file.encrypted:
                    self.put_opener()
            first = not file.look()
            file.add(position, f.get(('Int', META_DURATION), 0), start, init, video)
            if first:
                self.send_state()                   # it is recording
            if self.note.startswith('Not saved'):
                self.note = ''
                self.send_state()
        except (OSError, ValueError, struct.error) as exc:
            why = getattr(exc, 'strerror', None) or str(exc)
            self.trouble(f'Not saved in {self.folder}: {why}')
            self.agent.send(MT_DATABASE, db.ST_RECORD_ERROR, [
                CHAR.make_tlv('segments'), CHAR.make_tlv(self.note)], channel=1)

    def put_opener(self) -> None:
        """The page that opens encrypted recordings without UMM, beside them: a
        copy of the folder is then all anyone needs, with the password."""
        path, page = self.folder / OPENER, opener()
        try:
            if not path.exists() or path.read_text(encoding='utf-8') != page:
                path.write_text(page, encoding='utf-8')
        except (OSError, UnicodeError) as exc:
            self.say(f'{OPENER}: {exc}')            # the recording matters more

    def on_recorded(self, msg) -> None:
        f = fields(msg)
        file = self.files.get((f.get(('Int', INT_META_INDEX), 0), f.get(('Int', META_NUMBER), 0)))
        if file is not None:
            file.finish({'duration': f.get(('Int', META_DURATION), 0), 'kb': f.get(('Int', META_KB), 0),
                         'why': f.get(('Char', META_WHY), '')})
            self.delete_old()
            self.send_state()

    # ── answering ─────────────────────────────────────────────────────────────

    def on_query(self, msg) -> None:
        tlvs = decode_all(msg.tdata.value) if msg.tdata.value else []
        f = fields(msg)
        if ('Char', db.META_TABLE) not in f:
            return
        request = f.get(('Int', db.META_REQUEST))
        echo = [] if request is None else [INT.make_tlv(request, meta=db.META_REQUEST)]
        try:
            rows, more = self.query(tlvs, f)
        except (OSError, ValueError) as exc:
            self.agent.reply(msg, MT_DATABASE, db.ST_FAILED, echo + [CHAR.make_tlv(str(exc), meta=db.META_TEXT)])
            return
        for row in rows:
            self.agent.reply(msg, MT_DATABASE, db.ST_ROW, echo + row())
        self.agent.reply(msg, MT_DATABASE, db.ST_QUERY_DONE, echo + [
            INT.make_tlv(len(rows), meta=db.META_ROWS), BOOL.make_tlv(more, meta=db.META_MORE)])

    def query(self, tlvs: list, f: dict):
        """The rows a Query asks for, as functions that make each, oldest first."""
        table = f[('Char', db.META_TABLE)]
        make = {'segments': self.segments, 'recordings': self.recordings, 'finished': self.finished}.get(table)
        if make is None:
            raise ValueError(f"there is no table called '{table}' here; there is finished, recordings, segments")
        limit, newest = f.get(('Int', db.META_LIMIT), db.QUERY_ROWS), f.get(('Bool', db.META_NEWEST), False)
        if limit < 1:
            raise ValueError('limit is at least 1')
        own = {(CHAR.TYPE_ID, db.META_TABLE), (INT.TYPE_ID, db.META_LIMIT), (BOOL.TYPE_ID, db.META_NEWEST),
               (INT.TYPE_ID, db.META_REQUEST)}
        names = {INT_META_INDEX: 'camera', META_NUMBER: 'number', META_POSITION: 'position'}
        tests = []
        for t in tlvs:
            if (t.type_id, t.meta) in own:
                continue
            if t.type_id != INT.TYPE_ID or t.meta not in names or t.match not in _TESTS \
                    or (t.meta == META_POSITION and table != 'segments'):
                raise ValueError(f'the recording files cannot look for that in {table}: '
                                 'only Int[index], Int[number] and, in segments, Int[position-ms]')
            tests.append((names[t.meta], _TESTS[t.match], INT.unpack(t.value)))
        passes = lambda what, v: all(test(v, x) for w, test, x in tests if w == what)
        found, size = [], 0
        files = [x for x in self.in_order() if passes('camera', x.key[0]) and passes('number', x.key[1])]
        for file in reversed(files) if newest else files:
            for row, weight in make(file, passes, newest):
                if len(found) == limit or size >= db.QUERY_BYTES:
                    return found[::-1] if newest else found, True
                found.append(row)
                size += weight
        return found[::-1] if newest else found, False

    @staticmethod
    def about(file: File, table: str, start: float) -> list:
        return [CHAR.make_tlv(table, meta=db.META_TABLE),
                INT.make_tlv(file.key[0], meta=INT_META_INDEX), INT.make_tlv(file.key[1], meta=META_NUMBER),
                UTIME.make_tlv(start, meta=UTIME_META_START)]

    def recordings(self, file, _passes, _newest):
        yield lambda: self.about(file, 'recordings', file.head['start']) + [
            CHAR.make_tlv(file.head['cause'], meta=META_CAUSE),
            CHAR.make_tlv(file.head['area'], meta=META_AREA)] + (
                [BOOL.make_tlv(True, meta=META_ENCRYPTED)] if file.encrypted else []), 0

    def finished(self, file, _passes, _newest):
        end = file.end
        if end is None:                             # being recorded, unless nothing has come
            if self.going_on(file) or not file.look():       # for a while
                return
            end = {'duration': file.length(), 'kb': round(file.size / 1000), 'why': 'lost'}
        yield lambda: self.about(file, 'finished', file.head['start']) + [
            INT.make_tlv(end['duration'], meta=META_DURATION), INT.make_tlv(end['kb'], meta=META_KB),
            CHAR.make_tlv(end['why'], meta=META_WHY)], 0

    def segments(self, file, passes, newest):
        head = file.head

        def row(p):
            return lambda: self.about(file, 'segments', p.start) + [
                INT.make_tlv(p.position, meta=META_POSITION), INT.make_tlv(p.duration, meta=META_DURATION),
                INT.make_tlv(head.get('width', 0), meta=META_WIDTH),
                INT.make_tlv(head.get('height', 0), meta=META_HEIGHT),
                CHAR.make_tlv(head.get('mime', ''), meta=META_MIME),
                RAW.make_tlv(file.init(), meta=META_INIT), RAW.make_tlv(file.video(p), meta=META_VIDEO)]
        for p in reversed(file.look()) if newest else file.look():
            if passes('position', p.position):
                yield row(p), p.size

    # ── settings, and what it says of itself ──────────────────────────────────

    def on_settings(self, msg) -> None:
        f = fields(msg)
        new = {'folder': f.get(('Char', META_FOLDER), self.settings['folder']).strip(),
               'days': f.get(('Int', META_DAYS), self.settings['days']),
               'gb': f.get(('Int', META_GB), self.settings['gb']),
               'always_gb': f.get(('Int', META_ALWAYS_GB), self.settings['always_gb'])}
        if not Path(new['folder']).expanduser().is_absolute():
            self.note = 'Char[folder] must be a whole path, or start with ~/'
        elif min(new['days'], new['gb'], new['always_gb']) < 0:
            self.note = 'Int[days], Int[gb] and Int[always-gb] must be 0 (no limit) or more'
        else:
            moved, self.settings, self.note, self.told = new['folder'] != self.settings['folder'], new, '', True
            if moved:
                self.files.clear()
                self.look()
            self.delete_old()
        self.send_state()

    @staticmethod
    def going_on(file: File) -> bool:
        """Whether it is being recorded: not ended, and written to lately."""
        try:
            return file.end is None and time.time() - file.path.stat().st_mtime < QUIET
        except OSError:
            return False                            # someone took it away

    def summary(self, file: File) -> dict:
        return {'camera': file.key[0], 'number': file.key[1], 'start': file.head['start'],
                'cause': file.head['cause'], 'area': file.head['area'],
                'file': f'{file.path.parent.name}/{file.path.name}', 'bytes': file.size,
                'ms': file.end['duration'] if file.end else file.length()}

    def send_state(self, channel: int = 1) -> None:
        files = self.in_order()
        now = [f for f in files if self.going_on(f)]
        last = next((f for f in reversed(files) if f not in now and f.path.exists()), None)
        doc = {'settings': self.settings, 'node': os.environ.get('UMM_NODE', ''), 'recordings': len(files), 'bytes': sum(f.size for f in files),
               'oldest': files[0].head['start'] if files else None, 'deletes': self.told, 'always': self.always(files), 'note': self.note,
               'now': [self.summary(f) for f in now], 'latest': self.summary(last) if last else None}
        self.agent.send(self.mtype, FILES_STATE, [JSON.make_tlv(json.dumps(doc))], channel=channel)


_TESTS = {0: lambda a, b: a == b, 1: lambda a, b: a != b, 2: lambda a, b: a > b, 3: lambda a, b: a < b,
          4: lambda a, b: a >= b, 5: lambda a, b: a <= b, 9: lambda a, b: a < b, 10: lambda a, b: a > b}  # MatchOp


def capability(mtype: int, name: str):
    from umm.capability import make_capability, SubtypeSpec, TLVSpec as T
    return make_capability(
        what='RecordingFiles', instance=name, mtype=mtype,
        description='Keeps the camera recorder\'s recordings as MP4 files, one each, and answers '
                    'the recording viewer\'s questions about them, as the recordings\' database does.',
        subtypes=[
            SubtypeSpec(FILES_SETTINGS, 'Settings', 'Where, and how much to keep.', 'in',
                        response_subtype=FILES_STATE, input_tlvs=[
                            T(8, 'Char', 'The folder.', required=False, meta=META_FOLDER,
                              default=DEFAULTS['folder']),
                            T(2, 'Int', 'Days to keep them (0: no limit).', required=False, meta=META_DAYS,
                              default='7', minimum=0),
                            T(2, 'Int', 'And at most this much (0: no limit).', required=False, unit='GB',
                              meta=META_GB, default='10', minimum=0),
                            T(2, 'Int', 'The same for cameras that are always recorded.', required=False,
                              unit='GB', meta=META_ALWAYS_GB, default='20', minimum=0)]),
            SubtypeSpec(FILES_STATUS, 'FilesStatus', 'Ask what it has.', 'in', response_subtype=FILES_STATE),
            SubtypeSpec(FILES_STATE, 'FilesState', 'What it has.', 'out',
                        output_tlvs=[T(18, 'JSON', 'settings, node (its machine), recordings, bytes, oldest, note; now: '
                                                 'those being recorded; latest: the last one finished.')]),
        ])


def main() -> None:
    p = standard_parser('UMM Recording Files Agent: keeps recordings as MP4 files',
                        default_type=MT_FILES, default_name='RecordingFiles')
    p.add_argument('--quiet', action='store_true', help='don\'t print as it goes')
    args = parse_standard(p)

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name, agent_mtype=args.type)
    apply_permanent(agent, args)
    files = Files(agent, args.type, args.quiet)

    def stop(*_):
        def end():                     # what has come is saved first
            limit = threading.Timer(5, lambda: os._exit(0))
            limit.daemon = True
            limit.start()
            try:
                files.q.join()
                agent.disconnect()
            finally:
                os._exit(0)
        threading.Thread(target=end, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, capability(args.type, args.name))
    for mtype, sub, what in ((MT_RECORDER, RECORDING, files.on_recording),
                             (MT_RECORDER, RECORDED, files.on_recorded),
                             (MT_DATABASE, db.ST_QUERY, files.on_query),
                             (args.type, FILES_SETTINGS, files.on_settings)):
        agent.register(mtype=mtype, subtype=sub, callback=lambda m, what=what: files.put(what, m))
    hear_video(agent, MT_RECORDER, REC_SEGMENT, lambda m: files.put(files.on_segment, m))
    agent.register_request(args.type, FILES_STATUS, lambda m: files.put(
        lambda q: files.send_state(reply_channel(q, 1)), m))
    print(f"[FILES] {args.name} (mtype {args.type}): {len(files.files)} recordings in {files.folder}", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
