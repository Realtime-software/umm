"""
tests/test_radio.py - the radio example (examples/radio)

The frame splitter (chunks must be whole frames that join up to the stream
exactly), the message fields, the clip agent's before-and-after window, and
two things the example needed elsewhere: the send tool reading a project's
[meta] names, and an agent's own python = in umm.conf.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import umm_ctl  # noqa: E402
from umm.core.meta import INT_META_INDEX  # noqa: E402
from examples.radio import common  # noqa: E402
from examples.radio.common import (FrameSplitter, frame_at, frames_of, fields,  # noqa: E402
                                   chunk_from, chunk_tlvs, text_tlvs, INT, CHAR)


def mp3_frame(fill: int) -> bytes:
    """An MPEG-2 Layer III frame, 56 kbit/s at 24 kHz: 168 bytes, 24 ms (BBC World Service)."""
    return bytes([0xFF, 0xF3, 0x74, 0xC4]) + bytes([fill]) * 164


def mp3_frame_mpeg1() -> bytes:
    """An MPEG-1 Layer III frame, 128 kbit/s at 44.1 kHz, no padding: 417 bytes."""
    return bytes([0xFF, 0xFB, 0x90, 0x00]) + bytes(413)


def adts_frame(length: int = 300) -> bytes:
    """An AAC LC frame in ADTS, 44.1 kHz stereo: 1024 samples."""
    head = bytes([0xFF, 0xF1, (1 << 6) | (4 << 2), (2 << 6) | ((length >> 11) & 3),
                  (length >> 3) & 0xFF, ((length & 7) << 5) | 0x1F, 0xFC])
    return head + bytes(length - 7)


def msg(tlvs) -> SimpleNamespace:
    return SimpleNamespace(tdata=SimpleNamespace(value=b''.join(t.encode() for t in tlvs)))


class FrameTest(unittest.TestCase):

    def test_frame_headers(self):
        self.assertEqual(frame_at(mp3_frame(1), 0)[0], 168)
        self.assertAlmostEqual(frame_at(mp3_frame(1), 0)[1], 0.024)
        self.assertEqual(frame_at(mp3_frame_mpeg1(), 0)[:1], (417,))
        self.assertAlmostEqual(frame_at(mp3_frame_mpeg1(), 0)[1], 1152 / 44100)
        length, dur, codec = frame_at(adts_frame(), 0)
        self.assertEqual((length, codec), (300, 'aac'))
        self.assertAlmostEqual(dur, 1024 / 44100)
        self.assertIsNone(frame_at(b'\xff\xfe\x00\x00\x00\x00\x00', 0))   # layer I / junk

    def test_split_skips_junk_and_rejoins_exactly(self):
        frames = [mp3_frame(i % 200) for i in range(50)]
        stream = b'\x12\xff\x34' + bytes(77) + b''.join(frames) + mp3_frame(9)[:20]
        s, out = FrameSplitter(), []
        for i in range(0, len(stream), 1000):               # arrives in pieces
            out += list(s.feed(stream[i:i + 1000]))
        self.assertEqual(b''.join(f for f, _, _ in out), b''.join(frames))
        self.assertAlmostEqual(sum(d for _, d, _ in out), 50 * 0.024)

    def test_id3_tag_at_the_start_is_skipped(self):
        tag = b'ID3\x04\x00\x00\x00\x00\x00\x0a' + bytes(10)
        frames = [adts_frame() for _ in range(5)]
        out = list(FrameSplitter().feed(tag + b''.join(frames) + adts_frame()[:7]))
        self.assertEqual([f for f, _, _ in out], frames)

    def test_frames_of_a_chunk(self):
        audio = b''.join(mp3_frame(i) for i in range(10))
        self.assertEqual(len(frames_of(audio)), 10)


class FieldsTest(unittest.TestCase):

    def test_chunk_round_trip(self):
        audio = mp3_frame(3) * 2
        c = chunk_from(fields(msg(chunk_tlvs(2, 41, 1000.5, 10032, 56, 'mp3', 'News', audio))))
        self.assertEqual((c['station'], c['seq'], c['duration_ms'], c['bitrate'], c['codec'],
                          c['title'], c['audio']), (2, 41, 10032, 56, 'mp3', 'News', audio))
        self.assertAlmostEqual(c['start'], 1000.5, places=2)

    def test_clip_audio_names_its_station(self):
        tlvs = chunk_tlvs(2, 41, 1000.0, 10000, 56, 'mp3', '', b'x')
        tlvs[0] = INT.make_tlv(7, meta=INT_META_INDEX)
        tlvs.insert(1, INT.make_tlv(2, meta=common.META_STATION))
        self.assertEqual(chunk_from(fields(msg(tlvs)))['station'], 2)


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


class ClipperTest(unittest.TestCase):

    def setUp(self):
        from examples.radio.clipper import Clipper
        self.agent = FakeAgent()
        self.clipper = Clipper(self.agent, SimpleNamespace(type=common.MT_CLIP, keep=300))
        for seq in range(1, 6):                              # 10 s chunks from t = 1000
            self.chunk(seq)

    def chunk(self, seq):
        self.clipper.on_chunk(msg(chunk_tlvs(1, seq, 990.0 + 10 * seq, 10000, 56, 'mp3', '',
                                             bytes([seq]))))

    def transcript(self, seq, text):
        return msg(text_tlvs(1, seq, 990.0 + 10 * seq, 10000, text))

    def audio_sent(self):
        return [f[('Int', common.META_SEQ)] for mt, st, f in self.agent.sent
                if st == common.CLIP_AUDIO]

    def request(self, before, after):
        self.clipper.on_request(msg([
            INT.make_tlv(7, meta=INT_META_INDEX), CHAR.make_tlv('Australia', meta=common.META_WORD),
            INT.make_tlv(before, meta=common.META_BEFORE),
            INT.make_tlv(after, meta=common.META_AFTER)]))

    def test_request_becomes_a_router_subscription_on_the_word(self):
        self.request(15, 20)
        mtype, subtype, _, crit = self.agent.regs[1]
        self.assertEqual((mtype, subtype), (common.MT_TRANSCRIPT, common.TRANSCRIPT))
        self.assertEqual((crit[0].meta, crit[0].value), (common.META_TEXT, b'Australia\x00'))

    def test_before_and_after(self):
        self.request(15, 20)
        on_match = self.agent.regs[1][2]
        on_match(self.transcript(4, 'the team from Australia won'))   # chunk 4: 1030-1040
        # 15 s before 1030 reaches back into chunk 2 (1010-1020); chunk 5, held
        # already (the transcript comes after the audio), is inside 1040 + 20
        self.assertEqual(self.audio_sent(), [2, 3, 4, 5])
        self.chunk(5)                                        # sent already: no repeat
        self.chunk(6)                                        # 1050-1060: inside 1040 + 20
        self.chunk(7)                                        # starts at 1060: the end
        self.chunk(8)
        self.assertEqual(self.audio_sent(), [2, 3, 4, 5, 6])
        matches = [f for mt, st, f in self.agent.sent if st == common.CLIP_MATCH]
        self.assertEqual(matches[0][('Char', common.META_WORD)], 'Australia')

    def test_transcripts_follow_their_audio(self):
        self.request(0, 0)
        self.clipper.on_transcript(self.transcript(4, 'in Australia'))
        self.agent.regs[1][2](self.transcript(4, 'in Australia'))
        texts = [f[('Char', common.META_TEXT)] for mt, st, f in self.agent.sent
                 if st == common.CLIP_TEXT]
        self.assertEqual(texts, ['in Australia'])

    def word(self, word, before=0, after=0, cancel=False):
        tlvs = [INT.make_tlv(7, meta=INT_META_INDEX), CHAR.make_tlv(word, meta=common.META_WORD)]
        if cancel:
            return self.clipper.on_cancel(msg(tlvs))
        self.clipper.on_request(msg(tlvs + [INT.make_tlv(before, meta=common.META_BEFORE),
                                            INT.make_tlv(after, meta=common.META_AFTER)]))

    def test_a_clip_waits_for_any_of_its_words(self):
        self.word('Australia')
        self.word('cricket')
        words = {c[3][0].value for c in self.agent.regs.values()}
        self.assertEqual(words, {b'Australia\x00', b'cricket\x00'})
        by_word = {c[3][0].value: c[2] for c in self.agent.regs.values()}
        by_word[b'cricket\x00'](self.transcript(3, 'the cricket'))
        by_word[b'Australia\x00'](self.transcript(5, 'in Australia'))
        self.assertEqual(self.audio_sent(), [3, 5])          # one clip, both words

    def test_a_word_is_matched_as_a_whole_word(self):
        from umm.types._base import MatchOp
        self.word('men')
        (crit,) = [c[3] for c in self.agent.regs.values()]
        self.assertEqual(crit[0].match, MatchOp.WORD)

    def test_words_are_removed_one_at_a_time(self):
        self.word('Australia')
        self.word('cricket')
        self.word('Australia', cancel=True)
        self.assertEqual([c[3][0].value for c in self.agent.regs.values()], [b'cricket\x00'])
        self.assertIn(7, self.clipper.clips)
        self.word('cricket', cancel=True)
        self.assertEqual(self.clipper.clips, {})

    def test_the_same_word_again_changes_its_times(self):
        self.word('Australia', 5, 5)
        self.word('australia', 20, 40)
        self.assertEqual(len(self.agent.regs), 1)
        (req,) = self.clipper.clips[7].values()
        self.assertEqual((req['before'], req['after']), (20, 40))

    def test_status_lists_the_clips_and_the_latest_matches(self):
        self.request(15, 20)
        self.agent.regs[1][2](self.transcript(4, 'the team from Australia won'))
        self.clipper.on_status(msg([]))
        (doc,) = [json.loads(f[('JSON', 0)]) for mt, st, f in self.agent.sent if st == common.CLIP_LIST]
        self.assertEqual([(c['clip'], c['word'], c['matches']) for c in doc['clips']], [(7, 'Australia', 1)])
        self.assertEqual([(m['station'], m['seq'], m['word']) for m in doc['recent']], [(1, 4, 'Australia')])

    def test_cancel_drops_the_subscription(self):
        self.request(0, 0)
        self.clipper.on_cancel(msg([INT.make_tlv(7, meta=INT_META_INDEX)]))
        self.assertEqual(self.agent.regs, {})
        self.assertEqual(self.clipper.clips, {})


class CaptureTest(unittest.TestCase):
    """The capture agent: what it plays is set by Listen and Stop messages."""

    def setUp(self):
        from examples.radio.capture import Capture
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.files = Path(self.tmp.name).resolve()
        # 1.5 s of AAC: 65 frames of 1024 samples at 44.1 kHz
        (self.files / 'talk.aac').write_bytes(b''.join(adts_frame() for _ in range(65)))
        self.agent = FakeAgent()
        self.cap = Capture(self.agent, common.MT_RADIO, files=self.files, quiet=True)

    def states(self):
        return [f[('Char', common.META_STATE)] for mt, st, f in self.agent.sent
                if st == common.CAPTURE_STATE]

    def chunks(self):
        return [f for mt, st, f in self.agent.sent if st == common.AUDIO_CHUNK]

    def wait_for(self, state, seconds=5):
        end = time.time() + seconds
        while time.time() < end and state not in self.states():
            time.sleep(0.05)
        self.assertIn(state, self.states())

    def test_a_file_in_its_folder_plays_then_ends(self):
        self.cap.listen(3, 'talk.aac', chunk=1.0)
        self.wait_for('ended')
        chunks = self.chunks()
        self.assertEqual([c[('Int', common.META_SEQ)] for c in chunks], [1, 2])
        self.assertTrue(all(c[('Int', INT_META_INDEX)] == 3 for c in chunks))
        self.assertEqual(self.states()[0], 'connecting')

    def failed(self, seconds=3):
        end = time.time() + seconds
        while time.time() < end:
            bad = [x for x in self.states() if x.startswith('failed')]
            if bad:
                return bad[-1]
            time.sleep(0.05)
        self.fail(f'no failure reported: {self.states()}')

    def test_files_outside_its_folder_are_refused(self):
        for path in ('/etc/passwd', '../talk.aac', 'nothing.aac'):
            self.agent.sent.clear()
            self.cap.listen(3, path)
            self.assertIn('file', self.failed(), path)
            self.assertEqual(self.chunks(), [], path)

    def test_no_files_at_all_without_a_folder(self):
        from examples.radio.capture import Capture
        cap = Capture(self.agent, common.MT_RADIO, files=None, quiet=True)
        cap.listen(3, str(self.files / 'talk.aac'))
        self.assertIn('--files', self.failed())

    def test_several_stations_at_once(self):
        self.cap.listen(1, 'talk.aac', chunk=1.0)
        self.cap.listen(2, 'talk.aac', chunk=1.0)
        self.cap.stop(1)
        end = time.time() + 5
        while time.time() < end and 'ended' not in self.states():
            time.sleep(0.05)
        stations = {c[('Int', INT_META_INDEX)] for c in self.chunks()}
        self.assertEqual(stations, {2})                  # 1 was stopped, 2 played on
        self.assertEqual(self.cap.playing(), [2])
        self.agent.sent.clear()
        self.cap.on_status(msg([]))                      # a CaptureState per station
        told = {f[('Int', INT_META_INDEX)]: f[('Char', common.META_STATE)]
                for mt, st, f in self.agent.sent if st == common.CAPTURE_STATE}
        self.assertEqual(told[1], 'stopped')
        self.assertIn(2, told)

    def test_stop_stops_and_says_so(self):
        self.cap.listen(3, 'talk.aac', chunk=1.0)
        self.cap.stop(3)
        time.sleep(1.8)
        self.assertEqual(self.chunks(), [])
        self.assertEqual(self.states()[-1], 'stopped')

class SearchTest(unittest.TestCase):
    """Search: stations from a directory, only those the capture agent can play."""

    STATIONS = [
        {'name': 'Good MP3', 'url_resolved': 'http://a/one.mp3', 'codec': 'MP3', 'bitrate': 128, 'hls': 0},
        {'name': 'HLS one', 'url_resolved': 'http://a/live.m3u8', 'codec': 'AAC', 'bitrate': 96, 'hls': 1},
        {'name': 'Flac', 'url_resolved': 'http://a/x.flac', 'codec': 'FLAC', 'bitrate': 900, 'hls': 0},
        {'name': 'Good AAC', 'url_resolved': 'https://a/two', 'codec': 'AAC+', 'bitrate': 64, 'hls': 0},
        {'name': 'Same again', 'url_resolved': 'http://a/one.mp3', 'codec': 'MP3', 'bitrate': 128, 'hls': 0},
    ]

    def setUp(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        test = self
        self.asked = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                test.asked.append(self.path)
                body = json.dumps(test.STATIONS).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(body)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def test_only_playable_stations_once_each(self):
        from examples.radio.capture import search
        got = search(self.url, 'radio one')
        self.assertEqual([(x['name'], x['codec']) for x in got], [('Good MP3', 'MP3'), ('Good AAC', 'AAC+')])
        self.assertIn('name=radio+one', self.asked[0])

    def test_no_name_lists_the_most_listened_to(self):
        from examples.radio.capture import search
        search(self.url)
        self.assertNotIn('name=', self.asked[0])
        self.assertIn('order=clickcount', self.asked[0])

    def test_a_country_by_code_or_by_name(self):
        from examples.radio.capture import search
        search(self.url, country='au')
        search(self.url, 'jazz', country='New Zealand')
        self.assertIn('countrycode=AU', self.asked[0])
        self.assertIn('country=New+Zealand', self.asked[1])
        self.assertIn('name=jazz', self.asked[1])

    def test_search_message_answers_with_json(self):
        from examples.radio.capture import Capture
        agent = FakeAgent()
        cap = Capture(agent, common.MT_RADIO, directory=self.url)
        cap.on_search(msg([CHAR.make_tlv('one', meta=common.META_TEXT)]))
        end = time.time() + 5
        while time.time() < end and not agent.sent:
            time.sleep(0.05)
        (mt, st, f), = agent.sent
        self.assertEqual(st, common.SEARCH_RESULTS)
        doc = json.loads(f[('JSON', 0)])
        self.assertEqual(doc['query'], 'one')
        self.assertEqual(len(doc['stations']), 2)


class SendProjectMetaTest(unittest.TestCase):

    def test_send_tool_knows_a_projects_meta_names(self):
        from umm.tools import send
        send._setup_names(None, (), [str(ROOT / 'examples' / 'radio' / 'radio.conf')])
        self.assertEqual(send._parse_meta_token('word', 8), common.META_WORD)
        self.assertEqual(send._parse_meta_token('before', 2), common.META_BEFORE)


class AgentPythonTest(unittest.TestCase):

    def test_options_keep_quoted_paths_together(self):
        self.assertEqual(umm_ctl.split_options('--quiet --files "/Volumes/My Disk/audio"'),
                         ['--quiet', '--files', '/Volumes/My Disk/audio'])
        self.assertEqual(umm_ctl.split_options('--station 1  --quiet'), ['--station', '1', '--quiet'])
        self.assertEqual(umm_ctl.split_options(''), [])

    def test_an_agent_can_have_its_own_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / 'umm.conf'
            conf.write_text('[settings]\nrouter = localhost\nport = 1\npython = /usr/bin/python3\n\n'
                            '[agent.own]\nmodule = examples.radio.transcriber\nafter = manual\n'
                            'python = /opt/whisper/bin/python\n\n'
                            '[agent.plain]\nmodule = examples.radio.player\nafter = manual\n',
                            encoding='utf-8')
            cfg = umm_ctl.parse_config(conf)
            pm = umm_ctl.ProcessManager(cfg)
            self.assertEqual(pm.build_command(cfg.agents['own'])[0], '/opt/whisper/bin/python')
            self.assertEqual(pm.build_command(cfg.agents['plain'])[0], '/usr/bin/python3')


class RadioConfigTest(unittest.TestCase):
    """umm.conf: the radio agents sit after the railway group, not inside it."""

    def test_railway_group_keeps_its_last_message(self):
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf')
        self.assertIn('Layout,LayoutStatus',
                      [m.raw_line for m in cfg.groups['railway'].startup_messages])
        for name in ('radio-player', 'radio-transcriber', 'radio-clipper'):
            self.assertEqual(cfg.agents[name].startup_messages, [], name)
        (listen,) = cfg.agents['radio-capture'].startup_messages
        self.assertTrue(listen.startswith('Radio,Listen Int[index] 1 Char[url] "https://'), listen)

    def test_setup_whisper_points_the_transcriber_at_its_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / 'umm.conf'
            conf.write_text('[settings]\nrouter = localhost\nport = 1\n\n'
                            '[agent.radio-transcriber]\nmodule = examples.radio.transcriber\n'
                            'after = manual\n', encoding='utf-8')
            (Path(tmp) / 'umm.local.conf').write_text('[settings]\nport = 2\n', encoding='utf-8')
            cfg = umm_ctl.parse_config(conf, Path(tmp) / 'umm.local.conf')
            local = umm_ctl._set_local_python(cfg, '.venv-whisper/bin/python3',
                                              section='agent.radio-transcriber')
            text = local.read_text(encoding='utf-8')
            self.assertIn('[settings]\nport = 2', text)
            self.assertIn('[agent.radio-transcriber]\npython = .venv-whisper/bin/python3', text)
            self.assertTrue(umm_ctl.parse_config(conf, local).agents['radio-transcriber'].python
                            .endswith('.venv-whisper/bin/python3'))


    def test_a_new_copy_finds_the_shared_whisper(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / 'umm.conf'
            conf.write_text('[settings]\nrouter = localhost\nport = 1\n\n'
                            '[agent.radio-transcriber]\nmodule = examples.radio.transcriber\n'
                            'after = manual\n', encoding='utf-8')
            home = Path(tmp) / 'whisper'
            old = os.environ.get('UMM_WHISPER_HOME')
            os.environ['UMM_WHISPER_HOME'] = str(home)
            try:
                self.assertIsNone(umm_ctl.parse_config(conf).agents['radio-transcriber'].python)
                py = umm_ctl._whisper_venv_python()
                py.parent.mkdir(parents=True)
                py.write_text('')
                self.assertEqual(umm_ctl.parse_config(conf).agents['radio-transcriber'].python,
                                 str(py))
            finally:
                if old is None:
                    os.environ.pop('UMM_WHISPER_HOME', None)
                else:
                    os.environ['UMM_WHISPER_HOME'] = old


if __name__ == '__main__':
    unittest.main()
