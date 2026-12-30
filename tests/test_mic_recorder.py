"""
tests/test_mic_recorder.py
==========================
The microphone agent's trigger, timer, threshold, pre-record, trim,
re-trigger, Finish and Stop, fed blocks with set levels (no microphone, no
encoder); and the recorder's files, fed AudioChunk and Transcript messages.
"""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import umm_ctl  # noqa: E402
from umm.tools.send import parse_message  # noqa: E402
from umm.core.meta import INT_META_INDEX, UTIME_META_START  # noqa: E402
from media.radio import common as C  # noqa: E402
from media.radio.common import fields, chunk_tlvs, text_tlvs, INT, CHAR, UTIME  # noqa: E402
from media.radio import mic as M  # noqa: E402
from media.camera import camera as K  # noqa: E402

BLOCK_S = M.BLOCK / M.RATE
PCM = bytes(M.BLOCK * 2)


def msg(tlvs) -> SimpleNamespace:
    return SimpleNamespace(tdata=SimpleNamespace(value=b''.join(t.encode() for t in tlvs)),
                           channel=1)


class FakeAgent:
    def __init__(self):
        self.sent, self.regs = [], {}

    def send(self, mtype, subtype, tlvs=None, **kw):
        self.sent.append((mtype, subtype, fields(msg(tlvs or []))))

    def register(self, mtype, subtype, callback, match_tlvs=None, **kw):
        self.regs[len(self.regs) + 1] = (mtype, subtype, callback, match_tlvs)
        return len(self.regs)

    def unregister(self, reg_id):
        self.regs.pop(reg_id, None)


class FakeSource:
    def __init__(self, device, on_block, on_end):
        self.device, self.running = device, False

    def start(self):
        self.running = True

    def stop(self):
        self.running = False


class FakeEncoder:
    """A 'frame' per block: its bytes are the block's number, its length the block's."""
    n = 0

    def __init__(self, bitrate):
        pass

    def encode(self, pcm):
        FakeEncoder.n += 1
        return [(bytes([FakeEncoder.n % 256]) * 4, len(pcm) / 2 / M.RATE)]

    def flush(self):
        return []


class MicTest(unittest.TestCase):

    def setUp(self):
        self.agent = FakeAgent()
        self.mic = M.Mic(self.agent, C.MT_MIC, quiet=True, make_source=FakeSource,
                         make_encoder=FakeEncoder)
        self.t = 1000.0

    def tearDown(self):
        self.mic.outbox.flush()

    def feed(self, level, seconds):
        for _ in range(int(round(seconds / BLOCK_S))):
            self.mic.feed(PCM, level, self.t)
            self.t += BLOCK_S

    def sent(self, subtype=None, mtype=C.MT_MIC):
        self.mic.outbox.flush()
        return [f for mt, st, f in self.agent.sent
                if mt == mtype and (subtype is None or st == subtype)]

    def started(self):
        return self.sent(C.MIC_STARTED)

    def ended(self):
        return self.sent(C.MIC_ENDED)

    def why(self):
        return [f[('Char', C.META_WHY)] for f in self.ended()]

    def test_waits_then_records_a_timer_length_with_pre_record(self):
        self.mic.change({'trigger': 60, 'length': 3, 'pre': 2, 'every': 0})
        self.assertIsNone(self.mic.source)               # closed until asked
        self.mic.wait({})
        self.assertEqual(self.mic.state, 'waiting')
        self.assertTrue(self.mic.source.running)
        self.feed(30, 5)
        self.assertEqual(self.started(), [])
        self.feed(70, 0.1)
        (s,) = self.started()
        self.assertEqual((s[('Int', C.META_RUN)], s[('Int', C.META_NUMBER)]), (1, 1))
        self.assertEqual(s[('Char', C.META_CAUSE)], 'trigger')
        self.assertEqual(s[('Int', C.META_PRE)], 2)
        self.feed(30, 3)
        self.assertEqual(self.why(), ['timer'])
        self.assertEqual(self.mic.state, 'off')
        self.assertIsNone(self.mic.source)               # closed again
        # 2 s before + 3 s after the trigger, as chunks of station 100, titled R1-1
        chunks = self.sent(C.AUDIO_CHUNK, mtype=C.MT_RADIO)
        self.assertTrue(chunks)
        self.assertTrue(all(c[('Int', INT_META_INDEX)] == 100 for c in chunks))
        self.assertTrue(all(c[('Char', C.META_TITLE)] == 'R1-1' for c in chunks))
        total = sum(c[('Int', C.META_DURATION)] for c in chunks) / 1000
        self.assertAlmostEqual(total, 5.0, delta=0.11)
        self.assertAlmostEqual(chunks[0][('UTime', UTIME_META_START)], 1003.0, delta=0.06)
        self.assertAlmostEqual(self.ended()[0][('Int', C.META_DURATION)] / 1000, 5.0, delta=0.11)

    def test_chunks_are_the_chunk_length(self):
        self.mic.change({'length': 12, 'pre': 0, 'chunk': 5000, 'every': 0})
        self.mic.wait({})
        self.feed(80, 12)
        lengths = [c[('Int', C.META_DURATION)] for c in self.sent(C.AUDIO_CHUNK, C.MT_RADIO)]
        self.assertEqual(len(lengths), 3)
        self.assertTrue(4950 <= lengths[0] <= 5050 and 4950 <= lengths[1] <= 5050, lengths)
        seqs = [c[('Int', C.META_SEQ)] for c in self.sent(C.AUDIO_CHUNK, C.MT_RADIO)]
        self.assertEqual(seqs, [1, 2, 3])

    def test_retrigger_numbers_a_run_and_pre_record_stops_at_the_last_end(self):
        self.mic.change({'length': 2, 'pre': 5, 'retrigger': True, 'every': 0})
        self.mic.wait({})
        self.feed(30, 6)
        self.feed(80, 0.05)
        self.feed(30, 2)                                  # ends: timer
        self.assertEqual(self.mic.state, 'waiting')
        self.feed(30, 1)
        self.feed(80, 0.05)                               # the next sound, 1 s later
        a, b = self.started()
        self.assertEqual([x[('Int', C.META_NUMBER)] for x in (a, b)], [1, 2])
        self.assertEqual(a[('Int', C.META_RUN)], b[('Int', C.META_RUN)])
        self.assertEqual(a[('Int', C.META_PRE)], 5)
        self.assertEqual(b[('Int', C.META_PRE)], 1)       # only back to the end of the last
        self.mic.stop()
        self.assertEqual(self.why(), ['timer', 'stop'])
        self.mic.wait({})                                 # a new Wait is a new run
        self.feed(80, 0.05)
        self.assertEqual(self.started()[-1][('Int', C.META_RUN)], 2)

    def test_threshold_keeps_going_while_the_sound_lasts(self):
        self.mic.change({'mode': 'threshold', 'trigger': 60, 'threshold': 40,
                         'countdown': 2, 'pre': 0, 'every': 0})
        self.mic.wait({})
        self.feed(70, 1)
        self.feed(50, 5)            # quieter than the trigger, above the threshold
        self.assertEqual(self.ended(), [])
        self.feed(45, 0.5)
        self.feed(20, 1.5)          # quiet, but not for 2 s yet
        self.feed(45, 0.5)          # and back: the countdown starts again
        self.feed(20, 2.0)
        self.assertEqual(self.why(), ['quiet'])
        self.assertAlmostEqual(self.ended()[0][('Int', C.META_DURATION)] / 1000, 10.5, delta=0.11)

    def test_trim_ends_it_after_the_last_sound(self):
        self.mic.change({'length': 300, 'trim': 3, 'pre': 0, 'every': 0})
        self.mic.wait({})
        self.feed(80, 0.5)
        self.feed(10, 10)
        self.assertEqual(self.why(), ['trim'])
        self.assertAlmostEqual(self.ended()[0][('Int', C.META_DURATION)] / 1000, 3.5, delta=0.11)

    def test_finish_lets_a_recording_end_as_usual(self):
        self.mic.change({'length': 3, 'pre': 0, 'retrigger': True, 'every': 0})
        self.mic.wait({})
        self.feed(80, 1)
        self.mic.finish()
        self.assertEqual(self.mic.state_text(), 'finishing')
        self.feed(80, 2)
        self.assertEqual(self.why(), ['timer'])
        self.assertEqual(self.mic.state, 'off')           # no re-trigger after Finish
        self.assertIsNone(self.mic.source)

    def test_finish_while_waiting_stops_at_once_and_continuous_stops_now(self):
        self.mic.wait({})
        self.mic.finish()
        self.assertEqual(self.mic.state, 'off')
        self.mic.wait({'length': 0, 'pre': 0, 'every': 0})   # Continuous
        self.feed(80, 2)
        self.mic.finish()
        self.assertEqual(self.why(), ['finish'])
        self.assertEqual(self.mic.state, 'off')

    def test_record_by_hand_has_no_pre_record_and_does_not_retrigger(self):
        self.mic.change({'length': 2, 'retrigger': True, 'every': 0})
        self.mic.record({})
        self.assertEqual(self.mic.state, 'recording')
        (s,) = self.started()
        self.assertEqual((s[('Char', C.META_CAUSE)], s[('Int', C.META_PRE)]), ('hand', 0))
        self.feed(10, 2)
        self.assertEqual(self.why(), ['timer'])
        self.assertEqual(self.mic.state, 'off')

    def test_wait_settings_are_for_that_session_only(self):
        self.mic.change({'trigger': 70})
        self.mic.wait({'trigger': 40, 'retrigger': True})
        self.assertEqual((self.mic.s('trigger'), self.mic.s('retrigger')), (40, True))
        self.mic.stop()
        self.assertEqual((self.mic.s('trigger'), self.mic.s('retrigger')), (70, False))

    def test_bad_settings_are_refused(self):
        self.mic.wait({'mode': 'sometimes'})
        self.assertEqual(self.mic.state, 'off')
        self.assertIn('timer or threshold', self.mic.note)
        self.mic.change({'trigger': 120})
        self.assertEqual(self.mic.settings['trigger'], 60)
        self.assertEqual(M.check({'bitrate': 70}), 'Int[bitrate] is an MP3 bitrate such as 64, 96 or 128')

    def test_loud_quiet_and_level(self):
        self.mic.change({'mode': 'threshold', 'trigger': 60, 'threshold': 50, 'countdown': 1,
                         'every': 1000, 'pre': 0})
        self.mic.monitor(60)
        self.assertEqual(self.mic.state, 'monitoring')    # listens, doesn't record
        self.feed(30, 1)
        self.feed(65, 0.2)
        self.feed(30, 1.5)
        self.feed(65, 0.2)
        self.assertEqual(len(self.sent(C.MIC_LOUD)), 2)
        self.assertEqual(len(self.sent(C.MIC_QUIET)), 1)
        self.assertEqual(self.started(), [])
        levels = [f[('Int', C.META_LEVEL)] for f in self.sent(C.MIC_LEVEL)]
        self.assertIn(65, levels)
        self.mic.monitor(0)
        self.assertEqual(self.mic.state, 'off')
        self.assertIsNone(self.mic.source)

    def test_messages_give_settings_by_name(self):
        f = fields(msg([INT.make_tlv(45, meta=C.META_TRIGGER),
                        CHAR.make_tlv('threshold', meta=C.META_MODE),
                        M.BOOL.make_tlv(True, meta=C.META_RETRIGGER)]))
        self.assertEqual(M.settings_from(f), {'trigger': 45, 'mode': 'threshold',
                                              'retrigger': True})

    def test_the_rate_comes_from_the_frames_timestamps(self):
        # a Mac microphone that says 192000 Hz and sends 96000: 512 samples
        # every 5.333 ms, in microseconds, the first frame late
        frames = [(0, 512)] + [(45000 + i * 5333, 512) for i in range(40)]
        self.assertEqual(M.measured_rate(frames, 1e-6, 192000), 96000)
        frames = [(i * 1024, 1024) for i in range(40)]          # pts in samples, 1/44100
        self.assertEqual(M.measured_rate(frames, 1 / 44100, 44100), 44100)
        self.assertEqual(M.measured_rate([(None, 512)] * 40, 1e-6, 48000), 48000)

    def test_a_failed_microphone_says_why(self):
        self.mic.wait({})
        src = self.mic.source
        self.mic.ended(src, 'the microphone could not be opened: denied')
        self.assertEqual(self.mic.state, 'off')
        state = self.sent(C.MIC_STATE)[-1]
        self.assertEqual(state[('Char', C.META_STATE)], 'off')
        self.assertIn('denied', state[('JSON', 0)])


class LateMicrophoneTest(unittest.TestCase):
    """A Mac shows a microphone plugged in later only to a new process."""

    setUp, tearDown = MicTest.setUp, MicTest.tearDown

    def look(self, ask, known, *fresh, between=lambda: None):
        """What ask() is renewed with, when the microphone fails and new
        processes see FRESH, one after another."""
        renewed, fresh = [], list(fresh)
        self.mic.renew = renewed.append
        with mock.patch.object(M.sys, 'platform', 'darwin'), \
                mock.patch.object(K, 'list_devices', lambda: ([], known)), \
                mock.patch.object(K, 'fresh_devices', lambda: ([], fresh.pop(0))), \
                mock.patch.object(M.time, 'sleep', lambda _s: between()), \
                mock.patch.object(M.threading, 'Thread') as thread:
            ask()
            self.mic.ended(self.mic.source, 'Input/output error')
            if thread.called:
                kw = thread.call_args.kwargs
                kw['target'](*kw['args'])
        return renewed

    def test_a_wait_goes_on_when_it_is_plugged_in(self):
        self.mic.change({'device': 'LCS'})
        (was,) = self.look(lambda: self.mic.wait({'trigger': 40}), ['Other'], ['Other'],
                           ['Other'], ['Other', 'LCS USB Audio'])
        self.assertIn('"LCS" is not connected', self.mic.note)
        self.assertEqual(self.mic.state, 'off')
        new = M.Mic(self.agent, C.MT_MIC, quiet=True, make_source=FakeSource, make_encoder=FakeEncoder)
        new.resume(M.json.loads(M.json.dumps(was)))
        self.assertEqual((new.state, new.s('trigger'), new.s('device')), ('waiting', 40, 'LCS'))

    def test_there_already_or_unplugged_and_back(self):
        for known, fresh in (([], [['LCS']]), (['LCS'], [[], ['LCS']])):
            self.mic.change({'device': 'LCS'})
            self.assertEqual(len(self.look(lambda: self.mic.wait({}), known, *fresh)), 1)

    def test_stop_ends_the_looking(self):
        self.assertEqual(self.look(lambda: self.mic.wait({}), [], [], between=self.mic.stop), [])
        self.assertEqual(self.mic.note, '')

    def test_it_is_not_afresh_when_that_would_not_help(self):
        self.assertEqual(self.look(lambda: self.mic.wait({}), ['Any'], ['Any']), [])
        self.assertEqual(self.mic.note, 'Input/output error')

    def test_by_hand_and_monitor_do_not_start_much_later(self):
        for do, ask in (('record', lambda: self.mic.record({})), ('monitor', lambda: self.mic.monitor(60))):
            self.assertEqual(self.look(ask, [], []), [])
            self.assertEqual(self.mic.note, 'no microphone is connected')
            self.assertEqual([w['do'] for w in self.look(ask, [], ['Any'])], [do])
            self.mic.stop()


class RecorderTest(unittest.TestCase):

    def setUp(self):
        from media.radio.recorder import Recorder
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.agent = FakeAgent()
        self.rec = Recorder(self.agent, C.MT_RECORDER, self.root, quiet=True)

    def tearDown(self):
        self.rec.outbox.flush()
        self.tmp.cleanup()

    def chunk(self, station, seq, start, title='', secs=5.0, audio=b'\xff\xfb'):
        self.rec.on_chunk(msg(chunk_tlvs(station, seq, start, int(secs * 1000), 64, 'mp3',
                                         title, audio * 10)))

    def text(self, station, seq, start, words, secs=5.0):
        self.rec.on_transcript(msg(text_tlvs(station, seq, start, int(secs * 1000), words)))

    def files(self, pattern='**/*.mp3'):
        return sorted(p.relative_to(self.root).as_posix() for p in self.root.glob(pattern))

    def test_each_microphone_recording_is_a_file_with_its_transcripts(self):
        self.rec.keep(100)
        t0 = time.mktime((2026, 12, 3, 22, 41, 7, 0, 0, -1))
        self.chunk(100, 1, t0, 'R3-1')
        self.chunk(100, 2, t0 + 5, 'R3-1', secs=2)
        self.text(100, 1, t0, ' Woof woof. ')
        self.chunk(100, 3, t0 + 60, 'R3-2')               # the next recording
        self.text(100, 2, t0 + 5, 'Grr.', secs=2)          # a late transcript of the first
        self.rec.stop()
        self.assertEqual(self.files(), ['station-100/2026-12-03/22.41.07 R3-1.mp3',
                                        'station-100/2026-12-03/22.42.07 R3-2.mp3'])
        base = str(self.root / 'station-100' / '2026-12-03' / '22.41.07 R3-1')
        self.assertEqual(Path(base + '.mp3').read_bytes(), b'\xff\xfb' * 20)
        self.assertEqual(Path(base + '.txt').read_text(),
                         '[22:41:07] Woof woof.\n[22:41:12] Grr.\n')
        self.assertEqual(Path(base + '.srt').read_text(),
                         '1\n00:00:00,000 --> 00:00:05,000\nWoof woof.\n\n'
                         '2\n00:00:05,000 --> 00:00:07,000\nGrr.\n\n')
        self.rec.outbox.flush()                            # sent by a thread of its own
        saved = [f[('Char', C.META_FILE)] for mt, st, f in self.agent.sent if st == C.REC_SAVED]
        self.assertEqual(saved, ['station-100/2026-12-03/22.41.07 R3-1.mp3',
                                 'station-100/2026-12-03/22.42.07 R3-2.mp3'])

    def test_a_radio_station_is_cut_into_files_of_its_minutes(self):
        self.rec.keep(1, minutes=1)
        t0 = time.mktime((2026, 12, 3, 14, 0, 0, 0, 0, -1))
        for i in range(16):                                # 80 s
            self.chunk(1, i + 1, t0 + 5 * i, 'Song title')
        self.rec.stop()
        self.assertEqual(self.files(), ['station-1/2026-12-03/14.00.00.mp3',
                                        'station-1/2026-12-03/14.01.00.mp3'])

    def test_only_what_it_keeps_and_drop_stops(self):
        self.rec.keep(1)
        self.chunk(2, 1, 1000.0)                          # not kept
        self.chunk(1, 1, 1000.0)
        self.rec.drop(1)
        self.chunk(1, 2, 1005.0)
        self.assertEqual(len(self.files()), 1)
        self.assertEqual(len((self.root / self.files()[0]).read_bytes()), 20)
        # Keep registered (and Drop removed) subscriptions for that station only
        self.assertEqual(self.agent.regs, {})

    def test_a_gap_starts_a_new_file_and_ended_closes_it(self):
        self.rec.keep(100)
        self.chunk(100, 1, 1000.0, 'R1-1')
        self.rec.on_ended(msg([INT.make_tlv(100, meta=INT_META_INDEX),
                               INT.make_tlv(1, meta=C.META_RUN),
                               INT.make_tlv(1, meta=C.META_NUMBER)]))
        self.assertEqual(self.rec.open, {})
        self.rec.keep(5)
        self.chunk(5, 1, 2000.0)
        self.chunk(5, 2, 2100.0)                          # 95 s later
        self.rec.stop()
        self.assertEqual(len(self.files('station-5/**/*.mp3')), 2)

    def name(self, station, name, clip=None):
        tlvs = [INT.make_tlv(station, meta=INT_META_INDEX), CHAR.make_tlv(name, meta=C.META_FILE)]
        if clip is not None:
            tlvs = [INT.make_tlv(clip, meta=C.META_CLIP), CHAR.make_tlv(name, meta=C.META_FILE)]
        self.agent.sent.clear()
        self.rec.on_name(msg(tlvs))
        self.rec.outbox.flush()
        (answer,) = [f for mt, st, f in self.agent.sent if st == C.REC_NAMED]
        return answer[('Bool', C.META_OK)], answer[('Char', C.META_TEXT)]

    def test_name_takes_effect_from_the_next_recording(self):
        self.rec.keep(100)
        t0 = time.mktime((2026, 12, 3, 22, 41, 7, 0, 0, -1))
        self.chunk(100, 1, t0, 'R1-1')
        ok, text = self.name(100, 'garden/fox.mp3')       # in the middle of R1-1
        self.assertTrue(ok, text)
        self.assertIn('garden/fox', text)
        self.chunk(100, 2, t0 + 5, 'R1-1')                 # R1-1 keeps its name
        self.chunk(100, 3, t0 + 60, 'R1-2')                # the next one is named
        self.text(100, 3, t0 + 60, 'A fox.')
        self.chunk(100, 4, t0 + 120, 'R1-3')               # and only that one
        self.rec.stop()
        self.assertEqual(self.files(), ['garden/fox.mp3',
                                        'station-100/2026-12-03/22.41.07 R1-1.mp3',
                                        'station-100/2026-12-03/22.43.07 R1-3.mp3'])
        self.assertEqual((self.root / 'garden' / 'fox.txt').read_text(), '[22:42:07] A fox.\n')
        for i in (1, 2):                                    # a name used again: _1, _2
            self.assertTrue(self.name(100, 'garden/fox')[0])
            self.chunk(100, 4 + i, t0 + 300 * i, f'R{1 + i}-1')
            self.rec.stop()
        self.assertIn('garden/fox_1.mp3', self.files())
        self.assertIn('garden/fox_2.mp3', self.files())

    def test_bad_names_are_refused_and_say_why(self):
        self.rec.keep(1)
        for name, why in [('', 'empty'), ('/tmp/x', 'not inside'), ('~/x', 'not inside'),
                          ('../x', '..'), ('a/../../x', '..'), ('a:b', "characters"),
                          ('a?', 'characters'), ('trailing. ', 'end in a space or a dot')]:
            ok, text = self.name(1, name)
            self.assertFalse(ok, name)
            self.assertIn(why, text, name)
        ok, text = self.name(2, 'x')
        self.assertFalse(ok)
        self.assertIn('station 2 is not being kept', text)
        ok, text = self.name(0, 'x', clip=7)
        self.assertIn('clip 7 is not being kept: KeepClip it first', text)
        self.assertEqual(self.rec.names, {})

    def settings(self, tlvs):
        self.agent.sent.clear()
        self.rec.on_settings(msg(tlvs))
        self.rec.outbox.flush()
        (answer,) = [f for mt, st, f in self.agent.sent if st == C.REC_SET]
        return answer[('Bool', C.META_OK)], answer[('Char', C.META_TEXT)]

    def test_the_folder_is_a_setting_inside_its_limit(self):
        audio = self.root / 'umm' / 'Audio'
        ok, text = self.settings([CHAR.make_tlv(str(audio), meta=C.META_FOLDER)])
        self.assertTrue(ok, text)
        self.assertTrue(audio.is_dir())
        self.rec.keep(1)
        self.chunk(1, 1, time.mktime((2026, 12, 3, 14, 0, 0, 0, 0, -1)))
        self.rec.stop()
        self.assertEqual(self.files('umm/Audio/**/*.mp3'),
                         ['umm/Audio/station-1/2026-12-03/14.00.00.mp3'])
        for outside in ('/tmp/elsewhere', str(self.root / '..' / 'x'), ''):
            ok, text = self.settings([CHAR.make_tlv(outside, meta=C.META_FOLDER)])
            self.assertFalse(ok, outside)
            self.assertIn('empty' if not outside else 'is not inside', text)
        self.assertEqual(self.rec.root, audio.resolve())    # unchanged by the refusals
        ok, text = self.settings([INT.make_tlv(-1, meta=C.META_DAYS)])
        self.assertFalse(ok)

    def test_old_files_are_deleted_after_its_days(self):
        import os
        d = self.root / 'station-1' / '2026-01-01'
        d.mkdir(parents=True)
        old, keep = d / '10.00.00.mp3', d / 'notes.doc'
        old.write_bytes(b'x')
        keep.write_bytes(b'x')
        os.utime(old, (time.time() - 40 * 86400,) * 2)
        os.utime(keep, (time.time() - 40 * 86400,) * 2)
        ok, text = self.settings(parse_message('Recorder,Settings Int[days] 30')[2])   # by its word
        self.assertTrue(ok, text)
        self.assertFalse(old.exists())
        self.assertTrue(keep.exists())                    # not one of its files


class MicConfigTest(unittest.TestCase):

    def test_umm_conf_has_the_mic_group_and_its_settings_by_name(self):
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf')
        self.assertEqual(sorted(a for a, d in cfg.agents.items() if 'mic' in d.groups),
                         ['radio-mic', 'radio-player', 'radio-recorder', 'radio-transcriber'])
        (line,) = cfg.agents['radio-mic'].startup_messages
        from umm.tools.send import parse_message
        mt, st, tlvs = parse_message(line)
        self.assertEqual((mt, st), (C.MT_MIC, C.MIC_SETTINGS))
        self.assertEqual(M.settings_from(fields(msg(tlvs))),
                         {'trigger': 60, 'mode': 'threshold', 'threshold': 55,
                          'countdown': 5, 'pre': 2})
        self.assertEqual(cfg.agents['radio-recorder'].startup_messages,
                         ['Recorder,Settings Char[folder] "~/umm/Audio"',
                          'Recorder,Keep Int[index] 100'])
        mt, st, tlvs = parse_message(cfg.agents['radio-recorder'].startup_messages[0])
        self.assertEqual(fields(msg(tlvs))[('Char', C.META_FOLDER)], '~/umm/Audio')

    def test_the_mic_uses_the_shared_whisper_python(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / 'umm.conf'
            conf.write_text('[settings]\nrouter = localhost\nport = 1\n\n'
                            '[agent.radio-mic]\nmodule = media.radio.mic\nafter = manual\n',
                            encoding='utf-8')
            home = Path(tmp) / 'whisper'
            (home / 'bin').mkdir(parents=True)
            (home / 'bin' / 'python3').write_text('')
            old = os.environ.get('UMM_WHISPER_HOME')
            os.environ['UMM_WHISPER_HOME'] = str(home)
            try:
                cfg = umm_ctl.parse_config(conf)
            finally:
                if old is None:
                    os.environ.pop('UMM_WHISPER_HOME')
                else:
                    os.environ['UMM_WHISPER_HOME'] = old
            self.assertEqual(cfg.agents['radio-mic'].python, str(home / 'bin' / 'python3'))


if __name__ == '__main__':
    unittest.main()
