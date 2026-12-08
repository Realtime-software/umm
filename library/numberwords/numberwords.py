"""
library/numberwords/numberwords.py
==================================
Number Words - turns written numbers into numbers, and numbers into words.

    "one thousand and seventeen"  ->  1017
    "fifteen point nine"          ->  15.9
    1017                          ->  "one thousand and seventeen"

mtype = 8000  (NumberWords; move it with type = in its umm.conf section)

Receives:
    101  ToNumber    Char             - the words, e.g. "minus three point five"
    104  ToWords     Float or Int     - the number
    110  SetStyle    Char[style] british|american, Bool[and], Int[places]
                                      - how numbers are written; usually a
                                        start-up message (agent.conf)
Sends (on the channel the request came on):
    102  NumberIs    Float, Int when it is whole, Char[text] (the words asked)
    103  NotANumber  Char[text] (what was asked), Char[why]
    105  WordsAre    Char[text] (the words), Float (the number asked)
    111  StyleIs     Char[style], Bool[and], Int[places]  (after SetStyle)

Each answer's subtype follows its request's, as UMM's own replies do.

    runumm start numberwords
    Send: NumberWords,ToNumber Char "one thousand and seventeen"
    Send: NumberWords,ToWords Float 15.9

What it reads: "and" anywhere it may go, hyphens or spaces (twenty-one,
twenty one), "a hundred", "a thousand", hundreds, thousands, millions,
billions and trillions, "minus" or "negative", "point" or "dot" followed by
digits one at a time ("point nine five" = .95, with "oh", "zero" or "nought"
for 0), any letter case, commas, and numerals ("3 million", "2.5 billion",
"1,017").  Anything else is refused with NotANumber, saying which word it
did not know.

The conversions are plain functions, words_to_number() and number_to_words(),
so other code can import them.
"""

from __future__ import annotations

import re
import signal
import sys
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from pathlib import Path
from typing import List, Optional

# ── the conversions (no UMM needed) ──────────────────────────────────────────

UNITS = {
    'zero': 0, 'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5,
    'six': 6, 'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10, 'eleven': 11,
    'twelve': 12, 'thirteen': 13, 'fourteen': 14, 'fifteen': 15,
    'sixteen': 16, 'seventeen': 17, 'eighteen': 18, 'nineteen': 19,
}
TENS = {
    'twenty': 20, 'thirty': 30, 'forty': 40, 'fifty': 50, 'sixty': 60,
    'seventy': 70, 'eighty': 80, 'ninety': 90,
}
SCALES = {
    'thousand': 10 ** 3, 'million': 10 ** 6, 'billion': 10 ** 9,
    'trillion': 10 ** 12,
}
DIGITS = {'zero': 0, 'oh': 0, 'o': 0, 'nought': 0, 'naught': 0, 'one': 1,
          'two': 2, 'three': 3, 'four': 4, 'five': 5, 'six': 6, 'seven': 7,
          'eight': 8, 'nine': 9}
MINUS = ('minus', 'negative')
POINT = ('point', 'dot')
LARGEST = 10 ** 15 - 1        # "nine hundred and ninety-nine trillion ..."

_NUMERAL = re.compile(r'^\d+(\.\d+)?$')


class NotANumber(ValueError):
    """The words are not a number this agent can read; str() says why."""


def words_to_number(text: str) -> Decimal:
    """The number written in *text*, exactly, as a Decimal.

    >>> words_to_number("one thousand and seventeen")
    Decimal('1017')
    >>> words_to_number("fifteen point nine")
    Decimal('15.9')
    """
    if not isinstance(text, str) or not text.strip():
        raise NotANumber('no words')
    t = text.lower().replace('-', ' ').replace(',', '')
    words = t.split()
    sign = 1
    if words and words[0] in MINUS:
        sign, words = -1, words[1:]
    if not words:
        raise NotANumber('no number after the minus')

    # the part after "point": digits, one at a time
    frac = ''
    for i, w in enumerate(words):
        if w in POINT:
            rest = words[i + 1:]
            if not rest:
                raise NotANumber(f"nothing after '{w}'")
            for d in rest:
                if d in DIGITS:
                    frac += str(DIGITS[d])
                elif d.isdigit():
                    frac += d
                else:
                    raise NotANumber(f"'{d}' after '{w}' is not a digit: "
                                     f"say the digits one at a time")
            words = words[:i]
            break
    if not words:
        if not frac:
            raise NotANumber('no number')
        words = ['zero']             # "point five" = 0.5

    whole = _read_whole(words)
    value = whole + (Decimal('0.' + frac) if frac else 0)
    return sign * Decimal(value)


def _read_whole(words: List[str]) -> Decimal:
    total = Decimal(0)       # finished scale groups (thousands, millions...)
    current = Decimal(0)     # the group being read, below the next scale
    seen = False             # a number word in this group
    last_scale = None        # scales must come largest first
    a_pending = False        # "a" waits for hundred or a scale
    prev = None
    for w in words:
        if w == 'and':
            if not (seen or total):
                raise NotANumber("'and' before any number")
            prev = w
            continue
        if w == 'a':
            if seen:
                raise NotANumber("'a' in the middle of a number")
            a_pending = True
            prev = w
            continue
        if a_pending and w != 'hundred' and w not in SCALES:
            raise NotANumber(f"'a {w}': only 'a hundred', 'a thousand' and so on")
        if _NUMERAL.match(w):
            if seen:
                raise NotANumber(f"'{w}' after '{prev}'")
            current, seen = Decimal(w), True
        elif w in UNITS:
            u = UNITS[w]
            c = int(current) if current == int(current) else None
            # after "hundred" anything 1-19; after "twenty" only 1-9
            ok = not seen or (c is not None and u > 0 and (
                c % 100 == 0 or (u < 10 and c % 100 >= 20 and c % 10 == 0)))
            if not ok:
                raise NotANumber(f"'{w}' cannot follow '{prev}'")
            current += u
            seen = True
        elif w in TENS:
            c = int(current) if current == int(current) else None
            if seen and (c is None or c % 100):
                raise NotANumber(f"'{w}' cannot follow '{prev}'")
            current += TENS[w]
            seen = True
        elif w == 'hundred':
            if a_pending:
                current, seen, a_pending = Decimal(1), True, False
            if not seen:
                raise NotANumber("'hundred' needs a number before it")
            if current >= 100:
                raise NotANumber(f"'hundred' cannot follow '{prev}'")
            current *= 100
        elif w in SCALES:
            scale = SCALES[w]
            if a_pending:
                current, seen, a_pending = Decimal(1), True, False
            if not seen:
                raise NotANumber(f"'{w}' needs a number before it")
            if last_scale is not None and scale >= last_scale:
                raise NotANumber(f"'{w}' cannot come after '{_name(last_scale)}'")
            if current >= 1000:
                raise NotANumber(f"'{w}' cannot follow '{prev}'")
            total += current * scale
            current, seen, last_scale = Decimal(0), False, scale
        else:
            raise NotANumber(f"'{w}' is not a number word")
        prev = w
    if a_pending:
        raise NotANumber("'a' at the end")
    if prev == 'and':
        raise NotANumber("'and' at the end")
    if not seen and not total:
        raise NotANumber('no number')
    return total + current


def _name(scale: int) -> str:
    return next(k for k, v in SCALES.items() if v == scale)


def number_to_words(number, use_and: bool = True, places: int = 6) -> str:
    """*number* in words.  use_and: "one hundred and five" (British) rather
    than "one hundred five" (American).  places: the most digits said after
    "point", rounded, without trailing zeros.

    >>> number_to_words(1017)
    'one thousand and seventeen'
    >>> number_to_words(15.9)
    'fifteen point nine'
    """
    try:
        d = Decimal(str(number)) if not isinstance(number, Decimal) else number
    except InvalidOperation:
        raise NotANumber(f'{number!r} is not a number')
    if not d.is_finite():
        raise NotANumber(f'{number} has no words')
    places = max(0, min(int(places), 15))
    d = d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN) \
        if d.adjusted() + places < 28 else d
    neg = d < 0
    d = abs(d)
    whole = int(d)
    if whole > LARGEST:
        raise NotANumber(f'{number} is too big: the largest is {LARGEST:,}')
    frac = format(d - whole, 'f')          # "0.95" or "0"
    digits = frac.split('.')[1].rstrip('0') if '.' in frac else ''
    out = _whole_words(whole, use_and)
    if digits:
        out += ' point ' + ' '.join(_DIGIT_WORDS[int(c)] for c in digits)
    if neg and (whole or digits):
        out = 'minus ' + out
    return out


_DIGIT_WORDS = ['zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven',
                'eight', 'nine']
_SMALL = {v: k for k, v in UNITS.items()}
_TENS = {v: k for k, v in TENS.items()}


def _below_hundred(n: int) -> str:
    if n < 20:
        return _SMALL[n]
    t, u = divmod(n, 10)
    return _TENS[t * 10] + ('-' + _SMALL[u] if u else '')


def _below_thousand(n: int, use_and: bool) -> str:
    h, r = divmod(n, 100)
    if not h:
        return _below_hundred(r)
    s = _SMALL[h] + ' hundred'
    if r:
        s += (' and ' if use_and else ' ') + _below_hundred(r)
    return s


def _whole_words(n: int, use_and: bool) -> str:
    if n == 0:
        return 'zero'
    parts = []
    for name, scale in sorted(SCALES.items(), key=lambda kv: -kv[1]):
        g, n = divmod(n, scale)
        if g:
            parts.append(_below_thousand(g, use_and) + ' ' + name)
    if n:
        # "one thousand and seventeen": British puts "and" before a last
        # group under a hundred
        if parts and n < 100 and use_and:
            parts.append('and ' + _below_hundred(n))
        else:
            parts.append(_below_thousand(n, use_and))
    return ' '.join(parts)


# ── the agent ────────────────────────────────────────────────────────────────

MT_NUMBERWORDS = 8000
REC_TO_NUMBER  = 101
SND_NUMBER_IS  = 102
SND_NOT_NUMBER = 103      # the answer to ToNumber or ToWords that fails
REC_TO_WORDS   = 104
SND_WORDS_ARE  = 105
REC_SET_STYLE  = 110
SND_STYLE_IS   = 111

# field names (metas): Char[text] and the rest are built in; the library's
# own are numbered from its mtype block (8000), named in names.conf
CHAR_META_TEXT  = 11
META_STYLE      = 8001     # Char[style]  british | american
META_WHY        = 8002     # Char[why]
META_AND        = 8003     # Bool[and]
META_PLACES     = 8004     # Int[places]

STYLES = {'british': True, 'american': False}


def _capability(mtype: int):
    from umm.capability import make_capability, SubtypeSpec, TLVSpec
    T_INT, T_CHAR, T_BOOL, T_FLOAT = 2, 8, 7, 6
    return make_capability(
        what='NumberWords', mtype=mtype,
        description='Turns written numbers into numbers ("one thousand and '
                    'seventeen" is 1017), and numbers into words.',
        subtypes=[
            SubtypeSpec(subtype=REC_TO_NUMBER, name='ToNumber', direction='in',
                        response_subtype=SND_NUMBER_IS,
                        description='Read a number written in words. The answer is '
                                    'NumberIs, or NotANumber.',
                        input_tlvs=[TLVSpec(type_id=T_CHAR, name='Char', required=True,
                                            description='The words, such as "fifteen '
                                                        'point nine".')]),
            SubtypeSpec(subtype=REC_TO_WORDS, name='ToWords', direction='in',
                        response_subtype=SND_WORDS_ARE,
                        description='Write a number in words. The answer is WordsAre.',
                        input_tlvs=[TLVSpec(type_id=T_FLOAT, name='Float', required=False,
                                            description='The number (or an Int).')]),
            SubtypeSpec(subtype=REC_SET_STYLE, name='SetStyle', direction='in',
                        response_subtype=SND_STYLE_IS,
                        description='How numbers are written: Char[style] british '
                                    '(with "and") or american (without), Bool[and] '
                                    'to set the "and" alone, Int[places] for the most '
                                    'digits after "point" (6).',
                        input_tlvs=[TLVSpec(type_id=T_CHAR, name='style', required=False,
                                            description='british or american.',
                                            meta=META_STYLE),
                                    TLVSpec(type_id=T_BOOL, name='and', required=False,
                                            description='true: "one hundred and five".',
                                            meta=META_AND),
                                    TLVSpec(type_id=T_INT, name='places', required=False,
                                            description='Digits after the point, 0-15.',
                                            meta=META_PLACES)]),
            SubtypeSpec(subtype=SND_NUMBER_IS, name='NumberIs', direction='out',
                        description='The number: a Float, an Int as well when it is '
                                    'whole, and the words it was asked.',
                        output_tlvs=[]),
            SubtypeSpec(subtype=SND_WORDS_ARE, name='WordsAre', direction='out',
                        description='The words (Char[text]) and the number asked.',
                        output_tlvs=[]),
            SubtypeSpec(subtype=SND_NOT_NUMBER, name='NotANumber', direction='out',
                        description='What could not be read (Char[text]) and why '
                                    '(Char[why]).',
                        output_tlvs=[]),
            SubtypeSpec(subtype=SND_STYLE_IS, name='StyleIs', direction='out',
                        description='The style now, after SetStyle.',
                        output_tlvs=[]),
        ],
        author='Phil Braham',
    )


def main() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    import dataclasses
    from umm.agent import UMMAgent, reply_channel
    from umm.cli import standard_parser, parse_standard, apply_permanent
    from umm.capability import register_capability_handler
    from umm.core.tlv import decode_all
    from umm.core.registry import registry
    from umm.types.builtin import BoolType, StringType, FloatType, IntType

    p = standard_parser('UMM Number Words: written numbers to numbers, and back',
                        default_type=MT_NUMBERWORDS, default_name='NumberWords')
    args = parse_standard(p)
    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    Bool, Char, Float, Int = BoolType(), StringType(), FloatType(), IntType()
    style = {'and': True, 'places': 6}

    def fields(msg):
        out = []
        for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
            h = registry.get_by_id(t.type_id)
            if h is not None:
                try:
                    out.append((h.TYPE_NAME, t.meta, h.unpack(t.value)))
                except Exception:
                    pass
        return out

    async def reply(msg, subtype, tlvs):
        await agent.asend(mtype=args.type, subtype=subtype, tlvs=tlvs,
                          channel=reply_channel(msg))

    async def refuse(msg, text, why):
        print(f"[NUMBERWORDS] not a number: {text!r}: {why}", flush=True)
        await reply(msg, SND_NOT_NUMBER, [Char.make_tlv(str(text), meta=CHAR_META_TEXT),
                                          Char.make_tlv(why, meta=META_WHY)])

    async def on_to_number(msg):
        text = next((v for n, _, v in fields(msg) if n == 'Char'), None)
        if text is None:
            await refuse(msg, '', 'ToNumber needs the words in a Char')
            return
        try:
            d = words_to_number(text)
        except NotANumber as e:
            await refuse(msg, text, str(e))
            return
        tlvs = [Float.make_tlv(float(d))]
        if d == d.to_integral_value() and abs(d) < 2 ** 63:
            tlvs.append(Int.make_tlv(int(d)))
        tlvs.append(Char.make_tlv(text, meta=CHAR_META_TEXT))
        await reply(msg, SND_NUMBER_IS, tlvs)

    async def on_to_words(msg):
        num = next((v for n, _, v in fields(msg) if n in ('Float', 'Int')), None)
        if num is None:
            await refuse(msg, '', 'ToWords needs a Float or an Int')
            return
        try:
            words = number_to_words(num, style['and'], style['places'])
        except NotANumber as e:
            await refuse(msg, str(num), str(e))
            return
        await reply(msg, SND_WORDS_ARE, [Char.make_tlv(words, meta=CHAR_META_TEXT),
                                         Float.make_tlv(float(num))])

    async def on_set_style(msg):
        for name, meta, v in fields(msg):
            if name == 'Char':
                s = str(v).strip().lower()
                if s not in STYLES:
                    await refuse(msg, str(v), 'the style is british or american')
                    return
                style['and'] = STYLES[s]
            elif name == 'Bool':
                style['and'] = bool(v)
            elif name == 'Int':
                style['places'] = max(0, min(int(v), 15))
        print(f"[NUMBERWORDS] style: {'with' if style['and'] else 'without'} "
              f"\"and\", up to {style['places']} places", flush=True)
        await reply(msg, SND_STYLE_IS, [
            Char.make_tlv('british' if style['and'] else 'american', meta=META_STYLE),
            Bool.make_tlv(style['and'], meta=META_AND),
            Int.make_tlv(style['places'], meta=META_PLACES)])

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, dataclasses.replace(_capability(args.type),
                                                           mtype=args.type))
    agent.register(mtype=args.type, subtype=REC_TO_NUMBER, callback=on_to_number)
    agent.register(mtype=args.type, subtype=REC_TO_WORDS, callback=on_to_words)
    agent.register(mtype=args.type, subtype=REC_SET_STYLE, callback=on_set_style)
    print(f"[NUMBERWORDS] {args.name} (mtype {args.type}): ready", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
