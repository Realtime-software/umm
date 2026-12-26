"""
The speaker agent (umm.modules.speaker).

    python3 -m unittest tests.test_speaker -v

The speech program is a stand-in espeak-ng on PATH that writes down what it
was asked to say (its options and the text it read), so nothing is heard.

- The voice lists of macOS say and espeak-ng are read; Say's fields are
  found by meta word or in order, and a relayed message's fields in front
  (a chess move's) are not taken for the speaker's.
- Say speaks the text with its pace and voice, one at a time; a bad pace, an
  unknown voice or nothing to say is refused with Said false.
- Settings sets the defaults; Voices lists them; Stop stops a long Say and
  forgets what is waiting.
- Play plays a sound file, Int[count] times, in turn with what is said;
  a file that is not a sound, or is not there, is refused; Stop ends it.
- With no speech program it still runs, and Said says what to install.
- Chess speech rules, sent to a relay, say "Black check"
  when white moves and gives check.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from umm.core.meta import (CHAR_META_FILENAME, CHAR_META_TEXT,             # noqa: E402
                           CHAR_META_VOICE, INT_META_COUNT, INT_META_RATE)
from umm.core.tlv import TLV, TLV_STRING, decode_all                       # noqa: E402
from umm.modules import speaker                                            # noqa: E402
from umm.types.builtin import IntType                                       # noqa: E402
from test_ms_cmd import _Base                                               # noqa: E402
from test_slow_subscriber import _wait_until                                # noqa: E402

SP = 24

FAKE = """\
import json, os, sys, time
args = sys.argv[1:]
if args == ['--voices']:
    print('Pty Language       Age/Gender VoiceName          File                 Other Languages')
    print(' 5  en-gb           M  English_(Great_Britain) gmw/en')
    print(' 5  fr-fr           M  French_(France)    roa/fr')
    sys.exit(0)
text = sys.stdin.read()
with open(os.environ['FAKE_LOG'], 'a') as f:
    f.write(json.dumps({{'args': args, 'text': text}}) + '\\n')
if 'slowly' in text or any('slow' in a for a in args):
    time.sleep(20)
"""


def char(s, meta=0):
    return TLV(type_id=TLV_STRING, value=s.encode() + b'\x00', meta=meta)


def said(msg):
    t = decode_all(msg.tdata.value)
    return t[0].value != b'\x00\x00\x00\x00', t[1].value.rstrip(b'\x00').decode()


class FieldsTest(unittest.TestCase):

    def test_voice_lists(self):
        say = ("Albert              en_US    # Hello! My name is Albert.\n"
               "Daniel (English (UK)) en_GB    # Hello! My name is Daniel.\n")
        self.assertEqual([(v['id'], v['lang']) for v in speaker.parse_say_voices(say)],
                         [('Albert', 'en_US'), ('Daniel (English (UK))', 'en_GB')])
        es = FAKE.split("print('")[1:]
        out = '\n'.join(l.split("')")[0] for l in es)
        self.assertEqual([(v['id'], v['name']) for v in speaker.parse_espeak_voices(out)],
                         [('en-gb', 'English (Great Britain)'), ('fr-fr', 'French (France)')])

    def test_commands(self):
        self.assertEqual(speaker.Engine('say', 'say').command(150, 'Daniel')[0],
                         ['say', '-v', 'Daniel', '-r', '150', '-f', '-'])
        self.assertEqual(speaker.Engine('espeak-ng', 'e').command(None, None)[0], ['e', '--stdin'])
        argv, env = speaker.Engine('windows', 'ps').command(230, 'Zira')
        self.assertEqual((env['UMM_SPEAK_RATE'], env['UMM_SPEAK_VOICE']), ('2', 'Zira'))

    def test_fields_by_meta_and_in_order(self):
        class M:
            pass

        def fields(*tlvs):
            from umm.core.tlv import TLVBuffer
            m = M()
            m.tdata = TLV(type_id=0, value=b''.join(t.encode() for t in tlvs))
            return speaker.say_fields(m)
        I = IntType()
        self.assertEqual(fields(char('hi'), I.make_tlv(140), char('Fred')), ('hi', 140, 'Fred'))
        self.assertEqual(fields(char('Fred', CHAR_META_VOICE), char('hi', CHAR_META_TEXT),
                                I.make_tlv(200, meta=INT_META_RATE)), ('hi', 200, 'Fred'))
        # a relayed chess move: its own fields in front, with their own meta words
        move = [char('e2e4', 2001), char('e4', 2002), I.make_tlv(0, meta=1001),
                I.make_tlv(1, meta=1002)]
        self.assertEqual(fields(*move, char('Black check', CHAR_META_TEXT)),
                         ('Black check', None, None))
        # a field in front with no meta word is not read once one is named
        self.assertEqual(fields(char('f7f5'), I.make_tlv(3), char('Black check', CHAR_META_TEXT)),
                         ('Black check', None, None))


class SpeakerTest(_Base):

    def setUp(self):
        super().setUp()
        self.d = Path(tempfile.mkdtemp(prefix='ummsp'))
        self.addCleanup(shutil.rmtree, self.d, True)
        (self.d / 'fake.py').write_text(FAKE.format())
        fake = self.d / 'espeak-ng'      # a shell script: the Python's path may have spaces
        fake.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{self.d / "fake.py"}" "$@"\n')
        fake.chmod(0o755)
        player = self.d / 'player'
        player.write_text(fake.read_text())
        player.chmod(0o755)
        self.snd = self.d / 'sounds'
        self.snd.mkdir()
        for n in ('alarm.wav', 'slow.mp3', 'notes.txt'):
            (self.snd / n).write_bytes(b'RIFF')
        self.log = self.d / 'said.jsonl'
        self.env = dict(self.env, PATH=f"{self.d}{os.pathsep}{os.environ['PATH']}",
                        UMM_SPEAKER_ENGINE='espeak-ng', UMM_SPEAKER_PLAYER='player',
                        FAKE_LOG=str(self.log))

    def start(self, **env):
        p = subprocess.Popen([sys.executable, '-m', 'umm.modules.speaker'], cwd=ROOT,
                             env=dict(self.env, **env),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        self.assertTrue(_wait_until(lambda: 'umm_speaker' in self.rt.attached_names()
                                    or p.poll() is not None, 10))
        self.w = self.agent()
        self.said = self.watch(self.w, SP, 102)
        self.lists = self.watch(self.w, SP, 105)
        self.done = self.watch(self.w, SP, 107)
        time.sleep(0.3)
        return p

    def spoken(self):
        if not self.log.exists():
            return []
        return [json.loads(l) for l in self.log.read_text().splitlines()]

    def say(self, *tlvs):
        return self.say_with(101, *tlvs)

    def say_with(self, subtype, *tlvs):
        n = len(self.said)
        self.w.send(SP, subtype, list(tlvs))
        self.assertTrue(_wait_until(lambda: len(self.said) > n, 10))
        return said(self.said[-1])

    def state(self):
        n = len(self.lists)
        self.w.send(SP, 104, [])
        self.assertTrue(_wait_until(lambda: len(self.lists) > n, 5))
        return json.loads(decode_all(self.lists[-1].tdata.value)[0].value.rstrip(b'\x00'))

    def test_say_pace_voice_and_refusals(self):
        self.start()
        I = IntType()
        self.assertEqual(self.say(char('White check')), (True, 'White check'))
        self.assertEqual(self.say(char('Slower'), I.make_tlv(120), char('English (Great Britain)')),
                         (True, 'Slower'))
        self.assertEqual([s['args'] for s in self.spoken()],
                         [['--stdin'], ['-v', 'en-gb', '-s', '120', '--stdin']])
        self.assertEqual(self.spoken()[0]['text'], 'White check')
        ok, why = self.say(char('-x looks like an option'))
        self.assertTrue(ok, why)                         # the text is on stdin, not argv
        for tlvs, words in (([char('hi'), I.make_tlv(20)], 'a pace is 80 to 450'),
                            ([char('hi'), char('Klingon', CHAR_META_VOICE)], "no voice 'Klingon'"),
                            ([], 'needs Char[text]')):
            ok, why = self.say(*tlvs)
            self.assertFalse(ok)
            self.assertIn(words, why)
        self.assertEqual(len(self.spoken()), 3)

    def test_settings_voices_and_stop(self):
        self.start()
        st = self.state()
        self.assertEqual((st['engine'], len(st['voices']), st['rate']), ('espeak-ng', 2, None))
        self.w.send(SP, 106, [IntType().make_tlv(180, meta=INT_META_RATE), char('fr-fr')])
        self.assertTrue(_wait_until(lambda: self.done, 5))
        self.assertTrue(said(self.done[-1])[0], said(self.done[-1]))
        self.assertEqual((self.state()['rate'], self.state()['voice']), (180, 'fr-fr'))
        self.say(char('Bonjour'))
        self.assertEqual(self.spoken()[-1]['args'], ['-v', 'fr-fr', '-s', '180', '--stdin'])
        # a long Say, two waiting behind it: Stop ends it and forgets them
        n = len(self.said)
        for t in ('say this slowly', 'two', 'three'):
            self.w.send(SP, 101, [char(t)])
        self.assertTrue(_wait_until(lambda: self.spoken()[-1]['text'] == 'say this slowly', 5))
        self.w.send(SP, 103, [])
        self.assertTrue(_wait_until(lambda: len(self.said) >= n + 2, 5))
        got = [said(m) for m in self.said[n:]]
        self.assertIn((False, 'stopped: 2 not said'), got)
        self.assertIn((False, 'stopped'), got)
        time.sleep(0.5)
        self.assertEqual(self.spoken()[-1]['text'], 'say this slowly')

    def test_play_a_file(self):
        self.start()
        I = IntType()
        alarm = str(self.snd / 'alarm.wav')
        self.assertEqual(self.say_with(108, char(alarm, CHAR_META_FILENAME),
                                       I.make_tlv(2, meta=INT_META_COUNT)), (True, 'played alarm.wav'))
        self.assertEqual([s['args'] for s in self.spoken()], [[alarm], [alarm]])
        # a Play then a Say: one after the other
        n = len(self.said)
        self.w.send(SP, 108, [char(alarm)])
        self.w.send(SP, 101, [char('Wake up!')])
        self.assertTrue(_wait_until(lambda: len(self.said) == n + 2, 10))
        self.assertEqual([said(m)[1] for m in self.said[n:]], ['played alarm.wav', 'Wake up!'])
        for tlvs, words in (([char(str(self.snd / 'notes.txt'))], 'not a sound file'),
                            ([char(str(self.snd / 'gone.wav'))], 'no file'),
                            ([char(alarm), I.make_tlv(50)], '1 to 20'),
                            ([char('umm-test-none.wav')], 'no file')):      # not in the sounds folder
            ok, why = self.say_with(108, *tlvs)
            self.assertFalse(ok)
            self.assertIn(words, why)
        # Stop ends a playing file
        n = len(self.said)
        self.w.send(SP, 108, [char(str(self.snd / 'slow.mp3'))])
        self.assertTrue(_wait_until(lambda: self.spoken()[-1]['args'][0].endswith('slow.mp3'), 5))
        self.w.send(SP, 103, [])
        self.assertTrue(_wait_until(lambda: len(self.said) > n, 5))
        self.assertEqual(said(self.said[-1]), (False, 'stopped'))

    def test_no_speech_program(self):
        p = self.start(UMM_SPEAKER_ENGINE='no-such-program')
        ok, why = self.say(char('hello'))
        self.assertFalse(ok)
        self.assertIn('install espeak-ng', why)
        self.assertIsNone(p.poll())

    def test_chess_speech_rules(self):
        from umm.tools import send
        # the chess demo's words as relay rules (the program in U that says
        # them now is tested in test_u_chess)
        rules = ['Relay,RelayReplace Msg{2000,103 Int[1001] 0 Int[1002] 1} Msg{24,101 Char[text] "Black check"}',
                 'Relay,RelayReplace Msg{2000,103 Int[1001] 1 Int[1002] 2} '
                 'Msg{24,101 Char[text] "Checkmate. Black wins"}']
        relay = subprocess.Popen([sys.executable, '-m', 'umm.modules.relay'], cwd=ROOT,
                                 env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(relay)
        self.start()
        self.assertTrue(_wait_until(lambda: any('relay' in n.lower()
                                                for n in self.rt.attached_names()), 10))
        import contextlib
        import io
        for r in rules:
            with contextlib.redirect_stdout(io.StringIO()):
                self.w.send(21, 107, send.parse_message(r)[2])
        time.sleep(0.5)
        I = IntType()
        # white (0) moved and gives check: black is in check
        self.w.send(2000, 103, [char('e2e4', 2001), char('e4', 2002), char('fen', 2003),
                                I.make_tlv(0, meta=1001), I.make_tlv(1, meta=1002)])
        self.assertTrue(_wait_until(lambda: self.said, 10))
        self.assertEqual(said(self.said[-1]), (True, 'Black check'))
        self.w.send(2000, 103, [char('a', 2001), I.make_tlv(1, meta=1001), I.make_tlv(2, meta=1002)])
        self.assertTrue(_wait_until(lambda: len(self.said) == 2, 10))
        self.assertEqual([s['text'] for s in self.spoken()], ['Black check', 'Checkmate. Black wins'])
        self.assertEqual(self.spoken()[0]['args'], ['--stdin'])     # no pace taken from the move


if __name__ == '__main__':
    unittest.main()
