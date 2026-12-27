"""
umm.modules.speaker
===================
umm_speaker - says text aloud on this machine's speaker, and plays sound files.

mtype = 24  (Speaker)

Receives:
    101  Say        Char[text] what to say, [Int[rate] words a minute],
                    [Char[voice] a voice from VoiceList]
    103  Stop       -     stop speaking, and forget what is waiting
    104  Voices     -     the answer is VoiceList
    106  Settings   [Int[rate]] [Char[voice]]   the defaults for a Say that
                    gives none (Int[rate] 0 or Char[voice] "" goes back to
                    the speech program's own)
    108  Play       Char[filename] a sound file, [Int[count] times, 1-20]
Sends:
    102  Said       Bool ok, Char[text]  what was said or played, or why not
    105  VoiceList  JSON: the speech program, its voices, the defaults,
                    what is being said and how many are waiting
    107  Done       Bool ok, Char[text]  for Settings

    runumm start speaker
    Send: Speaker,Say Char "Hello from UMM"
          Speaker,Say Char "Slowly now" Int[rate] 120 Char[voice] "Daniel"
          Speaker,Play Char[filename] "alarm.wav" Int[count] 3

A relay rule makes any message speak, with no code:

    Relay,RelayReplace Msg{Observer,Started Int[index] 1}
                       Msg{Speaker,Say Char[text] "Something happened at camera 1"}

What is said or played waits its turn: one at a time, at most 20 waiting
(more are refused with Said false), so a Play then a Say sound one after
the other.  The speech program is the machine's own:
``say`` on macOS, ``espeak-ng`` (or ``espeak``) on Linux and the Raspberry
Pi (``sudo apt install espeak-ng``), and Windows' own speech.  The text
goes to it on standard input, never on a command line.  A voice is one the
program lists (Voices); a pace is 80 to 450 words a minute.

A sound file is a name in the sounds folder beside umm.conf (sounds/), or
a full path, ending .wav .mp3 .aiff .aif .m4a .ogg or .flac.  It is played
with afplay on macOS; on Linux and the Pi with ffplay, mpv or mpg123 if
there, else paplay or aplay (.wav only); on Windows with its own player
(.wav only).
"""

from __future__ import annotations

import collections
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Deque, List, Optional, Tuple

from ..agent import UMMAgent, UMMConnectionError
from ..capability import make_capability, SubtypeSpec, TLVSpec, register_capability_handler
from ..cli import standard_parser, parse_standard, apply_permanent
from ..core.messages import MType, UMMMsg
from ..core.meta import (CHAR_META_FILENAME, CHAR_META_TEXT, CHAR_META_VOICE,
                         INT_META_COUNT, INT_META_RATE)
from ..core.tlv import TLV, TLV_BOOL, TLV_INT, TLV_STRING, decode_all, split_source_router

ST_SAY, ST_SAID, ST_STOP, ST_VOICES, ST_VOICE_LIST, ST_SETTINGS, ST_DONE, ST_PLAY = range(101, 109)
TLV_JSON = 18

RATE_MIN, RATE_MAX = 80, 450
MAX_WAITING = 20
MAX_TEXT = 2000           # characters a Say may carry
SAY_TIMEOUT = 600         # seconds one Say, or one play of a file, may take
MAX_COUNT = 20            # times a Play may repeat
SOUNDS = Path(__file__).resolve().parents[2] / 'sounds'
SOUND_ENDINGS = {'.wav', '.mp3', '.aiff', '.aif', '.m4a', '.ogg', '.flac'}


# ── the speech programs ──────────────────────────────────────────────────────

_PS_SPEAK = ("Add-Type -AssemblyName System.Speech; "
             "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
             "if ($env:UMM_SPEAK_VOICE) { $s.SelectVoice($env:UMM_SPEAK_VOICE) }; "
             "if ($env:UMM_SPEAK_RATE) { $s.Rate = [int]$env:UMM_SPEAK_RATE }; "
             "$s.Speak([Console]::In.ReadToEnd())")
_PS_VOICES = ("Add-Type -AssemblyName System.Speech; "
              "(New-Object System.Speech.Synthesis.SpeechSynthesizer).GetInstalledVoices() | "
              "ForEach-Object { $_.VoiceInfo.Name + '|' + $_.VoiceInfo.Culture }")


class Engine:
    """One speech program: how to make it speak, and its voices."""

    def __init__(self, kind: str, program: str) -> None:
        self.kind = kind            # say, espeak-ng, espeak, windows
        self.program = program

    def command(self, rate: Optional[int], voice: Optional[str]) -> Tuple[List[str], dict]:
        """(argv, extra environment); the text goes on standard input."""
        env = {}
        if self.kind == 'say':
            argv = [self.program]
            if voice:
                argv += ['-v', voice]
            if rate:
                argv += ['-r', str(rate)]
            return argv + ['-f', '-'], env
        if self.kind in ('espeak-ng', 'espeak'):
            argv = [self.program]
            if voice:
                argv += ['-v', voice]
            if rate:
                argv += ['-s', str(rate)]
            return argv + ['--stdin'], env
        # windows: Rate is -10..10, about 180 words a minute at 0
        if voice:
            env['UMM_SPEAK_VOICE'] = voice
        if rate:
            env['UMM_SPEAK_RATE'] = str(max(-10, min(10, round((rate - 180) / 25))))
        return [self.program, '-NoProfile', '-Command', _PS_SPEAK], env

    def voices(self) -> List[dict]:
        """[{'id': what Say's voice names, 'name', 'lang'}]; [] if unknown."""
        try:
            if self.kind == 'say':
                out = _run([self.program, '-v', '?'])
                return parse_say_voices(out)
            if self.kind in ('espeak-ng', 'espeak'):
                return parse_espeak_voices(_run([self.program, '--voices']))
            out = _run([self.program, '-NoProfile', '-Command', _PS_VOICES])
            return [{'id': n, 'name': n, 'lang': c}
                    for n, _, c in (l.strip().partition('|') for l in out.splitlines()) if n]
        except (OSError, subprocess.SubprocessError):
            return []


def _run(argv: List[str]) -> str:
    return subprocess.run(argv, capture_output=True, text=True, timeout=20,
                          stdin=subprocess.DEVNULL).stdout


def parse_say_voices(text: str) -> List[dict]:
    """macOS `say -v ?`: 'Daniel (English (UK)) en_GB    # Hello! ...'."""
    out, seen = [], set()
    for line in text.splitlines():
        m = re.match(r'^(.+?)\s+([a-z]{2,3}[_-][A-Za-z0-9]+)\s+#', line)
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            out.append({'id': m.group(1).strip(), 'name': m.group(1).strip(),
                        'lang': m.group(2)})
    return out


def parse_espeak_voices(text: str) -> List[dict]:
    """espeak-ng --voices: 'Pty Language Age/Gender VoiceName File Other'."""
    out = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 4:
            out.append({'id': parts[1], 'name': parts[3].replace('_', ' '), 'lang': parts[1]})
    return out


def find_player() -> Optional[Tuple[str, List[str]]]:
    """(name, argv without the file) of the machine's sound player:
    UMM_SPEAKER_PLAYER names one (a program on PATH, given the file);
    else afplay on macOS, Windows' own, else ffplay, mpv, mpg123, paplay or
    aplay, the first there."""
    choice = os.environ.get('UMM_SPEAKER_PLAYER', '').strip()
    if choice:
        prog = shutil.which(choice)
        return (choice, [prog]) if prog else None
    if sys.platform == 'darwin':
        prog = shutil.which('afplay')
        return ('afplay', [prog]) if prog else None
    if sys.platform == 'win32':
        prog = shutil.which('powershell')
        return ('windows', [prog, '-NoProfile', '-Command',
                            '(New-Object Media.SoundPlayer $args[0]).PlaySync()']) if prog else None
    for name, opts in (('ffplay', ['-nodisp', '-autoexit', '-loglevel', 'error']),
                       ('mpv', ['--no-video', '--really-quiet']), ('mpg123', ['-q']),
                       ('paplay', []), ('aplay', ['-q'])):
        prog = shutil.which(name)
        if prog:
            return name, [prog] + opts
    return None


def find_engine() -> Optional[Engine]:
    """The machine's speech program: UMM_SPEAKER_ENGINE (say, espeak-ng,
    espeak, windows) chooses one; else say on macOS, Windows' own speech,
    else espeak-ng or espeak."""
    choice = os.environ.get('UMM_SPEAKER_ENGINE', '').strip().lower()
    order = [choice] if choice else (
        ['say'] if sys.platform == 'darwin' else
        ['windows'] if sys.platform == 'win32' else ['espeak-ng', 'espeak'])
    for kind in order:
        prog = shutil.which('powershell') if kind == 'windows' else shutil.which(kind)
        if prog:
            return Engine(kind, prog)
    return None


# ── the agent ────────────────────────────────────────────────────────────────

def _int(v: int) -> TLV:
    return TLV(type_id=TLV_INT, value=struct.pack('!i', v))


def _text(s: str, meta: int = CHAR_META_TEXT) -> TLV:
    return TLV(type_id=TLV_STRING, value=s.encode('utf-8', 'replace') + b'\x00', meta=meta)


def _bool(v: bool) -> TLV:
    return TLV(type_id=TLV_BOOL, value=struct.pack('!I', 1 if v else 0))


def _json(d) -> TLV:
    return TLV(type_id=TLV_JSON, value=json.dumps(d).encode('utf-8') + b'\x00')


def say_fields(msg: UMMMsg) -> Tuple[Optional[str], Optional[int], Optional[str]]:
    """(text, rate, voice) from a Say or Settings: by meta word, else in
    order among the fields with none (the first Char is the text, a second
    the voice, the first Int the rate).  Fields with another meta word are
    not the speaker's: a relayed message keeps the caught message's fields
    in front (a chess move's Char[san-move], Int[1001] ...).  With Char[text]
    named, the voice and pace are read only by name: what has no meta word
    came in front, not from the Say."""
    tlvs = decode_all(msg.tdata.value) if msg.tdata and msg.tdata.value else []
    tlvs, _ = split_source_router(tlvs)
    chars, ints = [], []
    text = voice = None
    rate = None
    for t in tlvs:
        if t.type_id == TLV_STRING:
            v = t.value.rstrip(b'\x00').decode('utf-8', 'replace')
            if t.meta == CHAR_META_VOICE:
                voice = v
            elif t.meta == CHAR_META_TEXT and text is None:
                text = v
            elif t.meta == 0:
                chars.append(v)
        elif t.type_id == TLV_INT and len(t.value) >= 4:
            v = struct.unpack('!i', t.value[:4])[0]
            if t.meta == INT_META_RATE:
                rate = v
            elif t.meta == 0:
                ints.append(v)
    if text is None and chars:          # the text by position: so may the rest be
        text = chars.pop(0)
        if voice is None and chars:
            voice = chars.pop(0)
        if rate is None and ints:
            rate = ints[0]
    return text, rate, voice


def play_fields(msg: UMMMsg) -> Tuple[Optional[str], Optional[int]]:
    """(filename, count) from a Play: Char[filename] and Int[count], else
    the first Char with no meta word, and then the first such Int."""
    tlvs = decode_all(msg.tdata.value) if msg.tdata and msg.tdata.value else []
    tlvs, _ = split_source_router(tlvs)
    name = count = None
    plain_c, plain_i = [], []
    for t in tlvs:
        if t.type_id == TLV_STRING:
            v = t.value.rstrip(b'\x00').decode('utf-8', 'replace')
            if t.meta == CHAR_META_FILENAME and name is None:
                name = v
            elif t.meta == 0:
                plain_c.append(v)
        elif t.type_id == TLV_INT and len(t.value) >= 4:
            v = struct.unpack('!i', t.value[:4])[0]
            if t.meta == INT_META_COUNT and count is None:
                count = v
            elif t.meta == 0:
                plain_i.append(v)
    if name is None and plain_c:        # the file by position: so may the count be
        name = plain_c[0]
        if count is None and plain_i:
            count = plain_i[0]
    return name, count


def capability(mtype: int, name: str):
    T = TLVSpec
    return make_capability(
        what='Speaker', instance=name, mtype=mtype,
        description="Says text aloud on this machine's speaker, at a pace and in a "
                    "voice of your choice, and plays sound files: one at a time.",
        subtypes=[
            SubtypeSpec(ST_SAY, 'Say', 'Say this aloud.', 'in', input_tlvs=[
                T(8, 'Char', 'What to say.', meta=CHAR_META_TEXT),
                T(2, 'Int', f'Words a minute, {RATE_MIN} to {RATE_MAX} (default: the '
                            'Settings, else the speech program\'s own).',
                  meta=INT_META_RATE, required=False, minimum=RATE_MIN, maximum=RATE_MAX),
                T(8, 'Char', 'A voice from VoiceList.', meta=CHAR_META_VOICE, required=False)],
                        response_subtype=ST_SAID),
            SubtypeSpec(ST_SAID, 'Said', 'It was said or played (after it ends), or why '
                        'not.', 'out', responds_to=ST_SAY,
                        output_tlvs=[T(7, 'Bool', 'Said.'),
                                     T(8, 'Char', 'What was said, or why not.',
                                       meta=CHAR_META_TEXT)]),
            SubtypeSpec(ST_STOP, 'Stop', 'Stop speaking, and forget what is waiting.', 'in'),
            SubtypeSpec(ST_VOICES, 'Voices', 'Ask for the voices and the defaults.', 'in',
                        response_subtype=ST_VOICE_LIST),
            SubtypeSpec(ST_VOICE_LIST, 'VoiceList', 'JSON: engine, voices, rate, voice, '
                        'player, the sound files, speaking, waiting.', 'out', responds_to=ST_VOICES,
                        output_tlvs=[T(18, 'JSON', 'The voices and the defaults.')]),
            SubtypeSpec(ST_SETTINGS, 'Settings', 'The pace and voice for a Say that gives '
                        'none (0 or "" for the speech program\'s own).', 'in', input_tlvs=[
                T(2, 'Int', 'Words a minute.', meta=INT_META_RATE, required=False),
                T(8, 'Char', 'A voice.', meta=CHAR_META_VOICE, required=False)],
                        response_subtype=ST_DONE),
            SubtypeSpec(ST_DONE, 'Done', 'Whether Settings worked.', 'out',
                        responds_to=ST_SETTINGS,
                        output_tlvs=[T(7, 'Bool', 'It worked.'),
                                     T(8, 'Char', 'What happened.', meta=CHAR_META_TEXT)]),
            SubtypeSpec(ST_PLAY, 'Play', 'Play a sound file, after anything waiting.', 'in',
                        input_tlvs=[
                T(8, 'Char', 'A file in the sounds folder (sounds/ beside umm.conf), or a '
                             'full path: .wav .mp3 .aiff .m4a .ogg .flac.',
                  meta=CHAR_META_FILENAME),
                T(2, 'Int', f'How many times, 1 to {MAX_COUNT} (default 1).',
                  meta=INT_META_COUNT, required=False, minimum=1, maximum=MAX_COUNT)],
                        response_subtype=ST_SAID),
        ],
        gui_panel='speaker')


class Speaker:
    def __init__(self, agent: UMMAgent, mtype: int, engine: Optional[Engine],
                 sounds: Path = SOUNDS) -> None:
        self.agent = agent
        self.mtype = mtype
        self.engine = engine
        self.sounds = sounds
        self.rate: Optional[int] = None
        self.voice: Optional[str] = None
        self._voices: Optional[List[dict]] = None
        self.lock = threading.Lock()
        self.waiting: Deque[dict] = collections.deque()
        self.wake = threading.Condition(self.lock)
        self.speaking: Optional[str] = None
        self.proc: Optional[subprocess.Popen] = None
        self.stops = 0                  # Stops so far: one that comes as a Say starts still stops it
        self.recent: Deque[dict] = collections.deque(maxlen=10)
        threading.Thread(target=self._worker, name='speaker', daemon=True).start()

    # -- checks ----------------------------------------------------------------

    def voices(self) -> List[dict]:
        if self._voices is None:
            self._voices = self.engine.voices() if self.engine else []
        return self._voices

    def voice_id(self, voice: str) -> Tuple[Optional[str], str]:
        """(the program's name for the voice, '') or (None, why not)."""
        listed = self.voices()
        if not listed:
            return voice, ''                 # the program did not say: let it judge
        v = voice.strip().lower()
        for d in listed:
            if v in (d['id'].lower(), d['name'].lower()):
                return d['id'], ''
        # macOS lists 'Daniel (English (UK))': 'Daniel' is enough if only one
        near = [d for d in listed if d['id'].lower().startswith(v + ' (')]
        if len(near) == 1:
            return near[0]['id'], ''
        return None, f"no voice '{voice}' here (Voices lists them)"

    @staticmethod
    def rate_problem(rate: int) -> str:
        if not RATE_MIN <= rate <= RATE_MAX:
            return f"a pace is {RATE_MIN} to {RATE_MAX} words a minute, not {rate}"
        return ''

    def sound_file(self, name: str) -> Tuple[Optional[Path], str]:
        """(the file to play, '') or (None, why not): a name in the sounds
        folder, or a full path; a sound file by its ending."""
        name = name.strip()
        if not name:
            return None, 'Play needs Char[filename]: a sound file'
        p = Path(name).expanduser()
        if not p.is_absolute():
            p = self.sounds / p
        if p.suffix.lower() not in SOUND_ENDINGS:
            return None, (f"'{name}' is not a sound file (" +
                          ' '.join(sorted(SOUND_ENDINGS)) + ')')
        if not p.is_file():
            return None, f"no file {p}"
        return p, ''

    def sound_files(self) -> List[str]:
        try:
            return sorted(f.name for f in self.sounds.iterdir()
                          if f.is_file() and f.suffix.lower() in SOUND_ENDINGS)[:200]
        except OSError:
            return []

    # -- handlers --------------------------------------------------------------

    def said(self, ok: bool, text: str) -> None:
        self.agent.send(self.mtype, ST_SAID, [_bool(ok), _text(text)])

    def queue(self, item: dict) -> str:
        with self.lock:
            if len(self.waiting) >= MAX_WAITING:
                return f'{MAX_WAITING} already waiting: not this one'
            self.waiting.append(item)
            self.wake.notify()
        return ''

    def on_say(self, msg: UMMMsg) -> None:
        text, rate, voice = say_fields(msg)
        why = self.accept(text, rate, voice)
        if why:
            self.said(False, why)

    def accept(self, text: Optional[str], rate: Optional[int], voice: Optional[str]) -> str:
        """Queue a Say; returns why not, or ''."""
        if self.engine is None:
            return ("no speech program here: install espeak-ng "
                    "(sudo apt install espeak-ng) and restart the speaker")
        text = (text or '').strip()
        if not text:
            return 'Say needs Char[text]: something to say'
        if len(text) > MAX_TEXT:
            return f'too long to say: at most {MAX_TEXT} characters'
        if rate:
            why = self.rate_problem(rate)
            if why:
                return why
        if voice:
            voice, why = self.voice_id(voice)
            if why:
                return why
        return self.queue({'text': text, 'rate': rate or None, 'voice': voice or None})

    def on_play(self, msg: UMMMsg) -> None:
        name, count = play_fields(msg)
        why = self.accept_play(name, count)
        if why:
            self.said(False, why)

    def accept_play(self, name: Optional[str], count: Optional[int]) -> str:
        player = find_player()
        if player is None:
            return ("no sound player here: install one "
                    "(sudo apt install alsa-utils ffmpeg) and restart the speaker")
        path, why = self.sound_file(name or '')
        if why:
            return why
        count = 1 if count is None else count
        if not 1 <= count <= MAX_COUNT:
            return f'Int[count] is how many times, 1 to {MAX_COUNT}, not {count}'
        return self.queue({'file': str(path), 'count': count, 'player': player})

    def on_stop(self, msg: UMMMsg) -> None:
        with self.lock:
            dropped = len(self.waiting)
            self.waiting.clear()
            self.stops += 1
            proc = self.proc
        if proc and proc.poll() is None:
            proc.terminate()
        if dropped:
            self.said(False, f'stopped: {dropped} not said')

    def state(self) -> dict:
        with self.lock:
            player = find_player()
            return {'engine': self.engine.kind if self.engine else None,
                    'player': player[0] if player else None, 'sounds': str(self.sounds),
                    'files': self.sound_files(),
                    'voices': self.voices(), 'rate': self.rate, 'voice': self.voice,
                    'rate_min': RATE_MIN, 'rate_max': RATE_MAX,
                    'speaking': self.speaking, 'waiting': len(self.waiting),
                    'recent': list(self.recent)}

    def on_voices(self, msg: UMMMsg) -> None:
        self.agent.send(self.mtype, ST_VOICE_LIST, [_json(self.state())])

    def settings(self, rate: Optional[int], voice: Optional[str]) -> Tuple[bool, str]:
        if rate is None and voice is None:
            return False, 'Settings needs Int[rate] or Char[voice]'
        if rate:
            why = self.rate_problem(rate)
            if why:
                return False, why
        if voice:
            voice, why = self.voice_id(voice)
            if why:
                return False, why
        if rate is not None:
            self.rate = rate or None
        if voice is not None:
            self.voice = voice or None
        return True, (f"pace {self.rate or 'as the speech program'}"
                      f"{' words a minute' if self.rate else ''}, "
                      f"voice {self.voice or 'its own'}")

    def on_settings(self, msg: UMMMsg) -> None:
        text, rate, voice = say_fields(msg)
        if voice is None and text is not None:
            voice = text                 # Settings has no text: a lone Char is the voice
        ok, text = self.settings(rate, voice)
        self.agent.send(self.mtype, ST_DONE, [_bool(ok), _text(text)])
        if ok:
            self.on_voices(msg)

    # -- speaking and playing ----------------------------------------------------

    def _worker(self) -> None:
        while True:
            with self.lock:
                while not self.waiting:
                    self.wake.wait()
                item = self.waiting.popleft()
                stops = self.stops
                self.speaking = item.get('text') or f"playing {Path(item['file']).name}"
            if 'file' in item:
                argv = item['player'][1] + [item['file']]
                ok, what = True, f"played {Path(item['file']).name}"
                for _ in range(item['count']):
                    ok, why = self.run(argv, None, {}, stops)
                    if not ok:
                        what = why
                        break
                label = f"played {Path(item['file']).name}"
            else:
                argv, extra = self.engine.command(item['rate'] or self.rate,
                                                  item['voice'] or self.voice)
                ok, what = self.run(argv, item['text'], extra, stops)
                what = item['text'] if ok else what
                label = item['text']
            with self.lock:
                self.speaking = None
                self.recent.appendleft({'text': label, 'ok': ok, 'time': time.time(),
                                        **({} if ok else {'why': what})})
            try:
                self.said(ok, what)
            except Exception:
                pass

    def run(self, argv: List[str], text: Optional[str], extra: dict,
            stops: int) -> Tuple[bool, str]:
        """Run the speech program (the text on its standard input) or the
        player; (True, '') or (False, why not)."""
        what = Path(argv[0]).name
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE if text is not None
                                    else subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, env=dict(os.environ, **extra))
        except OSError as exc:
            return False, f'could not run {what}: {exc}'
        with self.lock:
            self.proc = proc
            stopped = self.stops != stops        # a Stop came as it started
        if stopped:
            proc.terminate()
        try:
            _, err = proc.communicate(text.encode('utf-8') if text is not None else None,
                                      timeout=SAY_TIMEOUT)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return False, f'still going after {SAY_TIMEOUT} s: stopped'
        finally:
            with self.lock:
                self.proc = None
        if proc.returncode == 0 and not stopped:
            return True, ''
        if proc.returncode < 0 or stopped:
            return False, 'stopped'
        why = err.decode('utf-8', 'replace').strip().splitlines()
        return False, f"{what}: {why[-1] if why else f'exit {proc.returncode}'}"


def main(argv=None) -> None:
    p = standard_parser("umm_speaker: says text aloud on this machine's speaker, "
                        "and plays sound files",
                        default_type=int(MType.SPEAKER), default_name='umm_speaker')
    args = parse_standard(p, argv)
    engine = find_engine()

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type, reconnect=True)
    apply_permanent(agent, args)
    speaker = Speaker(agent, args.type, engine)

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    try:
        agent.connect()
    except UMMConnectionError as exc:
        print(f"umm_speaker: {exc}", file=sys.stderr)
        sys.exit(1)
    register_capability_handler(agent, capability(args.type, args.name))
    for st, cb in ((ST_SAY, speaker.on_say), (ST_STOP, speaker.on_stop),
                   (ST_VOICES, speaker.on_voices), (ST_SETTINGS, speaker.on_settings),
                   (ST_PLAY, speaker.on_play)):
        agent.register(mtype=args.type, subtype=st, callback=cb)
    if engine:
        print(f"[SPEAKER] {args.name} (mtype {args.type}): ready, speaking with "
              f"{engine.kind} ({len(speaker.voices())} voices)", flush=True)
    else:
        print(f"[SPEAKER] {args.name} (mtype {args.type}): no speech program found: "
              f"install espeak-ng (sudo apt install espeak-ng), then restart it", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
