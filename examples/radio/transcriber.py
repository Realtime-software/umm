"""
examples/radio/transcriber.py
=============================
Radio Transcriber Agent - turns each AudioChunk into a Transcript of what was
said in it, with Whisper running on this machine (faster-whisper).

mtype = 5501  (Transcript)

Receives:
    5500,101  AudioChunk   (all stations, or one with --station)
Sends:
    101  Transcript  Int[index] station, Int[seq], UTime[start], Int[duration-ms],
                     Char[text]

    python3 -m examples.radio.transcriber                   # base.en model
    python3 -m examples.radio.transcriber --model small.en  # slower, more accurate

The Transcript carries the chunk's station, seq and start, so it can be put
beside its audio.  Each chunk is transcribed with the last --overlap seconds
of the chunk before it in front (default 2), and each word goes in the
Transcript of the chunk it ends in: a word cut in two by a chunk boundary is
heard whole, in the next chunk.

It needs faster-whisper, which is large and supports only some Python
versions, so it gets a Python of its own:

    ./runumm setup whisper

makes a virtual environment with a suitable Python in ~/.umm/whisper,
outside the project so new releases use it too, installs faster-whisper
there, and sets python = ... for this agent in umm.local.conf.  The model is
downloaded the first time (base.en about 150 MB).

--engine script reads the text for each chunk, one line per chunk, from
--script FILE instead: a stand-in for testing without Whisper.
"""

from __future__ import annotations

import os
import queue
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.core.meta import INT_META_INDEX
from umm.types._base import MatchOp
from umm.capability import register_capability_handler
from examples.radio.common import (capability, MT_RADIO, MT_TRANSCRIPT, AUDIO_CHUNK, TRANSCRIPT, INT,
                                   fields, chunk_from, frames_of, text_tlvs)

EDGE = 0.3      # seconds: a word ending this close to the end of a chunk goes in the next


class WhisperEngine:
    def __init__(self, args) -> None:
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            # exit 0: restarting would not help, so runumm leaves it stopped
            print(f"[TRANSCRIBER] faster-whisper is not installed for {sys.executable}: "
                  f"run ./runumm setup whisper (see examples/radio/README.md)", flush=True)
            sys.exit(0)
        print(f"[TRANSCRIBER] loading Whisper model {args.model} "
              f"(downloaded the first time)", flush=True)
        self.model = WhisperModel(args.model, device=args.device, compute_type='int8')
        self.language = args.language

    @staticmethod
    def decode(path: str):
        """The file as 16 kHz mono samples, which is what Whisper takes.

        Done here with PyAV (which faster-whisper brings) rather than by
        faster-whisper's own loader, which fails with newer PyAV releases.
        """
        import av
        import numpy as np
        resampler = av.AudioResampler(format='s16', layout='mono', rate=16000)
        parts = []
        with av.open(path) as container:
            for frame in container.decode(audio=0):
                for out in resampler.resample(frame) or []:
                    parts.append(out.to_ndarray().reshape(-1))
            for out in resampler.resample(None) or []:
                parts.append(out.to_ndarray().reshape(-1))
        if not parts:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(parts).astype(np.float32) / 32768.0

    def words(self, path: str):
        """(start, end, word) for every word in an audio file."""
        segments, _ = self.model.transcribe(self.decode(path), language=self.language,
                                            beam_size=1,
                                            word_timestamps=True, vad_filter=True)
        for seg in segments:
            for w in seg.words or []:
                yield w.start, w.end, w.word


class ScriptEngine:
    def __init__(self, args) -> None:
        if not args.script:
            raise SystemExit('--engine script needs --script FILE')
        self.lines = Path(args.script).read_text(encoding='utf-8').splitlines()
        self.n = 0

    def text_for_chunk(self) -> str:
        line = self.lines[self.n % len(self.lines)] if self.lines else ''
        self.n += 1
        return line.strip()


class Transcriber:
    def __init__(self, agent: UMMAgent, args) -> None:
        self.agent, self.args = agent, args
        self.jobs: queue.Queue = queue.Queue()
        self.tails = {}              # station -> (frames, seconds) at the end of its last chunk
        self.engine = (ScriptEngine(args) if args.engine == 'script'
                       else WhisperEngine(args))

    def on_chunk(self, msg) -> None:
        c = chunk_from(fields(msg))
        if c is None:
            return
        if self.jobs.qsize() >= self.args.backlog:
            dropped = self.jobs.get_nowait()
            print(f"[TRANSCRIBER] falling behind: chunk {dropped['seq']} of station "
                  f"{dropped['station']} not transcribed", flush=True)
        self.jobs.put(c)

    def text_of(self, c: dict) -> str:
        if isinstance(self.engine, ScriptEngine):
            return self.engine.text_for_chunk()
        frames = frames_of(c['audio'])
        lead_frames, lead, last_seq, codec, end = self.tails.get(c['station'],
                                                                 ([], 0.0, 0, None, 0.0))
        if c['seq'] <= last_seq or c['codec'] != codec or abs(c['start'] - end) > 2.0:
            # a new source, or a gap (the microphone's next recording, a
            # reconnect): nothing of the old in front
            lead_frames, lead = [], 0.0
        # keep the end of this chunk for the next one
        tail, secs = [], 0.0
        for frame, dur, _ in reversed(frames):
            if secs >= self.args.overlap:
                break
            tail.insert(0, frame)
            secs += dur
        self.tails[c['station']] = (tail, secs, c['seq'], c['codec'],
                                    c['start'] + c['duration_ms'] / 1000)
        audio = b''.join(lead_frames) + c['audio']
        fd, path = tempfile.mkstemp(suffix='.aac' if c['codec'] == 'aac' else '.mp3')
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(audio)
            # A word belongs to the chunk it ends in, with the boundary moved
            # EDGE seconds earlier: a word that ends right at the end of the
            # audio may be cut off there, so it waits for the next chunk,
            # which hears it whole in the overlap in front.
            total = lead + c['duration_ms'] / 1000
            words = [w for s, e, w in self.engine.words(path)
                     if (e > lead - EDGE or not lead_frames) and e <= total - EDGE]
        finally:
            os.unlink(path)
        return ''.join(words).strip()

    def work(self) -> None:
        while True:
            c = self.jobs.get()
            t = time.time()
            try:
                text = self.text_of(c)
            except Exception as exc:
                print(f"[TRANSCRIBER] chunk {c['seq']}: {exc}", flush=True)
                continue
            try:
                self.agent.send(mtype=self.args.type, subtype=TRANSCRIPT, tlvs=text_tlvs(
                    c['station'], c['seq'], c['start'], c['duration_ms'], text))
            except Exception as exc:
                print(f"[TRANSCRIBER] send failed: {exc}", flush=True)
                continue
            if not self.args.quiet:
                print(f"[TRANSCRIBER] station {c['station']} chunk {c['seq']} "
                      f"({time.time() - t:.1f} s): {text or '(nothing said)'}", flush=True)


def main() -> None:
    p = standard_parser('UMM Radio Transcriber Agent: what was said in each AudioChunk',
                        default_type=MT_TRANSCRIPT, default_name='RadioTranscriber')
    p.add_argument('--station', type=int, help='transcribe only this station')
    p.add_argument('--engine', choices=['whisper', 'script'], default='whisper')
    p.add_argument('--model', default='base.en',
                   help='Whisper model: tiny.en, base.en (default), small.en, medium.en, ...')
    p.add_argument('--language', default=None,
                   help='language code, such as en (default: the model\'s own, or detected)')
    p.add_argument('--device', default='auto', help='cpu, cuda or auto (default)')
    p.add_argument('--overlap', type=float, default=2.0,
                   help='seconds of the chunk before to transcribe in front (default 2)')
    p.add_argument('--backlog', type=int, default=4,
                   help='chunks to hold while busy before dropping the oldest (default 4)')
    p.add_argument('--script', metavar='FILE', help='text for --engine script, a line per chunk')
    p.add_argument('--quiet', action='store_true', help='don\'t print each transcript')
    args = parse_standard(p)

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    tr = Transcriber(agent, args)          # loads the model before attaching

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, capability(
        'transcriber', args.type, args.model if args.engine == 'whisper' else 'script'))
    match = ([INT.make_subscription_tlv(args.station, MatchOp.EQ, meta=INT_META_INDEX)]
             if args.station is not None else None)
    agent.register(mtype=MT_RADIO, subtype=AUDIO_CHUNK, callback=tr.on_chunk, match_tlvs=match)
    threading.Thread(target=tr.work, daemon=True).start()
    print(f"[TRANSCRIBER] {args.name} (mtype {args.type}): ready, "
          f"{args.engine}{' ' + args.model if args.engine == 'whisper' else ''}", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
