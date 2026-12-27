"""
media.camera.surveillance - is it all working?
==============================================
What ``runumm surveillance`` and its status say.  It asks the cameras, the
observer, the recorder, the state machines that start recordings, and
whoever keeps them, and works out what would stop a camera being watched
and recorded.  They may be on any machine on the router: each says so
itself, and one answer from each is enough.

``ask`` talks to them; ``report`` only thinks, so tests can give it answers.
"""

from __future__ import annotations

import json
import threading
import time
from typing import List, Optional

from umm.core.meta import INT_META_INDEX
from media.camera.common import (
    fields, MT_CAMERA, MT_OBSERVER, MT_RECORDER, MT_FILES, CAMERA_STATUS, CAMERA_STATE,
    OBS_STATUS, OBS_STATE, REC_STATUS, REC_STATE, FILES_STATUS, FILES_STATE, META_STATE)

MT_CONTROL = 5516                  # [agent.camera-control]'s; a second one has its own
FSM_STATUS, FSM_STATE = 103, 104
CAUSES = {'both': ('movement', 'sound'), 'movement': ('movement',), 'sound': ('sound',)}


def ask(agent, controls=(MT_CONTROL,), wait: float = 1.5) -> dict:
    """The answers of everything that answers within WAIT seconds."""
    got = {'cameras': {}, 'observer': None, 'recorder': None, 'files': [], 'controls': {}}
    lock = threading.Lock()

    def heard(put):
        def on(msg):
            f = fields(msg)
            try:
                doc = json.loads(f.get(('JSON', 0)) or '{}')
            except ValueError:
                return
            with lock:
                put(msg, f, doc)
        return on

    def camera(msg, f, doc):
        got['cameras'][str(msg.origin)] = {
            'number': f.get(('Int', INT_META_INDEX)), 'state': f.get(('Char', META_STATE)), **doc}

    def control(msg, f, doc):
        doc['state'] = next((v for (kind, _), v in f.items() if kind == 'Char'), '')
        got['controls'][msg.mtype] = doc
    subs = [(MT_CAMERA, CAMERA_STATUS, CAMERA_STATE, camera),
            (MT_OBSERVER, OBS_STATUS, OBS_STATE, lambda m, f, d: got.update(
                observer={'on': f.get(('Char', META_STATE)) != 'off', **d})),
            (MT_RECORDER, REC_STATUS, REC_STATE, lambda m, f, d: got.update(recorder=d)),
            (MT_FILES, FILES_STATUS, FILES_STATE, lambda m, f, d: got.update(files=[d]))]
    subs += [(int(mt), FSM_STATUS, FSM_STATE, control) for mt in sorted(set(controls))]
    regs = [agent.register(mtype=mt, subtype=answer, callback=heard(put))
            for mt, _, answer, put in subs]
    try:
        time.sleep(0.2)
        for mt, question, _, _ in subs:
            agent.send(mt, question, [])
        time.sleep(wait)
    finally:
        for reg in regs:                     # it is asked again and again
            agent.unregister(reg)
    with lock:
        return json.loads(json.dumps(got))


def running(agent, wait: float = 2.0) -> list:
    """Every agent on the router: (name, mtype or None)."""
    from umm.core.messages import Channel, MType, UMMSubType
    from umm.core.tlv import decode_all
    heard, found = threading.Event(), []

    def on(msg):
        if msg.origin.id != 0:
            return
        try:
            doc = json.loads(decode_all(msg.tdata.value)[0].value.rstrip(b'\x00'))
        except Exception:
            return
        found[:] = [(str(a.get('name', '')), a.get('mtype')) for a in doc.get('agents', [])]
        heard.set()
    ch, umm = int(Channel.SERVICE), int(MType.UMM)
    reg = agent.register(umm, int(UMMSubType.LIST_AGENTS_RESPONSE), on, channel=ch)
    try:
        agent.send(umm, int(UMMSubType.LIST_AGENTS), channel=ch)
        heard.wait(wait)
    finally:
        agent.unregister(reg)
    return list(found)


def report(got: dict, on: bool = True, database: bool = False) -> dict:
    """What works and what does not: {'ok', 'cameras': [... each with its
    'problems'], 'problems': [...], 'recordings'}.  DATABASE: a database
    that keeps recordings is running."""
    obs, rec = got.get('observer'), got.get('recorder')
    problems: List[str] = []
    if obs is None:
        problems.append('The Observer does not answer: nothing says when something moves.')
    elif not obs.get('on'):
        problems.append('The Observer is stopped: press Start on its tab.')
    if rec is None:
        problems.append('The CameraRecorder does not answer: nothing can be recorded.')
    if not got.get('files') and not database:
        problems.append('Nothing is keeping the recordings: RecordingFiles does not answer.')
    controls = [c for c in (got.get('controls') or {}).values() if c]
    if not controls:
        problems.append('CameraControl does not answer: nothing starts a recording.')

    cams, numbers = [], {}
    for c in got.get('cameras', {}).values():
        numbers.setdefault(c.get('number'), []).append(c)
    for number, same in sorted(numbers.items(), key=lambda kv: kv[0] or 0):
        for c in same:
            one = _camera(number, c, obs, rec, controls)
            if len(same) > 1:
                one['problems'].insert(0, f'{len(same)} cameras have the number {number}: give one '
                                          'another Camera number on its tab.')
            cams.append(one)
    if not cams:
        problems.append('No camera answers: start one.')
    return {'ok': not problems and all(not c['problems'] for c in cams), 'on': on,
            'cameras': cams, 'problems': problems, 'recordings': (got.get('files') or [None])[0]}


def _camera(number, c: dict, obs: Optional[dict], rec: Optional[dict], controls: list) -> dict:
    s, why, notes = c.get('settings') or {}, [], []
    h264, state = s.get('codec') == 'h264', c.get('state') or 'off'
    sound = bool(s.get('sound')) and h264
    if state != 'on':
        note = str(c.get('note') or '').strip().rstrip('.')
        why.append(('It is off' if state == 'off' else f'It is not running yet ({state})')
                   + (f': {note}.' if note else '.')
                   + (' It is being tried again by itself.' if c.get('again') else ''))
    if not h264:
        why.append("It sends JPEG pictures, which can't be recorded: set it to send as H.264 on its tab.")
    mic = c.get('sound') or {}
    if sound and mic.get('state') == 'failed':
        why.append('Its microphone is not working: choose another on its tab.')
    if state == 'on' and h264:
        if obs is not None and not _in(obs, number, 'live'):
            why.append('The Observer is not receiving its pictures.')
        if rec is not None and not _in(rec, number, None):
            why.append('The CameraRecorder is not receiving its pictures.')
    mine = [k for k in controls if _setting(k, 'camera') == str(number)]
    watched = set()
    if obs is not None:
        own = [w for w in obs.get('watches', []) if w.get('camera') == number]
        for w in obs.get('watches', []):
            if w.get('camera') == number or (w.get('camera') is None
                                             and not any(o['cause'] == w['cause'] for o in own)):
                watched.add(w['cause'])
    if controls and not mine:
        why.append(f'No CameraControl is set to camera {number}, so it is not recorded by itself.')
    elif mine:
        causes = {x for k in mine for x in CAUSES.get(_setting(k, 'cause'), ())}
        can = causes & watched - (set() if sound else {'sound'})
        if not causes:
            why.append('CameraControl is off for it, so it is not recorded by itself.')
        elif obs is not None and not can:
            why.append(f'It is to be recorded for {" or ".join(sorted(causes))}, which the Observer '
                       'cannot report for it.')
        elif 'sound' in causes and not sound:
            notes.append('no sound, so only movement starts a recording')
    recording = any(k.get('state') in ('RECORDING', 'FINISHING') for k in mine) or \
        bool(rec) and any(x.get('camera') == number and x.get('state') == 'recording'
                          for x in rec.get('cameras', []))
    return {'camera': number, 'name': c.get('name') or 'Camera', 'node': c.get('node') or '',
            'state': state, 'codec': s.get('codec'), 'sound': sound, 'width': s.get('width'),
            'fps': c.get('fps'), 'recording': recording, 'problems': why, 'notes': notes}


def _in(who: dict, number, state) -> bool:
    return any(x.get('camera') == number and (x.get('state') == state if state else x.get('live'))
               for x in who.get('cameras', []))


def _setting(control: dict, name: str) -> str:
    return next((str(s.get('value')) for s in control.get('settings', []) if s.get('name') == name), '')


def lines(rep: dict) -> List[tuple]:
    """The report for a terminal: ('ok' | 'bad' | 'info', text)."""
    out = []
    for c in rep['cameras']:
        what = f"Camera {c['camera']} ({c['name']}{' on ' + c['node'] if c['node'] else ''})"
        if c['problems']:
            out += [('bad', f'{what}: {p}') for p in c['problems']]
        else:
            out.append(('ok', f"{what}: on, watched, and recorded when something happens"
                        + (', with sound' if c['sound'] else '')
                        + (' (recording now)' if c['recording'] else '')))
        out += [('info', f'{what}: {n}') for n in c['notes']]
    out += [('bad', p) for p in rep['problems']]
    r = rep.get('recordings')
    if r:
        out.append(('info', f"{r.get('recordings', 0)} recordings kept in {r.get('settings', {}).get('folder', '')} "
                            f"({r.get('bytes', 0) / 1e6:.0f} MB)"))
    return out
