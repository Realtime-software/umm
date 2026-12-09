# Number words

An agent that reads numbers written in words and writes numbers in words.

    "one thousand and seventeen"  ->  1017
    "fifteen point nine"          ->  15.9
    1017                          ->  "one thousand and seventeen"

Use it wherever numbers arrive as words. For example, a speech
transcriber, a chat message or a form can turn "set the heating to
twenty-one point five" into a number an agent can act on. Or a
speaker can say a reading aloud.

Version 1.0, by Phil Braham. Needs UMM 1.3.8 or later and nothing else.


## Install it

1. Download the entry's zip.
2. In the UMM Manager (1.3.9 or later), press **Add from library...** on
   the Agents page and choose the zip. It shows what the entry is, then
   adds it to a Library card.
3. Press **Start** on numberwords.

From a terminal:

    runumm library add ~/Downloads/numberwords-1.0.zip
    runumm start numberwords

On UMM 1.3.8 or older: unzip it into `UMMProject/library/` and add the
two sections in `agent.conf` to `umm.local.conf` (the Manager's Files
page).


## Try it

Start the parser with this entry's names, and the send tool:

    runumm start parser -- --project library/numberwords/names.conf
    runumm start send -- --project library/numberwords/names.conf

Then type these into the send tool:

    NumberWords,ToNumber Char "one thousand and seventeen"
    NumberWords,ToNumber Char "minus fifteen point nine five"
    NumberWords,ToWords Float 1017
    NumberWords,ToWords Int 2300000
    NumberWords,ToNumber Char "twenty eleven"

The parser shows the answers:

    NumberWords,NumberIs    Float 1017  Int 1017  Char[text] "one thousand and seventeen"
    NumberWords,NumberIs    Float -15.95  Char[text] "minus fifteen point nine five"
    NumberWords,WordsAre    Char[text] "one thousand and seventeen"  Float 1017
    NumberWords,WordsAre    Char[text] "two million three hundred thousand"  Float 2.3e+06
    NumberWords,NotANumber  Char[text] "twenty eleven"  Char[why] "'eleven' cannot follow 'twenty'"

The parser shows a Float to six significant figures (2.3e+06), but the
value sent is exact to a Float's precision. A whole number also comes as
an Int, which the parser shows in full.


## Its messages

mtype 8000, NumberWords. Move it with `type =` in its section if 8000 is
taken.

| Message | Subtype | From | Fields |
|---|---|---|---|
| ToNumber | 101 | anyone | `Char`: the words |
| NumberIs | 102 | NumberWords | `Float`, and `Int` when the number is whole; `Char[text]`, the words it was asked |
| NotANumber | 103 | NumberWords | `Char[text]`, what it was asked; `Char[why]`, why it could not be read or written |
| ToWords | 104 | anyone | `Float` or `Int`: the number |
| WordsAre | 105 | NumberWords | `Char[text]`, the words; `Float`, the number it was asked |
| SetStyle | 110 | anyone; usually its start-up message | `Char[style]` british or american; `Bool[and]`; `Int[places]` |
| StyleIs | 111 | NumberWords | `Char[style]`, `Bool[and]`, `Int[places]`, after SetStyle |

Each answer's subtype follows its question's: ToNumber (101) is
answered by NumberIs (102) or NotANumber (103), ToWords (104) by
WordsAre (105), or NotANumber for a number too big to write, and
SetStyle (110) by StyleIs (111). Answers go on the channel the question
came on.

### What it reads

- **Whole numbers** up to the trillions: "seventeen", "twenty-one" or
  "twenty one", "a hundred", "one hundred and five", "fifteen hundred",
  "one thousand and seventeen", "two million three hundred thousand".
- **"and"** wherever it may go, or not at all.
- **Negatives**: "minus three", "negative twelve".
- **Fractions**: "point" (or "dot") and then the digits one at a time.
  "fifteen point nine five" is 15.95, and "oh", "zero" or "nought" are 0.
  "point five" is 0.5.
- **Numerals**, and numerals mixed with words: "1017", "1,017",
  "3 million", "2.5 billion".
- Any mix of capitals and lower case, and extra spaces.

Anything else is refused with NotANumber, which names the word it could
not read. "twenty eleven", "two three" and "one point twenty" are all
refused: say the digits after "point" one at a time.

### What it writes

Whole numbers are written in words, up to 999 trillion. A fraction is
written as "point" and then each digit. A negative number starts with
"minus". The style, set by SetStyle, decides two things:

- **british** (the start-up default) writes "one hundred and five" and
  "one thousand and seventeen".
- **american** writes "one hundred five" and "one thousand seventeen".

`Bool[and]` sets the "and" on its own. `Int[places]` is the most digits
written after "point", 0 to 15 (default 6). The number is rounded to
that many places, and trailing zeros are dropped, so 15.90 is "fifteen
point nine".

To change the style, edit the `[startup.numberwords]` line in
`umm.local.conf`. To change it while the agent runs, send SetStyle.


## In your own code

The conversions are plain Python functions:

    from library.numberwords.numberwords import words_to_number, number_to_words
    words_to_number("one thousand and seventeen")   # Decimal('1017')
    number_to_words(15.95, use_and=True, places=6)  # 'fifteen point nine five'

`words_to_number` raises `NotANumber` (a ValueError) and says why.


## Tests

    python3 -m unittest discover -s library/numberwords/tests
