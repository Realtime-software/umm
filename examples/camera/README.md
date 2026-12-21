# A camera as messages

A camera agent sends what a camera sees as messages, and a viewer agent shows
them on a web page, live, wherever the messages reach: the camera can be on
one computer and the viewer on another, with a bridge between their routers.
Because the pictures are ordinary messages, any other agent can use them too:
save them, look for movement, or send one on when something happens.

    camera  ->  Frame (one JPEG each)       ->  viewer  (http://localhost:8910/)
            ->  or Segment (H.264, ~1 s)    ->  any other agent

| Agent | mtype | What it does |
|---|---|---|
| camera.py | 5510 Camera | Opens the camera when told to, and sends Frames (JPEG) or Segments (H.264) |
| viewer.py | 5511 CameraViewer | Shows every camera's pictures on a web page (it only listens) |

Both need PyAV: `./runumm setup whisper` installs it (with the radio's
transcriber), and runumm gives the camera that Python by itself.


## Run it

    ./runumm start
    ./runumm start camera

The camera starts closed.  Start it from its tab on the agents page
(http://localhost:8765/agents, or Agents in the UMM Manager), or with a
message:

    ./runumm start send -- 'Camera,Start'

Then watch it on the viewer's tab, beside the camera's, or at
http://localhost:8910/.  The camera's tab has no picture, by design: the
camera sends its messages to whoever wants them and doesn't know who that
is, and the viewer is just one of those.  To try it with no camera at all, use the
moving test picture:

    ./runumm start send -- 'Camera,Start Char[device] "test"'

`Camera,Stop` closes the camera; `Camera,Snapshot` takes one picture (it
opens the camera for a moment if it is off) and answers with a Picture.

On a Mac, the first time the camera opens, macOS asks to let the app that
started UMM use the camera (see "JPEG or H.264" below for more).  A Mac with
no camera lists only its screens: the camera agent then says so,
and `Char[device] "Capture screen 0"` sends the screen instead.


## Settings

Each is optional, in Settings or Start, and lasts until the agent restarts:

| Field | Default | |
|---|---|---|
| Char[device] | default | The camera: default, a name or number (Mac), /dev/video0 (Linux), its name (Windows), or test |
| Int[width] | 1280 | Width of the pictures; the height keeps the camera's shape |
| Int[fps] | 10 | Frames a second, 1 to 30 |
| Int[quality] | 75 | JPEG quality, 1 (smallest) to 100 (best) |
| Char[codec] | jpeg | jpeg: a Frame for each picture; h264: a Segment of video |
| Int[duration-ms] | 1000 | H.264: segment length |
| Int[bitrate] | 1500 | H.264: kbit/s |
| Int[camera] | 1 | The camera number its messages carry (Int[index]), for more than one camera |

To keep them, put them in umm.local.conf; a Camera,Start line there starts
the camera every time UMM starts:

    [startup.camera]
    Camera,Settings Int[width] 1280 Int[fps] 10 Char[codec] "h264"
    Camera,Start


## JPEG or H.264

**JPEG** (the default) sends a Frame for each picture: one whole JPEG, which
any program in any language can show or save as it is.  There is very little
delay, and a motion detector or a recorder can use each frame directly.  At
1280 wide and 10 frames a second it is about 0.5 to 1 MB a second, so it
suits a camera on your own network.

**H.264** sends a Segment about every second: one fragment of an MP4 video,
starting with a keyframe, with the MP4's start-up part beside it so a viewer
can join at any segment.  It is about a tenth of the size, which matters
across the internet or a slow bridge, but the picture is a second or two
behind.  The start-up part and then the segments, written one after another,
are an MP4 file that plays anywhere.  The encoder is libx264 where PyAV has
it, else the machine's own (a Mac's VideoToolbox, a Pi 4's, Windows' Media
Foundation).  A Snapshot is a JPEG in either mode.

The viewer plays H.264 with the browser's MediaSource (an iPhone's
ManagedMediaSource), keeping to the live end.  H.264's delay is mostly the
segment, which goes only when its last frame is in: Int[duration-ms] 250 or
500 shortens it, but uses more of the link, as each segment starts with a
whole picture.

Changing the codec, quality, segment or bitrate while the camera runs keeps
it open and changes only the encoder.  Changing the device, width or fps
opens it again; the new open waits for the last one to let go of the
camera, as a Mac camera opened twice at once waits for ever.

If a camera sends no picture within 20 seconds of Start (it is stuck, or
another app has it), the camera agent gives up, says so in CameraState's
note, and goes back to off.  Unplug the camera and plug it in again; if it
still sticks, restart the camera agent.

On a Mac, macOS lets the camera agent use the camera only if the app that
started UMM may (System Settings, Privacy & Security, Camera): start the
camera group from the UMM Manager, or allow the terminal you start it from.


## The viewer

    http://localhost:8910/                 every camera; choose one on the page
    http://localhost:8910/?camera=2        camera 2
    http://localhost:8910/frame.jpg        the latest JPEG picture
    http://localhost:8910/status           what it has, as JSON

To watch from another computer, give the viewer `--http-host 0.0.0.0` (in
its section of umm.local.conf, `options = --quiet --http-host 0.0.0.0`), or
run a viewer on that computer with a bridge to the camera's router.


## Messages

    5510 Camera   101 Frame        Int[index] Int[seq] UTime[start] Int[width] Int[height]
                                   Char[codec] jpeg  Raw[image]
                  102 Start        [settings]
                  103 Stop
                  104 Settings     settings
                  105 CameraStatus           answer: CameraState
                  106 CameraState  Char[state] Int[index] Int[seq] JSON
                  107 Snapshot               answer: Picture
                  108 Picture      as Frame
                  109 Segment      Int[index] Int[seq] UTime[start] Int[duration-ms]
                                   Int[width] Int[height] Char[codec] h264 Char[mime]
                                   Raw[init] Raw[video]

The field names are in examples/camera/camera.conf and project.conf.  Watch
the messages with the parser, or on the console (which shows a large Raw
field as its size):

    ./runumm start parser -- --project examples/camera/camera.conf


## Not yet

- Sound: the radio's microphone agent can run beside the camera, but its
  sound and the video are separate messages, not in step.
- Saving video: the radio's recorder saves audio; a camera recorder would
  write Segments to MP4 files the same way.
- A Raspberry Pi camera module (the ribbon-cable kind) is read through
  libcamera, not as /dev/video0; a USB camera on a Pi works as on Linux.
