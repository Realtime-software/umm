# A video as messages, with its sound

The video agent plays a video file as messages, and the camera's viewer shows
it, with its sound, wherever the messages reach: the file can be on one
computer and the screen on another, or on several at once.

    video  ->  Segment (picture and sound, ~1 s)  ->  viewer  (http://localhost:8910/)
                                                  ->  any other agent

| Agent | mtype | What it does |
|---|---|---|
| video.py | 5512 Video | Plays a file: Play, Pause, Seek, Stop |
| ../camera/viewer.py | 5511 CameraViewer | Shows every camera and every video (it only listens) |

It needs PyAV and numpy: `./runumm setup camera` installs them, and runumm
gives the agent that Python by itself.


## Run it

    ./runumm start
    ./runumm start video

Put some videos in `umm/Video` in your home folder (the agent makes the
folder), choose one on the Video tab of the agents page, press Play, and
watch it on the CameraViewer tab or at http://localhost:8910/.  Or with
messages:

    ./runumm start send -- 'Video,Play Char[file] "holiday.mp4"'
    ./runumm start send -- 'Video,Pause'
    ./runumm start send -- 'Video,Play'                       # go on
    ./runumm start send -- 'Video,Seek Int[position-ms] 90000'
    ./runumm start send -- 'Video,Stop'

A browser lets a page make a sound only after it has been clicked: if there
is none, press "Listen" in the picture.


## Its files

Any file FFmpeg can read will do: MP4, M4V, MOV, MKV, WebM, AVI and others.
Play is a message anyone may send, so the agent plays only the files in one
folder and those inside it.  For another folder, in umm.local.conf:

    [agent.video]
    options = --quiet --files "/Volumes/Films"

A link in the folder to a file outside it is refused.


## Settings

Each is optional, in Settings or Play, and lasts until the agent restarts:

| Field | Default | |
|---|---|---|
| Int[width] | 1280 | The picture's width, at most, 160 to 1920; the height keeps its shape |
| Int[bitrate] | 2500 | kbit/s for the picture, 100 to 5000 |
| Int[index] | 1 | The video number, for more than one video agent at a time |
| Bool[loop] | false | Play it again when it ends |

To keep them, put them in umm.local.conf, with a Play to start one with UMM:

    [startup.video]
    Video,Settings Int[width] 1920 Int[bitrate] 5000 Bool[loop] true
    Video,Play Char[file] "welcome.mp4"


## How it works

The picture is encoded again as H.264 and the sound as AAC, which every
browser plays, so any file works and each message is a size the router takes.
Each Segment is one fragment of an MP4, about a second long, with the picture
and the sound of that second in it: they cannot drift apart.  The MP4's
start-up part is beside it, so a viewer can join at any Segment, and the
start-up part and then the Segments, written one after another, are an MP4
file.  Films over 30 frames a second are sent at 25 or 30.

Segments go up to three seconds ahead, so a viewer has the next ones ready
and a busy moment does not show.  Several viewers play the same video within a
second or so of each other, not exactly together.

Encoding takes work.  If a computer cannot keep up, the video waits for it,
and VideoState's note says so: a smaller Int[width] is quicker.


## Messages

The Segments go on channel 10 (VIDEO), everything else on channel 1.

    5512 Video    101 Segment      Int[index] Int[seq] UTime[start] Int[duration-ms]
                                   Int[width] Int[height] Char[codec] h264 Char[mime]
                                   Raw[init] Raw[video]
                  102 Play         [Char[file]] [Int[position-ms]] [settings]
                  103 Pause
                  104 Stop
                  105 Seek         Int[position-ms]
                  106 Settings     settings
                  107 VideoStatus            answer: VideoState
                  108 VideoState   Char[state] Int[index] Char[file] Int[position-ms]
                                   Int[length-ms] JSON

To watch on another machine through a bridge, run a viewer there with, on its
bridge: `Bridge,ForwardRequest Int 5512 Int 0 Int[channel] 1`.
