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

from umm.core.messages import Channel
from umm.core.meta import INT_META_INDEX
from media.camera.common import (
    fields, MT_ENCRYPTION, ENC_STATUS, ENC_STATE, MT_CAMERA, MT_OBSERVER, MT_RECORDER, MT_FILES, CAMERA_STATUS, CAMERA_STATE, label_of,
    OBS_STATUS, OBS_STATE, REC_STATUS, REC_STATE, FILES_STATUS, FILES_STATE, META_STATE)

MT_CONTROL = 5516                  # [agent.camera-control]'s; a second one has its own
FSM_STATUS, FSM_STATE = 103, 104
WHEN = {'movement': 'when something moves', 'sound': 'when there is a sound'}


def ask(agent, controls=(MT_CONTROL,), wait: float = 1.5, there=None) -> dict:
    """The answers of everything that answers within WAIT seconds.

    It asks on the SERVICE channel, as it is housekeeping.  One from before
    they listened there is asked again on the app bus: THERE is the mtype of
    every agent on the router, once for each, and says which did not answer."""
    got = {'cameras': {}, 'observer': None, 'recorder': None, 'files': [], 'controls': {}, 'encryption': None}
    lock, answered = threading.Lock(), {}

    def heard(put):
        def on(msg):
            f = fields(msg)
            with lock:
                answered.setdefault(msg.mtype, set()).add(str(msg.origin))
            try:
                doc = json.loads(f.get(('JSON', 0)) or '{}')
            except ValueError:
                return
            with lock:
                put(msg, f, doc)
        return on

    def camera(msg, f, doc):
        got['cameras'][str(msg.origin)] = {
            'id': getattr(msg.origin, 'id', None),
            'number': f.get(('Int', INT_META_INDEX)), 'state': f.get(('Char', META_STATE)), **doc}

    def control(msg, f, doc):
        doc['state'] = next((v for (kind, _), v in f.items() if kind == 'Char'), '')
        doc['mtype'] = msg.mtype
        got['controls'][msg.mtype] = doc
    subs = [(MT_CAMERA, CAMERA_STATUS, CAMERA_STATE, camera),
            (MT_OBSERVER, OBS_STATUS, OBS_STATE, lambda m, f, d: got.update(
                observer={'on': f.get(('Char', META_STATE)) != 'off', **d})),
            (MT_RECORDER, REC_STATUS, REC_STATE, lambda m, f, d: got.update(recorder=d)),
            (MT_FILES, FILES_STATUS, FILES_STATE, lambda m, f, d: got.update(files=[d])),
            (MT_ENCRYPTION, ENC_STATUS, ENC_STATE, lambda m, f, d: got.update(encryption=d))]
    subs += [(int(mt), FSM_STATUS, FSM_STATE, control) for mt in sorted(set(controls))]
    service, app = int(Channel.SERVICE), int(Channel.APP)
    regs = [agent.register(mtype=mt, subtype=answer, callback=heard(put), channel=ch)
            for mt, _, answer, put in subs for ch in (service, app)]
    try:
        time.sleep(0.2)
        for mt, question, _, _ in subs:
            agent.send(mt, question, [], channel=service)
        time.sleep(wait)
        there = list(there or ())
        with lock:
            older = [(mt, q) for mt, q, _, _ in subs if len(answered.get(mt, ())) < there.count(mt)]
        for mt, question in older:
            agent.send(mt, question, [], channel=app)
        if older:
            time.sleep(wait)
    finally:
        for reg in regs:                     # it is asked again and again
            agent.unregister(reg)
    with lock:
        return json.loads(json.dumps(got))


def cameras(agent, wait: float = 1.0) -> list:
    """The cameras on AGENT's router: 'number', 'state', 'node' and so on."""
    got, lock = {}, threading.Lock()

    def on(msg):
        f = fields(msg)
        try:
            doc = json.loads(f.get(('JSON', 0)) or '{}')
        except ValueError:
            doc = {}
        with lock:
            got[str(msg.origin)] = {**doc, 'number': f.get(('Int', INT_META_INDEX)), 'state': f.get(('Char', META_STATE))}
    agent.register(mtype=MT_CAMERA, subtype=CAMERA_STATE, callback=on)
    time.sleep(0.2)
    agent.send(MT_CAMERA, CAMERA_STATUS, [])
    time.sleep(wait)
    with lock:
        return list(got.values())


def bridge(agent, mtype: int, wait: float = 1.0) -> Optional[dict]:
    """What a bridge (umm/modules/bridge.py) says of itself, or None."""
    from umm.core.tlv import decode_all
    heard, got = threading.Event(), {}

    def on(msg):
        try:
            got.update(json.loads(decode_all(msg.tdata.value)[0].value.rstrip(b'\x00')))
            heard.set()
        except Exception:
            pass
    ch = int(Channel.SERVICE)
    reg = agent.register(mtype=mtype, subtype=104, callback=on, channel=ch)
    try:
        agent.send(mtype, 103, [], channel=ch)
        heard.wait(wait)
    finally:
        agent.unregister(reg)
    return got or None


def running(agent, wait: float = 2.0) -> list:
    """Every agent on the router: (name, mtype or None)."""
    from umm.core.messages import MType, UMMSubType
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


def report(got: dict, on: bool = True, database: bool = False, expected=(), encrypted: bool = False) -> dict:
    """What works and what does not: {'ok', 'cameras': [... each with its
    'problems'], 'problems': [...], 'recordings'}.  DATABASE: a database
    that keeps recordings is running.  EXPECTED: the numbers of the cameras
    there should be; one that does not answer is among 'cameras', missing.
    ENCRYPTED: recordings are to be."""
    obs, rec = got.get('observer'), got.get('recorder')
    problems: List[str] = []
    if obs is None:
        problems.append('The Observer does not answer: nothing says when something moves.')
    elif not obs.get('on'):
        problems.append('The Observer is stopped: press Start on its tab.')
    if rec is None:
        problems.append('The CameraRecorder does not answer: nothing can be recorded.')
    if encrypted:
        enc = got.get('encryption')
        if rec is not None and not rec.get('encrypted'):
            problems.append('Recordings are still being saved without encryption: the CameraRecorder that is running '
                            'is from before it was added. Turn surveillance off and on again.')
        elif enc is None:
            problems.append('Nothing is being saved: recordings are to be encrypted, and RecordingEncryption does not answer.')
        elif enc.get('note'):
            problems.append(enc['note'])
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
    for n in sorted(set(expected) - set(numbers)) if on else ():
        cams.append({**_camera(n, {}, None, None, controls), 'state': 'missing', 'no_control': False,
                     'recording': False, 'notes': [],
                     'problems': ['Nothing is heard from it: is its computer on, and UMM running there?']})
    cams.sort(key=lambda c: c['camera'] or 0)
    working = {c['camera'] for c in cams if c['state'] == 'on'}
    for c in cams:
        c['also'] = [x['camera'] for x in cams if x['mode'] == 'with' and x['with'] == c['camera']]
        if c['mode'] == 'with' and c['with'] not in working and c['state'] == 'on':
            c['problems'].append(f"It is recorded when something happens on camera {c['with']}, "
                                 'which is not working.')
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
        why.append(('It is off' if state == 'off' else 'It is not on' if note
                    else f'It is not running yet ({state})')
                   + (f': {note}.' if note else '.')
                   + (' It is being tried again by itself.' if c.get('again') else ''))
    if not h264:
        why.append("It sends JPEG pictures, which can't be recorded: set it to send as H.264 on its tab.")
    mic = c.get('sound') or {}
    if sound and mic.get('state') == 'failed':
        name = str(s.get('mic') or 'default')
        why.append('Its microphone is not working: its tab says why.' if not mic.get('missing') else
                   ('No microphone is connected' if name == 'default' else
                    f'Its microphone, {name}, is not connected')
                   + ': plug it in, or choose another on its tab.')
    if state == 'on' and h264:
        if obs is not None and not _in(obs, number, 'live'):
            why.append('The Observer is not receiving its pictures.')
        if rec is not None and not _in(rec, number, None):
            why.append('The CameraRecorder is not receiving its pictures.')
    mine = [k for k in controls if _setting(k, 'camera') == str(number)]
    # how it is recorded: itself, with (another camera), always or never
    cause = _setting(mine[0], 'cause') if mine else ''
    other = _setting(mine[0], 'with') if mine else ''
    other = int(other) if other.isdigit() and other != str(number) else None
    mode = None if not mine else {'always': 'always', 'off': 'never'}.get(cause, 'with' if other else 'itself')
    source = other if mode == 'with' else number
    watched = set()
    if obs is not None and source not in obs.get('ignored', []):
        own = [w for w in obs.get('watches', []) if w.get('camera') == source]
        for w in obs.get('watches', []):
            if w.get('camera') == source or (w.get('camera') is None
                                             and not any(o['cause'] == w['cause'] for o in own)):
                watched.add(w['cause'])
        watched -= {k.get('cause') for k in obs.get('skipped', []) if k.get('camera') == source}
    if controls and not mine:
        why.append(f'No CameraControl is set to camera {number}, so it is not recorded by itself.')
    elif mine:
        hears = sound or mode == 'with'
        if mode in ('always', 'never') or obs is None:
            pass                             # as was chosen, or not known
        elif not watched:
            why.append(f"The Observer {'does not watch it' if mode == 'itself' else f'does not watch camera {other}'} "
                       'for anything, so it is never recorded.')
        elif watched == {'sound'} and not hears:
            why.append('The Observer watches it only for sound, and it sends none, so it is never recorded.')
        elif 'sound' in watched and not hears:
            notes.append('no sound, so only movement starts a recording')
            watched.discard('sound')
    recording = any(k.get('state') in ('RECORDING', 'FINISHING', 'ALWAYS') for k in mine) or \
        bool(rec) and any(x.get('camera') == number and x.get('state') == 'recording'
                          for x in rec.get('cameras', []))
    return {'camera': number, 'label': label_of(c), 'device': s.get('device') or 'default',
            'devices': c.get('cameras') or [], 'network': c.get('network') or [],
            'name': c.get('name') or 'Camera', 'node': c.get('node') or '',
            'id': c.get('id'), 'control': next((k.get('mtype') for k in mine), None),
            'settings': {s['name']: str(s.get('value')) for s in mine[0].get('settings', [])} if mine else {},
            'mode': mode, 'for': sorted(watched) if mode in ('itself', 'with') else [], 'with': other if mode == 'with' else None,
            'watched': obs is not None and number not in obs.get('ignored', []),
            'no_control': bool(controls) and not mine and h264,
            'state': state, 'codec': s.get('codec'), 'sound': sound, 'width': s.get('width'),
            'fps': c.get('fps'), 'recording': recording, 'problems': why, 'notes': notes}


def _when(c: dict) -> str:
    one = c.get('for') or []
    return WHEN[one[0]] if len(one) == 1 else 'when something happens'


def _in(who: dict, number, state) -> bool:
    return any(x.get('camera') == number and (x.get('state') == state if state else x.get('live'))
               for x in who.get('cameras', []))


def _setting(control: dict, name: str) -> str:
    return next((str(s.get('value')) for s in control.get('settings', []) if s.get('name') == name), '')


def lines(rep: dict) -> List[tuple]:
    """The report for a terminal: ('ok' | 'bad' | 'info', text)."""
    out = []
    for c in rep['cameras']:
        what = f"Camera {c['camera']}{', ' + c['label'] if c.get('label') else ''} ({c['name']}{' on ' + c['node'] if c['node'] else ''})"
        if c['problems']:
            out += [('bad', f'{what}: {p}') for p in c['problems']]
        else:
            out.append(('ok', f"{what}: " + {
                'always': 'on, and always recorded', 'never': 'on, and not recorded, as it is set',
                'with': f"on, and recorded {_when(c)} on camera {c['with']}"}.get(
                    c['mode'], f"on, watched, and recorded {_when(c)}")
                        + (', with sound' if c['sound'] else '')
                        + (' (recording now)' if c['recording'] else '')))
        out += [('info', f'{what}: {n}') for n in c['notes']]
    out += [('bad', p) for p in rep['problems']]
    o = rep.get('other')
    if o and o['connected']:
        n = o['cameras']
        out.append(('ok', f"The other computer ({o['name'] or o['address']}) answers, and its recordings are kept here too"
                          + (f": camera{'s' if len(n) > 1 else ''} {', '.join(map(str, n))}" if n else '')))
    r = rep.get('recordings')
    if r:
        out.append(('info', f"{r.get('recordings', 0)} recordings kept in {r.get('settings', {}).get('folder', '')} "
                            f"({r.get('bytes', 0) / 1e6:.0f} MB)"))
    return out
