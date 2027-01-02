"""
media/camera/common.py
=========================
What the camera agents share: their message types, the meta words that name
their fields, and helpers to build and read a Frame.

Messages (every field but the first carries a meta, so subscribers can match
any of them by name wherever it is):

  5510 Camera   101 Frame        Int[index] camera  Int[seq]  UTime[start]
                                 Int[width]  Int[height]  Char[codec]  Raw[image]
                102 Start        [settings]   open the camera and send frames
                103 Stop         -            stop sending, close the camera
                104 Settings     settings     change the settings
                105 CameraStatus -            the answer is CameraState
                106 CameraState  Char[state]  Int[index]  Int[seq]  JSON settings
                107 Snapshot     -            one picture now: the answer is Picture
                108 Picture      as Frame: one picture, for whoever asked
                109 Segment      Int[index] camera  Int[seq]  UTime[start]
                                 Int[duration-ms]  Int[width]  Int[height]
                                 Char[codec] h264  Char[mime]  Raw[init]  Raw[video]
  5511 CameraViewer   sends nothing but questions to the database: its mtype names it

Frame and Segment, and the recorder's Segment and ToEncrypt, go on channel 10
(VIDEO), which what listens to every channel is not sent; the rest is on the
app bus.  hear_video() listens on both, for cameras from before UMM 1.11.

In JPEG mode (Char[codec] jpeg, the default) the camera sends Frames: each
Raw[image] is one whole JPEG picture, which any program can show or save as
it is.  In H.264 mode (Char[codec] h264) it sends Segments instead, about a
second of video each: Raw[video] is one fragment of a fragmented MP4 (a moof
and its mdat), starting with a keyframe, and Raw[init] is the start-up part
(ftyp and moov) every fragment needs before it, sent in each Segment so a
viewer can join at any time.  Init then the fragments, in order, written to
a file, are a playable MP4.  Char[mime] is the codec as a browser's
MediaSource wants it (avc1.64001F).  With Bool[sound] the fragment holds the
microphone's sound as well (avc1.64001F, mp4a.40.2), so the two stay in step.
"""

from __future__ import annotations

from umm.core.messages import Channel
from umm.core.meta import INT_META_INDEX, UTIME_META_START
from media.radio.common import fields, Outbox, INT, CHAR, RAW, UTIME   # noqa: F401

MT_CAMERA  = 5510
MT_VIEWER  = 5511            # the viewer sends nothing: its mtype only names it
MT_OBSERVER = 5513           # observer.py says what its messages are
MT_RECORDER = 5514           # recorder.py
MT_DATABASE = 5515           # what is asked of whoever keeps the recordings, and the answers:
                             # files.py, or a database agent with camera_database.conf, or both
MT_REC_VIEWER = 5518         # recording_viewer.py's own
MT_OTHER     = 5522           # SurveillanceBridge: the bridge to the other computer, if there is one
MT_FILES    = 5517           # files.py's own (5516 is camera_control.fsm's)
MT_ENCRYPTION = 5525         # encryption.py

FRAME         = 101
START         = 102
STOP          = 103
SETTINGS      = 104
CAMERA_STATUS = 105
CAMERA_STATE  = 106
SNAPSHOT      = 107
PICTURE       = 108
SEGMENT       = 109

# Observer (5513)
WATCH         = 101
LISTEN        = 102
FORGET        = 103
OBS_SETTINGS  = 104
OBS_STATUS    = 105
OBS_STATE     = 106
VIEW          = 107
VIEW_PICTURE  = 108
OBS_START     = 109
OBS_STOP      = 110
LEVEL         = 111
STARTED       = 112
ENDED         = 113
LOST          = 114
BACK          = 115
IGNORE        = 116
EXPECT        = 117
SKIP          = 118

# CameraRecorder (5514)
RECORD        = 101
REC_STOP      = 102
REC_SETTINGS  = 103
REC_STATUS    = 104
REC_STATE     = 105
RECORDING     = 106
RECORDED      = 107
REC_SEGMENT   = 108
TO_ENCRYPT    = 109          # a Segment for the encryption agent, which sends the 108

# RecordingFiles (5517)
FILES_SETTINGS = 101
FILES_STATUS   = 102
FILES_STATE    = 103

# RecordingEncryption (5525)
ENC_STATUS     = 101
ENC_STATE      = 102

# Application meta words (named in media/camera/camera.conf [meta] and
# project.conf).  Int[seq], Int[duration-ms], Char[codec], Char[state] and
# Char[device] are the radio example's, the same words for the same things.
META_SEQ       = 1100   # Int: frame number, from 1, per Start
META_DURATION  = 1101   # Int: milliseconds: a Segment's length
META_BITRATE   = 1102   # Int: kbit/s, for H.264
META_CODEC     = 1103   # Char: jpeg or h264
META_STATE     = 1112   # Char: off, starting, on, failed: why
META_DEVICE    = 1124   # Char: the camera: default, a device, or test
META_IMAGE     = 1200   # Raw: the picture
META_WIDTH     = 1201   # Int: pixels across
META_HEIGHT    = 1202   # Int: pixels down
META_FPS       = 1203   # Int: frames a second it sends
META_QUALITY   = 1204   # Int: JPEG quality, 1 (smallest) to 100 (best)
META_CAMERA    = 1205   # Int: the camera number its frames carry (in Settings)
META_MIME      = 1206   # Char: the codec for a browser: avc1.64001F
META_INIT      = 1207   # Raw: an MP4's start-up part (ftyp, moov)
META_VIDEO     = 1208   # Raw: one fragment (moof, mdat)
META_SOUND     = 1211   # Bool: H.264: the microphone's sound in the Segments too
META_MIC       = 1212   # Char: the microphone: default, a device, or test
# the observer's: an area of the picture, in percent of it from the top left
META_AREA      = 1213   # Char: the area's name
META_X         = 1214   # Int: its left edge
META_Y         = 1215   # Int: its top edge
META_ACROSS    = 1216   # Int: its width
META_DOWN      = 1217   # Int: its height
META_ACTIVE    = 1218   # Int: how many triggers are going on the camera
# the recorder's; Int[number], Int[pre], Int[minutes], Char[cause] and Char[why]
# are the radio example's, and Int[position-ms] is the video agent's
META_POSITION  = 1209   # Int: how far into the recording
META_KB        = 1219   # Int: its size, in thousands of bytes
META_GB        = 1220   # Int: how much to keep, in thousands of millions of bytes
META_ALWAYS_GB = 1221   # Int: the same, for cameras that are always recorded
META_ENCRYPTED = 1222   # Bool: recordings are, or are to be, encrypted


VIDEO_CHANNEL = int(Channel.VIDEO)


def hear_video(agent, mtype: int, subtype: int, callback, match_tlvs=None) -> None:
    """Subscribe to video: on its channel, and on the app bus, where cameras
    and recorders from before UMM 1.11 send it."""
    for channel in (VIDEO_CHANNEL, int(Channel.APP)):
        agent.register(mtype=mtype, subtype=subtype, callback=callback, match_tlvs=match_tlvs, channel=channel)


def frame_tlvs(camera: int, seq: int, start: float, width: int, height: int,
               codec: str, image: bytes) -> list:
    return [INT.make_tlv(camera, meta=INT_META_INDEX),
            INT.make_tlv(seq, meta=META_SEQ),
            UTIME.make_tlv(start, meta=UTIME_META_START),
            INT.make_tlv(width, meta=META_WIDTH),
            INT.make_tlv(height, meta=META_HEIGHT),
            CHAR.make_tlv(codec, meta=META_CODEC),
            RAW.make_tlv(image, meta=META_IMAGE)]


def segment_tlvs(camera: int, seq: int, start: float, duration_ms: int, width: int,
                 height: int, mime: str, init: bytes, video: bytes) -> list:
    return [INT.make_tlv(camera, meta=INT_META_INDEX),
            INT.make_tlv(seq, meta=META_SEQ),
            UTIME.make_tlv(start, meta=UTIME_META_START),
            INT.make_tlv(duration_ms, meta=META_DURATION),
            INT.make_tlv(width, meta=META_WIDTH),
            INT.make_tlv(height, meta=META_HEIGHT),
            CHAR.make_tlv('h264', meta=META_CODEC),
            CHAR.make_tlv(mime, meta=META_MIME),
            RAW.make_tlv(init, meta=META_INIT),
            RAW.make_tlv(video, meta=META_VIDEO)]


def label_of(doc: dict) -> str:
    """What the camera of a CameraState is called: a network camera's name, or
    the device that was chosen; '' for whichever is the default."""
    device = str((doc.get('settings') or {}).get('device') or '').strip()
    if device == 'test':
        return 'test picture'
    return '' if device in ('', 'default') or device.startswith('/dev/') or device.isdigit() else device


def segment_from(f: dict):
    """The video in a Segment's fields, or None."""
    video, init = f.get(('Raw', META_VIDEO)), f.get(('Raw', META_INIT))
    if video is None or init is None:
        return None
    return {'camera': f.get(('Int', INT_META_INDEX), 0), 'seq': f.get(('Int', META_SEQ), 0),
            'start': f.get(('UTime', UTIME_META_START), 0.0),
            'duration_ms': f.get(('Int', META_DURATION), 0),
            'width': f.get(('Int', META_WIDTH), 0), 'height': f.get(('Int', META_HEIGHT), 0),
            'codec': 'h264', 'mime': f.get(('Char', META_MIME), ''),
            'init': init, 'video': video}


def frame_from(f: dict):
    """The picture in a Frame's or Picture's fields, or None."""
    image = f.get(('Raw', META_IMAGE))
    if image is None:
        return None
    return {'camera': f.get(('Int', INT_META_INDEX), 0), 'seq': f.get(('Int', META_SEQ), 0),
            'start': f.get(('UTime', UTIME_META_START), 0.0),
            'width': f.get(('Int', META_WIDTH), 0), 'height': f.get(('Int', META_HEIGHT), 0),
            'codec': f.get(('Char', META_CODEC), 'jpeg'), 'image': image}


def frame_specs():
    from umm.capability import TLVSpec as T
    return [T(2, 'Int', 'Camera number.', meta=INT_META_INDEX),
            T(2, 'Int', 'Frame number, from 1 each Start.', meta=META_SEQ),
            T(9, 'UTime', 'When the camera took it.', meta=UTIME_META_START),
            T(2, 'Int', 'Width.', unit='px', meta=META_WIDTH),
            T(2, 'Int', 'Height.', unit='px', meta=META_HEIGHT),
            T(8, 'Char', 'jpeg.', meta=META_CODEC),
            T(1, 'Raw', 'The picture: one whole JPEG.', meta=META_IMAGE)]


def segment_specs():
    from umm.capability import TLVSpec as T
    f = frame_specs()
    return f[:3] + [T(2, 'Int', 'Length (about).', unit='ms', meta=META_DURATION)] + f[3:5] + [
        T(8, 'Char', 'h264.', meta=META_CODEC),
        T(8, 'Char', 'The codec for a browser\'s MediaSource.', meta=META_MIME),
        T(1, 'Raw', 'The MP4\'s start-up part (ftyp, moov): the same in each Segment.',
          meta=META_INIT),
        T(1, 'Raw', 'The video, with its sound if it has any: one MP4 fragment (moof, '
                    'mdat) from a keyframe.',
          meta=META_VIDEO)]


# ── MP4: a recording's times ──────────────────────────────────────────────────

def _boxes(data: bytes, i: int, end: int):
    """(name, where its content starts, where it ends) of each box in data[i:end]."""
    while i + 8 <= end:
        size, body = int.from_bytes(data[i:i + 4], 'big'), i + 8
        if size == 1:
            size, body = int.from_bytes(data[i + 8:i + 16], 'big'), i + 16
        if size < body - i:
            return
        yield data[i + 4:i + 8], body, min(i + size, end)
        i += size


def _inside(data: bytes, names: tuple, i: int = 0, end: int = None):
    """The boxes found by going down through names."""
    for name, a, b in _boxes(data, i, len(data) if end is None else end):
        if name == names[0]:
            if len(names) == 1:
                yield a, b
            else:
                yield from _inside(data, names[1:], a, b)


def mp4_scales(init: bytes) -> dict:
    """{track number: (ticks a second, is it the picture)} from a start-up part."""
    out = {}
    for a, b in _inside(init, (b'moov', b'trak')):
        number = scale = None
        picture = False
        for c, _ in _inside(init, (b'tkhd',), a, b):
            c += 20 if init[c] else 12
            number = int.from_bytes(init[c:c + 4], 'big')
        for c, _ in _inside(init, (b'mdia', b'mdhd'), a, b):
            c += 20 if init[c] else 12
            scale = int.from_bytes(init[c:c + 4], 'big')
        for c, _ in _inside(init, (b'mdia', b'hdlr'), a, b):
            picture = init[c + 8:c + 12] == b'vide'
        if number and scale:
            out[number] = (scale, picture)
    return out


def mp4_times(fragment: bytes) -> list:
    """(track number, where its time is, how many bytes it has) for each track."""
    return list(_times(fragment))


def _times(fragment: bytes):
    for a, b in _inside(fragment, (b'moof', b'traf')):
        track = next((int.from_bytes(fragment[c + 4:c + 8], 'big')
                      for c, _ in _inside(fragment, (b'tfhd',), a, b)), None)
        for c, _ in _inside(fragment, (b'tfdt',), a, b):
            yield track, c + 4, 8 if fragment[c] else 4


def mp4_time(init: bytes, fragment: bytes) -> float:
    """When a fragment's picture starts, in seconds on its MP4's clock."""
    scales = mp4_scales(init)
    for track, i, n in _times(fragment):
        scale, picture = scales.get(track, (0, False))
        if picture:
            return int.from_bytes(fragment[i:i + n], 'big') / scale
    return 0.0


def mp4_shift(init: bytes, fragment: bytes, seconds: float) -> bytes:
    """The fragment, seconds earlier: a recording taken from the middle of what a
    camera sends then starts at 0, as players expect."""
    scales, out = mp4_scales(init), bytearray(fragment)
    for track, i, n in _times(fragment):
        t = int.from_bytes(fragment[i:i + n], 'big') - round(seconds * scales.get(track, (0,))[0])
        out[i:i + n] = max(0, t).to_bytes(n, 'big')
    return bytes(out)
