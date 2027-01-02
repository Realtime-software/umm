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
| observer.py | 5513 Observer | Says when something moves in a camera's picture, or it hears a sound (group observer) |
| recorder.py | 5514 CameraRecorder | Records a camera when told to, from a few seconds before (group recording) |
| files.py | 5517 RecordingFiles | Keeps the recordings as MP4 files, and deletes the oldest (group recording) |
| (umm/modules/database.py) | 5515 CameraDatabase | Keeps them in a database, instead or as well (group recording-database) |
| camera_alarm.fsm (umm/modules/fsm.py) | 5519 CameraAlarm | Sounds an alarm or speaks, from what the observer says (groups camera-alarm and surveillance; off until you choose) |
| camera_notify.fsm (umm/modules/fsm.py) | 5520 CameraNotify | Tells someone by email, phone notification, text or call (groups camera-notify and surveillance; off until you choose) |
| camera_down.fsm (umm/modules/fsm.py) | 5521 CameraDown | Tells someone, or sounds an alarm, when a camera stops working (group surveillance; off until you choose) |
| (umm/modules/bridge.py) | 5522 SurveillanceBridge | The bridge to a second surveillance computer: forwards its recordings here (only once it is set up) |
| other_down.fsm (umm/modules/fsm.py) | 5524 OtherDown | Tells someone, or sounds an alarm, when that computer stops answering (off until you choose) |
| camera_control.fsm (umm/modules/fsm.py) | 5516 CameraControl | Tells the recorder when, from what the observer says (group surveillance) |
| viewer.py | 5511 CameraViewer | Shows every camera's pictures, and the video agent's videos, on a web page |
| recording_viewer.py | 5518 RecordingViewer | Goes back through the recordings and plays them, on a web page of its own (group recording) |

They need PyAV, and sound and the observer need numpy: `./runumm setup
camera` installs both, and runumm gives the camera and the observer that
Python by itself.  Starting them offers to do it.  It takes the newest that is
ready-made for the system: on an Intel Mac, macOS 10.13 or later with Python
3.13 will do.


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
| Char[device] | default | The camera: default, a name or number (Mac), /dev/video0 (Linux), its name (Windows), a network camera's name in cameras.local.conf, or test |
| Int[width] | 1280 | Width of the pictures; the height keeps the camera's shape |
| Int[fps] | 10 | Frames a second, 1 to 30 |
| Int[quality] | 75 | JPEG quality, 1 (smallest) to 100 (best) |
| Char[codec] | jpeg | jpeg: a Frame for each picture; h264: a Segment of video |
| Int[duration-ms] | 1000 | H.264: segment length |
| Int[bitrate] | 1500 | H.264: kbit/s |
| Bool[sound] | false | H.264: the microphone's sound too, in step with the picture |
| Char[mic] | default | The microphone: default (a network camera's own sound), its name (Mac), plughw:1,0 (Linux; arecord -l lists them), or test, a beep each second |
| Int[camera] | 1 | The camera number its messages carry (Int[index]), for more than one camera |

The Camera tab saves what you change there, in umm.local.conf on the computer
the agent runs on.  By hand, put them there yourself; a Camera,Start line starts
the camera every time UMM starts:

    [startup.camera]
    Camera,Settings Int[width] 1280 Int[fps] 10 Char[codec] "h264"
    Camera,Start


## Network cameras

A camera on the network (an IP camera) that sends RTSP, as most do, works as
a USB one does.  Each has a section in cameras.local.conf, beside umm.conf on
the computer that is to read it (copy cameras.conf.example, or open
cameras.local.conf on the Manager's Files page):

    [front-door]
    address  = rtsp://192.168.1.168/ch01/1
    user     = admin
    password = its-password

Then choose front-door on the Camera tab, or say so in a message:

    ./runumm start send -- 'Camera,Settings Char[device] "front-door"'

The file is read each time the camera is opened, so nothing needs restarting
after a change.  It is private: UMM's messages, tabs and logs say only the
camera's name, and an address in a message is refused.

- **Which picture.**  Most send a large one and a smaller one, at different
  addresses.  Use the smaller, about 1280 wide: UMM has to decode every
  picture to watch it and to make its own H.264, and a large H.265 one is a
  great deal more work.  H.264 and H.265 can both be read.
- **Its sound.**  The microphone "default" is the camera's own sound.  Any of
  the computer's microphones can be chosen instead.
- **A wrong password** is said, and then not tried again for half an hour
  unless the file is changed: a few wrong tries lock many cameras.
- **On a Mac**, macOS keeps the agents that the UMM Manager starts away from
  the local network.  So runumm starts an agent that is set to a network
  camera by way of Terminal, whose window closes again.  After choosing one
  on the tab for the first time, restart the camera agent.
- **Plugged straight into a Mac's Ethernet socket**, with no router between,
  a camera can be reached by its IPv6 address, which needs no network
  settings: rtsp://[fe80::1234:56ff:fe78:9abc%en0]/ch01/1


## More than one camera

One camera agent for each camera, on as many computers as you like, all on one
router.  Give each a number of its own (**Camera number** on its tab): the
viewer, the observer, the recorder and the recordings go by it.  If two have
the same number, their tabs say so.

- **On another computer:** start its camera agent.  Its settings are kept there.
- **Another one on the same computer:** press **Add a camera** in UMM
  Surveillance and choose it, or:

      ./runumm surveillance add front-door     a network camera, by its name
      ./runumm surveillance add "USB Camera"   one that is plugged in
      ./runumm surveillance remove 2           take one out (any of this computer's)
      ./runumm surveillance add default        put the first one back, as it was set

  It gets the next free number, a camera agent of its own in umm.local.conf
  ([agent.camera-2], with its settings in [startup.camera-2]), and a
  CameraControl, so that it is recorded.  Choosing another Camera on camera
  1's tab is not this: it changes which camera camera 1 is.

Wherever a camera is listed, what it is called follows its number, when a
network camera or a particular one was chosen: "Camera 2, front-door".

Every camera receives what is sent to one, so a message can say which it is for:

    Camera,Start Int[index] 2                  camera number 2
    Camera,Stop Char[to] "Camera@mac-mini"     that agent, on that machine
    Camera,Stop                                every camera

A tab's buttons are for its own camera only, and the tab lists the others.  An
agent's startup lines are for that agent only: `several = yes` in its section
has the supervisor add the Char[to].

One observer, recorder and viewer serve them all, and so do CameraAlarm,
CameraNotify and CameraDown, which can also be set to one camera only.  CameraControl follows
one camera: runumm surveillance adds one for each, and umm.conf says how to do
it by hand.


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
are an MP4 file that plays anywhere.  Only H.264 can be recorded, or carry
sound: the Camera, CameraRecorder, CameraControl and Observer tabs say so when
a camera they need is off, sends JPEG, or has a microphone that is not working.  The encoder is libx264 where PyAV has
it, else the machine's own (a Mac's VideoToolbox, a Pi 4's, Windows' Media
Foundation).  A Snapshot is a JPEG in either mode.

The viewer plays H.264 with the browser's MediaSource (an iPhone's
ManagedMediaSource), keeping to the live end: when it falls behind it plays
up to a tenth faster, at the same pitch, until it has caught up.  H.264's delay is mostly the
segment, which goes only when its last frame is in: Int[duration-ms] 250 or
500 shortens it, but uses more of the link, as each segment starts with a
whole picture.

Changing the codec, quality, segment or bitrate while the camera runs keeps
it open and changes only the encoder.  Changing the device, width or fps
opens it again; the new open waits for the last one to let go of the
camera, as a Mac camera opened twice at once waits for ever.

A picture that cannot be read, such as a USB camera's first as it wakes, is
skipped.  A camera that stops by itself (unplugged, or no picture for 20
seconds) goes to off with the reason in its note, and is tried again after 3
seconds, then 6, up to once a minute, until it works or you press Stop.  On a
Mac a program never sees a camera plugged in after it started, so while the
camera is missing the agent has a new one look every 15 seconds, and starts
itself afresh, with its settings, when the camera is there.

If a camera sends no picture within 20 seconds of Start (it is stuck, or
another app has it), the camera agent gives up, says so in CameraState's
note, and goes back to off.  A stuck camera can't be let go from inside a
program, so on a Mac or Linux the agent then starts itself afresh, with its
settings, and tries again.  The note, with how many tries there have been,
stays until a picture comes.  Unplug the camera, wait a few seconds and plug
it in again, and check that no other app has it: it then comes on by itself.
On Windows, restart the agent.

On a Mac, macOS lets the camera agent use the camera only if the app that
started UMM may (System Settings, Privacy & Security, Camera): start the
camera group from the UMM Manager, or allow the terminal you start it from.


## Sound

    ./runumm start send -- 'Camera,Start Char[codec] "h264" Bool[sound] true'

puts the microphone's sound (AAC, mono, 64 kbit/s) in each Segment beside
the picture, so the two cannot drift apart and need no matching up later.
JPEG pictures cannot carry sound.  To try it with no camera or microphone,
add `Char[device] "test" Char[mic] "test"`: a beep on every second.

The microphone is open only while the camera sends Segments with sound.
CameraState's JSON says how it is: `sound` has its `state` (off, starting,
on or failed), its `level` (0 to 100, as the radio's microphone agent
measures it), and `why` it failed.  A failed microphone does not stop the
video: the sound is silent, and the microphone is tried again every 10
seconds.  `missing` is true when it is not connected.  On a Mac a program
never sees a microphone plugged in after it started, so every 30 seconds the
agent has a new one look, and starts itself afresh, with its settings, when
the microphone is there: the video misses a few seconds.  A level of exactly 0 usually means macOS has not allowed the app
that started UMM to use the microphone (System Settings, Privacy & Security,
Microphone), which gives silence, not an error.

A microphone's clock is never quite the computer's, so the sound is placed
by when it arrives and the difference is trimmed or filled, a twentieth of a
second at a time: it stays in step however long the camera runs.

Windows: the camera works there, but its microphone cannot be read yet.

The Camera tab lists the cameras and microphones the agent found when it
started.  Restart the agent to see one plugged in since, or choose Another,
by name and type it.  (The one chosen is found by itself, as above.)

Recording people's conversations is against the law in some places without
their consent, even where filming them is not: check before leaving it on.


## The viewer

    http://localhost:8910/                 every camera; choose one on the page
    http://localhost:8910/?camera=2        camera 2
    http://localhost:8910/?camera=v1       video 1 (media/video)
    http://localhost:8910/?embed&mute&share&camera=2
                                           one of several on a page of yours:
                                           only the picture, silent until its
                                           button is pressed, and holding no
                                           connection open (a browser allows six)
    http://localhost:8910/frame.jpg        the latest JPEG picture
    http://localhost:8910/status           what it has, as JSON

To watch from another computer, give the viewer `--http-host 0.0.0.0` (in
its section of umm.local.conf, `options = --quiet --http-host 0.0.0.0`), or
run a viewer on that computer with a bridge to the camera's router.


## The observer

    ./runumm start observer

watches every camera whose messages reach its router, JPEG or H.264, and
says when something moves or there is a loud enough sound.  It only reports;
what to do about it is for whoever hears it.

    ./runumm start send -- 'Observer,Watch Int[index] 1 Char[area] "door" Int[x] 10 Int[y] 20 Int[across] 25 Int[down] 60 Int[trigger] 40'
    ./runumm start send -- 'Observer,Listen Int[trigger] 60'
    ./runumm start send -- 'Observer,Forget Int[index] 1 Char[area] "door"'

An area is in percent of the picture, from its top left.  It is easier on the
observer's tab: drag on the picture, name the area, press Watch this area, and
see its level against the trigger.  Movement and Sound can each be unticked;
either sets it off.  With no Int[index] a watch is for every
camera that has none of its own.  umm.conf starts it with the whole picture
and the sound of every camera; the tab writes the lines to keep yours.

| Message | When |
|---|---|
| 112 Started | A level reached its trigger: Char[cause] movement or sound, Char[area], Int[level], UTime[start], Int[active] |
| 113 Ended | It has stayed below the trigger for Int[countdown] seconds: also the highest Int[level], Int[duration-ms] and Char[why] |
| 111 Level | The highest level of each second (Int[every] ms in Settings; 0 for none), with Int[active] 1 while it is going on |
| 114 Lost, 115 Back | A camera failed, or nothing came from it for 10 seconds; and it is sending again.  A camera told to stop is not lost |

116 Ignore, with Int[index], leaves a camera out whatever is watched, so it
costs next to nothing; it is still said when that one is lost.  117 Expect
says there should be a camera of that number: Lost is sent for one that is not
heard at all.  UMM Surveillance sends both.  118 Skip, with Int[index] and
Char[cause] movement or sound, does not watch one camera for that, though the
others are: the boxes on its tab.  Bool[on] false takes back any of these.

Int[active] counts what is still going on that camera, so an Ended with
Int[active] 0 means all is quiet.  That is what recording by itself waits for:
see below.

Movement is measured as Video Recorder with Trigger does it: ten times a
second, on a 64 x 48 grid, against a background that follows the picture over
a couple of seconds.  A change in the light of the whole picture is allowed
for.  The level is 100 x the square root of the part of the area that
changed: 1 % reads 10, 4 % reads 20, a quarter reads 50.  Two looks running
must reach the trigger.  The sound level is the radio microphone's.

It hears of what is in a Segment when the Segment ends, up to a second late;
UTime[start] says when it happened.  1280 x 720 H.264 at 30 frames a second
takes about a tenth of one core of a Mac, JPEG less.


## The recorder

    ./runumm start recording

starts the recorder, the files agent that keeps the recordings, and the
recording viewer.  The recorder decides nothing: it records when it is told to, from its
tab or by a message, so whatever controls it can be changed without touching
it.

    ./runumm start send -- 'CameraRecorder,Record Int[index] 1 Char[cause] "movement"'
    ./runumm start send -- 'CameraRecorder,Stop Int[index] 1'

**The camera must send H.264** (Char[codec] "h264"); its sound is recorded too
if it is on.  The recorder holds the last few seconds of every camera in
memory, so a recording starts before what set it off: Int[pre] in Settings, 5
seconds.  Record again while it records changes nothing, except that it takes
back a Stop that has not happened yet.  With no Int[index], both are for every
camera.

    camera  ->  Segment  ->  recorder  ->  Segment (with the recording's number)
                                              ->  recording-files  ->  a file
    recording-viewer  ->  Query  ->  recording-files  ->  Row  ->  recording-viewer

The recorder keeps nothing itself, and the recording viewer never opens a file, so each
can be on a different computer, with bridges between.  See "The recordings"
below for where they are.

A few seconds after a recording starts, the recorder asks whether anyone has
it, and its tab says **Recordings are not being saved** if it is not there.

| Message | When |
|---|---|
| 106 Recording | One has started: Int[index] the camera, Int[number], UTime[start], Char[cause], Char[area] |
| 107 Recorded | It has ended: also Int[duration-ms], Int[kb] and Char[why] |

Char[why] is stopped, off (the camera was turned off), lost (nothing came from
it for 10 seconds), long (longer than Int[minutes], 10) or changed (the
camera's settings).  After the last three it goes on by itself as another
recording.

The recording viewer, on its tab or at http://localhost:8911/, has the newest
in front and the earlier ones behind it, with a picture from each.  Go back
with Earlier and Later, the arrow keys (Page Up and Down: ten at a time; Home
and End), the scroll wheel, or the day's line at the side.  Click the one in front, or press Enter, to play it
with its sound; drag its bar to move about in it.  Save makes an MP4 file of
it that plays anywhere.  List shows them as a table.


## The recordings

files.py keeps each as an MP4 file that any player opens:

    umm/Recordings/2026-12-27/camera-1 10-14-06 movement in door.mp4

in your home folder, and deletes the oldest beyond 7 days or 10 GB, whichever
comes first: about 14 hours of recording at the usual 200 KB a second.
Cameras that are always recorded have a limit of their own, 20 GB, so they
never push out the others.  Change these on its tab, or by message:

    ./runumm start send -- 'RecordingFiles,Settings Int[days] 30 Int[gb] 100 Int[always-gb] 200'

A database has only the one limit, for all of them.

On a Raspberry Pi use a USB drive, not the SD card: Char[folder] is where.

Its tab says whether a recording is being saved now, and which file is the
latest.  FilesState has the same: now, a list, and latest.

- Everything known about a recording is inside its file, so there is no index
  to lose or repair.  Files can be renamed, copied, moved away and put back,
  in any folder one level down, while it runs.
- Each second is on the disk before the next comes.  After a power cut the
  file plays up to there.
- It deletes only files it made, never the one being recorded, and nothing at
  all until it has been given its Settings (umm.conf sends them).

**Or a database.**  runumm start recording-database starts the ordinary
database agent with camera_database.conf, which has its folder, and how much
to keep: edit it, and restart camera-database.  It hears the same messages from
the recorder, and answers the same Query messages from the recording viewer, so neither
is told which there is.  Its file does not shrink when old recordings go, but
the space is used again.

Run either, or both, or one on each of two computers.  Every one of them then
answers each question, and it does not matter:

- to play, the first answer that has the video is enough: they all have the
  same bytes, numbered by the recorder
- "I have not got it" counts only when all of them say so, so what one missed
  is filled in from another
- the list is all their answers together, with each recording once

**Encrypted.**  In UMM Surveillance, Encrypt the recordings has you choose a
password.  From then on the recorder sends its Segments as 5514,109 ToEncrypt,
which nobody saves, and encryption.py (RecordingEncryption) sends them on as
108, encrypted.  They are saved as .ummv files, with a page beside them that
opens them in any browser, without UMM.  The agent can lock recordings and not
open them: the recording viewer's page does that, with the password, and the
password goes nowhere else.  If the agent is not running nothing is saved.
locked.py says how they are encrypted.

    ./runumm surveillance encrypt on        # or off, once there is a password

UMM Player plays them without UMM running, and is what opens a .ummv file:

  open_recordings.html            the player: one page, for all of these
  umm_manager/macos_player.m      its window on a Mac (UMM Player for Mac.app)
  player.py                       its window on Linux (umm-manager --player)

After changing open_recordings.html or unlock.js, run
umm_manager/build_macos_app.sh on a Mac: the app has a copy of the page.

Another way to keep them is another agent: listen to 5514's 106, 107 and 108,
and answer 5515's Query for the tables recordings, finished and segments.


## Recording by itself

    ./runumm surveillance

starts everything, UMM and the camera included, and says whether it is all
working; it stays on, starting whenever UMM does, until
./runumm surveillance stop.  UMM Surveillance (double-click it in the UMM
folder, or ./runumm surveillance open) does the same with a switch, and shows
the cameras and a list of the recordings.  Or, one step at a time:

    ./runumm start surveillance

starts all of it: the camera, the observer, the recorder, the files agent,
both viewers, and CameraControl, a state machine that tells the recorder when.  Then
start the camera, on its tab or with Camera,Start.

    START       the camera is off or lost
    RUNNING     the camera is on, and quiet
    RECORDING   the observer has reported something: Record
    FINISHING   all is quiet again: a timer is running.  Something else goes
                back to RECORDING and cancels the timer; when the time is up,
                Stop, and RUNNING
    ALWAYS      it is set to be recorded always, and the camera is on

Its tab shows which, and has the settings; or by message:

    ./runumm start send -- 'CameraControl,Set Char[name] "after" Char[value] "60"'

| Setting | What it is |
|---|---|
| camera | Which camera: 1 |
| after | Seconds to go on once it is quiet: 30 |
| cause | When to record it: both (when the observer reports anything, movement or sound), always, or off |
| with | The camera those reports are about, if not this one: it is recorded when something happens there |

Several cameras can be set at once, with the observer told which it need not
look at (UMM Surveillance has the same under Settings, When to record):

    ./runumm surveillance record 1 itself also 2 3 4
    ./runumm surveillance record 1 itself after 60
    ./runumm surveillance record 5 always
    ./runumm surveillance record 6 never

What counts, movement or sound, where and how much, belongs to the observer, and how long before the movement
a recording starts to the recorder (Int[pre]).

- A recording started by hand ends too when it next finishes one.
- What was already going on when it started is not recorded; the next thing is.
- Stopping it while it records stops the recording.  If the observer stops
  working while it records, it takes that as quiet after a minute (from the
  observer's Level messages, so not with Int[every] 0).
- One state machine looks after one camera.  UMM Surveillance adds one for
  each; by hand, copy [agent.camera-control] in umm.conf as the comment says.
- A camera recorded with another cannot start a third: only one that is
  watched itself can.
- To do something else, change media/camera/camera_control.fsm.  Restart
  (102) reads it again.


## An alarm

The surveillance group can sound an alarm too.  It is off until you choose
what it acts on, on its tab.  To have the alarm without the recording:

    ./runumm start camera-alarm

It is the speaker agent and a state machine, camera_alarm.fsm (CameraAlarm,
mtype 5519), which sends Speaker,Play and Speaker,Say.  It needs the observer
but not the recorder.  Its tab sets what it does (sound, speech or both), the
sound and how many times, what the speech says ("Movement on camera 1, front
door", or only "Camera 1"), what sets it off, and how long before it can go
off again.  It acts on every camera, each with a wait of its own, or on the
one you choose.  By message:

    ./runumm start send -- 'CameraAlarm,Set Char[name] "alarm" Char[value] "both"'

The triggers are the observer's: this and camera_control.fsm only choose which
of its reports to act on.  Their tabs ask it how it is set (ObserverStatus,
5513,105), list its areas, and say when a choice can never come to anything.

## Telling someone

The surveillance group can send you a message too, with the notify agent: an
email, a phone notification, a text or a call.  Say who can be told, and how,
in notify.local.conf (copy notify.conf.example), and restart notify.  Then on
CameraNotify's tab choose who, and what it acts on: it is off until you do.
It sends "Movement on camera 1, front door, at 14:32 on 27 December", and then
nothing more about that camera for 5 minutes, which its tab can change.  It
too acts on every camera, or on the one you choose.  Without the recording:

    ./runumm start camera-notify

## If a camera stops working

CameraDown (camera_down.fsm, mtype 5521) hears the observer's Lost and Back.
Its tab chooses a message, an alarm or both, and whether to show a window on the
screen too (umm_dialog's, on the computer with the router; it stays until you
close it); all are off until you choose.  It waits
30 seconds, so a camera that is soon back says nothing, then "Camera 3 has not
been working since 02:14 on 27 December", with the reason if it is known, and
"Camera 3 is working again".  A camera you stop is not reported.  It has
nothing to do with the alarm above, so its waits cannot hold this up.

    ./runumm start send -- 'CameraDown,Set Char[name] "tell" Char[value] "both"'

A message needs the internet and the alarm does not, so both is safest.  If
the computer with the router goes down, only a second one can say so: see next.

## Two surveillance computers

Two computers, each with a router and cameras of its own, can each keep the
other's recordings.  On each, with the other's address:

    ./runumm surveillance other 192.168.1.50

or A second computer in UMM Surveillance.  Number the cameras differently on
the two.  This starts SurveillanceBridge, an ordinary bridge that asks the other
router for the recorder's Recording, Segment and Recorded (5514: 106 to 108)
and delivers them as if they had been sent here (the Segments, which are video,
on channel 10), so RecordingFiles hears them as it does its own recorder's.  Each file is the same on both, byte for byte, and each
Segment is there about a second after it was filmed, so if a computer is lost
the other has its recordings up to then.  Neither needs the other to go on.

Each bridge only fetches, so one bridge's forwards are half of it: the other
direction is the other computer's bridge, which is attached to this router too
(mtype 5523).  SurveillanceBridge's tab asks both, and Where the recordings go
says whether each direction is on.

- What is recorded while the two are not connected is not copied afterwards.
- RecordingFiles' limits are for both computers' recordings together.
- The other's cameras can be watched live here, in the viewer (below), but
  do not set off alarms here, and are not recorded a second time.
- What crosses the network is not encrypted: use a private one, or a VPN.

### Watching the other computer's cameras

UMM Surveillance shows them beside the cameras here, with a Watch button.
The viewer lists them after the cameras here: "Camera 1, front-door (on
mac-mini)", or http://localhost:8910/?camera=o1 for the other computer's
camera 1.  Only the computer you watch from has to have this.

- SurveillanceBridge always carries CameraStatus there and CameraState back
  (the last two lines of [startup.surveillance-bridge]).  That is the list.
- The pictures come only while a page shows that camera, and only that
  camera's: the viewer sends 5522,101 ForwardRequest with its Int[index], for
  20 seconds at a time.  Choose another, or close the page, and it stops
  within about 25 seconds.
- They come on channel 7.  The observer and the recorder do not listen
  there, so they do not hear them.

When the connection goes the bridge sends LinkLost, and LinkBack when it
returns.  OtherDown (other_down.fsm) turns those into a message, an alarm or
both, and a window if you like, after two minutes, as a restart takes that long; it is off until you
choose, on its tab.  Set it on both, so each watches the other.  It says that
the computer, its UMM or the network has gone.  A camera that stops there is
for that computer's own CameraDown.

## Messages

Video goes on channel 10 (VIDEO): the camera's Frame and Segment, and the
recorder's Segment and ToEncrypt.  Everything else is on channel 1.  A
subscription on channel 0 does not bring channel 10, so an agent of yours that
wants the pictures subscribes there:

    from media.camera.common import hear_video, MT_CAMERA, SEGMENT
    hear_video(agent, MT_CAMERA, SEGMENT, on_segment)

(hear_video listens on channel 1 too, for a camera from an earlier UMM.)  To
see the messages go by: ./runumm start parser -- --channel 10

With two computers, update both together: the bridge of an earlier UMM does not
carry channel 10, so a computer that still has one gets no copies and no live
picture from one that is up to date.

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

    5513 Observer 101 Watch  102 Listen  103 Forget  104 Settings  105 ObserverStatus
                  106 ObserverState  107 View  108 Picture  109 Start  110 Stop
                  111 Level  112 Started  113 Ended  114 Lost  115 Back
                  116 Ignore  117 Expect  118 Skip
                  (their fields are at the top of observer.py)

    5514 CameraRecorder
                  101 Record  102 Stop  103 Settings  104 RecorderStatus
                  105 RecorderState  106 Recording  107 Recorded  108 Segment
                  109 ToEncrypt
                  (their fields are at the top of recorder.py)

    5516 CameraControl    a state machine's: 103 Status, 104 StateInfo, 105 Set;
                          900 TimeUp and 901 NothingHeard are its own timers

    5515 Recordings  what is asked of whoever keeps the recordings, and the answers:
                  104 Query, 105 QueryDone, 106 Row ... as the database agent's

    5517 RecordingFiles
                  101 Settings  Char[folder] Int[days] Int[gb] Int[always-gb]
                  102 FilesStatus  103 FilesState

    5525 RecordingEncryption
                  101 EncryptionStatus  102 EncryptionState

    5518 RecordingViewer  has no messages of its own: it asks 5515 (Recordings)

The field names are in media/camera/camera.conf and project.conf.  Watch
the messages with the parser, or on the console (which shows a large Raw
field as its size):

    ./runumm start parser -- --project media/camera/camera.conf


## Not yet

- Sound on Windows.
- Recording a camera that sends JPEG pictures.
- A Raspberry Pi camera module (the ribbon-cable kind) is read through
  libcamera, not as /dev/video0; a USB camera on a Pi works as on Linux.
