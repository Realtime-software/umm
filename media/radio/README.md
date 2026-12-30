# Internet radio as messages

Agents that turn an internet radio station into UMM messages, play it back,
write down what is said, send you the audio when a word you asked for is
mentioned, and save it to files; and a microphone that records when it hears
a sound, which the same agents play, write down and save.

    capture  ->  AudioChunk (10 s each)  ->  player       (one unbroken stream)
                        |
                        +->  transcriber  ->  Transcript  (what was said)
                        |                          |
                        +-------------->  clipper  <-+  the router finds the word
                                             |
                                             +->  ClipAudio, ClipText, ClipMatch

| Agent | mtype | What it does |
|---|---|---|
| capture.py | 5500 Radio | Reads an MP3 or AAC stream and publishes AudioChunk messages, each a whole number of the stream's own frames |
| player.py | listens | Puts the chunks back together and plays them on a web page (http://localhost:8900/), to a file, or into a program |
| transcriber.py | 5501 Transcript | Whisper, on this machine: one Transcript per chunk |
| clipper.py | 5502 Clip | Keeps the last five minutes; on a match, sends the audio from before it to after it |
| recorder.py | 5505 Recorder | Saves the stations and clips it is told to keep to files, with their transcripts (.txt and .srt) |
| mic.py | 5504 Mic | A microphone that records when it hears a sound, as AudioChunks of a station of its own (100) |

`./runumm start radio` starts the first five; `./runumm start mic` starts the
microphone with the recorder, the transcriber and the player (see "The
microphone and the recorder" below).


## Run it

    ./runumm start
    ./runumm start radio

Open http://localhost:8900/ and press play: BBC World Service, with the
transcript under the player. To be told about Australia, from 30 seconds
before it is mentioned to a minute after:

    ./runumm start send -- --project media/radio/radio.conf \
        Clip,ClipRequest Int[index] 7 Char[word] "Australia" Int[before] 30 Int[after] 60

To wait for more words on the same clip, send a ClipRequest for each with
the same Int[index]: the clip is sent when any of them is said.  ClipCancel
with a Char[word] removes that word, without one the whole clip.

Listen to clip 7 (its own page on another port, and a file):

    python3 -m media.radio.player --clip 7 --http 8901 --out australia.mp3

Or use the console's agents page, http://localhost:8765/agents: each of the
four agents has a tab there - what the station is playing, the transcript as
it arrives, the words waited for and their matches, and the player.

Watch the messages with the parser:

    ./runumm start parser -- --project media/radio/radio.conf

To listen to another station while it runs, send the capture agent a Listen
(or use its tab on the agents page, which has Listen and Stop buttons):

    ./runumm start send -- 'Radio,Listen Int[index] 1 Char[url] "http://host/stream.mp3"'
    ./runumm start send -- 'Radio,Stop Int[index] 1'

The player, transcriber and clip agent carry on with the new station.  The
station it starts with is the Listen in [startup.radio-capture], sent each
time it attaches; put your own in umm.local.conf to change it (it replaces
the one in umm.conf):

    [startup.radio-capture]
    Radio,Listen Int[index] 1 Char[url] "http://host/stream.mp3"

To find a station's stream address, use Find a station on the capture
agent's tab, or send it a Search (it asks the Radio Browser directory,
radio-browser.info, and lists only stations it can play):

    ./runumm start send -- 'Radio,Search Char[text] "Radio Paradise"'

The source can be an Icecast or Shoutcast URL, or a .m3u or .pls playlist.
HLS streams (.m3u8) are not handled.  A local MP3 or AAC file is played only
from a folder given with --files (Listen is a message anyone may send):

    [agent.radio-capture]
    options = --quiet --files /path/to/audio

then Char[url] "talk.aac", and Bool[loop] true to repeat it.

More stations are more Listen messages: one capture agent captures any
number at once, each with its own Int[index].

    ./runumm start send -- 'Radio,Listen Int[index] 2 Char[url] "http://other/stream.mp3"'
    ./runumm start send -- 'Radio,Stop Int[index] 2'

The player plays them all, with a station chooser on its page
(http://localhost:8900/?station=2), and the transcriber and clipper take
them all.  To have several every time, give the capture agent a Listen line
each, one per line in [startup.radio-capture].  For a station not in English, give
the transcriber --model base: base.en understands English only.


## Whisper

The transcriber needs faster-whisper. It is large (about 100 MB, and the
model is downloaded the first time: base.en about 150 MB) and is made only for
Python 3.9 to 3.14, so it gets a Python of its own:

    ./runumm setup whisper        (setup all installs it too)

finds a Python it can use, makes a virtual environment with it in
~/.umm/whisper (outside the project, so every copy and every new release
uses the same one), installs faster-whisper there, and sets the
transcriber's python in umm.local.conf:

    [agent.radio-transcriber]
    python = /Users/you/.umm/whisper/bin/python3

In a new release, setup whisper finds it and only adds that line.
UMM_WHISPER_HOME puts it somewhere else.

Without Whisper the transcriber says so and stops; the other agents run.

`--model` chooses the model: tiny.en is fastest, small.en and medium.en more
accurate.  base.en on an Apple Silicon Mac transcribes a 10-second chunk in
under a second.


## The messages

Every field after the first has a meta word, so a subscription can match any
of them by name, wherever it is.  radio.conf names them for the parser and the
send tool.

    5500,102 Listen       Int[index] station  Char[url]  [Int[duration-ms]]  [Bool[loop]]
    5500,103 Stop         Int[index] station
    5500,104 CaptureStatus [Int[index] station]   (the answer is 105 CaptureState)
    5500,101 AudioChunk   Int[index] station  Int[seq]  UTime[start]  Int[duration-ms]
                          Int[bitrate]  Char[codec]  Char[title]  Raw[audio]
    5501,101 Transcript   Int[index] station  Int[seq]  UTime[start]  Int[duration-ms]
                          Char[text]
    5502,101 ClipRequest  Int[index] clip  Char[word]  Int[before]  Int[after]  [Int[station]]
    5502,102 ClipCancel   Int[index] clip  [Char[word]]   (no word: all the clip's words)
    5502,103 ClipStatus   (the answer is 104 ClipList, JSON)
    5502,105 ClipAudio    Int[index] clip  Int[station]  then AudioChunk's fields
    5502,106 ClipText     Int[index] clip  Int[station]  then Transcript's fields
    5502,107 ClipMatch    Int[index] clip  Int[station]  Int[seq]  Char[word]  Char[text]

A Transcript has the same station, seq and start as its AudioChunk, so the
two can be put side by side, logged by the database agent, or replayed.

    5504,101 Wait         [settings]  wait for a sound at the trigger level, then record
    5504,102 Record       [settings]  record now
    5504,103 Stop         end a recording now, stop listening
    5504,104 Finish       let a recording end as usual, then stop listening
    5504,105 Settings     settings: Int[trigger] Char[mode] Int[length] Int[threshold]
                          Int[countdown] Int[pre] Int[trim] Bool[retrigger] Int[station]
                          Int[duration-ms] Int[bitrate] Int[every] Char[device]
    5504,106 MicStatus    (the answer is 107 MicState: Char[state], run, number, JSON)
    5504,108 Monitor      [Int[seconds]]  open the microphone just to send its level
    5504,110 Level        Int[index] station  Int[level]  Int[trigger]  Char[state]
    5504,111 Loud         Int[index] station  Int[level]
    5504,112 Quiet        Int[index] station
    5504,113 RecordingStarted  Int[index] station  Int[run]  Int[number]  Char[cause]
                          Int[level]  UTime[start]  Int[pre]
    5504,114 RecordingEnded    Int[index] station  Int[run]  Int[number]  Char[why]
                          Int[duration-ms]
    5505,101 Keep         Int[index] station  [Int[minutes]]
    5505,102 Drop         [Int[index] station]
    5505,103 KeepClip     Int[index] clip
    5505,104 DropClip     [Int[index] clip]
    5505,105 Settings     [Char[folder]]  [Int[days]]  where to save; delete files
                          older than that (0: keep them).  Answer: 111 SettingsDone
    5505,106 RecorderStatus  (the answer is 107 RecorderState, JSON)
    5505,108 Saved        Char[file]  Int[index] station or clip  UTime[start]
                          Int[duration-ms]
    5505,109 Name         Int[index] station (or Int[clip])  Char[file]  the next file's name
    5505,110 Named        Int[index]  Char[file]  Bool[ok]  Char[text]   the answer
    5505,111 SettingsDone Bool[ok]  Char[text]  Char[folder]             the answer

The field names are in radio.conf and, for [startup.NAME] lines and the send
tool without --project, in the top-level project.conf.


## The microphone and the recorder

mic.py works like a sound-triggered recorder.  Told to Wait, it opens the
microphone, keeps the last few seconds (Int[pre]), and when the level reaches
Int[trigger] it starts a recording with them.  In Timer mode the recording
lasts Int[length] seconds (0: until Stop or Finish); in Threshold mode it lasts
until the level has stayed below Int[threshold] for Int[countdown] seconds.
Int[trim] ends one that many seconds after the last sound.  With
Bool[retrigger] it waits for the next sound afterwards, numbering the
recordings of one Wait as a run (R3-1, R3-2 ...); Finish lets the current one
end as usual and closes the microphone, Stop ends it at once.  Settings in a
Wait or Record are for that session only, so a schedule is two timer messages:

    Timer,Request UTime[start] 22:00 Int[days] 1 Msg{Mic,Wait Bool[retrigger] true}
    Timer,Request UTime[start] 06:00 Int[days] 1 Msg{Mic,Finish}

The level is the sound's RMS in dBFS plus 100: about 0 for silence, 100 for the
loudest the microphone takes.  It is relative, so set the trigger against what
the Mic tab on the agents page shows (Monitor opens the microphone just for
that).  The recordings go out as AudioChunks of Int[station] (100), titled with
their run and number, encoded as MP3 by PyAV; RecordingStarted and
RecordingEnded mark them, and Loud and Quiet say when it heard something,
recording or not.

It needs PyAV and numpy (runumm setup camera installs both, and runumm gives
it that Python).  It reads the microphone with PyAV on a Mac and with arecord
on Linux.  Char[device] chooses the microphone: ":1" on a Mac, "plughw:1,0" on
Linux; "file:NAME" plays a file from the folder given with --files as if it
were the microphone, for trying settings out.

If the microphone is not connected, MicState's note says so, by name.  On a
Mac a program never sees a microphone plugged in after it started, so after a
Wait the agent has a new one look every 30 seconds, and starts itself afresh
and goes on waiting when the microphone is there.  Stop ends that.

recorder.py writes what it is told to Keep into its folder, which Settings
Char[folder] sets (umm.conf's [startup.radio-recorder] sends "~/umm/Audio").
Only a folder inside --within, a command-line setting that defaults to the
home folder, is accepted, so no message can make it write anywhere else:

    station-1/2026-12-03/14.00.00.mp3            a radio station, Int[minutes] a file
    station-100/2026-12-03/22.41.07 R3-2.mp3     the microphone: a file a recording
    clip-7/2026-12-03/09.15.40.mp3               a clip

with a .txt (each line with its time) and an .srt (subtitles) beside each.  A
new title in a microphone station's chunks, or a gap of 30 seconds in any
station, starts a new file.  Saved announces each finished file.

Name gives the next file a name of your own, inside the folder, once:

    Recorder,Name Int[index] 100 Char[file] "garden/fox"

A recording going on keeps its name; the next one is garden/fox.mp3 (with
.txt and .srt), and the one after is named as usual again.  If garden/fox.mp3
is already there it becomes garden/fox_1.mp3, then _2 and so on (the usual
names are numbered the same way).  Named answers with Bool[ok] and
Char[text]: what will happen, or why not (not kept, outside the folder, a
character a file name can't have).  Settings is answered by SettingsDone the
same way.

## How it works

**Seamless.** MP3 and AAC streams are made of frames of a few milliseconds
each.  The capture agent cuts only between frames, so the chunks played one
after another are the stream, byte for byte; nothing is decoded or encoded.
The player's web page starts two chunks behind, so one is always in hand
while the next is on its way.

**Words cut in two.** A word can be split by the end of a chunk.  The
transcriber puts the last two seconds of the chunk before in front of each
chunk, and each word goes in the Transcript of the chunk it ends in, so a cut
word is heard whole the next time.

**Who finds the word.** The router does: each ClipRequest becomes a
subscription to Transcripts whose `Char[text]` has the word as a whole
word (the Char `word` match: it ignores case, and "men" finds "Men's" but
not "government" or "moment"; for "Australian" as well as "Australia", add
both words).  The router keeps no messages, so it cannot send audio from
before the match: that is why the clip agent keeps the last five minutes.

**Who gets the clip.** Whoever subscribes to its `Int[index]`.  As with a
RelayRequest, anyone can send a ClipRequest and the clip agent does not know
or care who asked.


## Limits of the prototype

- 10-second chunks put the player 10 to 20 seconds behind the live stream,
  and a match is known only once its chunk has been transcribed.
- Matching is on whole chunks: Int[before] and Int[after] are measured from
  the start and end of the chunk the word is in, not from the word itself.
- Chunks are about 70 KB at 56 kbit/s and 160 KB at 128 kbit/s, well inside
  the router's 1 MB limit, but over the C library's 32 KB buffer: C agents
  skip them.
- Recording a station for your own use is one thing; passing its audio on to
  other people may break the station's terms.
