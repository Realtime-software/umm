"""
examples/radio/clipper.py
=========================
Radio Clip Agent - "send me the audio when Australia is mentioned, from 30
seconds before to a minute after".  It keeps the last few minutes of every
station, and when a word it was asked for turns up in a transcript, sends the
audio and the transcripts around it as ClipAudio and ClipText.

mtype = 5502  (Clip)

Receives:
    101  ClipRequest  Int[index] clip, Char[word], Int[before] s, Int[after] s,
                      [Int[station]] - only this station (default: all)
    102  ClipCancel   Int[index] clip, [Char[word]] - that word only (default: all)
    103  ClipStatus   -            - the answer is ClipList
    5500,101 AudioChunk, 5501,101 Transcript   - every station's
Sends:
    104  ClipList     JSON         - {"clips": the words asked for and how many matches,
                                      "recent": the latest matches}
    105  ClipAudio    Int[index] clip, Int[station], then the AudioChunk's fields
    106  ClipText     Int[index] clip, Int[station], then the Transcript's fields
    107  ClipMatch    Int[index] clip, Int[station], Int[seq], Char[word], Char[text]

    python3 -m examples.radio.clipper
    Send: Clip,ClipRequest Int[index] 7 Char[word] "Australia" Int[before] 30 Int[after] 60
    Play: python3 -m examples.radio.player --clip 7

The word is found by the router, not by this agent: each ClipRequest becomes
a subscription to Transcript messages whose Char[text] has the word as a
whole word (the Char "word" match: any case, so "men" finds "Men's" but not
"government"; to catch "Australian" too, add it as another word).  What the router
cannot do is send audio from before the match, because it keeps no messages.
That is this agent's part: it keeps --keep seconds of each station (default
300), sends the chunks from Int[before] seconds before the matching chunk,
then the chunks that follow until Int[after] seconds after it.  Another match
inside that time makes it longer.

A clip can wait for several words: each ClipRequest adds a word to its clip
(Int[index]), as a subscription of its own, with its own before and after, so
the clip is sent when any of them is said.  A ClipRequest for a word the clip
already has changes its times; ClipCancel with a Char[word] takes that word
away, and without one takes the whole clip away.

Like a RelayRequest, a ClipRequest can come from anyone, and the clip goes to
whoever subscribes to its Int[index]: the agent doesn't know or care who
asked.
"""

from __future__ import annotations

import collections
import json
import signal
import time
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.core.meta import INT_META_INDEX, UTIME_META_START
from umm.types._base import MatchOp
from umm.types.builtin import JsonType
from umm.capability import register_capability_handler
from examples.radio.common import (
    MT_RADIO, MT_TRANSCRIPT, MT_CLIP, AUDIO_CHUNK, TRANSCRIPT, CLIP_REQUEST, CLIP_CANCEL,
    CLIP_STATUS, CLIP_LIST, CLIP_AUDIO, CLIP_TEXT, CLIP_MATCH, META_SEQ, META_TEXT, META_WORD,
    META_BEFORE, META_AFTER, META_STATION, META_DURATION, INT, capability, CHAR, fields, chunk_from, chunk_tlvs, text_tlvs)

_json = JsonType()


class Clipper:
    def __init__(self, agent: UMMAgent, args) -> None:
        self.agent, self.args = agent, args
        self.audio = collections.defaultdict(collections.deque)   # station -> chunks
        self.texts = {}                                           # (station, seq) -> fields
        self.clips = {}       # clip id -> {(word, station): request}
        self.windows = {}     # (clip id, station) -> {'until': t, 'sent': set, 'texts': set}
        self.recent = collections.deque(maxlen=20)   # the latest matches, for ClipList

    # ── what comes in from the stations ───────────────────────────────────────

    def on_chunk(self, msg) -> None:
        c = chunk_from(fields(msg))
        if c is None:
            return
        q = self.audio[c['station']]
        q.append(c)
        while q and q[-1]['start'] - q[0]['start'] > self.args.keep:
            old = q.popleft()
            self.texts.pop((old['station'], old['seq']), None)
        for (clip, station), w in list(self.windows.items()):
            if station != c['station']:
                continue
            if c['start'] < w['until']:
                self.send_chunk(clip, c, w)
            else:
                del self.windows[(clip, station)]
                print(f"[CLIP] clip {clip}: station {station} done", flush=True)

    def on_transcript(self, msg) -> None:
        f = fields(msg)
        station, seq = f.get(('Int', INT_META_INDEX)), f.get(('Int', META_SEQ))
        if station is None or seq is None:
            return
        self.texts[(station, seq)] = f
        for (clip, st), w in self.windows.items():
            if st == station and seq in w['sent'] and seq not in w['texts']:
                self.send_text(clip, f, w)

    # ── clips ─────────────────────────────────────────────────────────────────

    def send_chunk(self, clip: int, c: dict, w: dict) -> None:
        if c['seq'] in w['sent']:
            return
        w['sent'].add(c['seq'])
        tlvs = chunk_tlvs(c['station'], c['seq'], c['start'], c['duration_ms'],
                          c['bitrate'], c['codec'], c['title'], c['audio'])
        tlvs[0] = INT.make_tlv(clip, meta=INT_META_INDEX)
        tlvs.insert(1, INT.make_tlv(c['station'], meta=META_STATION))
        self.agent.send(mtype=self.args.type, subtype=CLIP_AUDIO, tlvs=tlvs)
        t = self.texts.get((c['station'], c['seq']))
        if t is not None:
            self.send_text(clip, t, w)

    def send_text(self, clip: int, f: dict, w: dict) -> None:
        station, seq = f[('Int', INT_META_INDEX)], f[('Int', META_SEQ)]
        w['texts'].add(seq)
        tlvs = text_tlvs(station, seq, f.get(('UTime', UTIME_META_START), 0.0),
                         f.get(('Int', META_DURATION), 0), f.get(('Char', META_TEXT), ''))
        tlvs[0] = INT.make_tlv(clip, meta=INT_META_INDEX)
        tlvs.insert(1, INT.make_tlv(station, meta=META_STATION))
        self.agent.send(mtype=self.args.type, subtype=CLIP_TEXT, tlvs=tlvs)

    def on_match(self, clip: int, key, msg) -> None:
        req = self.clips.get(clip, {}).get(key)
        if req is None:
            return
        f = fields(msg)
        station, seq = f.get(('Int', INT_META_INDEX)), f.get(('Int', META_SEQ))
        start = f.get(('UTime', UTIME_META_START), 0.0)
        end = start + f.get(('Int', META_DURATION), 0) / 1000
        text = f.get(('Char', META_TEXT), '')
        req['matches'] += 1
        self.recent.append({'time': time.strftime('%H:%M:%S'), 'clip': clip, 'station': station,
                            'seq': seq, 'word': req['word'], 'text': text})
        print(f"[CLIP] clip {clip}: \u201c{req['word']}\u201d on station {station}, "
              f"chunk {seq}: {text}", flush=True)
        self.agent.send(mtype=self.args.type, subtype=CLIP_MATCH, tlvs=[
            INT.make_tlv(clip, meta=INT_META_INDEX), INT.make_tlv(station, meta=META_STATION),
            INT.make_tlv(seq, meta=META_SEQ), CHAR.make_tlv(req['word'], meta=META_WORD),
            CHAR.make_tlv(text, meta=META_TEXT)])
        w = self.windows.setdefault((clip, station), {'until': 0.0, 'sent': set(), 'texts': set()})
        w['until'] = max(w['until'], end + req['after'])
        self.texts[(station, seq)] = f
        for c in self.audio.get(station, ()):     # what was kept from before, and the match
            if c['start'] + c['duration_ms'] / 1000 > start - req['before'] and c['start'] < w['until']:
                self.send_chunk(clip, c, w)

    def on_request(self, msg) -> None:
        f = fields(msg)
        clip, word = f.get(('Int', INT_META_INDEX)), f.get(('Char', META_WORD))
        if clip is None or not word or not word.strip():
            print("[CLIP] ClipRequest needs Int[index] and Char[word]", flush=True)
            return
        word = word.strip()
        station = f.get(('Int', META_STATION))
        key = (word.lower(), station)
        words = self.clips.setdefault(clip, {})
        old = words.pop(key, None)
        if old is not None:                        # the same word again: new times
            self.agent.unregister(old['reg'])
        req = {'word': word, 'before': max(0, f.get(('Int', META_BEFORE), 0)),
               'after': max(0, f.get(('Int', META_AFTER), 30)), 'station': station,
               'matches': old['matches'] if old else 0}
        crit = [CHAR.make_subscription_tlv(word, MatchOp.WORD, meta=META_TEXT)]
        if station is not None:
            crit.append(INT.make_subscription_tlv(station, MatchOp.EQ, meta=INT_META_INDEX))
        req['reg'] = self.agent.register(
            mtype=MT_TRANSCRIPT, subtype=TRANSCRIPT, match_tlvs=crit,
            callback=lambda m, clip=clip, key=key: self.on_match(clip, key, m))
        words[key] = req
        print(f"[CLIP] clip {clip}: {'now' if old else 'also'} waiting for \u201c{word}\u201d"
              f"{f' on station {station}' if station is not None else ''}, "
              f"{req['before']} s before to {req['after']} s after "
              f"({len(words)} word{'s' if len(words) != 1 else ''})", flush=True)

    def cancel(self, clip: int, word: str = None, quiet: bool = False) -> None:
        """Take one word (any station) away from a clip, or the whole clip."""
        words = self.clips.get(clip, {})
        gone = [k for k in words if word is None or k[0] == word.strip().lower()]
        for k in gone:
            self.agent.unregister(words.pop(k)['reg'])
        if not words:
            self.clips.pop(clip, None)
            for k in [k for k in self.windows if k[0] == clip]:
                del self.windows[k]
        if gone and not quiet:
            what = 'cancelled' if word is None else f"no longer waiting for \u201c{word.strip()}\u201d"
            print(f"[CLIP] clip {clip}: {what}", flush=True)

    def on_cancel(self, msg) -> None:
        f = fields(msg)
        clip = f.get(('Int', INT_META_INDEX))
        if clip is not None:
            self.cancel(clip, f.get(('Char', META_WORD)) or None)

    def on_status(self, msg) -> None:
        listing = [{'clip': k, 'word': r['word'], 'before': r['before'], 'after': r['after'],
                    'station': r['station'], 'matches': r['matches'],
                    'sending': sorted(st for (c, st) in self.windows if c == k)}
                   for k, words in sorted(self.clips.items())
                   for _, r in sorted(words.items(), key=lambda kv: kv[1]['word'].lower())]
        self.agent.send(mtype=self.args.type, subtype=CLIP_LIST,
                        tlvs=[_json.make_tlv(json.dumps({'clips': listing,
                                                         'recent': list(self.recent)}))])


def main() -> None:
    p = standard_parser('UMM Radio Clip Agent: the audio around a word in the transcripts',
                        default_type=MT_CLIP, default_name='RadioClipper')
    p.add_argument('--keep', type=float, default=300,
                   help='seconds of each station to keep for Int[before] (default 300)')
    args = parse_standard(p)

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    clipper = Clipper(agent, args)

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, capability('clipper', args.type))
    agent.register(mtype=MT_RADIO, subtype=AUDIO_CHUNK, callback=clipper.on_chunk)
    agent.register(mtype=MT_TRANSCRIPT, subtype=TRANSCRIPT, callback=clipper.on_transcript)
    agent.register(mtype=args.type, subtype=CLIP_REQUEST, callback=clipper.on_request)
    agent.register(mtype=args.type, subtype=CLIP_CANCEL, callback=clipper.on_cancel)
    agent.register(mtype=args.type, subtype=CLIP_STATUS, callback=clipper.on_status)
    print(f"[CLIP] {args.name} (mtype {args.type}): ready, keeping {args.keep:g} s "
          f"of each station", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
