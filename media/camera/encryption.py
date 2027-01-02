"""
media/camera/encryption.py
==========================
Recording Encryption Agent - encrypts what the camera recorder records, before
it is saved.

mtype = 5525  (RecordingEncryption)

Receives:
    5514,109 ToEncrypt    a Segment as the recorder made it, which nobody saves
    101  EncryptionStatus       the answer is EncryptionState
Sends:
    5514,108 Segment      the same, with Raw[init] and Raw[video] encrypted:
                          saved by whoever saves any other, here and, over the
                          bridge, on the other computer
    5515,102 RecordError  it could not be encrypted, so it is not saved: why
    102  EncryptionState  JSON: on, id (which key), made, pieces (encrypted
                          since it started), note

While recordings are to be encrypted the recorder sends its Segments only to
this agent.  If it is not running nothing is saved, rather than something that
is not encrypted; runumm starts it again if it ends.

It can lock recordings and not unlock them: see locked.py, which says how they
are encrypted, and where the key is.

    python3 -m media.camera.encryption
"""

from __future__ import annotations

import json
import signal
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent, reply_channel
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.capability import register_capability_handler
from umm.core.meta import INT_META_INDEX, UTIME_META_START
from umm.modules import database as db
from umm.types.builtin import JsonType
from media.camera import locked
from media.camera.common import (
    fields, hear_video, VIDEO_CHANNEL, Outbox, INT, CHAR, RAW, UTIME, MT_RECORDER, MT_DATABASE, MT_ENCRYPTION, REC_SEGMENT, RECORDED,
    TO_ENCRYPT, ENC_STATUS, ENC_STATE, META_DURATION, META_WIDTH, META_HEIGHT, META_MIME, META_INIT, META_VIDEO,
    META_POSITION, mp4_time, mp4_shift)
from media.radio.common import META_NUMBER

JSON = JsonType()
KEPT = 64              # recordings whose own key is remembered: those going on


class Encryption:
    def __init__(self, agent, mtype: int, quiet: bool = False) -> None:
        self.agent, self.mtype, self.quiet = agent, mtype, quiet
        self.key = locked.Watch()
        self.going = {}                # (camera, number) -> (its Lock, its 0 on the camera's clock)
        self.pieces, self.note = 0, ''
        self.outbox = Outbox(agent, self.say)

    def say(self, text: str) -> None:
        if not self.quiet:
            print(f"[ENCRYPTION] {text}", flush=True)

    def lock(self, camera: int, number: int, position: int, init: bytes, video: bytes):
        """A recording keeps the key it began with, whatever is chosen since."""
        known = self.going.get((camera, number))
        if known is None:
            doc = self.key.look()
            if doc is None:
                raise ValueError(self.key.wrong or 'there is no key: choose a password in UMM Surveillance')
            known = locked.Lock(doc, camera, number), mp4_time(init, video) - position / 1000
            while len(self.going) >= KEPT:
                self.going.pop(next(iter(self.going)))
            self.going[camera, number] = known
        return known

    def on_segment(self, msg) -> None:
        f = fields(msg)
        init, video = f.get(('Raw', META_INIT)), f.get(('Raw', META_VIDEO))
        camera, number = f.get(('Int', INT_META_INDEX), 0), f.get(('Int', META_NUMBER), 0)
        position = f.get(('Int', META_POSITION), 0)
        if not init or not video:
            return
        try:
            lock, zero = self.lock(camera, number, position, init, video)
            init, video = (lock.box(locked.INIT, 0, init),
                           lock.box(locked.VIDEO, position, mp4_shift(init, video, zero)))
        except (OSError, ValueError) as exc:
            self.trouble(f'Not encrypted, so not saved: {exc}')
            return
        self.pieces += 1
        self.outbox.send(mtype=MT_RECORDER, subtype=REC_SEGMENT, channel=VIDEO_CHANNEL, tlvs=[
            INT.make_tlv(camera, meta=INT_META_INDEX), INT.make_tlv(number, meta=META_NUMBER),
            INT.make_tlv(position, meta=META_POSITION),
            INT.make_tlv(f.get(('Int', META_DURATION), 0), meta=META_DURATION),
            UTIME.make_tlv(f.get(('UTime', UTIME_META_START), 0.0), meta=UTIME_META_START),
            INT.make_tlv(f.get(('Int', META_WIDTH), 0), meta=META_WIDTH),
            INT.make_tlv(f.get(('Int', META_HEIGHT), 0), meta=META_HEIGHT),
            CHAR.make_tlv(f.get(('Char', META_MIME), ''), meta=META_MIME),
            RAW.make_tlv(init, meta=META_INIT), RAW.make_tlv(video, meta=META_VIDEO)])
        if self.note:
            self.note = ''
            self.send_state()

    def trouble(self, why: str) -> None:
        if why != self.note:
            self.note = why
            print(f"[ENCRYPTION] {why}", flush=True)
            self.send_state()
            self.outbox.send(mtype=MT_DATABASE, subtype=db.ST_RECORD_ERROR, channel=1, tlvs=[
                CHAR.make_tlv('segments'), CHAR.make_tlv(why)])

    def on_recorded(self, msg) -> None:
        f = fields(msg)
        self.going.pop((f.get(('Int', INT_META_INDEX), 0), f.get(('Int', META_NUMBER), 0)), None)

    def send_state(self, channel: int = 1) -> None:
        doc = self.key.look() or {}
        self.outbox.send(mtype=self.mtype, subtype=ENC_STATE, channel=channel, tlvs=[JSON.make_tlv(json.dumps(
            {'on': self.key.on, 'id': doc.get('id', ''), 'made': doc.get('made'), 'pieces': self.pieces,
             'note': self.note or self.key.wrong}))])


def capability(mtype: int, name: str):
    from umm.capability import make_capability, SubtypeSpec, TLVSpec as T
    return make_capability(
        what='RecordingEncryption', instance=name, mtype=mtype,
        description='Encrypts the cameras\' recordings before they are saved. They are unlocked in the '
                    'recording viewer, with the password.',
        subtypes=[
            SubtypeSpec(ENC_STATUS, 'EncryptionStatus', 'Ask what it is doing.', 'in', response_subtype=ENC_STATE),
            SubtypeSpec(ENC_STATE, 'EncryptionState', 'What it is doing.', 'out', output_tlvs=[
                T(18, 'JSON', 'on, id (which key), made, pieces (encrypted since it started), note.')]),
        ])


def main() -> None:
    p = standard_parser('UMM Recording Encryption Agent: encrypts recordings before they are saved',
                        default_type=MT_ENCRYPTION, default_name='RecordingEncryption')
    p.add_argument('--quiet', action='store_true', help='don\'t print as it goes')
    args = parse_standard(p)
    try:
        locked.aes(bytes(32), bytes(16))
    except OSError as exc:
        print(f"[ENCRYPTION] this computer cannot encrypt: {exc}", flush=True)
        sys.exit(1)

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name, agent_mtype=args.type)
    apply_permanent(agent, args)
    enc = Encryption(agent, args.type, args.quiet)

    def stop(*_):
        def end():
            try:
                enc.outbox.flush()
                agent.disconnect()
            finally:
                import os
                os._exit(0)
        threading.Thread(target=end, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, capability(args.type, args.name))
    hear_video(agent, MT_RECORDER, TO_ENCRYPT, enc.on_segment)
    agent.register(mtype=MT_RECORDER, subtype=RECORDED, callback=enc.on_recorded)
    agent.register_request(args.type, ENC_STATUS, lambda m: enc.send_state(reply_channel(m, 1)))
    print(f"[ENCRYPTION] {args.name} (mtype {args.type}): "
          + ('recordings are encrypted' if enc.key.on else 'ready; recordings are not to be encrypted'), flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
