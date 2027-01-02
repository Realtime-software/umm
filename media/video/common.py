"""
media/video/common.py
========================
What the video agent and the viewer share: the message types, the meta words
that name the fields, and helpers to build and read them.

  5512 Video    101 Segment      Int[index] video  Int[seq]  UTime[start]
                                 Int[duration-ms]  Int[width]  Int[height]
                                 Char[codec] h264  Char[mime]  Raw[init]  Raw[video]
                102 Play         [Char[file]] [Int[position-ms]] [settings]
                103 Pause        -
                104 Stop         -
                105 Seek         Int[position-ms]
                106 Settings     settings
                107 VideoStatus  -            the answer is VideoState
                108 VideoState   Char[state]  Int[index]  Char[file]
                                 Int[position-ms]  Int[length-ms]  JSON

A Segment is the camera's (media/camera/common.py) with sound in it: one
fragment of a fragmented MP4, about a second long, starting with a keyframe,
that holds the picture and, if the file has any, its sound, so the two cannot
drift apart.  Char[mime] names both codecs (avc1.64001F, mp4a.40.2).
Int[seq] starts from 1 at each Play from a stop, each Seek and each time
round a loop: the times in the MP4 start again there too.
"""

from __future__ import annotations

from umm.core.meta import INT_META_INDEX
from umm.types.builtin import BoolType
from media.radio.common import META_LOOP, META_FILE
from media.camera.common import (   # noqa: F401
    VIDEO_CHANNEL, fields, Outbox, INT, CHAR, META_SEQ, META_STATE, META_WIDTH, META_BITRATE,
    segment_tlvs, segment_from, segment_specs)

BOOL = BoolType()

MT_VIDEO = 5512

SEGMENT      = 101
PLAY         = 102
PAUSE        = 103
STOP         = 104
SEEK         = 105
SETTINGS     = 106
VIDEO_STATUS = 107
VIDEO_STATE  = 108

META_POSITION = 1209   # Int: where in the file, in milliseconds
META_LENGTH   = 1210   # Int: the file's length, in milliseconds

INDEX = INT_META_INDEX
