# What's New in UMM

`./runumm version` shows which release you have. Releases before 1.1.0
were not numbered: if you downloaded UMM before 30 November 2026, you
have 1.0.0.

To upgrade, unzip the new release beside the old one, copy across your
own files (umm.local.conf, identities.conf and keys/, and any agents or
.conf files you wrote), then run `./runumm setup` in the new folder. The
UMM Manager Guide, section 1.4, has the details.


## Next release

- Encrypted recordings. Tick Encrypt the recordings, in UMM Surveillance, and
  choose a password: what is recorded from then on is encrypted before it
  reaches the disk, here and on a second surveillance computer, so a stolen
  computer or disk can't be used to watch it. You are asked for the password
  when you play one. Save still makes an ordinary video, and a page beside the
  recordings opens them in any browser without UMM. Write down the recovery
  key it shows you: without that and the password, nobody can open them. It is
  off until you turn it on. Update both computers first if you have two, and
  copy the keys folder when you move to another release.
- UMM Player opens encrypted recordings without UMM running: double-click a
  .ummv file on a Mac, or on Linux and a Raspberry Pi once UMM Surveillance
  has been opened there.  It lists a whole folder or USB stick by day, asks
  for the password once, and saves several as ordinary videos.  The Mac app
  can be copied to a Mac without UMM.  Elsewhere, the page beside the
  recordings is the same player, in a browser.
- A protected channel, number 9. Until now anybody could listen to any
  message: [permissions] says who may send, not who may hear. On channel 9
  only the identities you list may send or listen:

      [permissions]
      protected = camera, recorder

  With no list, or in Open mode, nobody may use it. A subscription on channel
  0, which hears every other channel, does not hear this one. Nothing uses the
  channel yet: it is there for agents you write, and for the cameras later.
- The message version is now 1.5. An agent refuses to use the protected
  channel through an older router, which would pass the message to anybody.
  Otherwise old and new agents and routers work together as before.
- Two surveillance computers: each can now watch the other's cameras live. UMM
  Surveillance shows them beside its own, with a Watch button, and the Camera
  Viewer lists them, such as "Camera 1, front-door (on mac-mini)". A camera's
  pictures cross your network only while somebody is
  watching it, and they are not encrypted.
- A bridge can forward one camera's messages out of several: a ForwardRequest
  with Int[index] brings only the messages that have that Int[index].
- The Manager has links to the Chess, Parcel sorting and Tank demos: one press
  starts the demo and opens its page. Any group can have one, with a line in
  its section of umm.conf or umm.local.conf:

      [group.myproject]
      link = Greenhouse http://localhost:8080/

- The Manager's Surveillance link is no longer there to begin with, as many
  people use UMM for other things. If you used it, put it back with this in
  umm.local.conf; it now opens the UMM Surveillance app itself:

      [group.surveillance]
      link = Surveillance /surveillance

- UMM Surveillance: Remove camera now works for a computer's first camera too,
  with a warning if it is the only one. A computer with no camera of its own
  can keep the other's recordings without being reported as faulty.
- Fixed: on a Raspberry Pi, Add a camera listed a dozen of the Pi's own video
  converters (/dev/video10 and so on) as cameras. On any Linux machine, a USB
  camera is now listed once, not twice.
- Fixed: on a Raspberry Pi, UMM's windows could freeze as they began to play a
  camera's video. The fault is in the Pi's hardware video decoder, so they now
  use the software one. If a window's page ever stops on Linux, it is loaded
  again by itself.
- Fixed: on a Raspberry Pi, the recordings page kept a whole processor core
  busy for as long as it was open, just to show its still pictures, so the
  window was slow to answer. It now rests once they are drawn, a recording
  you press Play on starts in about two seconds rather than eight, and nothing
  behind the password box slows your typing.
- Fixed: after you had changed between cameras about six times, the Camera
  Viewer could stop until its page was opened again.
- Security fix: an agent attached with PERM_KEEP_CONN has its place, and the
  messages it missed, kept for it while it is away. Another agent using the
  same name could take that place, and with it the identity and tier of the
  first. Now only the same identity gets it back.
- The parser shows every message on one line: a line break inside a text is
  shown as \n. The bridge's, the relays' and the router's status messages no
  longer have any.
- UMM Surveillance asks its agents how they are on the Service channel (8), so
  the parser no longer shows it, unless you start it with --show-service. An
  agent from an earlier UMM is still asked on the app bus.
- Video has a channel to itself, number 10: what the cameras, the recorder and
  the video player send. Channel 1 is left with the messages you would want to
  read, and a subscription on channel 0 no longer brings video, so the parser
  and the console are not sent it unless you ask: --show-video, or the
  console's new ch10 Video button. An agent of your own that takes a camera's
  Frame or Segment must now subscribe on channel 10 (media/camera/README.md
  has a line that does it). If two computers keep each other's recordings,
  update both at the same time, or the copies stop until you do.

## 1.10.0 - 2 January 2027

The main thing in this release is network cameras, which UMM Surveillance now
reads as well as USB ones. Turn an Old Computer into a Security Camera, in the
manuals, says how to set one up.

- Network (IP) cameras: the camera agent reads one by RTSP, with its own
  sound, and everything else works with it as with a USB camera. Put its
  address, user name and password in cameras.local.conf, on the Manager's
  Files page, and choose it by its name on the Camera tab. Messages and logs
  only ever say the name. A password the camera refuses is not tried over and
  over, which would lock many cameras.
- Turn the sound on, in a live picture, is now called Listen, and says that it
  is only for hearing the camera: recording, and what sets a camera off, go on
  the same. UMM Surveillance remembers it for each camera.
- Add a camera, in UMM Surveillance, adds another camera on the same computer
  and sets up what records it (runumm surveillance add, and remove). The red
  Remove camera button in its Settings takes it out again. Cameras
  are shown with their names, "Camera 2, front-door", and the CameraViewer's
  tab has a button for each. That tab's picture, which could be black, is
  back.
- Save, on a recording or a camera's picture, now works in the windows of UMM
  Surveillance and the UMM Manager: it asks where to put the file. It used to
  blank the window. The recordings page says how long recordings are kept, and
  that Save puts a copy somewhere else.
- The web console is started again if it stops, and the UMM Manager says that
  it stopped rather than quoting its log. Asking the supervisor to restart an
  agent (RestartAgent) no longer kills the new one three seconds later.
- Boards, a new page in the UMM Manager, sets up a UMM relay board (an ESP32,
  examples/esp32) over USB: its Wi-Fi, the computer it joins, its name and its
  message type. They are kept on the board, so one program does for every
  board, and it finds the computer by name, whatever its address.
  ./runumm board does the same in a terminal. The program now runs on the
  ESP32-C5 too, which joins 5 GHz Wi-Fi.
- Turning surveillance off in UMM Surveillance asks in a box on the screen,
  not in a line on the page.
- umm_dialog, which shows windows with questions and notices, starts with
  UMM, in the core group, so any agent or U script can use it. On a computer
  joined to another's router it is still started by hand (main_only = true).
- A window can say that a camera has stopped working, or that the second
  surveillance computer has stopped answering: Show a window on the screen
  too, on the tabs of CameraDown and OtherDown. Off until you choose it.
- The UMM Manager shows each agent by its own name, CameraTimes say, and its
  name in umm.conf in its details.
- A camera that is plugged in after the camera agent started, on a Mac, is
  found by itself within about half a minute: a USB hub that was unplugged,
  say. Before, it stayed off until surveillance was turned off and on.
- A camera's microphone that is plugged in after the camera agent started, on
  a Mac, is found by itself within about half a minute. Before, its sound
  stayed off until the agent was restarted. While it is not connected, UMM
  Surveillance and the Camera tab say that, by name. The microphone agent
  (Mic) does the same while it waits for a sound.
- When an agent has been added from the library, the Manager says where it
  is: on the Library card, near the bottom of the Agents page.


## 1.9.0 - 29 December 2026

The main thing in this release is UMM Surveillance. It turns a computer with
a camera, an old one if you like, into a security camera that records when
something moves or makes a sound, and keeps the recordings on your own
computers. The manuals have a new guide to it: Turn an Old Computer into a
Security Camera.

- Video files as messages, with their sound (media/video): a new video agent
  (mtype 5512, group video) plays a file and the camera's viewer shows it,
  on this machine or another. Play, Pause, Seek and Stop from its tab on the
  agents page or by message. It plays the files in umm/Video in your home
  folder, and needs PyAV and numpy, as the camera does.
- The viewer lists videos beside the cameras, plays sound, and opens on
  whichever is live.
- A camera can send sound with its picture (Bool[sound], off to begin with):
  the microphone's sound goes in the H.264 Segments, in step with the video,
  and the viewer plays it. Choose the microphone on the Camera tab, which
  also shows the sound level. If the microphone fails, the video goes on
  without it and the microphone is tried again. On a Mac or Linux; not yet
  on Windows. A program that reads Segments sees no change unless it is on.
- The Camera and Observer tabs save what you change, so the agents start with
  it next time: in umm.local.conf, on the computer the agent runs on. New:
  runumm keep NAME 'MESSAGE', the message NodeKeep (12,116) and, for panels,
  ctx.keep().
- A camera started at the moment its tab opened could say there was no camera.
- The Camera tab has proper lists of the cameras and microphones it found,
  and no longer puts back the old settings while you are changing them.
- The viewer keeps closer to live with an H.264 camera, about a second and
  a half behind: if it falls further back it plays a little faster until it
  has caught up.
- An observer for cameras (media/camera/observer.py, mtype 5513, group
  observer): says when something moves in a camera's picture, or in areas of
  it you draw on its tab, and when there is a sound above a level: Started
  and Ended messages, and Lost when a camera goes missing. It works with JPEG
  and H.264. It only reports: a state machine, a relay rule or any agent
  decides what to do.
- Named timers: Char[name] in a timer request names the timer. The same name
  again replaces it and starts its time again, and Timer,Cancel takes the
  name, so nothing has to keep the timer's number. Requests without a name
  work as before. The timer's tab has a box for the name.
- A state machine file (.fsm) can send a timer request, with Msg{...}, so a
  state can have a timeout; and it takes messages and fields by name, such as
  Timer,Request and Int[index]. A line it cannot read is now an error with
  its line number: a RCV_MSG or SND_MSG not written in numbers used to be
  ignored without a word.
- A state machine with SUBSCRIPTIONS per-state could miss a message when two
  conditions differed only in the field they looked at.
- The startup messages of an agent added while UMM is running are sent when
  it starts. The supervisor used to refuse them until UMM was restarted,
  because it had not read the new agent's names.
- The times in a camera's H.264 Segments were wrong after the first (they
  ran 16 times too fast). The viewer does not use them, so nothing showed.
- The chess lamps and the spoken check are now programs in U, chess_lights
  and chess_speech (runumm u chess_speech), in place of the groups
  chess-lights and chess-speech. Their relay rules still work if you have
  copied them to umm.local.conf.
- U: on halt ... end runs when a program ends, however it does, to put things
  back as they were. A field name with a hyphen, such as game-status, can be
  used as game_status. A program that is still running is not run a second
  time: before, the first could then not be halted.
- A program in U, chess (runumm u chess), starts everything for a game of
  chess: the rules, a computer player, the spoken check and the lights. A
  program can now run and halt others, with send U,Run and send U,Halt.
- U: a program can be run again after an error, with a line in it: restart
  on-failure 5 (or restart always 5). After 5 restarts in a minute U gives it
  up. In on halt, restarting says whether the program will run again.
- U's panel has a Halt button for each program and a box, Run whenever U
  starts, kept in umm.local.conf. U starts Arith and Text for those programs
  if they are not running.
- The Agents page shows whether a group of messages only is on: a green dot and Stop group when it
  is, Start group when it is not. It goes off by itself when the router or
  this machine's relay agent stops, as the rules are lost with it.
- Starting such a group when no relay agent is running says so and sends
  nothing. Before, the rules were sent to nobody and reported as sent.
- The database agent sends rows back when asked: Query (8,104) names a table
  and, if you like, times, a limit and tests on fields; a Row comes for each,
  then QueryDone. No SQL, and from any machine.
- keep = 7 days, 20 GB in a table's section of database.conf deletes the
  oldest rows beyond either. Nothing is deleted without it.
- database.conf finds a field by its meta number or name (Raw[1208] or
  Raw[video]), as well as the older match number, and message = Camera,Segment
  can replace mtype and subtype. The agent's log says when nothing fills a
  column.
- Fixed: with --permanent, the database agent recorded each message twice
  after the router had restarted.
- Fixed: a UTime field with a fraction of a second was recorded in the
  database with the wrong time, up to 18 hours late. (received_at was right.)
- Fixed: a state machine added its subscriptions again each time the router
  restarted, until no more were allowed (64), and could ignore the first
  message after a restart, taking it for a repeat.
- Record a camera (group recording): the new camera recorder (mtype 5514)
  records when it is told to, from its tab or by message, starting a few
  seconds before. The camera must send H.264.
- The recordings are ordinary MP4 files (recording-files, mtype 5517), a week
  or 10 GB of them, or are kept in a database (group recording-database), or
  both: any number of agents can keep them, here or on other machines, and
  what one missed is filled in from another.
- A recording viewer (recording-viewer, mtype 5518, http://localhost:8911)
  goes back in time through them, like Time Machine: the newest in front,
  earlier ones behind, and the day's line at the side with a mark for each.
  It plays them with their sound, or saves one as an MP4 file.
- database.conf: create_tables = yes, index = COLUMNS, and a path in the home
  folder (~/).
- Record by itself (group surveillance): a state machine, camera-control
  (mtype 5516), tells the recorder to start when the observer reports
  movement or sound, and to stop a set time after it has gone quiet. The
  time, what starts it, the area and the camera are on its tab.
- State machine files: SET gives a file settings, used as $name and changed
  by the new Set message (105); ON_START and ON_STOP say what to send when
  the agent starts, and if it is stopped in a state. Every state machine now
  has a tab, with its state and settings.
- Fixed: Int[days] in the radio recorder's Settings did nothing when it was
  typed by name, in umm.conf or in a message: old files were not deleted. If
  you have such a line, they will be from now on. (On its tab it worked.)
- Fixed: a state machine's pass-through (SND_MSG *mtype,subtype) wrapped the
  message's fields inside another, so nobody could read them.
- An alarm for the cameras (group camera-alarm, and part of surveillance): a
  sound, speech, or both, when the observer reports something. It is off until
  you choose what it acts on. The speech can say which camera and what set it
  off. Its tab shows how the observer is set and lists its areas. Two sounds
  come with UMM, alarm.wav and chime.wav.
- A message when a camera sees or hears something (group camera-notify, and
  part of surveillance; off until you choose what it acts on): by email, phone
  notification, text or call, through the notify agent. Its tab lists the
  people in notify.local.conf.
- State machine files: a SND_MSG or RCV_MSG line can end with WHEN $name
  value, to count only for that setting, and a text can hold {Char[area]}, a
  field of the message received.
- Fixed: on a Raspberry Pi the camera agent could say that PyAV had no v4l2
  input, and not open a camera that works.
- More than one camera on a router, on one computer or several. Start, Stop,
  Snapshot, Settings and CameraStatus can say which camera they are for:
  Int[index] its number, or Char[to] "Camera@mac-mini". Without either they
  are for every camera, as before. The Camera tab controls its own camera
  only, says which machine it is on, lists the others, and warns if two have
  the same number.
- An agent's section can say several = yes, when several share its mtype:
  its startup lines then say which one they are for (Char[to]).
- Fixed: an agent named like another with a dash and more (CameraControl-2)
  was sent the other's startup lines instead of its own.
- Fixed: with agents of one name on two machines, the Manager's Agents page
  could show the other machine's Camera, and saved its settings on both.
- The tabs that depend on a camera (CameraControl, CameraAlarm, CameraNotify,
  CameraRecorder, Observer) say when it is off, sends JPEG so cannot be
  recorded or heard, or has a microphone that is not working, with a button
  to its tab. The Camera tab offers H.264 when a recorder is running.
- The default microphone on Linux: where the system has none that works, as
  on a Raspberry Pi with a USB microphone, the first one found is used.
- On a Mac, the Manager has an Agents menu: every open agent window, with
  its machine, and the console's pages. Choose one to bring it forward.
- runumm surveillance: one command starts UMM, the surveillance agents and
  the cameras, then says whether each camera is watched and recorded, and if
  not, why. It stays on, starting whenever UMM does, until runumm
  surveillance stop. A machine that uses another's router has only its
  camera, unless you name others. status, and status --json, only look.
- A camera that stops by itself (unplugged, or sending nothing) is tried
  again until it works or you press Stop, and one picture that cannot be
  read no longer turns it off.
- The RecordingFiles tab says whether it is recording now, and shows the
  latest file.
- UMM Surveillance, a window for the cameras: a switch to turn it all on or
  off, each camera live with a green or red light and the reason, a list
  of recordings to play, and which agents run on this computer, with a button
  to open each one's tab. The more cameras, the smaller their pictures.
  Settings, on each camera, has what sets it off (the Observer's areas and
  triggers), the camera, when to record it, the alarm and the messages.
  Double-click UMM Surveillance for Mac.app, for Windows.cmd, or for Linux and Pi; or use the
  Manager's Surveillance link, or runumm surveillance open.
- A second camera gets a CameraControl of its own from UMM Surveillance, or
  from runumm surveillance controls. Give it a camera number of its own.
- Two cameras on one machine no longer stop UMM starting with a message
  that they claim the same mtype.
- The settings of a second state machine of your own, such as another
  camera's CameraControl, are saved from its tab: before, they were used but
  not saved, as "mtype 5 is one of UMM's own services".
- The camera viewer gives its pictures only to pages on this computer's own
  addresses. Before, any web page open in the browser could read them.
- The viewer's address takes ?mute, and ?share for more than six cameras on
  one page, which a browser would otherwise leave black; and the recordings page ?key= and &play.
- The camera alarm and messages act on every camera, or on one: "Movement on
  camera 2". Each camera has a wait of its own, so one that is busy does not
  hide another. If you have saved their settings, they stay on the camera you
  had: choose Every camera on their tabs.
- A state machine file can be a machine for each camera, door or anything
  else a message has a number or a name for: EACH camera Int[index]
  (Reference Manual).
- When each camera is recorded is a choice, under Settings, When to record,
  in UMM Surveillance: when something happens on it, when something happens
  on another camera, always, or never. One camera can set off several, and
  the Observer then looks only at that one, which saves work. From a
  terminal: runumm surveillance record 1 itself also 2 3 4.
  How long it goes on once it is quiet is there too (record 1 itself after
  60).
- Whatever the Observer reports is recorded: movement or sound, where and how
  much, are set on its tab and nowhere else. CameraControl no longer has a
  choice of its own between them, or an area; one you had saved is passed
  over. New on the Observer's tab: Movement and Sound can be turned off for
  one camera (its new message, Skip).
- Cameras that are always recorded have a space limit of their own (20 GB
  unless you change it), so they never push out the other recordings. The
  RecordingFiles tab says how long that lasts.
- A camera that stops working can sound an alarm, send you a message, or
  both, and again when it is back: the new camera-down (mtype 5521), part of
  surveillance and off until you choose. It waits 30 seconds first, and says
  nothing about a camera you stopped.
- A camera that has hung is said to be: "the camera is not answering, after 3
  tries. Unplug it, wait a few seconds and plug it in again". It only said that
  it was starting.
- Two surveillance computers, each with cameras of its own, can each keep the
  other's recordings, so if one stops or is stolen the other has them: A second
  computer in UMM Surveillance, or runumm surveillance other ADDRESS, on both.
  Each can tell you, or sound an alarm, when the other stops answering (the
  new OtherDown, mtype 5524, off until you choose).
  SurveillanceBridge's tab shows which way the recordings go, both ways, and
  whether each is on.
- A bridge's tab lists what it forwards as from one router to the other, by
  address, and is wide enough to read.
- A bridge says when its connection to the far router goes, and when it is
  back: LinkLost (11,109) and LinkBack (11,110), which any agent can act on.
- New: runumm setup camera installs just what cameras, microphones and video
  need (PyAV and numpy), without Whisper, and starting one of them offers to.
  It takes the newest that is ready-made for the system, so an older Mac can
  be used: Intel, macOS 10.13 or later, with Python 3.13.
- The first time you turn surveillance on in UMM Surveillance, it offers to
  install what the cameras need, then turns it on: nothing to set up first.
  The same in a terminal: runumm surveillance setup.
- Phone messages, email and feeds work with the Python from python.org on a
  Mac, which comes without the certificates secure connections need.
- A new guide in the manuals: Turn an Old Computer into a Security Camera,
  for a Mac, a Raspberry Pi or a Linux PC.
- On Linux, that first install asks for the password once, in a terminal,
  and then turns surveillance on by itself. Start by itself says so when the
  camera could not be used with nobody logged in, and what to type.
- On Ubuntu and Debian, UMM's own window could not play a camera's H.264
  video. That first install now adds what it needs (gstreamer1.0-libav and
  gstreamer1.0-plugins-bad), and the viewer says so if it is missing.
- runumm setup clears macOS's download mark from UMM Surveillance as well,
  and no longer makes a Mac without Apple's developer tools offer them.
- Surveillance can start by itself when the computer does, so it comes back
  after a power cut: tick it in UMM Surveillance, or runumm surveillance
  autostart on. On a Mac and Windows that is after login, on Linux at boot.
  A computer that joins another waits until that one answers. If CameraDown
  is set to send you a message, you get one when surveillance is back.
- Something that was already going on when surveillance started, or when
  recording was turned on, is recorded: it used to be missed until it had
  gone quiet and started again. The Observer's Level says when it is going on.
- While surveillance is on, the computer does not go to sleep.
- A camera that joins, on this computer or another, is set up to be recorded
  within a minute or two even if UMM Surveillance's window is closed.
- On Fedora, setting up cameras also installs the real H.264 library: Fedora
  comes with a stand-in that plays nothing, so there was no live picture.
- With no camera plugged in, UMM says so plainly.
- What sets it off, on the Observer's tab, is simpler: tick Movement, Sound or
  both, with each one's trigger beside it, for the camera shown. An area you
  draw takes the place of the whole picture, which used to go on counting.
- The UMM Manager, UMM Surveillance and the console work in older browsers and
  on older Macs: Safari 11, and the apps' own windows from macOS 10.13.
- A camera that got stuck is started afresh on Python 3.9 too; it stopped there.
- The Manager's own window installs on a Mac with an older Python (3.9, say),
  where pip tried to compile a part of it and failed.
- On a Mac, the Manager in the browser has a Dock icon and can be quit from it.
  Double-clicking it again opens its page, or moves it to its own window once
  that is installed; macOS said it was "not open anymore".
- A console password can be set with Apple's own Python (from Xcode), which
  lacks scrypt.  Password identities there need the cryptography package, and
  UMM says so.
- UMM Surveillance remembers your cameras, and says when one is missing. If
  you have taken one away for good, press Forget it.
- The Observer takes Ignore, to leave a camera out, and Expect, for one that
  should be there. It no longer opens the video of a camera that nothing is
  watched on.
- A camera set never to be recorded is no longer shown as a fault.
- State machine files: SET with $camera is a setting that is the same as
  another until it is given a value; WHEN NOT; a setting as a value in WHEN;
  received fields in a Msg{...}; and fields on a pass-through line, in place
  of those received.
- The parser shows a long Raw field, such as video, as its size (Raw[video]
  187000 bytes), so what it shows can be saved without filling the disk. Add
  --hex for all of it. --record still saves every byte, for --replay.
- Fixed: a camera unplugged and plugged in again could stay at Starting until
  its agent was restarted, with a processor busy. The agent now starts itself
  afresh when the camera is stuck, and carries on.
- Number 5515, which asks whoever keeps the recordings for them, is now called
  Recordings (Recordings,Query and Recordings,Row): it was CameraDatabase, but
  the recording files answer it too. The number is the same. If you typed the
  old name in a file of your own, change it, or use the number.
- The list of recordings is asked for whole once, then only its newest, and
  only when a recording begins or ends, or once a minute. Before, UMM
  Surveillance asked for all of it every 16 seconds.
- State machine files: RCV_MSG ... EVERY 20 acts on a message no more than once
  in 20 seconds. CameraControl uses it for the timer that watches over the
  Observer, which was set again twice a second while recording.
- The speaker's tab has everyday examples in place of the chess demo's.
- The C router carries messages up to 1 MB, as the Python router does. Before,
  it dropped any over 32 KB, so it could not carry camera video or radio. To
  have it, build it again: make -C umm-c router. C and COBOL agents still skip
  a message over 32 KB.


## 1.8.1 - 24 December 2026

- The Manager and runumm nodes no longer warn when the same agent runs on
  several machines, such as a camera viewer on each: that is deliberate.
  They still warn when different agents use the same mtype.
- The camera's tab: Start is greyed out while the camera runs, and Stop
  while it is off, so the buttons show which it is.
- UMM Manager has an icon of its own, on macOS and in the Linux applications
  menu, and on macOS its own name in the menu bar in place of Python.
- The Manager's launchers say which system they are for: UMM Manager for
  Mac.app, UMM Manager for Windows.cmd, and UMM Manager for Linux and Pi in
  place of umm-manager. An applications-menu entry that names the old script
  is put right when the Manager is next opened. If UMM Manager is in your
  Mac's Dock, add the new one in its place.
- runumm manager opens the UMM Manager from a terminal on any system, and
  leaves the terminal free; it takes the place of ./umm-manager. On macOS it
  hands over UMM's settings in that terminal, such as UMM_RESTRICTED_MODE.
  With options it runs in the terminal: runumm manager --terminal, or
  runumm manager --no-browser --port 8790 over SSH.

## 1.8.0 - 24 December 2026

- Print on any machine's printer, by message: umm_printer (mtype 27) runs
  on the machine that has the printer, and prints a PDF, a JPEG or PNG
  picture, or plain text sent from any machine on the router. Its tab on
  the Agents page lists every machine's printers, prints a file or some
  words, and shows the jobs. macOS, Linux and the Raspberry Pi.
- Every machine, Windows too, also has a printer called PDF, which saves
  the document as a PDF file in ~/umm/Printed, with nothing to install.
- runumm print report.pdf --on pi does it from a terminal; runumm print
  lists the printers. Volume 2, section 8.19, which also has the steps for
  printing from one machine to another.
- For panels on the Agents page: ctx.sendFields sends a message from its
  fields, for bytes that a typed line cannot hold.
- The console picks up a new agent, and new message and field names
  (project.conf, umm_names.conf, a Library agent's names.conf), within a
  few seconds, in pages that are already open too. It needed a restart
  before.
- The Manager's Home page says which router UMM uses, and Change... beside
  it joins another machine's, or goes back to this machine's own. It is
  kept, so UMM starts that way each time. The Settings page has both too,
  as Router is on and This machine's name.
- Another machine's section on the Agents page lists its timer, type
  directory and web console with its other core agents.
- Each other machine's cards on the Agents page have a tint of their own,
  so it is clear whose agents you are looking at.
- Own window, on an agent's panel, now closes the panel in the Manager; it
  comes back when that window is closed, or with Show here.
- Two printer agents on one router no longer bring a warning that they
  share an mtype: each prints for its own machine.
- A machine that has joined another's router runs a web console of its own,
  so its Manager can show the agents' panels. It said "The web console is
  not running" before.
- The Core card and runumm status list the web console, with the timer and
  the type directory.
- Fix: on Windows, with UMM in a folder whose path has a space in it (such
  as C:\Users\Jo Blow), runumm status did not see UMM's own processes, and
  left out the timer and the type directory.

## 1.7.0 - 22 December 2026

- start_from = terminal, for an agent that connects to another computer
  (a bridge to a Pi, say). On a Mac, macOS's Local Network privacy blocks
  agents started from the UMM Manager from reaching other computers ("No
  route to host"), and the Manager cannot be allowed it; agents started
  from Terminal are not blocked. With start_from = terminal, runumm starts
  the agent by way of Terminal: a window opens briefly, and the agent runs
  in the background as usual, restarted as usual. Ignored elsewhere.
- runumm gives the agents it starts no input. An agent restarted after the
  terminal that started it had closed could not start ("Fatal Python
  error: init_sys_streams ... Bad file descriptor") and gave up after five
  restarts.
- The bridge says why it cannot reach a router, in its log and on its tab
  (under that router), with the Local Network hint on a Mac. The Agents
  page also finds a bridge (it attaches as NAME-A) for its tab in the
  Manager.
- Bridge: a ForwardRequest may say which channel its copies arrive on,
  with Int[channel]. Int[channel] 1 delivers them on the app bus, where the
  agents there receive them as if sent there, so bringing a camera or the
  radio across a bridge is one line and needs no relay rule:
  Bridge,ForwardRequest Int 5510 Int 0 Int[channel] 1. Without it they
  arrive on channel 7 as before. 7 to 255 are allowed too; 0 and 2-6 are the
  system's and refused. A copy is still never forwarded again, so forwards
  both ways onto channel 1 cannot loop. The bridge's tab has "Arrive on",
  channel 1 unless you choose 7, and lists each forward's channel. Worked
  Examples sections 3.5 and 3.6 use it.
- The radio (with the microphone, recorder, transcriber and player) and
  the camera have moved from examples/ to a new folder, media/: media/radio
  and media/camera. They are agents to use, not examples of how to write
  one. umm.conf, the agents page and the manuals use the new names. If your
  umm.local.conf names one of their modules (module = examples.radio....),
  change it to media.radio...; a --project examples/radio/radio.conf
  becomes --project media/radio/radio.conf.
- A camera example (media/camera): the camera agent (mtype 5510) sends
  what a camera sees as messages, and a viewer agent (5511) shows them live
  on a web page (http://localhost:8910/), on this computer or another one
  across a bridge. `runumm start camera` starts both; Camera,Start opens
  the camera, Camera,Stop closes it, and Camera,Snapshot takes one
  picture. It sends JPEG Frames (one whole picture each, little delay, any
  agent can use them) or, with Char[codec] "h264", H.264 Segments of about
  a second (a tenth of the size, a second or two behind; one after another
  they make an MP4 file). Char[device] "test" is a moving test picture for
  trying it with no camera. On the agents page the camera's tab has its
  buttons and settings, and the viewer's tab shows the pictures. It needs PyAV: runumm setup whisper
  installs it. New meta words: image, width, height, fps, quality, camera,
  mime, init, video. media/camera/README.md.
- The Agents page in the Manager says what each group is for, on its card,
  and what each agent does, when you click it, whether or not it is
  running. The words are a new line, description = ..., in an agent's
  [agent.NAME] or a group's [group.NAME] section, so your own agents and
  groups can have one too. An agent from the library shows its summary.
- The console's message details show when the message was received: date,
  time and timezone.
- The parser takes --truncate, the default, so a --dont-truncate in
  umm.conf can be overridden for one run: runumm start parser -- --truncate.
- The switch agent's supplied pins are now for a 4-channel opto-isolated
  relay module on jumper wires (--pins 17,27,22,23 --active-low: IN1-IN4 on
  GPIO 17, 27, 22, 23), with its wiring and the config.txt line that keeps
  the relays off at boot. umm.conf's comment has lines for other boards
  (Waveshare 3- and 8-relay boards, 1- and 2-channel modules). If you used
  the old pins (26, 20, 21), put them in umm.local.conf.

## 1.6.1 - 17 December 2026

- umm_system (mtype 26), a new standard agent: answers questions about
  its machine, the same on macOS, Linux, the Pi and Windows, with nothing
  to install. System,Info says which system it is (os: macos, linux or
  windows), its version, name, processor, processors and memory;
  System,Disk the size and free space of a disk in MB; System,Load how
  busy the processors are, free memory and uptime. New meta words: os,
  release, machine, path, python, umm, cpus, total, free, uptime, load.
  Volume 2, section 8.18.
- umm_cmd: a Run may leave out its request id (UmmCmd,Run Char "uptime |
  umm_ms" at the console); umm_cmd makes one up and sends it back in
  Started and every reply.
- UMM Manager on Windows: Edit in a text editor on the Files page (and
  for umm.local.conf) opens Notepad when Windows has no editor set for the
  file's kind, as for .conf and .allow; before, nothing happened.
- diskspace.u asks umm_system instead of running df, so it runs unchanged
  on every system, and chooses that system's sound by asking System,Info.
- umm_cmd works on Windows: command lines run with PowerShell (pwsh if
  installed), | umm_ms works through bin\umm_ms.cmd, and Kill and time
  limits end the whole pipeline. --shell takes powershell, pwsh or cmd.
  cmd.allow has PowerShell lines for Windows, including the free space on
  C:. bin\umm_cmd.cmd starts umm_cmd by hand.

## 1.6.0 - 17 December 2026

- U: uses lines name the outside agents a program calls, and U checks
  them before it runs. uses NAME (notify): it does not run while one is
  missing, and U says which. uses auto NAME: U starts it with runumm
  start (u.conf's [start] gives the runumm name) and waits for it. uses
  ignore NAME: no check. Every outside agent a program calls must be on
  a uses line, so a misspelled name stops it (u.conf [settings] uses =
  optional lets programs with no uses lines call any agent); calls to
  them always go on the external channel. diskspace.u and ask.u use
  them.
- Agents page: U's tab has a Now card, saying what U is running, which
  programs are watching for messages (and since when) and how many are
  waiting. It updates itself when a program starts, finishes, stops or
  is halted.
- Security on Windows. Restricted mode, identities, the authenticated port
  5310, enrollment, the console login, the key service and sealed fields
  now work on Windows as on Linux and macOS. Windows now starts in
  Restricted mode like the others: to keep Open, set
  UMM_RESTRICTED_MODE=OPEN (setx UMM_RESTRICTED_MODE OPEN keeps it).
  Python on Windows has no Unix sockets, so there the router's link
  connections are two 127.0.0.1 ports, and a connection must first send a
  token that only your user can read (link.json in the link folder).
  Private files (keys, password hashes, the console password, *.local.conf,
  the Manager's token) are made private with their access lists on
  Windows, and runumm validate warns about any others can read.
  UMM_LINK_LOOPBACK=1 selects the loopback link on Linux and macOS too,
  for testing (Python router only).
- Database setup agents (tank-database-setup, sorting-database-setup)
  create their tables and exit. They used to stay running as a second
  database agent, so every reading was recorded twice. runumm start
  reports an agent that ends by itself with code 0 as finished, not as
  exited immediately.
- umm_dialog (mtype 25), a new standard agent: Dialog,Alert shows a
  window on its machine's screen with a message, up to three buttons
  (none: OK), a box to type in, an icon and a time limit, and answers with
  the button pressed and what was typed. macOS's own dialogs; tkinter on
  Linux, the Pi and Windows. New meta words: Char[button], Char[box],
  Char[icon] and Int[timeout]. Start it from the dialog card on the
  Agents page. Volume 2, section 8.17.
- U: u.conf has a [waits] section, so a message whose answer takes longer
  can wait longer: Dialog,Alert waits until a button is pressed. Every
  other ask keeps the timeout. An ask in an assignment takes the answer's
  field named like the variable (Char[box] = ask Dialog,Alert ...), else
  its first field.
- U: newid, a new random request id each time it is read (1 to
  2147483647, never repeated in a program), so a program need not pick
  one by hand to tell its own answers from other senders'.
- U example diskspace.u: the free disk space every five minutes, through
  umm_cmd, shown in a window; below a limit, a warning window and a sound
  from the speaker. cmd.allow allows its df command. Worked Examples,
  section 6.5.
- umm_dialog windows say when their Alert was sent, under the message.
- Agents page forms: a field that may be given more than once has a
  + another link, adding a box for each (up to the agent's limit), so
  Dialog's Alert form takes its three buttons one per box. Capabilities
  can give a repeated field's limit (most). Dialog's icon is a list.

## 1.5.0 - 13 December 2026

- examples/u: U, a first prototype of UMM as a language. Every value is a
  TLV and every call is a message, operators included: operators.conf maps
  + to Arith,Add and so on, and the agent decides what each means for the
  types it is given. Its agents are the u group (runumm start u), and its
  messages travel on channels of their own: 60 the interpreter, 61
  operators, 62 calls to U's own agents. See examples/u/README.md.
- runumm u PROGRAM... runs U programs (runumm u hello for an example),
  starting U's agents first if you agree, with what the programs show in
  the same terminal.
- U's interpreter is an agent in the u group. It runs the programs sent
  to it with U,Run, queued one after another, from the folders listed in
  its own settings file, examples/u/u.conf (which replaces
  operators.conf); a file anywhere else is refused.
- U can watch for messages: on blocks run when a message arrives, with its
  fields as variables; start blocks run in threads of their own; wait,
  stop, reply and elif are new. A watching program goes on beside the
  queue until halted (Ctrl-C in runumm u, or runumm u --halt NAME);
  runumm u --status lists them. examples/u/monitor.u is an example.
- Wrapped libraries that open windows (tkinter.messagebox, turtle) work on
  macOS too: their calls run on the main thread, which macOS requires. A
  wrapped tkinter entry's README says where its windows appear and how to
  get tkinter (Homebrew's Python leaves it out). README: "An agent from a
  Python library".
- runumm runs agents with the UMM folder's own .venv when umm.local.conf
  does not name a Python, so UMM started from a terminal uses the packages
  Setup and the Manager installed there. Before, it used the system Python,
  and on a fresh install the web console stopped (no websockets).
- runumm wrap: makes an agent of a Python library (math,
  tkinter.messagebox) or a .py file or package folder of your own, and adds
  it, asking what to wrap, which functions and its name, then offering to
  start it. Its mtype is the next free block in 10000-10999. runumm
  Reference, section 4.5.
- UMM Manager: when the web console is not running though UMM is, an
  agent's panel says why, from the console's log, instead of staying blank;
  if the websockets package is missing it has a Setup button. Own window and
  the Console link say the same instead of opening a page with an error.
- A Long type (22): a signed 64-bit integer, for whole numbers past an
  Int's 32 bits, such as `Long 5000000001` in the send tool. The Python,
  C, Rust and Ruby libraries read and write it, both routers match on it
  (`=`, `!=`, `>`, `<`, `>=`, `<=`), and the console offers it in
  subscriptions and forms. It is a type of its own rather than an 8-byte
  Int, so an older agent skips it instead of misreading it.
- A field of a type nothing here knows, such as a structure two agents
  share as a type of their own (50 and up), is shown as
  `Type117 (user-defined, 48 bytes)` in the parser and console, instead
  of its bytes being guessed at as text. Its bytes show in the parser's
  --hex mode and in the console's tooltip. The routers pass such fields
  on untouched, as before.
- Wrapper generator: `python -m umm.tools.wrap LIBRARY` turns a
  Python library into a UMM Agent Library entry. Each function becomes a
  message, with its reply one subtype up and Failed (100) when a call cannot
  be made. It writes the agent, its capability, names.conf, a README, the
  licence and tests from the functions' signatures and docstrings. The
  receiving agent decides the types: it converts what it can and refuses the
  rest. A whole number past an Int comes back as a Long. With --one-thread
  every call runs in one thread, for a library such as tkinter whose
  windows must all be made in the same thread. Developer Guide, chapter 13.
- mtypes for wrapped libraries: 10000-10999 for your own (the generator
  takes the next free block of ten when --mtype is left out), and 9000-9999
  for those shared in the Agent Library, which runumm library add now
  accepts for an entry with a wrapped = line. Every library entry also owns
  the meta words mtype x 100 to mtype x 100 + 99, so an entry with more than
  ten fields keeps their names when added. The library's check script lists
  the functions a wrapped entry exposes and flags code the generator did not
  write. Volume 2, Appendix A.
- Ubuntu: the UMM Manager opens in your web browser. It used to open
  nothing, leaving Firefox on an old Manager tab ("NetworkError when
  attempting to fetch resource"), or open the page in LibreOffice Writer.
  On Linux it now uses the desktop's default browser, or the first one
  installed.
- Ubuntu and Debian: Set up, and Install the app window, find that
  Python's venv support (python3-venv) is missing and offer to install it
  in a terminal, where sudo asks for your password. A Python with no pip
  goes straight to UMM's own .venv. A .venv that could not be finished is
  no longer left behind, and one without pip is made again.
- Linux: one password for Setup. Set up gathers the system packages it is
  about to need (Python's venv support, GTK's WebKit for the Manager's own
  window, and with Set up everything the agents' programs) into one
  install, then carries on: on a new Ubuntu that is one Finish in a
  terminal instead of three steps. On a Linux desktop the Setup buttons
  install the Manager's window too, and the Manager offers to move to it
  afterwards; it no longer offers the window at first start there.
  runumm setup --window does the same from a terminal. On a Linux desktop
  Setup also puts UMM Manager in the applications menu, as the Files app
  opens the umm-manager script in a text editor.
- Linux: Fedora (dnf), Arch (pacman) and openSUSE (zypper) get the
  window's and the agents' packages under their own names; Fedora and
  openSUSE play sounds with mpg123, as their ffmpeg is in extra
  repositories. Tested on Ubuntu 26.04 and Fedora 45; Arch and openSUSE not yet.
- UMM Manager: before Setup has run, it says so when it starts ("Set up
  UMM first", with Set up now), and the Console and Own window buttons
  say the same, where the console used to fail to open. Once set up but
  not started, they say to press Start UMM. The output panel at the
  bottom has Expand. Finish in a terminal finds Fedora's Ptyxis and GNOME
  Console (and tilix, kitty, alacritty, foot); with no terminal program it
  says so, not "no DISPLAY". Checked on Fedora 45.
- Whisper on a Linux whose Python is too new for faster-whisper (Fedora 45
  has only 3.15): Setup offers to install Python 3.14 beside it
  (python3.14 on Fedora, python314 on openSUSE, python3.14-venv on Debian
  and Ubuntu where the archive has it), in the same one sudo step.
- Linux and macOS: closing the terminal that started UMM (or the Manager
  that started it) no longer ends the router and the supervisor while
  their services run on. Background agents now run in a session of their
  own. If such leftovers are found with no router, runumm start (and the
  Manager's Start) clears them, where it used to say UMM was already
  running and do nothing.

## 1.4.0 - 11 December 2026

New:

- **Watch agents the supervisor does not start.** A startup message such as
  `Supervisor,Watch Char EspSwitch Int 30` has the supervisor send that agent
  a heartbeat; it publishes `AgentLost` when the agent stops answering,
  disconnects or never connects, and `AgentBack` when it returns, for
  anything to subscribe to; a relay rule can make them Notify messages
  (`{Char[identifier]} lost: {Char[text]}`). C agents answer the heartbeat
  with `umm_agent_answer_heartbeat()`, as the ESP32 switch now does.
- **Every agent's messages on the Agents page.** Each agent's tab, in the
  UMM Manager and the console, now ends with what it takes and sends: each
  message's fields and an example to copy, whether or not it is running.
- **Each message's channel, in the console and the parser.** A column gives
  its number and name (8 Service), or just the number with numbers on; App,
  the usual one, is dimmed. In the parser it replaces the "Service/" prefix
  and the "ch=8" after the type; --show-channel is no longer needed.
- **Send can send on any channel.** A third number after mtype,subtype
  gives the channel: `20,1,3 Char "hello"` goes on channel 3, on the
  command line, at the `umm>` prompt and in script files. Without it,
  channel 1 as before.
- **The timer shows in the Manager.** The core timer and the type
  directory, which the supervisor starts from supervisor.conf, are listed
  under core in `runumm status` and on the Manager's Agents page. Add
  another... (or `runumm copy timer NAME MTYPE`) makes a timer of your own
  on another mtype.
- **Setting up Notify is clearer.** With nobody to notify yet, its panel
  shows an example recipient, what each line means and which file it goes
  in (notify.local.conf). A recipient or mail service put in umm.conf or
  umm.local.conf, where it would be ignored, is now refused with where it
  belongs. notify.conf.example and a new part of the UMM Manager Guide
  (4.4, Email and app passwords) explain the mail settings and why Notify
  should use an app password; a refused sign-in now says so.
- **The send tool says when a message is refused.** It prints the router's
  reason instead of "Sent". An unknown subtype name lists the names it
  knows, or which --project file has it.
- **The parser's subs and who see every subscription,** also those made
  before the parser started: they ask the router.
- **The counter of Worked Examples 6.2 ships** in examples/counter, so it
  need not be copied from the manual.

Fixed:

- Messages on channels 2-5 were sometimes misnamed: any subtype 1 or 2
  there was shown as a system message (20,1 on channel 3 as
  CapabilityResponse or DebugMsg).
- The parser's --channel 0 still hid channel 8; any --channel now shows the
  channels asked for.
- The supervisor's heartbeat (`H` in supervisor.conf) never recognised an
  answer, so an agent started with it was restarted after two intervals.
- The console's empty log said "connect to a router" even after it had
  connected by itself.
- The command console asked the command agents what they may run each time
  the Manager checked for other machines, on the app bus; it now asks only
  when an agent joins, on channel 8 (SERVICE).
- UMM Manager: the Setup page checks again when Set up finishes; the
  "Options for this start" box keeps its cursor when the panel refreshes;
  the Files editor no longer shrinks beside a side panel; on Windows, paths
  with backslashes are kept in options.


## 1.3.9 - 9 December 2026

- **Agents from the Agent Library in one step.** In the UMM Manager,
  **Add from library...** on the Agents page (or *UMM > Add from
  library...*) takes an entry's zip, shows what it is and its files, and
  adds it: it appears on a Library card, ready to start, and its panel
  has **Remove**. On the command line, `runumm library
  add ZIP` checks an entry downloaded from umm.braham.net/library/,
  shows what it is, unpacks it into `library/` and adds its sections to
  `umm.local.conf`; `runumm library list` and `runumm library remove
  NAME` go with it. It refuses an entry that would change UMM's own
  settings or send start-up messages to anything but itself. Each
  entry's message names now show in the parser, the send tool and the
  console without `--project`. Releases now include an empty `library`
  folder with a README.
- **Each agent's panel is on the Manager's Agents page.** Click an
  agent and its panel (the timer's clock times, the radio's stations, or
  a form for each of its messages) is below the cards, so there is no
  going back and forth between the Manager and the web Agents page. A
  stopped agent shows the messages it took when it last ran, greyed, until
  you press Start. **Own window** opens a big panel in a window of its
  own. The Manager's link to the web Agents page has gone; the page stays
  for browsers on other machines.
- **The radio keeps playing when you look at another agent.** A panel
  that is playing sound (the radio player's) goes on playing out of sight,
  on the Manager's Agents page and the web one. A note in the corner (and
  in the Manager's top bar, on every page) says what is playing, with
  **Stop**; click the agent again and its panel is as you left it.
- **The command console's panel shows on the Agents page.** Agents whose
  mtype is left to their module (cmd-console, speaker, notify and others)
  had no panel in the Manager.
- **The demos' pages from the Manager.** When a chess agent is selected,
  or its group is running, the Agents page has **Open the chess board**
  (the console's /chess page, to play or to watch the engines); the tank,
  conveyor and feeds demos get theirs the same way.
- **The web Agents page lists the agents that are not running.** Below
  the running agents it names the ones in your configuration that are
  not running (a few, and the rest a click away), so they no longer look
  as if they do not exist. `/agents?agent=NAME` opens with that agent's
  tab. The console keeps what each agent's messages are (in
  `.pids/caps/`), so the Manager can show them while it is stopped,
  and only this machine's pages may show the console inside
  theirs.
- **The supervisor's node replies are positive, like every other
  reply.** NodeReport, the answer to NodeStatus, is now 12,114 (was
  -110), and NodeResult, the answer to NodeStart, NodeStop and
  NodeRestart, is 12,115 (was -111). Negative subtypes are kept for
  events an agent sends of its own accord, such as the timer's Fired;
  a reply is never negative. runumm and the Manager still hear a
  machine on 1.3.8, which answers on the old numbers, but a Manager on
  1.3.8 will not hear a machine on 1.3.9: update every machine.
- **One description of the bridge.** UMM kept a second, out-of-date
  description of the bridge, from before ForwardRequest (11,101 was
  "Subscribe"), which the console's /capability/11 page and
  `python3 -m umm.capability --builtin` showed. There is now one
  description, the one the bridge itself answers with.
- **The FSM, type directory and supervisor are described as they are.**
  The FSM's description listed only a StateChange it never sends; it
  now has Force, Restart, Status and StateInfo, and the FSM answers
  with the same one. The type directory's had the wrong numbers
  (TypeAdded was -101; it is 110) and now lists all ten of its
  messages. The supervisor's now includes the node messages (110-115,
  -112, -113). These are what the console's capability pages and
  `python3 -m umm.capability --builtin` show.
- **The sorting demo's acknowledgements are positive.** The conveyor's
  C1Acknowledged and C2Acknowledged are now 1002,109 and 1002,110 (were
  -101 and -102), and the feeder's FeederAcknowledged 1007,103 (was
  -101).


## 1.3.8 - 8 December 2026

- **The parser redraws when you resize its window.** Long lines are cut
  to the window's width (unless you give `--dont-truncate`). Now, when
  you make the window wider or narrower, the parser clears it and prints
  the latest messages again at the new width, with their original times.
  Switching between names and numbers (`r`) redraws them too. On macOS
  and Linux.
- **Unregister goes on the subscription's channel.** An agent cancelling
  a subscription on the SERVICE channel (8), such as the Manager's
  status checks, no longer shows an Unregister on the app bus. The
  router's own Unregisters, sent when an agent detaches, do the same.
  (Python and C libraries, and the Python router.)
- **The console shows subscriptions by name.** A Register's subscription
  field shows as `SubSpec{UMM,AgentAttached}` instead of `T19`.
- **Options for this start belong to one agent.** In the Manager, what
  you type in Options for this start for one agent no longer appears in
  the box when you click another.
- **Volume 1 is easier to start with.** Getting UMM is three steps
  (unzip, open the Manager, Set up everything), with the packages and
  checks moved to a new Appendix G. It has pictures of the Manager, the
  parser, the console and the tank demo, a new section 3.6 that sends a
  timer message and watches it come back, and a Where Next section
  pointing to the Worked Examples. These manuals were also put on the
  site on 7 and 8 December.

## 1.3.7 - 6 December 2026

- **The manuals are PDFs.** Manuals.zip now holds a PDF of each manual,
  which opens in Preview, a web browser or any PDF reader, with pictures,
  tables, page numbers and a list of chapters at the side. A link to
  another manual opens that manual's PDF, so keep them in one folder.
- **Pictures of the Manager.** The UMM Manager Guide shows the Setup,
  Home, Agents, Files, Settings and Security pages, the console, and a
  second machine on the Agents page.
- **What You Need is short.** The Manager Guide's section 1.1 asks only
  for a computer, Python 3.7 or later and a web browser: Set up
  everything installs the rest. What it installs, and the compilers it
  cannot (for the C router, the Rust and the COBOL examples), are in a
  new Appendix B.
- **umm.conf's opening comment** describes the file and gives the
  `./runumm` commands, in place of an old note about the sorting demo
  and `python3 umm_ctl.py`.


## 1.3.6 - 6 December 2026

- **Set up everything no longer stops at sudo's password.** In the
  Manager, Set up and Set up everything run with no terminal, so a
  program that needs `sudo` to install (Ruby, on a Raspberry Pi, say)
  failed with "sudo needs a password, and there is nobody to type it".
  The job's panel now offers **Finish in a terminal**, which runs the
  same setup in a terminal window, where sudo asks for the password.
- **Agents that cannot be built here are a note, not a warning.** The
  Rust pump and the COBOL services were a standing warning on the Home
  page wherever Rust or GnuCOBOL is not installed, however often you
  ran Set up. They are now a grey note that says what the machine
  lacks (or that Set up builds them), and `runumm validate` and
  `runumm setup` show it the same way.
- **Housekeeping is off the app bus.** The questions runumm, the Manager
  and the console ask every few seconds (NodeStatus, NodeHello,
  NodeReport, ListAgents, AgentStatus) and their answers now go on
  channel 8 (SERVICE) instead of channel 1, and the parser hides
  channel 8 unless you give it `--show-service` or `--channel 8`. A
  parser no longer shows a constant stream of them. NodeChanged, an
  agent starting or stopping on a node, stays on channel 1. Update
  every machine: an older supervisor still answers, but does not hear
  a newer one's NodeHello.
- **The parser's own questions are off the app bus too.** A parser asks
  the router for the agents' names when it starts and whenever an agent
  attaches. It never shows its own question, so channel 1 showed a
  UMM,ListAgentsResponse from nowhere each time anything attached (every
  15 seconds or so while the Manager polls). It asks on channel 8 now,
  and so does umm_cmd.
- **The console shows everything from the start, and its channel buttons
  turn channels off and on.** It subscribes to 0,0 on all channels when
  it opens. Each channel button is lit while that channel is shown;
  click it to hide the channel, and again to show it. Channel 8, the
  housekeeping, starts off. The choice is kept for the next visit.
- **A Mac keeps one node name.** A node is named after its host name,
  and macOS changes the host name with the network ("Mac" on one,
  "Mac-mini" on another), so a Mac could come back as a new node and
  the Manager showed its old name as another machine, not heard from.
  On macOS the node name is now the Local Host Name (System Settings,
  General, Sharing), which stays put; `node =` in [settings] still
  sets one of your own. The Manager also forgets a node that has gone
  quiet when its machine answers under another name, or is this one.
- **Remove from list.** A machine the Manager has not heard from has a
  Remove from list button on the Agents page, for one you have got rid
  of. It comes back if it answers again.
- **Worked Examples: two machines on one router.** Chapter 3 now starts
  with three examples that use one router for both machines (a Pi on a
  Mac's router; a parser and the send tool on the Pi; the tank demo
  with its pump on the Pi and its level and controller on the Mac).
  The bridge examples follow, renumbered 3.4 to 3.7.
- **The Manager's side panel can be widened.** Drag its left edge; the
  width is kept for next time, and a double-click on the edge puts it
  back to the usual width.
- **The Manager's Agents page cards can be put in your own order.**
  Drag a card by its handle (the dots left of its name); the order is
  kept, and a link above the cards puts them back. The usual order now
  has the In a terminal card (the parser, send) second, after core.

## 1.3.5 - 5 December 2026

### New

- **The Manager asks before its window closes while UMM runs.** Closing it
  leaves UMM running in the background, which was easy to forget: it now
  asks whether to stop UMM and close, close and leave it running, or not
  close. Closed again while it asks, the window closes.
- **Two manuals in place of the Startup Guide.** The *UMM Manager Guide*
  does everything with the Manager, with a one-line "From a terminal"
  pointer where there is one, and starts with A First Session. The
  *runumm Reference* is the command underneath: every command and option,
  a machine with no screen, a service that starts UMM at boot, the
  Manager over SSH, scripts (`--json`, exit codes) and the tests. Its
  Appendix A lists every command, checked against `runumm help`. The
  radio's messages moved to Volume 3, Appendix E.

### Fixed

- **`runumm help nodes` and `runumm help setup`.** `help nodes` said it
  did not know `nodes`. `help setup` showed the demos' `setup` group, whose
  name it shares, instead of the command: a command's help now comes
  first, and an agent or group of the same name is named after it.
- **The notify agent's settings file on the Files page.** umm_notify said
  "no settings file", and the Manager's Files page did not offer one: it
  listed only files already made. It now lists `notify.local.conf` (and the
  `NAME.local.conf` of any `NAME.conf.example`) before it is made, showing
  the example to fill in; Save makes it, readable only by you.
- **Starting a group with terminal agents.** `runumm start dev` ran the
  parser in the foreground and stopped there: the rest never started, and in
  the Manager the parser's output filled the job panel, which could not be
  stopped, and every button waited for it. Starting a group (or `all`) now
  skips agents that run in a terminal and says how to open each. The parser
  and send tools are in no group now (the `dev` group is gone): the
  Manager shows them on an "In a terminal" card. The Manager's job panel
  has a Stop button, keeps its place when you scroll up, and keeps the last
  2000 lines.


## 1.3.4 - 5 December 2026

### New

- **Open and Restricted modes.** `UMM_RESTRICTED_MODE=OPEN` in the
  environment (then `./runumm restart`) is for a computer you control: every agent may send
  everything, there are no identities, and the web console is open to your
  network with full control, or with a password (`./runumm console-password`).
  Restricted (`RESTRICTED`, or the variable not set) works as before;
  `./runumm mode` shows which is in use. Switching
  changes nothing else: `[permissions]`, identities and keys stay in their
  files, unenforced in Open mode, and `runumm status` says so. Open mode keeps
  StartAgent off, umm_cmd's allow list and the console's own-page check. On
  Windows UMM works only in Open mode, and says so.
- **Bridges and the modes.** A bridge passes on senders' tiers only from a
  router that checks identities: router B if it proved an identity there,
  its own router unless that is in Open mode (`--open-a`): what comes from
  any other counts as tier open. `open_bridges = no` in `[settings]` is full
  security: in Restricted mode runumm then starts a bridge only with
  `--identity-b`, so it joins Restricted systems only.
- **A microphone that records when it hears a sound** (`radio-mic`, 5504
  Mic), like a sound-triggered recorder: Wait for a sound at the trigger
  level, keep a few seconds from before it, and record for a set length
  (Timer) or while the sound lasts (Threshold), with trim and re-trigger.
  The recordings are AudioChunks of a station of their own, so the
  transcriber, player and clips work with them. A schedule is two timer
  messages, `Mic,Wait` and `Mic,Finish`; Loud and Quiet messages let rules
  react to a sound without recording it. `./runumm start mic` starts it with
  the recorder, transcriber and player; it needs PyAV and numpy, which
  `./runumm setup whisper` installs. Its tab shows the level against the
  trigger, sets it up and sends the schedule.
- **A recorder** (`radio-recorder`, 5505 Recorder) saves stations, the
  microphone's recordings and clips to files: the audio as it came, and
  what was said as `.txt` and `.srt` beside it. Its folder is a start-up
  message, `Recorder,Settings Char[folder] "~/umm/Audio"`, which you can
  change in `[startup.radio-recorder]` (only inside the home folder, or
  `--within` on its command line). `Recorder,Keep Int[index] 1` keeps a
  station, an hour a file; `Recorder,Name Int[index] 100 Char[file]
  "garden/fox"` names the next file (a recording going on keeps its name,
  and a name already used gets `_1`, `_2`); `Recorder,Settings Int[days] 30`
  deletes files after a month. Name and Settings are answered with done or
  why not.
- The radio's field names (`Int[trigger]`, `Char[word]`) work in
  `[startup.NAME]` lines and the send tool without `--project`: they are in
  the top-level `project.conf`.

- **runumm says why an agent stopped.** `runumm status` shows each agent
  as running, stopped, restarting, finished (it ended by itself) or failed,
  with why: `exit 1 at 22:41:07`, `killed by SIGKILL`, `gave up after 5
  restarts in a minute`. Before, a crashed agent looked the same as one you
  stopped. `runumm stop NAME` clears a failure.
- **`--json`** on `runumm status`, `show`, `validate`, `mode` and `version`
  prints the same information as JSON, for scripts and the coming UMM
  Manager app.
- **UMM Manager** (first version): `python3 umm_manager.py` opens a page
  in your browser to start, stop and watch UMM without the command line:
  Home (start, restart, stop, failures, the mode, configuration problems),
  Agents (a card per group, each agent a button coloured by its state, with
  its details and log beside it) and Logs. It runs runumm for you and
  listens on this machine only, with a token in its address. The parser
  and the send tool get **Open in Terminal**: a terminal window of their
  own (Terminal on macOS, the desktop's terminal on Linux, Windows Terminal
  or a Command Prompt on Windows). Startup Guide, section 2.6.
- **The UMM Manager as an app**: `UMM Manager.app` (macOS),
  `UMM Manager.cmd` (Windows) and `umm-manager` (Linux, and the
  applications menu) open it with a double-click. Its Setup page runs
  setup with progress (Set up, Set up everything) and installs its own
  window (pywebview), with menus; without that it opens in the browser.
  One Manager per UMM folder: opening it again brings up the one running.
- **UMM Manager: Security and Settings pages.** Choose Open or Restricted
  mode for what the Manager starts (kept in `~/.umm/manager.json`;
  `UMM_RESTRICTED_MODE` where it was started still wins), set or remove
  the console password, see each bridge and allow or refuse bridges
  without an identity; change the router identity, ports, console
  address, log folder and bridge addresses. **Add another...** in an
  agent's panel makes a second copy of it (another timer, another
  umm_cmd) under its own name and mtype.
- **UMM Manager: groups of messages only** (such as `chess-lights` and
  `chess-speech`) have a card on the Agents page, marked *messages only*.
  Its **Start group** sends the group's `[startup.NAME]` lines; **Stop
  group** sends its `[stop.NAME]` lines and cancels the rules it made.
- **`runumm set KEY=VALUE`** changes `umm.local.conf`, keeping the rest of
  it; it saves only if runumm can read the result and it brings no new
  errors, and keeps the old file as `umm.local.conf.bak`.
- **`runumm copy SOURCE NAME MTYPE`** adds another copy of an agent to
  `umm.local.conf`; `runumm copy NAME --remove` removes it.
- **Other machines on the same router (nodes).** Each machine is a node
  with a name (`node = pi` in its umm.local.conf, else its host name).
  On a machine whose router is elsewhere, `./runumm start supervisor`
  starts no router and runs the supervisor for that node; then from any
  machine `./runumm nodes` lists them and `./runumm --node pi start
  relays` (status, stop, restart) does it there, by name, from the Pi's
  own configuration. Each machine's supervisor sends the startup
  messages of its own agents. `runumm nodes` shows each machine's agents
  with their mtypes and warns when two machines' agents share one.
  The Manager's Agents page has a section for each machine, with Start,
  Stop and Restart there too; Home lists the machines.
  Startup Guide, section 6.1.
- **One start for the system.** On the main machine `runumm start` (and
  `restart`) also asks every other machine whose supervisor answers to
  start its own default agents, from its own configuration (`runumm
  start --missing` there: only what is not running, nothing stopped);
  `--here` starts this machine alone. `runumm --node pi start` with no
  name, and the Manager's Start its agents, do the same for one machine.
  A machine's supervisor attaches again when the main machine restarts,
  and runumm nodes and the Manager warn when a machine runs another UMM
  release. A new machine can join while the system runs: start it there.
- **The command console** (`runumm start cmd-console`, mtype 23): a tab
  on the console's Agents page that runs a command on the umm_cmd of any
  machine, or of several at once, and shows each machine's output, exit
  code and errors apart. It offers the commands each umm_cmd allows,
  keeps the last 50 requests, stops a long one, and saves output to
  files. umm_cmd's replies and umm_ms's lines now end with which
  umm_cmd sent them (NAME@NODE), and umm_cmd answers Allowed (17,106)
  with its allow-file's patterns. Startup Guide, section 6.5.
- **A speaker** (`runumm start speaker`, mtype 24): says text aloud on
  its machine's speaker (Say, with an optional pace in words a minute and
  a voice from the machine's own list), and plays sound files (Play, a
  name in the new `sounds` folder or a full path, a number of times).
  One thing at a time, so a sound and then words follow each other. It
  uses the machine's own speech program: say on macOS, espeak-ng on Linux
  and the Pi (`sudo apt install espeak-ng`), Windows' own. A tab on the
  Agents page says, plays and sets the defaults. `runumm start
  chess-speech` makes the chess demo say "White check", "Black check" and
  who has won, with five relay rules whose words are in umm.conf; a
  timer makes an alarm clock (Startup Guide, section 3.5; Vol 2, 8.16).
- **Relay rules that replace a message** (RelayReplace, 21,107): the
  same two Msgs as a RelayRequest, but the second is sent as written, and
  none of the caught message's fields come along unless the rule copies
  them: `Char[1002] copy`, `Int[index] <- Int[1001]` (converted between
  types), or `{Char[1002]}` inside a text, as in `Char[text] "Played
  {Char[1002]}"`. A rule whose field is missing sends nothing. The relay's
  tab chooses the kind and marks each rule; stopping a group cancels both
  kinds. The chess speech rules use it (Vol 2, 8.14).
- **A daily timer can send a sequence.** With `Int[days]` and several
  Msgs, the timer sends them in turn once a day, each after the UTime
  written before it, then waits for the same time the next day: an alarm
  that plays a sound, says "Wake up!", and speaks again five minutes later
  is one request. Before, `Int[days]` took one message.
- **A repeat is a start and a period.** `UTime[next-period]` is an exact
  period, from one start to the next (for a sequence too);
  `Int[days]`, `Int[weeks]`, `Int[months]` and `Int[years]` (and
  `Int[next-period]`, the same as days) go by the clock and calendar,
  the 31st falling back to the month's last day. A start already past
  moves on by whole periods to the first one still to come, so a request
  can be sent again as it was written: a relay rule (RelayReplace) that
  catches the last message of a sequence and sends the same request
  keeps it going. A start in the past without a period fires at once.
  The same request with a fixed start, sent while the first is still
  running, is confirmed with the running timer's reference and not
  added again, so two rules sending it cannot double it every round.
  A round the same request has already sent is never sent again: a copy
  that arrives just after it (as from a relay rule) goes to the next one.
- **runumm installs what an agent needs.** `runumm needs AGENT` lists
  what the agents need beyond UMM (Python packages such as python-chess,
  programs such as espeak-ng and ffmpeg for the speaker on Linux, Whisper)
  and what this machine lacks; `--install` installs it, with brew, apt,
  dnf or winget for programs. `runumm start` checks first, and
  `auto_install` in `[settings]` says what it does: `ask` (the default:
  asks when there is a terminal), `yes` (installs without asking, for a
  headless node or one another machine starts) or `no`. An agent of your
  own lists its needs with `needs = python:serial=pyserial,
  program:espeak-ng`. `runumm setup` has a Programs section, and the UMM
  Manager says what is missing before Start, with Install, then start.
- `runumm console-password --stdin` takes the password on standard input
  (the Manager uses it; the password is never on a command line).
- **`runumm setup --defaults`** answers each question with its default
  (install what is missing, build what is not built, rebuild nothing).
  runumm setup also makes the Manager's launchers executable and, on
  macOS, clears the download's quarantine mark from UMM Manager.app.
- **The Manager edits the configuration files.** Its new Files page lists
  umm.conf, umm.local.conf, cmd.allow and the other .conf files in the UMM
  folder, and edits them in the page. umm.conf and umm.local.conf are saved
  only if runumm can use them and they bring no new errors; every file's
  old copy is kept as NAME.bak; a file changed on disk since it was opened
  is not overwritten. **Text editor...** opens one in your own editor,
  and what you save there shows in the page at once.
- **The Manager offers its window.** Started in the browser without the
  app window installed, the Manager asks once whether to install it; after
  **Install** it closes and opens again in a window of its own. **Don't ask
  again** keeps the browser (Setup still installs the window). On Linux
  the window also needs GTK's WebKit (python3-gi and gir1.2-webkit2-4.1):
  the Manager now checks for it, and **Install in a terminal** installs it
  with sudo, which asks for your password, before pywebview.
- **The console in a window of its own.** The Manager's left panel has
  the web pages, the console and the Agents page, on every page. With the
  Manager in its window, each opens in a window of its own; in the browser
  they open in a tab. Opening one that is open brings it forward as it is.
  A Page menu has Back, Forward and Reload for these windows. The windows keep their pages' settings (as a browser
  does) in ~/.umm/webview.
- **An updated Manager replaces an older one.** In the browser, closing
  the tab leaves the Manager running, and opening it again showed that
  one. Now, if UMM has been updated since it started, the older Manager is
  closed and the new one opens.
- **Terminal agents show as running.** `runumm start parser` now keeps a
  pid file like a background agent, so `runumm status` shows it running
  and `runumm stop parser` stops it.
- **Options for the parser and the send tool in the Manager.** Their
  panel has an "Options for this start" box, added after the options in
  umm.conf (such as `--project examples/tankLevel/tank.conf` or
  `--channel 1`), kept for next time, and "Its options..." shows what the
  agent takes.
- **Who each agent is, in the agent lists.** `runumm agents` has an
  "identity / tier" column, and the console's Agents tab shows the same
  under each name: `hall-panel (authenticated)` for an agent that proved
  an identity, otherwise its tier (`open`; umm_link itself is
  `privileged`). Both read it from the router's ListAgents reply, which
  already carried it. Security Guide, Chapter 3, step 7.

### Fixed

- **Text and coordinate criteria with two agents.** The match plugins knew
  a subscription only by the agent's own registration id, so two agents
  subscribing with text (Char) or coordinate criteria could be given each
  other's messages, and one agent leaving removed the other's criteria.
  The Python router now gives the plugins an id of its own for each
  subscription. (The C router was not affected.)
- **Message order through a match plugin.** A message matched by a plugin
  was delivered after the plugin answered, so the same sender's next
  message could reach the same agent first. An agent's messages now wait
  for the plugin's answer in turn, and keep their order as Volume 2, 1.3
  promises. A plugin that does not answer within 5 seconds is logged, and
  the message goes only to the subscribers that did not need it.
- **Windows: agents that print arrows and other symbols.** An agent's
  output goes to the log through a pipe, which Windows Python writes in
  the local code page, so a line with a character such as an arrow failed:
  the tank demo's pump handler broke at every pump change. runumm now
  starts every program in UTF-8, as the log is read, and the Manager
  reads runumm in UTF-8 too.
- **Windows: `runumm logs`.** It needed the `tail` program, which Windows
  lacks; it now follows the log itself there. The Manager's Logs page no
  longer keeps the Windows line ends.
- **Windows: the console's Send button.** It showed the Mac shortcut;
  away from a Mac it now reads Ctrl+Enter, the key that sends.
- **Typed quotes in a message.** A Mac turns "text" into curly quotes as
  you type, and the Agents page, the console and the send tool refused the
  message ("cannot read the field"). Curly quotes now count as plain ones
  (inside plain quotes they are kept as text), and the pages' text boxes
  no longer change what you type.
- **The Agents page's Send a message for the parser** started at `0,` (the
  parser's mtype, 0, means any). An agent on mtype 0 now starts at `20,1`,
  the utility message for trying things out.

- **The console's Capabilities link** went to a page that was never there
  (capability_viewer.html not found). What each agent takes and sends is
  on the Agents page, in its tab: the link is gone, and /capabilities
  goes to the Agents page.
- **The Manager's window on Linux.** It was garbled on a Raspberry Pi
  (WebKitGTK's GPU renderer, worst over VNC: now turned off for the
  window) and then empty (the page stopped where it used the browser's
  local storage, which the window on Linux does not have).
- **UMM Manager.app opens from a protected folder.** In Documents, Desktop,
  Downloads or on an external drive, macOS refused the app the UMM folder
  without asking, and it closed at once. Its executable is now a small
  compiled program (umm_manager/macos_launcher.c, built and signed ad hoc
  by umm_manager/build_macos_app.sh) that runs the same script, so macOS
  asks to allow it; if it is not allowed it says so.
- The radio transcriber no longer puts the end of one recording in front of
  the next: it adds the overlap only where a chunk follows on from the last.
- The relay no longer drops a message from a sender that comes and goes:
  a second `runumm start send` of the same message (a new sender given the
  same slot and message number) was taken for a repeat and not relayed.
- **The parser names the supervisor's node messages.** NodeReport,
  NodeHello and the rest (12,110-113 and -110 to -113), which the Manager
  asks for every few seconds, showed as `Supervisor,-110`; umm_names.conf
  now names them. Volume 2, Appendix E.3, lists them with the agents'
  lifecycle events.
- **The security messages have names everywhere.** AuthFailed and the
  enrollment messages (18,111-117) and the key service's messages (19,
  `Keys`) were named only while those agents ran; umm_names.conf now
  names them, so the send tool takes `Keys,KeyRequest` and the parser
  names them in a recording.
- **The parser shows a relay's copy fields as written.** In a
  RelayReplace, `Float[level] copy` showed as `Float[level]{4294967294}
  1.2732e-313` (the copy marker read as a number); it now shows
  `Float[level] copy`, or `Int[index] <- Int[1001]`. The relay was never
  affected.


## 1.3.3 - 3 December 2026

### New

- **Start-up messages as a plain list.** Messages to send when an agent
  attaches, or when a group starts or stops, go in a `[startup.NAME]` or
  `[stop.NAME]` section, one per line as the send tool takes them, with no
  keys to number:

      [startup.bridge-pi]
      Bridge,ForwardRequest Int 5500 Int 101
      Bridge,ForwardRequest Int 5501 Int 101

  NAME is an agent (sent each time it attaches) or a group (sent when it
  starts or stops); any other name is a group of messages only. A section
  in umm.local.conf replaces the one in umm.conf whole, and
  `runumm validate` names the file and line of a line it cannot read. The
  supplied umm.conf uses them. `startup_msg = ...` keys still work, and in
  umm.local.conf still override umm.conf.
- **A new manual: Worked Examples.** Step by step, from starting one agent
  and watching the bus (the parser's options, names and colours of your
  own, recording and replaying) to two machines: a bridge, a relay putting
  its copies on the local bus, the radio played on another machine, and
  commands run on another machine. Then rules instead of code (chess check
  lights, a notification when the radio hears a word, an alarm light, a
  lookup table, on at 21:00 and off at 23:00), security, watching a news
  feed for a word, and an agent of your own on the agents page. Examples that
  were in the other manuals have moved there.
- **The supervisor reads the settings again** on ReloadSettings (12,106),
  answered with SettingsReloaded (12,107): a `startup_msg` line added to
  umm.local.conf is sent at once to its agent if it is running.
  `runumm start AGENT` and `runumm restart AGENT` ask for it first, so an
  edited startup line takes effect without restarting UMM.
- **The parser switches between names and numbers while it runs:** type
  `r` and Enter (`names` and `numbers` choose one).
- **Names on the agents page:** the Relay tab lists its rules by name, and
  the Bridge tab takes and shows names (`Radio`, `AudioChunk`) as well as
  numbers.

### Fixed

- The relay accepts the same mtype and subtype on another channel, such as
  a bridge's copies on channel 7 put on channel 1 (`5500,101,7` to
  `5500,101`); it refuses only a rule that would catch what it sends. A
  refused rule is now shown beside Add on the Relay tab, not only in a
  passing message.
- The radio player's tab finds its stations from the player itself, so it
  works when the capture agent is on another machine; its own play button
  plays the stream, and starts again from now after a pause.
- The parser names a message on another channel by its own subtype name
  (`Bridge/PiCmd,Started`, not `Bridge/PiCmd,102`).
- The Relay tab says how to give a channel (`mtype,subtype,channel`).
- Text tests on unnamed fields could not skip a field: the send syntax
  has `Char ignore` (any value passes, as `Char ignore Char word "storm"`
  for a feed item's headline), and the string-match plugin now passes an
  ignored field and finds a named field (`Char[text]`) by its name.
## 1.3.2 - 2 December 2026

### Changed

- `./runumm setup all` no longer asks a question at each step: asking for
  all is the answer. It installs every missing package, the optional ones
  and Whisper included, and builds the C, Rust and COBOL parts that are not
  built yet (with --yes it rebuilds those already built). Plain
  `./runumm setup` still asks first.

### Fixed

- A new copy of UMM finds Whisper by itself: when `~/.umm/whisper` is there
  and the transcriber has no `python =` setting, the transcriber runs with
  it. Before, a new copy without your old umm.local.conf started the
  transcriber with the default Python, which has no Whisper.
## 1.3.1 - 2 December 2026

### New

- **Whole-word text matching.** The Char type has a `word` match (18): the
  subscription's text as a whole word or words, ignoring case, so `men`
  finds "Men's" and "for men." but not "government" or "moment", and
  `prime minister` finds the phrase. Both routers have it, and it can be
  used wherever `contains` can (send lines, relay rules).
- **Browse radio stations.** Find a station on the capture tab takes a
  country as well as a name, and either can be left empty: a country alone
  lists its most listened-to stations, and neither lists the most
  listened-to anywhere. Radio,Search takes an optional `Char[country]`
  (a name, or a two-letter code such as AU).

### Fixed

- The radio's clip words are matched as whole words: a clip waiting for
  "men" was also sent for "government", "documentary" and "moment". To
  catch "Australian" as well as "Australia", add both words.
- The capture tab says that the list in the address box is only the
  stations used on that computer, and points to Find a station.
## 1.3.0 - 1 December 2026

### New

- **umm_notify** (`./runumm start notify`, mtype 22) sends UMM messages
  on to people: email through your own mail account, phone notifications
  with ntfy, and texts and phone calls with Twilio. A Notify message names
  who to tell; without Char[text], its other fields are the text, so a
  relay rule turns any message into a notification (the radio's ClipMatch,
  a checkmate, a timer's reminder). Who can be notified, their addresses
  and the passwords are in notify.local.conf (see notify.conf.example), not
  set by message; each person gets at most per_hour an hour. It has a tab
  on the agents page.
- Built-in Char metas `to`, `subject`, `text` and `via` (9 to 12).

### Fixed

- An `options` line in umm.conf can hold a value with spaces in quotes,
  such as `--files "/Volumes/My Disk/audio"`: runumm used to split it at
  every space.

### Changed

- **Several radio stations by message.** One capture agent now captures any
  number of stations at once: a Listen with a new Int[index] starts another
  beside the others, and Stop ends one (or, with no number, all). One
  player plays them all, with a station chooser on its page (`?station=2`).
  The capture tab has a row per station and Add a station. `--station` is
  gone from the capture agent and the player (the player's `--only N`
  plays one station); keep several with startup_msg, startup_msg_2, ...
- **Find a station by name.** Radio,Search asks the Radio Browser directory
  (radio-browser.info) and answers with the stations the capture agent can
  play (MP3 or AAC, not HLS); the capture tab has Find a station, with a
  Listen button on each result.
- The radio's transcripts use the built-in `Char[text]` (meta 11) instead
  of meta 1106, so a relayed ClipMatch is read by Notify as it is.
- The clip tab lists the latest matches, including those made before the
  page was opened.
- On the agents page, each message is offered once: a message an agent's
  own panel sends is no longer repeated in its generic list below.


## 1.2.2 - 30 November 2026

### Changed

- `./runumm setup all` offers to install Whisper for the radio transcriber
  too, in its own section (it asks separately, as it is large and has a
  Python of its own); `./runumm setup whisper` still does it alone.
- Whisper's environment is made in `~/.umm/whisper`, outside the project,
  so every copy of UMM shares it and a new release finds it: `setup
  whisper` then only points that copy's transcriber at it.
  (`UMM_WHISPER_HOME` puts it elsewhere.) In 1.2.1 it was `.venv-whisper`
  in the project, which an upgrade left behind.


## 1.2.1 - 30 November 2026

### New

- **`./runumm setup whisper`** installs Whisper for the radio transcriber:
  it finds a Python that faster-whisper is made for (3.9 to 3.14, not yet
  3.15), makes .venv-whisper with it, installs faster-whisper there, and
  gives the transcriber that Python in umm.local.conf. `./runumm setup`
  shows whether it is installed.

- **Change station while the radio runs.** The capture agent is set by
  messages instead of command-line options: Radio,Listen with a URL starts
  listening to it (stopping the old one), Radio,Stop stops, and
  CaptureState says what it is doing. Its tab on the agents page has a URL
  box with Listen and Stop. Its start-up station is a startup_msg line in
  umm.conf. `--source`, `--chunk`, `--loop` and `--fast` are gone; local
  files are played only from a folder given with `--files`.
- **A clip can wait for several words.** Each ClipRequest adds a word to
  its clip number, and the clip is sent when any of them is said; each word
  has its own times before and after. ClipCancel with a Char[word] removes
  just that word. The clip agent's tab lists the words under their clip.

### Fixed

- The radio player says plainly when its web page's port is taken (by
  another player, say) and how to choose another, instead of failing with
  a traceback and being restarted.
- The railway group's last start-up message (Layout,LayoutStatus) had
  ended up under [agent.radio-clipper] in umm.conf, so it was sent when the
  clip agent attached (with a warning in the log) and not when the railway
  started.
- Without Whisper, the radio transcriber now says to run
  `./runumm setup whisper` and stops, instead of being restarted again and
  again.


## 1.2.0 - 30 November 2026

### New

- **Internet radio example** (`./runumm start radio`, media/radio):
  capture a station as 10-second AudioChunk messages, play it back as one
  unbroken stream on a web page, transcribe each chunk with Whisper, and
  ask for the audio around a word ("send me Australia, from 30 seconds
  before to a minute after"), with the router finding the word.
- **The agents page** (http://localhost:8765/agents, linked from the
  console): a tab for each running agent, with a form for each message it
  takes, built from its capability, and its messages as they pass. The
  timer, switch, relay, bridge, radio and feed agents have tabs of their own:
  the timer's sends a message later, as a sequence, every day, or from one
  time until another (a relay rule from 21:00 until 23:00). A new agent
  needs only a capability to get a tab, and one JavaScript file in
  umm_gui/panels for a tab of its own design (Volume 3, section 2.3).
- **Times on the clock**: a UTime can be written `21:00` (the next 21:00),
  `"tomorrow 21:00"` or `"2026-12-01 21:00"`, in the send tool, the console
  and init.conf.
- **Every day at the same time**: the timer's `Int[days] N` repeats a
  message every N days at the same clock time, unmoved by the clocks
  changing.
- **Capabilities for forms**: a field can give its meta word, a default,
  the values it may take and its range; unused, they are left out, so
  older tools see the capability as before.
- **An agent's own Python**: `python = ...` in an agent's umm.conf section
  runs that agent with another interpreter, for packages the rest of UMM
  does not need.

### Changed

- The console shows a Raw field over 256 bytes as its size, not its bytes.

### Fixed

- The send tool's `--project` now loads the project's `[meta]` names, so
  fields such as `Char[word]` are sent with their meta. Before, loading
  project.conf failed on its `[colors]` section and stopped every project
  file after it from loading.


## 1.1.0 - 30 November 2026

### New

- **Release numbers.** The release is in the VERSION file and shown by
  `./runumm version` and `./runumm status`, beside the protocol version.
  This file lists what each release changes.
- **`./runumm help start`** (also stop, restart and cleanstart) lists the
  ways to start, every group with what it starts (or, for a message-only
  group, the messages it sends), and every agent.

### Changed

- When a package is missing (websockets, python-chess, feedparser, a
  database driver), the error says which `./runumm setup` command
  installs it: `./runumm setup` installs what the core needs, and
  `./runumm setup all` adds the packages the examples use.
- Every group list in runumm's help now includes every group, including
  message-only ones.

### Manuals

- Startup Guide: a table of which packages `setup` and `setup all`
  install, how to install them by hand, playing the computer at chess,
  the Engines panel, the chess check lights, and group start-up and stop
  messages.


## 1.0.0 - up to 29 November 2026

The first public releases, made between 20 and 29 November 2026. They
included:

- The router, the supervisor and runumm, with agents in Python, C, Rust,
  Ruby and COBOL, and the web console.
- Security: identities, per-person passwords, privileged and open
  tiers, bridges that carry the sender's tier, and sealed content (see
  the Security Guide).
- Bridges between routers, with forwards set up by ForwardRequest
  messages.
- The general relay (mtype 21): pattern and template messages.
- Timer sequences, the send tool with Msg{...} inner messages, and
  `./runumm setup`.
- The switch agent for the Raspberry Pi and the ESP32, with SwitchFlash.
- Examples: chess, home automation, the model railway, and more.
- runumm honours `restart = always` and `restart_delay`.

The last of them, on 29 November, added:

- **Message-only groups**: a group in umm.conf can be just messages,
  with no agents. `./runumm start NAME` sends its startup_msg lines and
  `./runumm stop NAME` its stop_msg lines.
- **stop_msg for every group**, and stopping a group cancels the relay
  rules its startup_msg lines set up (`cancel_relays = no` keeps them).
- **Chess check lights**: the chess-lights group lights one lamp when
  white is in check and another when black is, and flashes it for
  checkmate, using relay rules and the switch agent only.
- **The chess Engines panel**: stop or start each engine, or all of
  them, with a warning if an engine is playing your side.
- The switch agents take the switch number from `Int[index]` wherever it
  is in the message.
- A fix for an agent waiting to restart being started a second time.
