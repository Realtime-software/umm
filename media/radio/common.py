"""
media/radio/common.py
========================
What the radio agents share: their message types, the meta words that name
their fields, helpers to build and read those fields, and the frame splitter
that cuts an MP3 or AAC stream into chunks that join up again seamlessly.

Messages (field order as sent; every field but the first carries a meta, so
subscribers can match any of them by name wherever it is):

  5500 Radio      101 AudioChunk   Int[index] station  Int[seq]  UTime[start]
                                   Int[duration-ms]  Int[bitrate]  Char[codec]
                                   Char[title]  Raw[audio]
                  102 Listen       Int[index] station  Char[url]  [Int[duration-ms]]
                                   [Bool[loop]]
                  103 Stop         Int[index] station
                  104 CaptureStatus [Int[index] station]
                  105 CaptureState Int[index] station  Char[state]  Char[url]
                                   Char[title]  Char[station-name]  Int[seq]
                                   Int[duration-ms]
                  106 Search       Char[text] a station's name (or part of it)
                  107 SearchResults JSON: the stations found that can be played
  5501 Transcript 101 Transcript   Int[index] station  Int[seq]  UTime[start]
                                   Int[duration-ms]  Char[text]
  5502 Clip       101 ClipRequest  Int[index] clip  Char[word]  Int[before]
                                   Int[after]  [Int[station]]
                  102 ClipCancel   Int[index] clip  [Char[word]]
                  103 ClipStatus   -
                  104 ClipList     JSON
                  105 ClipAudio    Int[index] clip  Int[station] + AudioChunk's fields
                  106 ClipText     Int[index] clip  Int[station] + Transcript's fields
                  107 ClipMatch    Int[index] clip  Int[station]  Int[seq]
                                   Char[word]  Char[text]

  5504 Mic        the microphone (mic.py): Wait, Record, Stop, Finish, Settings,
                  MicStatus, Monitor in; MicState, Level, Loud, Quiet,
                  RecordingStarted, RecordingEnded out, and its recordings as
                  AudioChunks of a station of its own
  5505 Recorder   saves stations to files (recorder.py): Keep, Drop, KeepClip,
                  DropClip, Settings, RecorderStatus, Name in; RecorderState, Saved,
                  Named out

A chunk is a whole number of the stream's own frames, so chunks played one
after another sound exactly like the stream: nothing is decoded or encoded.
"""

from __future__ import annotations

import struct
from typing import Dict, Iterator, List, Optional, Tuple

from umm.core.registry import registry
from umm.core.tlv import decode_all
from umm.core.meta import INT_META_DAYS, INT_META_INDEX, UTIME_META_START, CHAR_META_TEXT
from umm.types.builtin import IntType, StringType, RawType, UTimeType

MT_RADIO      = 5500
MT_TRANSCRIPT = 5501
MT_CLIP       = 5502
MT_MIC        = 5504
MT_RECORDER   = 5505

AUDIO_CHUNK   = 101
LISTEN        = 102     # to the capture agent: listen to this source
STOP          = 103     # to the capture agent: stop listening
CAPTURE_STATUS = 104    # to the capture agent: say what you are doing
CAPTURE_STATE = 105     # from the capture agent: what it is doing
SEARCH        = 106     # to the capture agent: find stations by name
SEARCH_RESULTS = 107    # from the capture agent: the stations found, JSON
TRANSCRIPT    = 101
CLIP_REQUEST  = 101
CLIP_CANCEL   = 102
CLIP_STATUS   = 103
CLIP_LIST     = 104
CLIP_AUDIO    = 105
CLIP_TEXT     = 106
CLIP_MATCH    = 107
# Mic (5504)
MIC_WAIT      = 101     # wait for a sound loud enough, then record
MIC_RECORD    = 102     # record now
MIC_STOP      = 103     # stop now: end a recording, stop listening
MIC_FINISH    = 104     # let a recording end as usual, then stop listening
MIC_SETTINGS  = 105     # change the settings
MIC_STATUS    = 106     # say what you are doing
MIC_STATE     = 107     # what it is doing
MIC_MONITOR   = 108     # open the microphone for a while just to send its level
MIC_LEVEL     = 110     # the level, every so often
MIC_LOUD      = 111     # the sound reached the trigger level
MIC_QUIET     = 112     # and has been quiet for the countdown since
MIC_STARTED   = 113     # a recording started
MIC_ENDED     = 114     # a recording ended
# Recorder (5505)
REC_KEEP      = 101     # save a station's audio and transcripts
REC_DROP      = 102     # stop saving a station
REC_KEEP_CLIP = 103     # save a clip
REC_DROP_CLIP = 104
REC_SETTINGS  = 105     # how long to keep files
REC_STATUS    = 106
REC_STATE     = 107     # JSON: what it is saving, and the latest files
REC_SAVED     = 108     # a file is finished
REC_NAME      = 109     # the name of a station's next file
REC_NAMED     = 110     # the answer: done, or why not
REC_SET       = 111     # the answer to Settings: done, or why not

# Application meta words (named in media/radio/radio.conf [meta])
META_SEQ       = 1100   # Int: chunk number, from 1, per capture run
META_DURATION  = 1101   # Int: chunk length in milliseconds
META_BITRATE   = 1102   # Int: kbit/s
META_CODEC     = 1103   # Char: mp3 or aac
META_TITLE     = 1104   # Char: the station's "now playing" title
META_AUDIO     = 1105   # Raw: the chunk's frames
META_TEXT      = CHAR_META_TEXT   # Char: what was said (the built-in text, 11)
META_WORD      = 1107   # Char: the word or phrase a clip waits for
META_BEFORE    = 1108   # Int: seconds of audio to send from before the match
META_AFTER     = 1109   # Int: seconds to keep sending after the match
META_STATION   = 1110   # Int: the station, where Int[index] is a clip
META_LOOP      = 1111   # Bool: play a file again when it ends
META_STATE     = 1112   # Char: what the capture agent is doing
META_STATION_NAME = 1113  # Char: the station's own name for itself
META_COUNTRY   = 1114   # Char: a country's name or two-letter code, for Search
# the microphone agent (mic.py) and the recorder (recorder.py)
META_TRIGGER   = 1115   # Int: the level (0-100) that starts a recording
META_MODE      = 1116   # Char: timer or threshold
META_LENGTH    = 1117   # Int: seconds a Timer recording lasts (0: until stopped)
META_THRESHOLD = 1118   # Int: the level that keeps a Threshold recording going
META_COUNTDOWN = 1119   # Int: seconds of quiet that end a Threshold recording
META_PRE       = 1120   # Int: seconds kept from before the trigger
META_TRIM      = 1121   # Int: seconds after the last sound that end a recording
META_RETRIGGER = 1122   # Bool: wait for the next sound when a recording ends
META_EVERY     = 1123   # Int: ms between Level messages (0: none)
META_DEVICE    = 1124   # Char: the microphone (default, a device, or file:NAME)
META_LEVEL     = 1125   # Int: the sound level, 0 (silence) to 100 (loudest)
META_RUN       = 1126   # Int: a run: the recordings of one Wait or Record
META_NUMBER    = 1127   # Int: a recording's number in its run
META_CAUSE     = 1128   # Char: what started a recording: trigger or hand
META_WHY       = 1129   # Char: what ended it: timer, quiet, trim, stop, finish, ended
META_SECONDS   = 1130   # Int: seconds (Monitor's length)
META_FILE      = 1131   # Char: a file the recorder saved, inside its folder
META_DAYS      = INT_META_DAYS   # Int: days the recorder keeps files (0: always): UMM's own word
META_MINUTES   = 1133   # Int: minutes of a station in one file
META_CLIP      = 1134   # Int: a clip number, for the recorder
META_OK        = 1135   # Bool: a request was done (true) or refused (false)
META_FOLDER    = 1136   # Char: the recorder's folder

INT, CHAR, RAW, UTIME = IntType(), StringType(), RawType(), UTimeType()


# ── fields ─────────────────────────────────────────────────────────────────────

def fields(msg) -> Dict[Tuple[str, int], object]:
    """A message's fields keyed by (type name, meta): the first of each wins."""
    out: Dict[Tuple[str, int], object] = {}
    for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
        h = registry.get_by_id(t.type_id)
        if h is None:
            continue
        key = (h.TYPE_NAME, t.meta)
        if key not in out:
            try:
                out[key] = h.unpack(t.value)
            except Exception:
                pass
    return out


def chunk_tlvs(station: int, seq: int, start: float, duration_ms: int,
               bitrate: int, codec: str, title: str, audio: bytes) -> list:
    return [INT.make_tlv(station, meta=INT_META_INDEX),
            INT.make_tlv(seq, meta=META_SEQ),
            UTIME.make_tlv(start, meta=UTIME_META_START),
            INT.make_tlv(duration_ms, meta=META_DURATION),
            INT.make_tlv(bitrate, meta=META_BITRATE),
            CHAR.make_tlv(codec, meta=META_CODEC),
            CHAR.make_tlv(title, meta=META_TITLE),
            RAW.make_tlv(audio, meta=META_AUDIO)]


def text_tlvs(station: int, seq: int, start: float, duration_ms: int, text: str) -> list:
    return [INT.make_tlv(station, meta=INT_META_INDEX),
            INT.make_tlv(seq, meta=META_SEQ),
            UTIME.make_tlv(start, meta=UTIME_META_START),
            INT.make_tlv(duration_ms, meta=META_DURATION),
            CHAR.make_tlv(text, meta=META_TEXT)]


def chunk_from(f: dict) -> Optional[dict]:
    """The chunk in an AudioChunk's or a ClipAudio's fields, or None."""
    audio = f.get(('Raw', META_AUDIO))
    seq = f.get(('Int', META_SEQ))
    if audio is None or seq is None:
        return None
    return {'station': f.get(('Int', META_STATION), f.get(('Int', INT_META_INDEX), 0)),
            'seq': seq, 'start': f.get(('UTime', UTIME_META_START), 0.0),
            'duration_ms': f.get(('Int', META_DURATION), 0),
            'bitrate': f.get(('Int', META_BITRATE), 0),
            'codec': f.get(('Char', META_CODEC), ''),
            'title': f.get(('Char', META_TITLE), ''), 'audio': audio}


# ── sending from threads ───────────────────────────────────────────────────────

class Outbox:
    """Sends messages in order on a thread of its own, so an agent can send
    while it holds its own lock: agent.send from another thread waits for the
    agent's event loop, which may itself be waiting for that lock."""

    def __init__(self, agent, say=print) -> None:
        import queue
        import threading
        self.agent, self.say = agent, say
        self.q = queue.Queue()
        threading.Thread(target=self.run, daemon=True).start()

    def send(self, **kw) -> None:
        self.q.put(kw)

    def run(self) -> None:
        while True:
            kw = self.q.get()
            try:
                self.agent.send(**kw)
            except Exception as exc:
                self.say(f"send failed: {exc}")
            finally:
                self.q.task_done()

    def flush(self) -> None:
        """Wait until everything queued has gone (for tests, and on stopping)."""
        self.q.join()


# ── frames ─────────────────────────────────────────────────────────────────────

_MP3_BITRATES = {   # (MPEG-1?, layer) -> kbit/s by index
    (True, 3):  [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],
    (True, 2):  [0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384],
    (False, 3): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
    (False, 2): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
}
_MP3_RATES = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}
_AAC_RATES = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050,
              16000, 12000, 11025, 8000, 7350]


def frame_at(buf: bytes, i: int) -> Optional[Tuple[int, float, str]]:
    """(length in bytes, duration in seconds, codec) of a frame at buf[i], or None."""
    if i + 7 > len(buf) or buf[i] != 0xFF or (buf[i + 1] & 0xE0) != 0xE0:
        return None
    b1, b2 = buf[i + 1], buf[i + 2]
    if (b1 & 0xF6) == 0xF0:                                # AAC in ADTS
        sr = (b2 >> 2) & 0x0F
        if sr >= len(_AAC_RATES):
            return None
        length = ((buf[i + 3] & 3) << 11) | (buf[i + 4] << 3) | (buf[i + 5] >> 5)
        if length < 7:
            return None
        blocks = (buf[i + 6] & 3) + 1
        return length, 1024 * blocks / _AAC_RATES[sr], 'aac'
    version, layer = (b1 >> 3) & 3, 4 - ((b1 >> 1) & 3)   # layer bits 01 = III, 10 = II
    if version == 1 or layer not in (2, 3):                # reserved, or layer I
        return None
    mpeg1 = version == 3
    bi, si, pad = b2 >> 4, (b2 >> 2) & 3, (b2 >> 1) & 1
    if bi in (0, 15) or si == 3:
        return None
    kbps, rate = _MP3_BITRATES[(mpeg1, layer)][bi], _MP3_RATES[version][si]
    if layer == 3 and not mpeg1:
        length, samples = 72 * kbps * 1000 // rate + pad, 576
    else:
        length, samples = 144 * kbps * 1000 // rate + pad, 1152
    return length, samples / rate, 'mp3'


class FrameSplitter:
    """Feed it stream bytes; it gives back whole frames, resyncing past junk.

    A frame is accepted only when another frame header follows it, so a stray
    0xFF in the data or a broken frame after a dropout is skipped, not passed on.
    """

    def __init__(self) -> None:
        self.buf = b''
        self.skipped = 0
        self._started = False

    def feed(self, data: bytes) -> Iterator[Tuple[bytes, float, str]]:
        self.buf += data
        if not self._started:
            if len(self.buf) < 10:
                return
            if self.buf[:3] == b'ID3':                     # tag at the start of a file
                size = 10 + ((self.buf[6] & 0x7F) << 21 | (self.buf[7] & 0x7F) << 14
                             | (self.buf[8] & 0x7F) << 7 | (self.buf[9] & 0x7F))
                if len(self.buf) < size:
                    return
                self.buf = self.buf[size:]
            self._started = True
        i, buf = 0, self.buf
        while True:
            f = frame_at(buf, i)
            if f is None:
                if i + 7 > len(buf):
                    break
                i += 1
                self.skipped += 1
                continue
            length, dur, codec = f
            end = i + length
            if end + 7 > len(buf):
                break                                      # wait for the next header
            if frame_at(buf, end) is None or frame_at(buf, end)[2] != codec:
                i += 1
                self.skipped += 1
                continue
            yield buf[i:end], dur, codec
            i = end
        self.buf = buf[i:]


def frames_of(data: bytes) -> List[Tuple[bytes, float, str]]:
    """Every whole frame in a chunk's audio, which holds nothing but frames."""
    out, i = [], 0
    while i < len(data):
        f = frame_at(data, i)
        if f is None or i + f[0] > len(data):
            i += 1
            continue
        out.append((data[i:i + f[0]], f[1], f[2]))
        i += f[0]
    return out


# ── capabilities: what each agent tells the console and anyone who asks ──────

MT_PLAYER = 5503        # the player sends nothing: its mtype only names it


def _caps():
    from umm.capability import make_capability, SubtypeSpec, TLVSpec
    T = TLVSpec
    chunk = [T(2, 'Int', 'Station.', meta=INT_META_INDEX),
             T(2, 'Int', 'Chunk number, from 1.', meta=META_SEQ),
             T(9, 'UTime', 'When its first sound went out.', meta=UTIME_META_START),
             T(2, 'Int', 'Length.', unit='ms', meta=META_DURATION),
             T(2, 'Int', 'Bitrate.', unit='kbit/s', meta=META_BITRATE),
             T(8, 'Char', 'mp3 or aac.', meta=META_CODEC),
             T(8, 'Char', 'The station\'s now-playing title.', meta=META_TITLE),
             T(1, 'Raw', 'The chunk: whole frames of the stream.', meta=META_AUDIO)]
    text = chunk[:4] + [T(8, 'Char', 'What was said.', meta=META_TEXT)]
    clip_id = T(2, 'Int', 'Clip number: whoever listens for it gets the clip.',
                meta=INT_META_INDEX, default='7')
    station = T(2, 'Int', 'The station.', meta=META_STATION)
    return {
        'capture': lambda mtype, source: make_capability(
            what='RadioCapture', instance=source, mtype=mtype,
            description='Listens to internet radio stations, any number at once, and publishes '
                        'them as AudioChunk messages, each a whole number of the stream\'s '
                        'frames. Listen starts or changes a station, Stop ends one.',
            subtypes=[
                SubtypeSpec(LISTEN, 'Listen', 'Stop the current source and listen to this one.',
                            'in', input_tlvs=[
                                T(2, 'Int', 'The station number: a new one starts another '
                                            'station, one in use changes it.',
                                  meta=INT_META_INDEX, default='1'),
                                T(8, 'Char', 'Stream or playlist URL (http or https), or a '
                                             'file in the agent\'s --files folder.', meta=2),
                                T(2, 'Int', 'Chunk length.', unit='ms', meta=META_DURATION,
                                  required=False, default='10000', minimum=1000, maximum=60000),
                                T(7, 'Bool', 'Play a file again when it ends.', meta=META_LOOP,
                                  required=False)]),
                SubtypeSpec(STOP, 'Stop', 'Stop a station (or, with no number, all of them); '
                            'the agent stays attached.', 'in',
                            input_tlvs=[T(2, 'Int', 'The station (empty: all).',
                                          meta=INT_META_INDEX, required=False)]),
                SubtypeSpec(CAPTURE_STATUS, 'CaptureStatus', 'Ask what it is doing.', 'in',
                            response_subtype=CAPTURE_STATE,
                            input_tlvs=[T(2, 'Int', 'The station (empty: every one).',
                                          meta=INT_META_INDEX, required=False)]),
                SubtypeSpec(CAPTURE_STATE, 'CaptureState', 'What it is doing: on every change, '
                            'and for CaptureStatus.', 'out', output_tlvs=[
                                chunk[0],
                                T(8, 'Char', 'connecting, listening, reconnecting, stopped, '
                                             'ended, or failed: why.', meta=META_STATE),
                                T(8, 'Char', 'The source.', meta=2),
                                T(8, 'Char', 'Now playing.', meta=META_TITLE),
                                T(8, 'Char', 'The station\'s name for itself.',
                                  meta=META_STATION_NAME),
                                T(2, 'Int', 'The last chunk sent.', meta=META_SEQ),
                                T(2, 'Int', 'Chunk length.', unit='ms', meta=META_DURATION)]),
                SubtypeSpec(SEARCH, 'Search', 'Find stations in the Radio Browser directory '
                            '(radio-browser.info), most listened-to first: only those it can '
                            'play, MP3 or AAC and not HLS.  With no name and no country, the '
                            'most listened-to stations of all.', 'in',
                            response_subtype=SEARCH_RESULTS,
                            input_tlvs=[T(8, 'Char', 'The station\'s name, or part of it.',
                                          meta=CHAR_META_TEXT, required=False),
                                        T(8, 'Char', 'A country: its name or two-letter code '
                                          '(AU, GB).', meta=META_COUNTRY, required=False)]),
                SubtypeSpec(SEARCH_RESULTS, 'SearchResults', 'JSON: query, and stations: name, '
                            'url, codec, bitrate, country, language, homepage (or error).',
                            'out', responds_to=SEARCH,
                            output_tlvs=[T(18, 'JSON', 'The results.')]),
                SubtypeSpec(AUDIO_CHUNK, 'AudioChunk', 'A few seconds of the station.',
                            'out', output_tlvs=chunk)]),
        'player': lambda mtype, url: make_capability(
            what='RadioPlayer', instance=url, mtype=mtype,
            description='Puts AudioChunk messages back together as one unbroken stream, '
                        'and plays it on a web page.' + (f' Listen at {url}' if url else ''),
            subtypes=[]),
        'transcriber': lambda mtype, model: make_capability(
            what='RadioTranscriber', instance=model, mtype=mtype,
            description='Writes down what was said in each AudioChunk, with Whisper on '
                        'this machine.',
            subtypes=[SubtypeSpec(TRANSCRIPT, 'Transcript', 'What was said in one chunk: '
                                  'the same station, seq and start as its AudioChunk.',
                                  'out', output_tlvs=text)]),
        'clipper': lambda mtype: make_capability(
            what='RadioClipper', mtype=mtype,
            description='Keeps the last few minutes of every station; when the router finds '
                        'a word in a transcript, sends the audio and transcripts around it.',
            subtypes=[
                SubtypeSpec(CLIP_REQUEST, 'ClipRequest', 'Add a word to a clip: the audio '
                            'around it is sent each time it is said. A clip can wait for '
                            'several words; the same word again changes its times.', 'in',
                            input_tlvs=[
                                clip_id,
                                T(8, 'Char', 'The word or words (case is ignored).', meta=META_WORD),
                                T(2, 'Int', 'Seconds of audio from before it.', unit='s',
                                  meta=META_BEFORE, default='30', minimum=0),
                                T(2, 'Int', 'Seconds to keep sending after it.', unit='s',
                                  meta=META_AFTER, default='60', minimum=0),
                                T(2, 'Int', 'Only this station.', meta=META_STATION,
                                  required=False)]),
                SubtypeSpec(CLIP_CANCEL, 'ClipCancel', 'Stop waiting for one of a clip\'s '
                            'words, or (with no word) for all of them.', 'in',
                            input_tlvs=[clip_id, T(8, 'Char', 'The word to stop waiting for '
                                                   '(empty: every word of the clip).',
                                                   meta=META_WORD, required=False)]),
                SubtypeSpec(CLIP_STATUS, 'ClipStatus', 'Ask for the clips.', 'in',
                            response_subtype=CLIP_LIST),
                SubtypeSpec(CLIP_LIST, 'ClipList', 'The clips asked for, and the latest '
                            'matches, as JSON.', 'out',
                            output_tlvs=[T(18, 'JSON', '{"clips": [clip, word, before, after, '
                                                       'station, matches, sending], "recent": '
                                                       '[time, clip, station, seq, word, text]}')]),
                SubtypeSpec(CLIP_AUDIO, 'ClipAudio', 'Audio of a clip.', 'out',
                            output_tlvs=[clip_id, station] + chunk[1:]),
                SubtypeSpec(CLIP_TEXT, 'ClipText', 'A transcript in a clip.', 'out',
                            output_tlvs=[clip_id, station] + text[1:]),
                SubtypeSpec(CLIP_MATCH, 'ClipMatch', 'The word was said.', 'out',
                            output_tlvs=[clip_id, station, chunk[1],
                                         T(8, 'Char', 'The word.', meta=META_WORD),
                                         T(8, 'Char', 'What was said.', meta=META_TEXT)]),
            ]),
    }


def capability(kind: str, *args):
    """The capability of one of the radio agents: capture, player, transcriber, clipper."""
    return _caps()[kind](*args)
