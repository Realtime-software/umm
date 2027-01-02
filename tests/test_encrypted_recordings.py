"""
tests/test_encrypted_recordings.py
==================================
Encrypted recordings (media/camera/locked.py, encryption.py): the encryption
against its published answers, the key, what is saved and what never is, and a
whole recording encrypted on the way to its file and unlocked again, here as a
browser does it (media/camera/unlock.js).

    python3 -m unittest tests.test_encrypted_recordings -v
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import test_camera_recorder as S  # noqa: E402
import umm_ctl  # noqa: E402
from router_procs import wait_until  # noqa: E402
from media.camera import common as C  # noqa: E402
from media.camera import encryption as E  # noqa: E402
from media.camera import files as F  # noqa: E402
from media.camera import locked as L  # noqa: E402
from media.camera import recorder as R  # noqa: E402
from media.camera import recordings as P  # noqa: E402
from media.camera import surveillance  # noqa: E402
from media.camera.common import fields  # noqa: E402

# a key for these tests only
P1 = int(
    'ded470ed3e87c789804bc6fe51322cf54d83762e9eb016ed36bda11e25e2074548694122c8c76e9bce54e63caf618361'
    '07749c22c960490a1211d921ed7b54a32ecff03470ea31fc92cf33dba3837a4f095e7e7da61f409b93291a5fff4b0252'
    '4afcbba7935cf49f2a74b305eb1de250f4b6f94173c50ee76475348f9e72f70bcb2ec4d5e13f95c3a1b38a00d3de39c7'
    '8e00be5d789eb1b59d906591571f759057d2013b08a550b220637f67ffb4575f05ebe7bb1ceba9d912a9c8d6da796605', 16)
P2 = int(
    'd4ab686a6e0f7912e397d48f0ea9804f9d00088d8a2ec059132e730c4000fb4972f67772e3f272cea70fd68c8fce2f4a'
    'cceb56e0742a64b74f06b2d61500301857ba36f5acfde771be51f4a9642206fa13b1a3879a90f75f3da2c4eb1885f8e2'
    'f5ec9c3a439c40ee11b042a4861b9550c3e889f39347af4ab8547f9f8da2075b7d21fc7b97588c0f7b416cf77dff2e9b'
    '909a8ec77b259d73066c9b47161c4e4bcb9592538c2569c404bc7c243fb4ed399c65abb93b2f6404217c22dbf53e92ef', 16)
N = P1 * P2
D = pow(L.EXPONENT, -1, (P1 - 1) * (P2 - 1)) if sys.version_info >= (3, 8) else None


def key_doc(on=True) -> dict:
    n = N.to_bytes(384, 'big')
    way = lambda w: {'for': w, 'salt': base64.b64encode(bytes(16)).decode(), 'rounds': 600000,
                     'iv': base64.b64encode(bytes(12)).decode(), 'key': base64.b64encode(bytes(1800)).decode()}
    return {'on': on, 'id': hashlib.sha256(n).hexdigest()[:16], 'n': base64.b64encode(n).decode(),
            'made': 1_800_000_000, 'node': 'here', 'ways': [way('password'), way('recovery')]}


def unlock(box: bytes) -> tuple:
    """(what, camera, number, position, the piece), or ValueError."""
    size, name = struct.unpack('!I4s', box[:8])
    assert size == len(box) and name == L.NAME
    body, tag = box[8:-32], box[-32:]
    n = struct.calcsize(L.HEADER)
    _v, what, camera, number, position, _id = struct.unpack(L.HEADER, body[:n])
    size, = struct.unpack('!H', body[n:n + 2])
    wrapped, at = body[n + 2:n + 2 + size], n + 2 + size
    plain = pow(int.from_bytes(wrapped, 'big'), D, N).to_bytes(384, 'big')
    seed = L._xor(plain[1:33], L._mask(plain[33:], 32))
    block = L._xor(plain[33:], L._mask(seed, 351))
    assert plain[0] == 0 and block[:32] == hashlib.sha256(b'').digest()
    own = block[32:].lstrip(b'\0')[1:]
    if not hmac.compare_digest(tag, hmac.new(hmac.new(own, b'check', 'sha256').digest(), body, 'sha256').digest()):
        raise ValueError('changed')
    counter, (m,) = body[at:at + 16], struct.unpack('!I', body[at + 16:at + 20])
    return what, camera, number, position, L.ctr(hmac.new(own, b'encrypt', 'sha256').digest(), counter,
                                                 body[at + 20 + m:])


class WithKey(unittest.TestCase):
    """A key file of its own, never the one in keys/."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'recordings.json'
        was = os.environ.get('UMM_RECORDING_KEY')
        os.environ['UMM_RECORDING_KEY'] = str(self.path)
        self.addCleanup(lambda: os.environ.__setitem__('UMM_RECORDING_KEY', was) if was
                        else os.environ.pop('UMM_RECORDING_KEY'))
        super().setUp()


class LockTest(unittest.TestCase):

    def test_published_answers(self):
        # NIST SP 800-38A, F.5.5
        key = bytes.fromhex('603deb1015ca71be2b73aef0857d77811f352c073b6108d72d9810a30914dff4')
        counter = bytes.fromhex('f0f1f2f3f4f5f6f7f8f9fafbfcfdfeff')
        plain = bytes.fromhex('6bc1bee22e409f96e93d7e117393172aae2d8a571e03ac9c9eb76fac45af8e51')
        self.assertEqual(L.ctr(key, counter, plain).hex(),
                         '601ec313775789a5b7a7f504bbf3d228f443e3ca4d62b59aca84e990cacaf5c5')
        for n in (0, 1, 15, 16, 17, 100_001):
            data = os.urandom(n)
            there = L.ctr(key, bytes(16), data)
            self.assertEqual((len(there), L.ctr(key, bytes(16), there)), (n, data))

    def test_what_is_locked_comes_back(self):
        lock = L.Lock(key_doc(), 3, 1_800_000_000_123)
        for what, position, data in ((L.INIT, 0, b'start'), (L.VIDEO, 2500, os.urandom(70_001)), (L.VIDEO, 3500, b'')):
            box = lock.box(what, position, data)
            self.assertTrue(L.is_locked(box))
            self.assertEqual(unlock(box), (what, 3, 1_800_000_000_123, position, data))
            self.assertTrue(len(data) < 8 or data not in box)
        for at in (9, 20, 30, 450, len(box) - 1):
            changed = bytearray(box)
            changed[at] ^= 1
            with self.assertRaises((ValueError, AssertionError)):
                unlock(bytes(changed))

    def test_the_same_twice_is_never_the_same(self):
        lock = L.Lock(key_doc(), 1, 2)
        self.assertNotEqual(lock.box(L.VIDEO, 0, bytes(100))[-132:], lock.box(L.VIDEO, 0, bytes(100))[-132:])
        self.assertNotEqual(lock.locked, L.Lock(key_doc(), 1, 2).locked)

    def test_the_start_has_what_opens_it_without_the_key_file(self):
        box = L.Lock(key_doc(), 1, 2).box(L.INIT, 0, b'x')
        self.assertIn(b'"for":"recovery"', box)
        self.assertNotIn(b'"on"', box)
        self.assertNotIn(b'ways', L.Lock(key_doc(), 1, 2).box(L.VIDEO, 0, b'x'))

    def test_the_page_that_opens_them_is_one_file(self):
        page = L.opener()
        self.assertIn('const UMMLock', page)
        self.assertNotIn('src="', page.split('<script>')[0])
        self.assertNotIn('http', page)


class KeyTest(WithKey):

    def test_kept_private_and_turned_on_and_off(self):
        self.assertIsNone(L.load())
        self.assertFalse(L.Watch().on)
        with self.assertRaisesRegex(ValueError, 'no key'):
            L.turn(True)
        L.save({**key_doc(False), 'password': 'never kept'})
        self.assertNotIn('never kept', self.path.read_text())
        if os.name == 'posix':
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        watch = L.Watch()
        self.assertFalse(watch.on)
        L.turn(True)
        self.assertTrue(watch.on)

    def test_one_that_cannot_be_read_is_on(self):
        """Better nothing saved, and told, than saved unencrypted."""
        self.path.write_text('{"on": false')
        w = L.Watch()
        self.assertTrue(w.on)
        self.assertIn('recordings.json', w.wrong)

    def test_what_is_not_a_key(self):
        good = key_doc()
        for wrong in ({}, [], {**good, 'n': 'AAAA'}, {**good, 'id': '0' * 16}, {**good, 'ways': good['ways'][:1]},
                      {**good, 'ways': [{**w, 'rounds': 10} for w in good['ways']]}, {**good, 'made': None}):
            with self.assertRaises(ValueError):
                L.save(wrong)
        self.assertFalse(self.path.exists())

    def test_the_one_it_replaces_is_kept(self):
        old = key_doc()
        L.save(old)
        n = (N + 2).to_bytes(384, 'big')
        new = {**old, 'n': base64.b64encode(n).decode(), 'id': hashlib.sha256(n).hexdigest()[:16]}
        L.save(new)
        self.assertEqual(L.load()['id'], new['id'])
        self.assertEqual(json.loads(self.path.with_name(f"recordings-{old['id']}.json").read_text())['id'], old['id'])


class RecorderTest(WithKey, S.RecorderTest):
    """The recorder gives its Segments to the encryption agent, and to nobody else."""

    def setUp(self):
        super().setUp()

    def only(self):
        return len(self.sent(C.REC_SEGMENT)), len(self.sent(C.TO_ENCRYPT))

    def test_never_both(self):
        L.save(key_doc(True))
        self.segment(n=6)
        self.tell('CameraRecorder,Record Int[index] 1 Int[pre] 2')
        self.segment(n=3)
        plain, secret = self.only()
        self.assertEqual(plain, 0)
        self.assertGreater(secret, 4)
        self.assertTrue(self.rec.encrypted)

    def test_changed_while_recording_is_another_recording(self):
        L.save(key_doc(False))
        self.segment(n=6)
        self.tell('CameraRecorder,Record Int[index] 1 Int[pre] 0')
        self.segment(n=2)
        plain = self.only()[0]
        L.turn(True)
        self.segment(n=3)
        self.assertEqual(self.only(), (plain, 3))
        number = lambda sub: {f[('Int', S.META_NUMBER)] for f in self.sent(sub)}
        self.assertFalse(number(C.REC_SEGMENT) & number(C.TO_ENCRYPT))
        self.assertEqual([f[('Char', S.META_WHY)] for f in self.sent(C.RECORDED)], ['changed'])

    def test_a_message_cannot_turn_it_off(self):
        L.save(key_doc(True))
        self.tell('CameraRecorder,Settings Bool[encrypted] false')
        self.assertTrue(self.rec.encrypted)


for name in dir(S.RecorderTest):               # those are run where they belong
    if name.startswith('test_'):
        setattr(RecorderTest, name, None)


class AgentTest(WithKey):

    def setUp(self):
        super().setUp()
        self.agent = S.FakeAgent()
        self.enc = E.Encryption(self.agent, C.MT_ENCRYPTION, quiet=True)

    def piece(self, position=0, number=7, t=100.0):
        self.enc.on_segment(S.msg([
            S.INT.make_tlv(1, meta=C.INT_META_INDEX), S.INT.make_tlv(number, meta=S.META_NUMBER),
            S.INT.make_tlv(position, meta=C.META_POSITION), S.INT.make_tlv(1000, meta=C.META_DURATION),
            C.RAW.make_tlv(S.init_of(), meta=C.META_INIT),
            C.RAW.make_tlv(S.fragment(t + position / 1000), meta=C.META_VIDEO)]))

    def sent(self, mtype, subtype):
        self.enc.outbox.flush()
        return [f for m, s, f in self.agent.sent if (m, s) == (mtype, subtype)]

    def test_what_it_sends_unlocks_to_a_recording_from_0(self):
        L.save(key_doc())
        for position in (0, 1000, 2000):
            self.piece(position)
        got = self.sent(C.MT_RECORDER, C.REC_SEGMENT)
        self.assertEqual([unlock(f[('Raw', C.META_VIDEO)]) for f in got],
                         [(b'V', 1, 7, p, S.fragment(p / 1000)) for p in (0, 1000, 2000)])
        self.assertEqual(unlock(got[0][('Raw', C.META_INIT)])[4], S.init_of())
        self.assertFalse(self.sent(C.MT_ENCRYPTION, C.ENC_STATE))

    def test_without_a_key_it_sends_none_and_says_so(self):
        for text in (None, 'not a key'):
            if text:
                self.path.write_text(text)
            self.piece()
            self.assertFalse(self.sent(C.MT_RECORDER, C.REC_SEGMENT))
            self.assertIn('not saved', json.loads(self.sent(C.MT_ENCRYPTION, C.ENC_STATE)[-1][('JSON', 0)])['note'])
            self.assertEqual(len(self.sent(C.MT_DATABASE, S.db.ST_RECORD_ERROR)), 2 if text else 1)

    def test_a_recording_keeps_the_key_it_began_with(self):
        L.save(key_doc())
        self.piece()
        self.path.unlink()
        self.piece(1000)
        self.assertEqual(len(self.sent(C.MT_RECORDER, C.REC_SEGMENT)), 2)


class FilesTest(S.FilesTest):
    """An encrypted recording's file."""

    def locked(self, number=5, pieces=3, end=True):
        lock, files = L.Lock(key_doc(), 1, number), self.files
        about = [S.INT.make_tlv(1, meta=C.INT_META_INDEX), S.INT.make_tlv(number, meta=S.META_NUMBER)]
        self.about = about
        files.on_recording(self.message(C.RECORDING, about + [C.UTIME.make_tlv(S.T0, meta=C.UTIME_META_START)]))
        self.parts = [lock.box(L.VIDEO, i * 1000, S.fragment(i, os.urandom(500))) for i in range(pieces + 1)]
        self.start = lock.box(L.INIT, 0, S.init_of())
        for i in range(pieces):
            self.piece(i)
        if end:
            self.finish()
        return files.files[1, number].path

    def piece(self, i):
        self.files.on_segment(self.message(C.REC_SEGMENT, self.about + [
            S.INT.make_tlv(i * 1000, meta=C.META_POSITION), S.INT.make_tlv(1000, meta=C.META_DURATION),
            C.UTIME.make_tlv(S.T0 + i, meta=C.UTIME_META_START),
            C.RAW.make_tlv(self.start, meta=C.META_INIT), C.RAW.make_tlv(self.parts[i], meta=C.META_VIDEO)]))

    def finish(self):
        self.files.on_recorded(self.message(C.RECORDED, self.about + [
            S.INT.make_tlv(3000, meta=C.META_DURATION), S.CHAR.make_tlv('stop', meta=S.META_WHY)]))

    def test_kept_as_it_came(self):
        path = self.locked()
        self.assertEqual(path.suffix, '.ummv')
        self.assertEqual((self.folder / L.OPENER).read_text(encoding='utf-8'), L.opener())
        again = self.another()
        file = again.files[1, 5]
        self.assertTrue(file.encrypted)
        self.assertEqual(file.init(), self.start)
        self.assertEqual([file.video(p) for p in file.look()], self.parts[:3])
        self.assertNotIn(b'moof', path.read_bytes())

    def test_the_last_piece_may_come_after_the_end(self):
        path = self.locked()
        self.piece(3)
        file = self.another().files[1, 5]
        self.assertEqual((len(file.look()), file.end['why'], file.path), (4, 'stop', path))

    def test_never_part_of_one_unencrypted(self):
        self.locked(end=False)
        self.parts[3] = S.fragment(3)
        self.piece(3)
        self.assertIn('encrypted or it is not', self.files.note)
        self.assertEqual(len(self.files.files[1, 5].look()), 3)

    def test_the_oldest_are_deleted_as_any_are(self):
        path = self.locked()
        self.files.settings['days'], self.files.told = 1, True
        os.utime(path, (S.T0, S.T0))
        self.files.files[1, 5].head['start'] = 1000
        self.assertEqual(self.files.delete_old(), 1)
        self.assertFalse(path.exists())


for name in dir(S.FilesTest):
    if name.startswith('test_'):
        setattr(FilesTest, name, None)


class WholeTest(WithKey, S.SavedTest):
    """Through a router and every agent, and back."""
    SAVERS = ('files',)
    test_a_real_one_plays_from_0 = None

    def setUp(self):
        super().setUp()
        L.save(key_doc())
        self.heard = []
        for sub in (C.REC_SEGMENT, C.TO_ENCRYPT):
            self.agent.register(C.MT_RECORDER, sub, lambda m: self.heard.append((m.subtype, fields(m))))
        self.encryption = self.start('media.camera.encryption', '--quiet')
        told = []
        self.agent.register(C.MT_ENCRYPTION, C.ENC_STATE, lambda m: told.append(json.loads(fields(m)[('JSON', 0)])))
        self.assertTrue(wait_until(lambda: self.agent.send(C.MT_ENCRYPTION, C.ENC_STATUS) or told, 10))
        self.assertTrue(told[-1]['on'])

    def test_saved_and_read_back(self):
        init = S.init_of()
        got = self.record([(init, S.fragment(100 + i, os.urandom(50_000))) for i in range(14)])
        self.assertEqual((got['cause'], got['ms'], got['encrypted']), ('sound', 13000, True))
        key = got['key']
        info = self.view.info(key)
        self.assertEqual((info['encrypted'], info['length'], info['name'][-4:]), (True, 13000, '.mp4'))
        self.assertEqual(unlock(self.view.opened(key)['init'])[4], init)
        seen, at = [], 0
        while True:
            data, ends = self.view.part(key, at)
            if not data:
                break
            while data:
                size = int.from_bytes(data[:4], 'big')
                seen.append(unlock(data[:size]))
                data = data[size:]
            at = ends
        self.assertEqual(sorted({p for _, _, _, p, _ in seen}), list(range(0, 13000, 1000)))
        for _, _, _, position, video in seen:
            self.assertEqual(C.mp4_time(init, video), position / 1000)
        with self.assertRaisesRegex(P.NotThere, 'encrypted'):
            next(self.view.whole(key))
        self.assertEqual([p.suffix for p in self.folder.glob('*/*')], ['.ummv'])
        self.assertTrue(all(L.is_locked(f[('Raw', C.META_VIDEO)]) for s, f in self.heard if s == C.REC_SEGMENT))

    def test_if_the_agent_stops_nothing_is_saved_and_it_is_said(self):
        self.encryption.kill()
        self.encryption.wait()
        for i in range(12):
            self.agent.send(C.MT_CAMERA, C.SEGMENT, C.segment_tlvs(
                1, i + 1, S.T0 + i, 1000, 320, 240, 'avc1.64001F', S.init_of(), S.fragment(i)))
            if i == 2:
                self.tell('CameraRecorder,Record Int[index] 1')
        self.assertTrue(wait_until(lambda: any('not being saved' in s['note'] for s in self.states), 15))
        self.assertFalse([s for s, _ in self.heard if s == C.REC_SEGMENT])
        self.assertFalse(list(self.folder.glob('*/*')))


class SurveillanceTest(WithKey):

    def test_the_agent_runs_with_the_rest_only_when_it_is_on(self):
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf')
        names = lambda *a: {x.name for x in umm_ctl._surveillance_agents(cfg, *a)[0]}
        self.assertNotIn(umm_ctl.ENCRYPTION, names([], []))
        L.save(key_doc())
        self.assertIn(umm_ctl.ENCRYPTION, names([], []))
        self.assertIn(umm_ctl.ENCRYPTION, names([], [umm_ctl.ENCRYPTION]))      # or nothing would be saved
        self.assertNotIn(umm_ctl.ENCRYPTION, names(['camera'], []))

    def test_the_other_computer_is_sent_only_what_would_be_saved(self):
        """A ToEncrypt never leaves for it: the encrypted Segment does."""
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf')
        sent = [m.split()[2:5:2] for m in cfg.agents[umm_ctl.OTHER].startup_messages]
        self.assertIn([str(C.MT_RECORDER), str(C.REC_SEGMENT)], sent)
        self.assertNotIn([str(C.MT_RECORDER), str(C.TO_ENCRYPT)], sent)

    def test_what_is_wrong_is_said(self):
        got = {'observer': {'on': True}, 'recorder': {'encrypted': True}, 'files': [{}], 'controls': {1: {}},
               'cameras': {}, 'encryption': {'note': ''}}
        said = lambda **k: ' '.join(surveillance.report({**got, **k}, encrypted=True)['problems'])
        self.assertNotIn('ncrypt', said())
        self.assertIn('without encryption', said(recorder={}))
        self.assertIn('Nothing is being saved', said(encryption=None))
        self.assertIn('no key', said(encryption={'note': 'no key'}))
        self.assertNotIn('ncrypt', ' '.join(surveillance.report({**got, 'encryption': None})['problems']))


del name

if __name__ == '__main__':
    unittest.main()
