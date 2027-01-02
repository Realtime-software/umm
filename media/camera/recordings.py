"""
media/camera/recordings.py
==========================
For the recording viewer: what the camera recorder has recorded, read back with
Query messages (to 5515) from whoever keeps it, and the web page that shows and
plays it (recordings.html).

Whoever keeps it: the files agent (files.py), the database agent with
camera_database.conf, or any number of them, here and on other machines.  Each
answers every question, and it does not matter how many do:

    playing     the first answer that has the video is enough: every one of
                them has the same bytes, numbered by the recorder
    not there   "I have not got it" is no answer while another may have it: it
                is missing only when none of them has it, so what one missed is
                filled in from another
    the list    all the answers together; what two of them have appears once.
                It is asked for whole once, and then only its newest, when the
                recorder has said that one began or ended, or a minute has gone

A recording is fetched a few Segments at a time, as the page needs them.  Its
times are moved to start at 0 (mp4_shift), so it plays as a file would.

One that is encrypted is given to the page as it is, and the page unlocks it
(unlock.js): the password, and what it unlocks, never come here.
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
from pathlib import Path

from umm.core.meta import INT_META_INDEX, UTIME_META_START
from umm.modules import database as db
from umm.types._base import MatchOp
from umm.types.builtin import BoolType
from media.camera.locked import is_locked
from media.camera.common import (
    fields, INT, CHAR, MT_DATABASE, MT_FILES, FILES_STATUS, FILES_STATE, MT_RECORDER, RECORDING, RECORDED, META_DURATION, META_WIDTH, META_HEIGHT, META_MIME, META_INIT,
    META_VIDEO, META_AREA, META_POSITION, META_KB, META_ENCRYPTED, mp4_time, mp4_shift)
from media.radio.common import META_CAUSE, META_WHY, META_NUMBER

BOOL = BoolType()
ANSWER_IN = 10.0       # seconds to wait for a first answer
OTHERS_IN = 2.0        # and then for the others heard from before, since they last sent anything
NEW_IN = 0.5           # and, for the list, for any not heard from before
LISTED = 1000          # recordings on the page, the newest
NEWEST = 10            # of them, asked for once the rest are known
LOOK_AGAIN = 60.0      # seconds the list is good for, unless one begins or ends
ALL_AGAIN = 600.0      # and until all of it is asked for: some may have been deleted
PART = 5               # Segments fetched at a time
GAP = 250              # ms between two Segments that still follow each other
STILLS = 60            # pictures for the page that are kept
PAGE_FILE = Path(__file__).with_name('recordings.html')


class NotThere(Exception):
    """Nobody answered, or nobody has it."""


def position(f: dict) -> int:
    return f.get(('Int', META_POSITION), 0)


def ends_at(f: dict) -> int:
    return position(f) + f.get(('Int', META_DURATION), 0)


class Recordings:
    def __init__(self, agent) -> None:
        self.agent = agent
        self.cond = threading.Condition()
        self.waiting = {}              # request -> {saver: its answer}
        self.savers = set()            # those that have answered, by where they are attached
        self.open = {}                 # key -> what is known of a recording being played
        self.stills = {}               # key -> a second of it, for its picture
        self.listing = threading.Lock()
        self.known = {}                # saver -> the list as it has it: see gather()
        self.changed = set()           # (key, whether it has ended) since it was asked for
        self.asked_at = self.all_at = 0.0
        self.kept_by = {}              # files agent -> its settings, and what it deletes
        self.kept_asked = 0.0

    def listen(self) -> None:
        for sub in (db.ST_ROW, db.ST_QUERY_DONE, db.ST_FAILED):
            self.agent.register(mtype=MT_DATABASE, subtype=sub, callback=self.on_answer)
        for sub in (RECORDING, RECORDED):
            self.agent.register(mtype=MT_RECORDER, subtype=sub, callback=self.on_change)
        self.agent.register(mtype=MT_FILES, subtype=FILES_STATE, callback=self.on_files)

    # ── how long they are kept, for the page to say ───────────────────────────

    def on_files(self, msg) -> None:
        try:
            doc = json.loads(fields(msg).get(('JSON', 0)) or '{}')
            known = {k: int(doc['settings'].get(k) or 0) for k in ('days', 'gb', 'always_gb')}
            known.update(node=str(doc.get('node') or ''), deletes=bool(doc.get('deletes')),
                         always=bool((doc.get('always') or {}).get('recordings')))
        except (ValueError, KeyError, TypeError, AttributeError):
            return
        with self.cond:
            self.kept_by[known['node'] or msg.origin.pack()] = known     # one that restarted is the same one
            self.cond.notify_all()

    def kept(self, wait: float = 1.0) -> dict:
        """{days, gb, always_gb (0: no limit), always: there are some}, or {} when
        no files agent says.  This machine's, when it has one; otherwise, of
        several, the one that keeps them for the shortest time."""
        with self.cond:
            if not self.kept_by:
                now = time.monotonic()
                if self.kept_asked and now - self.kept_asked < LOOK_AGAIN:
                    return {}
                self.kept_asked = now
                self.agent.send(MT_FILES, FILES_STATUS, [], channel=1)
                self.cond.wait_for(lambda: self.kept_by, wait)
            node = os.environ.get('UMM_NODE', '')
            some = list(self.kept_by.values())
            some = [k for k in some if node and k['node'] == node] or some
            if not some:
                return {}
            least = min(some, key=lambda k: (not k['deletes'], k['days'] or 1e9, k['gb'] or 1e9))
            limit = lambda k: least[k] if least['deletes'] else 0
            return {'days': limit('days'), 'gb': limit('gb'), 'always_gb': limit('always_gb'), 'always': least['always']}

    # ── asking ────────────────────────────────────────────────────────────────

    def on_answer(self, msg) -> None:
        f, saver = fields(msg), msg.origin.pack()
        with self.cond:
            answers = self.waiting.get(f.get(('Int', db.META_REQUEST)))
            if answers is None:
                return                 # another's
            a = answers.setdefault(saver, {'rows': [], 'why': '', 'done': False})
            a['heard'] = time.monotonic()
            if msg.subtype == db.ST_ROW:
                a['rows'].append(f)
            else:
                a['why'], a['done'] = f.get(('Char', db.META_TEXT), ''), True
                self.savers.add(saver)
                self.cond.notify_all()

    def put(self, table: str, *tests, limit: int = 1, newest: bool = False) -> int:
        """Ask, and go on: take() has the answers."""
        request = random.randint(1, 0x7fffffff)
        with self.cond:
            self.waiting[request] = {}
        self.agent.send(MT_DATABASE, db.ST_QUERY, [
            CHAR.make_tlv(table, meta=db.META_TABLE), INT.make_tlv(limit, meta=db.META_LIMIT),
            BOOL.make_tlv(newest, meta=db.META_NEWEST),
            INT.make_tlv(request, meta=db.META_REQUEST), *tests], channel=1)
        return request

    def take(self, request: int, enough=None, look: bool = False) -> dict:
        """{saver: its rows}.  Waits for them all, but no longer than until one's
        rows are enough(rows); look waits for savers not heard from before too."""
        asked = time.monotonic()
        with self.cond:
            try:
                while True:
                    answers, now = self.waiting[request], time.monotonic()
                    done = {s: a for s, a in answers.items() if a['done']}
                    good = {s: a['rows'] for s, a in done.items() if not a['why']}
                    if enough and any(enough(rows) for rows in good.values()):
                        return good
                    if not done:
                        until = asked + ANSWER_IN
                        if any('heard' in a for a in answers.values()):
                            until = max(a['heard'] for a in answers.values()) + ANSWER_IN
                        if now >= until:
                            raise NotThere(
                                'Nobody who keeps recordings is answering: start recording-files '
                                '(group recording), or the bridge if it is on another machine.')
                    else:
                        first = min(a['heard'] for a in done.values())
                        until = first + NEW_IN if look or len(good) < len(done) else first
                        for s in self.savers - set(done):
                            heard = max(first, answers.get(s, {}).get('heard', 0))
                            if now >= heard + OTHERS_IN:
                                self.savers.discard(s)       # it has gone, until it answers again
                            else:
                                until = max(until, heard + OTHERS_IN)
                        if now >= until:
                            if not good:
                                raise NotThere('It could not be read: '
                                               + '; '.join(sorted({a['why'] for a in done.values()})))
                            return good
                    self.cond.wait(until - now)
            finally:
                self.waiting.pop(request, None)

    def ask(self, table: str, *tests, limit: int = 1, newest: bool = False, enough=None) -> dict:
        return self.take(self.put(table, *tests, limit=limit, newest=newest), enough)

    def segments(self, key: str, after: int, start: int, limit: int = PART) -> list:
        """The next Segments that go on past start (ms), from whoever has them,
        up to the next gap; their positions are beyond after."""
        def wanted(rows):
            return [f for f in rows if ends_at(f) > start + 50]

        def enough(rows):
            rows = wanted(rows)
            return bool(rows) and position(rows[0]) <= start + GAP
        found = [r for r in map(wanted, self.ask(
            'segments', *self.of(key), INT.make_subscription_tlv(after, MatchOp.GT, meta=META_POSITION),
            limit=limit, enough=enough).values()) if r]
        if not found:
            return []
        rows = min(found, key=lambda r: (position(r[0]), -len(r)))
        for i in range(1, len(rows)):
            if position(rows[i]) > ends_at(rows[i - 1]) + GAP:
                return rows[:i]                    # another may have what is missing here
        return rows

    # ── the list ──────────────────────────────────────────────────────────────

    @staticmethod
    def key(f: dict) -> str:
        return f"{f.get(('Int', INT_META_INDEX))}-{f.get(('Int', META_NUMBER))}"

    @staticmethod
    def of(key: str) -> list:
        """The tests that pick out one recording."""
        camera, _, number = key.partition('-')
        return [INT.make_tlv(int(camera), meta=INT_META_INDEX),
                INT.make_tlv(int(number), meta=META_NUMBER)]

    def on_change(self, msg) -> None:
        with self.cond:
            self.changed.add((self.key(fields(msg)), msg.subtype == RECORDED))

    def list(self, known: bool = False) -> list:
        """The recordings whose video has not all been deleted, newest first.
        known: for a page that asks again and again, with only what is new
        asked of whoever keeps them."""
        with self.listing:
            with self.cond:
                changed, self.changed = self.changed, set()
            now = time.monotonic()
            try:
                if not (known and self.known and now - self.all_at < ALL_AGAIN):
                    self.whole_list()
                elif changed or now - self.asked_at >= LOOK_AGAIN:
                    self.add_newest(changed)
            except NotThere:
                self.known = {}
                raise
            return self.together()

    def whole_list(self) -> None:
        self.known = self.gather(LISTED)
        self.asked_at = self.all_at = time.monotonic()

    def add_newest(self, changed: set) -> None:
        got = self.gather(NEWEST)
        for saver, (_, begun, ends) in got.items():
            was = self.known.get(saver)
            if was is None or (len(begun) >= NEWEST and not begun.keys() & was[1].keys()):
                return self.whole_list()           # a new saver, or there are some between
        for saver, (since, begun, ends) in got.items():
            was = self.known[saver]
            got[saver] = (since, {**was[1], **begun}, {**was[2], **ends})
        for key, ended in changed:                 # a long one ends among older ones
            if not any(key in saver[2 if ended else 1] for saver in got.values()):
                return self.whole_list()
        self.known, self.asked_at = got, time.monotonic()

    def gather(self, limit: int) -> dict:
        """{saver: (its oldest Segment or None, {key: recording}, {key: its end})}"""
        asked = [self.put('segments'), self.put('finished', limit=limit, newest=True),
                 self.put('recordings', limit=limit, newest=True)]
        try:
            oldest, finished, begun = (self.take(r, look=True) for r in asked)
        finally:
            with self.cond:
                for r in asked:
                    self.waiting.pop(r, None)
        by_key = lambda rows: {self.key(f): f for f in rows}
        return {saver: ((oldest.get(saver) or [None])[0], by_key(rows), by_key(finished.get(saver, ())))
                for saver, rows in begun.items()}

    def together(self) -> list:
        out = {}
        for first, begun, ends in self.known.values():
            if first is None:
                continue                           # it has no video at all
            since = first.get(('UTime', UTIME_META_START), 0)
            for key, f in begun.items():
                start = f.get(('UTime', UTIME_META_START), 0)
                end = ends.get(key)
                ms = end.get(('Int', META_DURATION), 0) if end else 0
                if start + ms / 1000 < since:
                    continue
                x = {'key': key, 'camera': f.get(('Int', INT_META_INDEX)), 'start': start,
                     'cause': f.get(('Char', META_CAUSE), ''), 'area': f.get(('Char', META_AREA), ''),
                     'ms': ms if end else None,
                     'kb': end.get(('Int', META_KB)) if end else None,
                     'why': end.get(('Char', META_WHY), '') if end else '',
                     'encrypted': bool(f.get(('Bool', META_ENCRYPTED)))}
                if key in out:                     # the one that knows more, or has more of it
                    encrypted = x['encrypted'] or out[key]['encrypted']
                    x = max(out[key], x, key=lambda x: (x['why'] not in ('', 'lost'), x['ms'] or 0, x['cause'] != ''))
                    x['encrypted'] = encrypted
                out[key] = x
        return sorted(out.values(), key=lambda x: (-x['start'], x['key']))[:LISTED]

    # ── one of them ───────────────────────────────────────────────────────────

    def opened(self, key: str) -> dict:
        with self.cond:
            known = self.open.get(key)
        if known:
            return known
        found = [r[0] for r in self.ask('segments', *self.of(key), enough=lambda r: r and not position(r[0])
                                        ).values() if r]
        if not found:
            raise NotThere('That recording has been deleted: it was among the oldest.')
        f = min(found, key=position)
        init, video, first = f[('Raw', META_INIT)], f[('Raw', META_VIDEO)], position(f)
        locked = is_locked(init)
        known = {'init': init, 'encrypted': locked, 'mime': f.get(('Char', META_MIME), ''), 'first': first,
                 'width': f.get(('Int', META_WIDTH), 0), 'height': f.get(('Int', META_HEIGHT), 0),
                 'start': f.get(('UTime', UTIME_META_START), 0) - first / 1000,
                 'segment': f.get(('Int', META_DURATION), 1000),
                 'zero': 0.0 if locked else mp4_time(init, video) - first / 1000}    # its 0 on the camera's clock
        with self.cond:
            while len(self.open) > 50:
                self.open.pop(next(iter(self.open)))
            self.open[key] = known
        return known

    def info(self, key: str) -> dict:
        with self.cond:
            self.open.pop(key, None)           # its start may have been deleted since
        known = self.opened(key)
        last = [ends_at(r[-1]) for r in self.ask('segments', *self.of(key), newest=True).values() if r]
        return {**{k: known[k] for k in ('mime', 'width', 'height', 'first', 'start', 'encrypted')},
                'length': max(last, default=known['first']), 'name': self.file_name(key)}

    def part(self, key: str, start: int) -> tuple:
        """A few Segments from the one that is showing at start (ms), or, over a
        gap, from the next there is; b'' at the end.  And where they end (ms)."""
        known = self.opened(key)
        rows = self.segments(key, int(start - 1.5 * known['segment'] - 50), start)
        return (b''.join(self.moved(known, f[('Raw', META_VIDEO)], known['zero']) for f in rows),
                ends_at(rows[-1]) if rows else start)

    @staticmethod
    def moved(known: dict, video: bytes, seconds: float) -> bytes:
        return video if known['encrypted'] else mp4_shift(known['init'], video, seconds)

    def still(self, key: str, at: int) -> bytes:
        """An MP4 of the Segment at a time (ms), for the recording's picture."""
        with self.cond:
            if (key, at) in self.stills:
                return self.stills[key, at]
        known = self.opened(key)
        rows = self.segments(key, int(at - 1.5 * known['segment'] - 50), at, limit=2)
        if not rows:
            raise NotThere('There is no picture there.')
        video = rows[0][('Raw', META_VIDEO)]
        made = known['init'] + self.moved(known, video, mp4_time(known['init'], video))
        with self.cond:
            while len(self.stills) >= STILLS:
                self.stills.pop(next(iter(self.stills)))
            self.stills[key, at] = made
        return made

    def whole(self, key: str):
        """The recording as an MP4 file, piece by piece."""
        known = self.opened(key)
        if known['encrypted']:
            raise NotThere('That recording is encrypted: save it from the Recording Viewer\'s page, '
                           'which unlocks it.')
        yield known['init']
        zero, after, end = known['zero'] + known['first'] / 1000, -1, known['first']
        while True:
            rows = self.segments(key, after, end - 50)
            for f in rows:
                after, end = position(f), ends_at(f)
                yield mp4_shift(known['init'], f[('Raw', META_VIDEO)], zero)
            if not rows:
                return

    def file_name(self, key: str) -> str:
        return (f"camera{key.partition('-')[0]}-"
                + time.strftime('%Y-%m-%d-%H%M%S', time.localtime(self.opened(key)['start'])) + '.mp4')


PAGE = PAGE_FILE.read_text(encoding='utf-8')
