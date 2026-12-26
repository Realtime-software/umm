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
  5511 CameraViewer   listens only: its mtype names it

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

from umm.core.meta import INT_META_INDEX, UTIME_META_START
from media.radio.common import fields, Outbox, INT, CHAR, RAW, UTIME   # noqa: F401

MT_CAMERA  = 5510
MT_VIEWER  = 5511            # the viewer sends nothing: its mtype only names it
MT_OBSERVER = 5513           # observer.py says what its messages are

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
