"""
media/camera/camera.py
=========================
Camera Agent - sends what a camera sees as Frame messages, each one whole
JPEG picture, so a viewer anywhere the messages reach can show it, and any
agent can look at it, save it or pass it on.

mtype = 5510  (Camera)

Receives:
    102  Start        [settings]  open the camera and send frames
    103  Stop         -           stop sending, close the camera
    104  Settings     settings    change the settings (they last until it
                                  restarts: put them in [startup.camera] to keep them)
    105  CameraStatus -           the answer is CameraState
    107  Snapshot     -           one picture now, as Picture (the camera opens
                                  for it if it is off, and closes again)
Sends:
    101  Frame        Int[index] camera, Int[seq], UTime[start], Int[width],
                      Int[height], Char[codec] jpeg, Raw[image]
    106  CameraState  Char[state] off, starting or on, Int[index], Int[seq],
                      JSON settings, note, cameras, fps, kbps, encoder, segments
    108  Picture      as Frame: the answer to Snapshot
    109  Segment      in h264 mode, instead of Frames: Int[index] camera, Int[seq],
                      UTime[start], Int[duration-ms], Int[width], Int[height],
                      Char[codec] h264, Char[mime], Raw[init], Raw[video]

With more than one camera on a router, each message to a camera can say which
one it is for; without either of these it is for every camera:
    Int[index] 2         the camera with this number
    Char[to] "Camera@mac-mini"   this camera agent, on this machine (its tab's
                         buttons, and its startup lines, say this; the
                         machine may be left out)

Settings (each optional, in Settings or Start):
    Int[camera] 1        the camera number its frames carry (Int[index])
    Char[device] default the camera: default, a device (macOS "0" or its name,
                         Linux "/dev/video0", Windows its name), the name of
                         a network camera in cameras.local.conf, or test, a
                         moving test picture that needs no camera
    Int[width] 1280      the pictures' width; the height keeps the camera's shape
    Int[fps] 10          frames a second, 1 to 30
    Int[quality] 75      JPEG quality, 1 (smallest) to 100 (best)
    Char[codec] jpeg     jpeg: a Frame for each picture; h264: a Segment of
                         video every Int[duration-ms], about a tenth the size
    Int[duration-ms] 1000  H.264: segment length, 250 to 10000 ms
    Int[bitrate] 1500    H.264: kbit/s
    Bool[sound] false    H.264: the microphone's sound in the Segments, in step
    Char[mic] default    the microphone: default (a network camera's own), a
                         device (its name on a Mac, plughw:1,0 on Linux), or
                         test, a beep each second

In H.264 mode each Segment is one fragment of a fragmented MP4 starting with a
keyframe, with the MP4's start-up part beside it, so a viewer can join at any
segment, and the segments one after another (after one start-up part) are an
MP4 file.  The encoder is libx264 where PyAV has it (each segment goes as soon
as it ends), else the machine's own (a Mac's VideoToolbox, a Pi 4's, Windows'
Media Foundation).  A Snapshot is a JPEG in either mode.

    python3 -m media.camera.camera      (needs PyAV: runumm setup camera
                                            installs it, and the camera uses it)

The camera is open only while it sends (or takes a Snapshot); CameraState
says which.  On a Mac, the first time, macOS asks to let the app that started
UMM use the camera.  A frame is dropped, not queued, when the router is
slower than the camera, so what is shown is never behind.

The microphone is open only while Segments with sound are sent.  If it cannot
be opened, or stops, the video goes on, silent; CameraState says why, and it
is tried again every few seconds.
"""

from __future__ import annotations

import errno
import json
import os
import signal
import struct
import subprocess
import sys
import threading
import time
from fractions import Fraction
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent, reply_channel
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.capability import register_capability_handler
from umm.core.meta import CHAR_META_TO, INT_META_INDEX
from umm.types.builtin import JsonType
from media.camera.common import (
    fields, Outbox, INT, CHAR, VIDEO_CHANNEL, frame_tlvs, frame_specs, MT_CAMERA, FRAME, START, STOP,
    SETTINGS, CAMERA_STATUS, CAMERA_STATE, SNAPSHOT, PICTURE, SEGMENT, META_SEQ, META_STATE,
    META_DEVICE, META_WIDTH, META_FPS, META_QUALITY, META_CAMERA, META_CODEC, META_DURATION,
    META_BITRATE, META_SOUND, META_MIC, segment_tlvs, segment_specs)
from media.camera.sound import AacTrack, CameraSound, RATE, SoundClock, microphone, linux_mics
from media.camera import network

JSON = JsonType()
DEFAULTS = {'camera': 1, 'device': 'default', 'width': 1280, 'fps': 10, 'quality': 75,
            'codec': 'jpeg', 'segment': 1000, 'bitrate': 1500, 'sound': False,
            'mic': 'default'}
_FIELDS = [('camera', 'Int', META_CAMERA), ('device', 'Char', META_DEVICE),
           ('width', 'Int', META_WIDTH), ('fps', 'Int', META_FPS),
           ('quality', 'Int', META_QUALITY), ('codec', 'Char', META_CODEC),
           ('segment', 'Int', META_DURATION), ('bitrate', 'Int', META_BITRATE),
           ('sound', 'Bool', META_SOUND), ('mic', 'Char', META_MIC)]
WARM_UP = 0.8          # seconds a camera opened for a Snapshot settles its exposure
SNAP_WAIT = 15.0       # seconds a Snapshot waits for a picture
OPEN_WAIT = 20.0       # seconds Start waits for the camera's first picture
AGAIN = 3.0            # seconds until a camera that failed is tried again, doubling to
AGAIN_MOST = 60.0
BAD_PACKETS = 90       # this many in a row that are no picture: reopen the camera
CLOSE_WAIT = 5.0       # seconds a camera reopened waits for the last open to let go
STUCK_WAIT = 2.0       # seconds a camera given up on has to let go, or it is stuck,
STOP_WAIT = 10.0       # and one that was closed; then the agent starts itself afresh
RESUME = 'UMM_CAMERA_RESUME'    # what to carry on with, over that
# settings that need the camera opened again; the others only change the encoders
REOPEN = ('device', 'fps', 'width')
BACKLOG = 3            # frames waiting to go before new ones are dropped
AAC_KBPS = 64          # the microphone's sound, mono
SOUND_LATE = 0.5       # seconds the sound may lag the picture before it is silence
MIC_RETRY = 10.0       # seconds before a microphone that failed is tried again
MIC_LOOK = 30.0        # seconds between looks for one that was not there (on a Mac)
CAMERA_LOOK = 15.0     # and for a camera
MIC_QUIET = 5.0        # seconds with nothing from a microphone before saying so


def settings_from(f: dict) -> dict:
    return {k: f[(t, m)] for k, t, m in _FIELDS if (t, m) in f}


def check(s: dict) -> str:
    if 'width' in s and not 160 <= s['width'] <= 3840:
        return 'width must be 160 to 3840'
    if 'fps' in s and not 1 <= s['fps'] <= 30:
        return 'fps must be 1 to 30'
    if 'quality' in s and not 1 <= s['quality'] <= 100:
        return 'quality must be 1 to 100'
    if 'camera' in s and s['camera'] < 0:
        return 'camera must be 0 or more'
    if 'codec' in s and s['codec'] not in ('jpeg', 'h264'):
        return 'codec must be jpeg or h264'
    if 'segment' in s and not 250 <= s['segment'] <= 10000:
        return 'a segment (duration-ms) must be 250 to 10000 ms'
    if 'bitrate' in s and not 100 <= s['bitrate'] <= 20000:
        return 'bitrate must be 100 to 20000 kbit/s'
    if 'device' in s and not str(s['device']).strip():
        return 'device must not be empty (default for the usual camera)'
    if 'device' in s and '://' in s['device']:      # and maybe a password: not repeated
        return (f"put a network camera's address and password in {network.CONF.name}, and give "
                'its name there as the camera')
    if 'mic' in s and not str(s['mic']).strip():
        return 'mic must not be empty (default for the usual microphone)'
    return ''


def qscale(quality: int) -> int:
    """JPEG quality 1-100 as the encoder's scale, 31 (smallest) to 2 (best)."""
    return round(2 + (100 - max(1, min(100, quality))) * 29 / 99)


class SourceError(Exception):
    pass


# ── the camera ────────────────────────────────────────────────────────────────

def list_cameras() -> list:
    return list_devices()[0]


# The list is read from FFmpeg's log, which the whole process shares: two
# threads asking at once would each get some of the other's lines
_listing = threading.Lock()


# a Raspberry Pi's own video converters, which Linux lists beside the cameras
NO_CAMERA = ('bcm2835-codec', 'bcm2835-isp', 'pispbe', 'rpi-hevc-dec', 'rpivid')


def is_camera(path: str, ask=None) -> bool:
    """Whether a Linux /dev/video* is a camera: a USB one is listed twice, the
    second time only for notes about its pictures, and a Raspberry Pi lists a
    dozen converters.  Asking (VIDIOC_QUERYCAP) does not disturb one in use.
    One that cannot be asked is taken for a camera."""
    try:
        if ask is None:
            import fcntl
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
            try:
                about = fcntl.ioctl(fd, 0x80685600, bytes(104))
            finally:
                os.close(fd)
        else:
            about = ask(path)
    except (ImportError, OSError):
        return True
    driver = about[:16].split(b'\0')[0].decode('ascii', 'replace')
    everything, this = struct.unpack_from('=II', about, 84)
    can = this if everything & 0x80000000 else everything
    return driver not in NO_CAMERA and bool(can & 0x1001)        # it captures video


def list_devices() -> tuple:
    """The cameras and the microphones the system knows by name, without
    opening any.  (No microphones on Windows: they can't be read there yet.)"""
    try:
        import av
        import av.logging
    except ImportError:
        return [], []
    fmt = {'darwin': 'avfoundation', 'win32': 'dshow'}.get(sys.platform)
    if fmt is None:
        return [p for p in sorted(str(p) for p in Path('/dev').glob('video*')) if is_camera(p)], linux_mics()
    names, mics, video = [], [], True
    with _listing:
        level = av.logging.get_level()
        try:
            av.logging.set_level(av.logging.INFO)      # the list is logged at INFO
            with av.logging.Capture() as logs:
                try:
                    av.open('' if fmt == 'avfoundation' else 'dummy', format=fmt,
                            options={'list_devices': 'true'}).close()
                except Exception:
                    pass
        except Exception:
            return [], []
        finally:
            av.logging.set_level(level)
    for _level, _name, line in logs:
        line = line.strip()
        if 'audio devices' in line.lower():
            video = False
        elif fmt == 'avfoundation' and line.startswith('[') and '] ' in line:
            (names if video else mics).append(line.split('] ', 1)[1])          # "[0] FaceTime HD Camera"
        elif fmt == 'dshow' and '(video)' in line and '"' in line:
            names.append(line.split('"')[1])
    return names, mics


def fresh_devices() -> Optional[tuple]:
    """list_devices() of a new process, or None.  On a Mac a process knows only
    the devices there were when it first asked: one plugged in since is never
    listed in it, and cannot be opened, until it starts again."""
    code = ('import json; from media.camera.camera import list_devices; '
            'print(json.dumps(list_devices()))')
    try:
        out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True,
                             timeout=20, cwd=str(Path(__file__).resolve().parents[2])).stdout
        names, mics = json.loads(out.strip().splitlines()[-1])
        return names, mics
    except Exception:
        return None


def has_mic(name: str, mics: list) -> bool:
    """Would FFmpeg find the microphone NAME (or how its name starts) in MICS?"""
    if name == 'default' or name.startswith(':') or name.isdigit():
        return bool(mics)
    return any(m.startswith(name) for m in mics)


def has_camera(name: str, cameras: list) -> bool:
    """And the camera NAME in CAMERAS?  A Mac lists its screens there too."""
    if name == 'default':
        return any(not c.startswith('Capture screen') for c in cameras)
    if name.isdigit():
        return int(name) < len(cameras)
    return any(c.startswith(name) for c in cameras)


class Source:
    """Reads the camera on a thread of its own and hands each frame (a PyAV
    VideoFrame) and the time it was taken to on_frame(frame, t)."""

    def __init__(self, device: str, fps: int, width: int, on_frame, on_end) -> None:
        self.device, self.fps, self.width = device, fps, width
        self.on_frame, self.on_end = on_frame, on_end
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.after = None          # the camera before this one, still letting go
        self.network = network.find(device)
        self.sound = None          # a CameraSound, while a network camera's sound is wanted

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stopping.set()

    def run(self) -> None:
        why = ''
        # a Mac camera opened again before the last open has let go of it
        # waits for ever: wait for that one to finish first
        before, self.after = self.after, None
        if before is not None and before.thread.is_alive():
            before.thread.join(CLOSE_WAIT)
        try:
            if self.stopping.is_set():
                return
            self.read()
        except Exception as exc:
            why = (network.explain(exc, self.network) if self.network is not None else
                   str(exc) or exc.__class__.__name__)
        self.on_end(self, '' if self.stopping.is_set() else (why or 'the camera stopped'))

    def tries(self):
        """(name, format, options) to open, best first: a camera takes only
        the sizes and rates it has, so ask for less each time."""
        dev, w = self.device, self.width
        size = f'{w}x{w * 9 // 16}'
        if dev == 'test':
            return [(f'testsrc2=size={size}:rate={max(self.fps, 1)}', 'lavfi', {})]
        if sys.platform == 'darwin':
            name = dev
            if dev == 'default':
                # the first camera: a Mac lists its screens as cameras too
                found = [n for n in list_cameras() if not n.startswith('Capture screen')]
                if not found:
                    raise SourceError('no camera on this Mac (it lists only its screens): '
                                      'connect one, or give Char[device] "test" for a test '
                                      'picture, or "Capture screen 0" to send the screen')
                name = found[0]
            return [(name, 'avfoundation', {'framerate': r, 'video_size': size})
                    for r in ('30', '15')] + \
                   [(name, 'avfoundation', {'framerate': r}) for r in ('30', '15', '25', '24')]
        if sys.platform.startswith('linux'):
            name = '/dev/video0' if dev == 'default' else dev
            if dev == 'default' and not os.path.exists(name):
                # a Raspberry Pi's others, from video10 on, are no cameras
                found = [n for n in list_cameras() if len(n) == len(name)]
                if not found:
                    raise SourceError('no camera was found. Plug one in')
                name = found[0]
            return [(name, 'v4l2', {'input_format': 'mjpeg', 'video_size': size,
                                    'framerate': '30'}),
                    (name, 'v4l2', {'video_size': size}), (name, 'v4l2', {})]
        if sys.platform == 'win32':
            name = dev
            if dev == 'default':
                found = list_cameras()
                if not found:
                    raise SourceError('no camera was found. Plug one in, or give its name')
                name = found[0]
            return [(f'video={name}', 'dshow', {'video_size': size, 'framerate': '30'}),
                    (f'video={name}', 'dshow', {})]
        raise SourceError(f'no camera support on {sys.platform}: use Char[device] "test"')

    def open(self, av):
        if self.network is not None:
            return network.connect(av, self.network), 'rtsp'
        errors = []
        for name, fmt, options in self.tries():
            # one entry can hold several names: 'video4linux2,v4l2'
            if not any(fmt in names.split(',') for names in av.formats_available):
                raise SourceError(f'this PyAV has no {fmt} input: the camera cannot be read')
            try:
                return av.open(name, format=fmt, options=options), fmt
            except Exception as exc:
                errors.append(str(exc))
        hint = (' (on a Mac, allow the camera for the app that started UMM: System '
                'Settings, Privacy & Security, Camera)' if sys.platform == 'darwin' else '')
        raise SourceError(f'the camera could not be opened: {errors[-1] if errors else "?"}{hint}')

    def read(self) -> None:
        try:
            import av
        except ImportError:
            raise SourceError('the camera agent needs PyAV: run "./runumm setup camera", '
                              'which installs it, or pip install av for its Python')
        container, fmt = self.open(av)
        paced = fmt == 'lavfi'               # the test picture comes as fast as it is asked
        t0 = time.time()
        try:
            stream = container.streams.video[0]
            tb = float(stream.time_base or 0)
            first_pts = None
            audio = list(container.streams.audio)[:1] if fmt == 'rtsp' else []
            # the network holds pictures up unevenly: theirs is the camera's clock
            clock = SoundClock() if fmt == 'rtsp' else None
            for frame in self.frames(container, stream, audio):
                if self.stopping.is_set():
                    return
                if clock is not None:
                    mic = self.sound
                    if mic is not None and not audio:
                        self.sound = None
                        mic.on_end(mic, 'the camera sends no sound: see if it can be turned on '
                                        'in the camera\'s own settings')
                    now = time.time()
                    at = (frame.pts or 0) * tb
                    self.on_frame(frame, clock.at(at, at, now) if frame.pts is not None else now)
                    continue
                if paced:
                    if first_pts is None:
                        first_pts = frame.pts or 0
                    due = t0 + ((frame.pts or 0) - first_pts) * tb
                    if due > time.time() and self.stopping.wait(due - time.time()):
                        return
                self.on_frame(frame, time.time())
        finally:
            container.close()

    def hear(self, packet) -> None:
        """A packet of a network camera's own sound."""
        mic = self.sound
        if mic is None:
            return
        try:
            for frame in packet.decode():
                mic.feed(frame)
        except Exception as exc:
            self.sound = None
            mic.on_end(mic, f'the camera\'s sound could not be read: {exc.__class__.__name__}')

    def frames(self, container, stream, audio=()):
        """The frames, waiting when there are none yet: a camera on a Mac
        answers "try again" (EAGAIN) until it has a picture, which is not an error.
        Nor is a picture that cannot be read, such as a USB camera's first as it
        wakes: the next will do."""
        packets = container.demux(stream, *audio)
        tries = bad = 0
        while not self.stopping.is_set():
            try:
                packet = next(packets)
            except StopIteration:
                return
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK) or tries > 10000:
                    raise
                tries += 1
                time.sleep(0.001)
                packets = container.demux(stream, *audio)
                continue
            tries = 0
            if audio and packet.stream.type == 'audio':
                self.hear(packet)
                continue
            try:
                frames = packet.decode()
            except ValueError:                 # FFmpeg refused it, as PyAV puts it
                bad += 1
                if bad >= BAD_PACKETS:
                    raise
                continue
            bad = 0
            yield from frames


class Jpeg:
    """Encodes frames as JPEG pictures of a given width (the height keeps the
    frame's shape) and quality.

    Each picture has an encoder of its own (about 1.5 ms to open): a JPEG
    needs nothing from the one before, and a long-lived encoder refused some
    cameras' frames after the first few.  It tries yuvj420p, the usual way,
    then yuv420p marked as full range; a way that fails is not tried again,
    and if both fail the error says what the camera's frames are like."""

    WAYS = ('yuvj420p', 'yuv420p')

    def __init__(self, width: int, quality: int) -> None:
        self.width, self.quality = width, quality
        self.way = 0

    def _open(self, w: int, h: int):
        import av
        ctx = av.CodecContext.create('mjpeg', 'w')
        ctx.width, ctx.height, ctx.pix_fmt = w, h, self.WAYS[self.way]
        ctx.time_base = Fraction(1, 30)
        q = str(qscale(self.quality))
        options = {'qmin': q, 'qmax': q}
        if self.way:
            options['strict'] = '-1'                # yuv420p for a JPEG is non-standard
            try:
                ctx.color_range = 2                 # full range, as a JPEG is
            except Exception:
                pass
        ctx.options = options
        ctx.open()
        return ctx

    def _encode(self, frame, w: int, h: int) -> bytes:
        ctx = self._open(w, h)
        fmt = self.WAYS[self.way]
        try:
            out = frame.reformat(width=w, height=h, format=fmt,
                                 dst_color_range=2 if self.way else None)
        except TypeError:                           # an older PyAV
            out = frame.reformat(width=w, height=h, format=fmt)
        out.pts = 0
        data = b''.join(bytes(p) for p in ctx.encode(out))
        data += b''.join(bytes(p) for p in ctx.encode(None))
        return data

    def encode(self, frame) -> tuple:
        w = min(self.width, frame.width) & ~1
        h = max(2, round(w * frame.height / frame.width) & ~1)
        while True:
            try:
                return self._encode(frame, w, h), w, h
            except Exception as exc:
                if self.way + 1 < len(self.WAYS):
                    self.way += 1
                    continue
                fmt = getattr(getattr(frame, 'format', None), 'name', '?')
                raise RuntimeError(
                    f'the JPEG encoder refused the camera\'s frames ({exc}): they are '
                    f'{frame.width}x{frame.height} {fmt}, colour range '
                    f'{getattr(frame, "color_range", "?")}, colour space '
                    f'{getattr(frame, "colorspace", "?")}') from None


# encoders to try for H.264, best first: libx264 sends each segment as soon as
# it ends; a hardware encoder (Mac, Pi 4, Windows) uses less of the processor
# but holds frames back a little longer
H264_ENCODERS = ['libx264', 'h264_videotoolbox', 'h264_v4l2m2m', 'h264_mf', 'libopenh264']
_H264_OPTIONS = {'libx264': {'preset': 'veryfast', 'tune': 'zerolatency',
                             'x264-params': 'scenecut=0'},
                 'h264_videotoolbox': {'realtime': '1'}}


def h264_encoder():
    """The first H.264 encoder this PyAV has, or None."""
    import av
    for name in H264_ENCODERS:
        try:
            av.codec.Codec(name, 'w')
            return name
        except Exception:
            continue
    return None


class _Sink:
    """Where the MP4 muxer writes: kept in memory, and cut into boxes."""

    def __init__(self) -> None:
        self.buf, self.pos = bytearray(), 0

    def write(self, b) -> int:
        self.buf += bytes(b)
        self.pos += len(b)
        return len(b)

    def tell(self) -> int:
        return self.pos

    def flush(self) -> None:
        pass


def mp4_boxes(buf) -> tuple:
    """The whole top-level boxes at the start of buf: [(type, bytes)], and how
    many bytes they take."""
    out, i = [], 0
    while i + 8 <= len(buf):
        n = int.from_bytes(buf[i:i + 4], 'big')
        if n < 8 or i + n > len(buf):
            break
        out.append((bytes(buf[i + 4:i + 8]).decode('latin-1'), bytes(buf[i:i + n])))
        i += n
    return out, i


def avc_mime(init: bytes) -> str:
    """The codec a browser's MediaSource wants, from the avcC box: avc1.PPCCLL."""
    i = init.find(b'avcC')
    if i < 0 or i + 8 > len(init):
        return 'avc1.42E01F'
    return 'avc1.%02X%02X%02X' % (init[i + 5], init[i + 6], init[i + 7])


def fragment_start(moof: bytes) -> int:
    """A fragment's first time (tfdt), in the stream's time base (ms here)."""
    i = moof.find(b'tfdt')
    if i < 0:
        return 0
    if moof[i + 4] == 1:
        return int.from_bytes(moof[i + 8:i + 16], 'big')
    return int.from_bytes(moof[i + 8:i + 12], 'big')


class H264:
    """Encodes frames as H.264 in a fragmented MP4, a keyframe every segment,
    with the microphone's sound beside them if asked, and hands each fragment to on_segment(init, video, start, width, height,
    mime) as soon as the muxer has written it whole."""

    def __init__(self, width: int, fps: int, segment_ms: int, kbps: int, on_segment,
                 sound: bool = False) -> None:
        self.want_sound, self.audio = sound, None
        self.width, self.fps, self.segment_ms, self.kbps = width, fps, segment_ms, kbps
        self.on_segment = on_segment
        self.out = self.stream = None
        self.sink = _Sink()
        self.init = None
        self.size = None
        self.t0, self.last_pts = 0.0, -1
        self.encoder = None

    def open(self, frame, t: float) -> None:
        import av
        self.encoder = h264_encoder()
        if self.encoder is None:
            raise RuntimeError('this PyAV has no H.264 encoder: use Char[codec] "jpeg"')
        w = min(self.width, frame.width) & ~1
        h = max(2, round(w * frame.height / frame.width) & ~1)
        self.size, self.t0 = (w, h), t
        options = {'movflags': 'frag_keyframe+empty_moov+default_base_moof',
                   'video_track_timescale': '1000'}         # ms: fragment_start
        if self.want_sound:                 # sound that lags must not hold the picture back
            options['max_interleave_delta'] = '500000'      # us
        self.out = av.open(self.sink, mode='w', format='mp4', options=options)
        st = self.out.add_stream(self.encoder, rate=self.fps)
        st.width, st.height, st.pix_fmt = w, h, 'yuv420p'
        st.time_base = Fraction(1, 1000)
        cc = st.codec_context
        cc.time_base = Fraction(1, 1000)
        cc.gop_size = max(1, round(self.fps * self.segment_ms / 1000))
        cc.max_b_frames = 0
        cc.bit_rate = self.kbps * 1000
        cc.options = dict(_H264_OPTIONS.get(self.encoder, {}))
        self.stream = st
        if self.want_sound:
            self.audio = AacTrack(self.out, RATE, 'mono', AAC_KBPS)

    def encode(self, frame, t: float) -> None:
        import av
        if self.out is None:
            self.open(frame, t)
        w, h = self.size
        f = frame.reformat(width=w, height=h, format='yuv420p')
        f.pict_type = av.video.frame.PictureType.NONE    # the encoder picks the keyframes
        pts = max(int((t - self.t0) * 1000), self.last_pts + 1)
        self.last_pts = pts
        f.pts, f.time_base = pts, Fraction(1, 1000)
        if self.audio is not None and self.audio.end() < pts / 1000 - SOUND_LATE:
            self.audio.silence(pts / 1000 - SOUND_LATE / 2)     # no microphone (yet)
        self.out.mux(self.stream.encode(f))
        self.drain()

    def sound(self, samples, t: float) -> None:
        """16-bit mono samples at RATE, the first heard at time t."""
        if self.audio is None:
            return                              # before the first picture
        a = samples.astype('float32').reshape(1, -1) / 32768.0
        t -= self.t0
        if t < 0:
            a, t = a[:, round(-t * RATE):], 0.0
        if a.shape[1]:
            self.audio.put(a, t)
            self.drain()

    def mime(self) -> str:
        return avc_mime(self.init or b'') + (', mp4a.40.2' if self.audio is not None else '')

    def drain(self) -> None:
        boxes, used = mp4_boxes(self.sink.buf)
        keep = 0
        i = 0
        while i < len(boxes):
            kind, data = boxes[i]
            if kind in ('ftyp', 'moov'):                    # the start-up part
                self.init = data if kind == 'ftyp' else (self.init or b'') + data
                keep += len(data)
                i += 1
            elif kind == 'moof':
                if i + 1 >= len(boxes):
                    break                                   # its mdat is still coming
                mdat = boxes[i + 1][1]
                start = self.t0 + fragment_start(data) / 1000
                self.on_segment(self.init or b'', data + mdat, start, self.size[0],
                                self.size[1], self.mime())
                keep += len(data) + len(mdat)
                i += 2
            else:                                           # mfra at the end: not needed
                keep += len(data)
                i += 1
        del self.sink.buf[:keep]

    def close(self) -> None:
        """Send what is left as a last, shorter segment."""
        if self.out is None:
            return
        try:
            self.out.mux(self.stream.encode(None))
            if self.audio is not None:
                self.audio.silence(self.last_pts / 1000)
                self.audio.close()
            self.out.close()
            self.drain()
        except Exception:
            try:
                self.out.close()        # never left to the garbage collector
            except Exception:
                pass
        self.out = None


# ── the agent ─────────────────────────────────────────────────────────────────

class Camera:
    def __init__(self, agent, mtype: int, quiet: bool = False, make_source=None,
                 make_encoder=None, make_video=None, make_mic=microphone) -> None:
        self.agent, self.mtype, self.quiet = agent, mtype, quiet
        self.name, self.node = 'Camera', ''     # its name, and its machine's (runumm says)
        self.make_source = make_source or (lambda dev, fps, width, on_frame, on_end:
                                           Source(dev, fps, width, on_frame, on_end))
        self.make_encoder = make_encoder or Jpeg
        self.make_video = make_video or H264
        self.video = None              # the H.264 encoder, in h264 mode
        self.make_mic, self.mic = make_mic, None
        self.mic_note = ''             # why there is no sound
        self.mic_at = 0.0              # when it was opened, last heard, or failed
        self.mic_heard = False
        self.mic_gone = ''             # said instead, while it is not connected
        self.look_at = 0.0             # when to look for it next
        self.look_camera_at = 0.0      # and for a camera that is not there
        self.levels = []               # (time, level) of the last few seconds' sound
        self.mics = []
        self.segments = 0
        self.frames = []               # when the last few seconds' frames went
        self.lock = threading.RLock()
        self.outbox = Outbox(agent, self.say)
        self.settings = dict(DEFAULTS)
        self.state = 'off'             # off, starting, on (failed: off with a note)
        self.note = ''
        self.sending = False           # Start asked for frames
        self.again_at = 0.0            # it failed, though it is to be on: when to try again
        self.fails = 0                 # how many times running
        self.silent = 0                # and how many with no picture at all
        self.source, self.token = None, None
        self.last_source = None        # the camera closed last, maybe still letting go
        self.leaving = []              # (camera closed, when it must have let go)
        self.renew = None              # starts this agent afresh, with what resume() needs
        self.jpeg = None
        self.seq = 0
        self.next_due = 0.0
        self.last_t = 0.0              # when the camera's last frame came
        self.snaps = []                # reply channels of Snapshots waiting
        self.snap_until = 0.0
        self.opened_at = 0.0
        self.sent = []                 # (time, bytes) of the last few seconds' frames
        self.dropped = 0
        self.cameras = None

    def say(self, text: str) -> None:
        if not self.quiet:
            print(f"[CAMERA] {text}", flush=True)

    def send(self, subtype: int, tlvs: list, channel: int = 1) -> None:
        self.outbox.send(mtype=self.mtype, subtype=subtype, tlvs=tlvs, channel=channel)

    # ── opening and closing ───────────────────────────────────────────────────

    def silence(self) -> str:
        """The note on a camera that opens, or is stuck opening, but sends no
        picture.  It stays through a Start or Settings, which the supervisor
        sends again when this agent starts itself afresh, until it does."""
        if not self.silent:
            return ''
        said = (f'the camera sent no picture in {OPEN_WAIT:.0f} s' if self.silent == 1 else
                f'the camera is not answering, after {self.silent} tries')
        return (f'{said}. Unplug it, wait a few seconds and plug it in again, and check no '
                'other app is using it')

    def want_open(self) -> bool:
        return self.sending or bool(self.snaps)

    def settle(self) -> None:
        if self.want_open() and self.source is None:
            s = self.settings
            self.encoders()
            self.opened_at, self.next_due, self.last_t = time.time(), 0.0, 0.0
            self.state = 'starting'
            # frames from a camera given up on (still stuck opening) are ignored
            token = object()
            self.token = token
            self.source = self.make_source(s['device'], s['fps'], s['width'],
                                           lambda f, t: self.on_frame(f, t, token),
                                           self.ended)
            self.source.after, self.last_source = self.last_source, None
            self.source.start()
        elif not self.want_open() and self.source is not None:
            self.close()
            self.state = 'off'
        self.settle_mic()

    def own_sound(self) -> bool:
        """Is the sound the camera's own?  A network camera's usually is."""
        return self.settings['mic'] == 'default' and getattr(self.source, 'network', None) is not None

    def settle_mic(self) -> None:
        """The microphone is open only while Segments with sound are sent."""
        s = self.settings
        want = (self.sending and self.source is not None and s['sound']
                and s['codec'] == 'h264')
        camera = self.source if self.own_sound() else None
        if self.mic is not None and not (want and self.mic.device == s['mic']
                                         and getattr(self.mic, 'camera', None) is camera):
            mic, self.mic = self.mic, None
            mic.stop()
            self.mic_note = ''
        if not want:
            self.mic_note, self.levels = '', []
        elif self.mic is None and not self.mic_note:
            self.levels, self.mic_heard, self.mic_at = [], False, time.time()
            self.mic = (CameraSound(camera, self.on_sound, self.mic_ended) if camera is not None
                        else self.make_mic(s['mic'], self.on_sound, self.mic_ended))
            self.mic.device = s['mic']
            self.mic.start()

    def on_sound(self, samples, level: float, t: float) -> None:
        with self.lock:
            if self.mic is None or self.video is None:
                return
            # its first sound, or its first after a silence that was complained of
            first = not self.mic_heard or bool(self.mic_note)
            self.mic_heard, self.mic_at = True, time.time()
            self.mic_gone, self.look_at = '', 0.0
            if first:
                self.mic_note = ''
            self.levels.append((t, level))
            while self.levels[0][0] < t - 3:
                self.levels.pop(0)
            try:
                self.video.sound(samples, t)
            except Exception as exc:
                self.lose_mic(f'the sound could not be encoded: {exc}')
                first = True
        if first:
            self.send_state()

    def mic_ended(self, mic, why: str) -> None:
        with self.lock:
            if mic is not self.mic:
                return
            said = self.mic_note
            self.lose_mic(why or 'the microphone stopped')
            new = self.mic_note != said     # not again at each try
        if new:
            self.send_state()

    def lose_mic(self, why: str) -> None:
        """The video goes on, silent; tick() tries the microphone again."""
        mic, self.mic = self.mic, None
        mic.stop()
        why = self.mic_gone or why
        if why != self.mic_note:
            self.say(f"no sound: {why}")
        self.mic_note, self.mic_at, self.levels = why, time.time(), []

    def sound_state(self) -> dict:
        s = self.settings
        if not s['sound']:
            return {'state': 'off'}
        if s['codec'] != 'h264':
            return {'state': 'off', 'why': 'sound goes only with H.264 video (Char[codec] "h264")'}
        if self.mic_note:
            return {'state': 'failed', 'why': self.mic_note,
                    **({'missing': True} if self.mic_gone else {})}
        if self.mic is None:
            return {'state': 'off'}
        if not self.mic_heard:
            return {'state': 'starting'}
        return {'state': 'on', 'level': round(max((n for _, n in self.levels), default=0))}

    def encoders(self) -> None:
        """New encoders for the settings; an H.264 one sends what it has first."""
        s = self.settings
        video, self.video = self.video, None
        if video is not None:
            video.close()
        self.jpeg = self.make_encoder(s['width'], s['quality'])
        self.video = (self.make_video(s['width'], s['fps'], s['segment'], s['bitrate'],
                                      self.on_segment, sound=s['sound']) if s['codec'] == 'h264' else None)

    def ended(self, src, why: str) -> None:
        """The camera stopped by itself, or could not be opened.  If it is meant
        to be on, tick() tries it again, until Stop."""
        with self.lock:
            if src is not self.source:
                return
            if self.sending:                    # nobody asked it to stop
                self.fails += 1
                self.again_at = time.time() + min(AGAIN_MOST, AGAIN * 2 ** min(self.fails - 1, 9))
            self.source, self.sending, self.state = None, False, 'off'
            video, self.video = self.video, None
            if video is not None:
                video.close()
            self.settle_mic()
            snaps, self.snaps = self.snaps, []
            self.note = why
            self.say(f"stopped: {why}")
        for ch in snaps:
            self.send_state(ch)
        self.send_state()

    # ── each frame ────────────────────────────────────────────────────────────

    def on_frame(self, frame, t: float, token=None) -> None:
        with self.lock:
            if self.source is None or (token is not None and token is not self.token):
                return
            self.silent = 0
            if self.state == 'starting':
                self.state = 'on' if self.sending else 'starting'
                self.mic_at = time.time() if self.own_sound() else self.mic_at
                if self.sending:
                    self.note = ''
                    self.say(f"on: {frame.width}x{frame.height} from the camera")
                    changed = True
                else:
                    changed = False
            else:
                changed = False
            snap = bool(self.snaps) and (t - self.opened_at >= WARM_UP or self.sending
                                         or self.settings['device'] == 'test')
            fps = self.settings['fps']
            # a frame a little early is on time: up to half the camera's own
            # interval, so a camera's jitter doesn't skip frames it should send
            gap = t - self.last_t if self.last_t else 0.0
            self.last_t = t
            if self.fails and t - self.opened_at > AGAIN_MOST:
                self.fails = 0                     # it has settled down
            early = max(0.005, min(0.5 * gap, 0.5 / fps))
            due = self.sending and t >= self.next_due - early
            if not (snap or due):
                pass
            elif due and not snap and self.outbox.q.qsize() >= BACKLOG:
                self.dropped += 1                  # the router is behind: skip this one
                self.next_due = t + 1 / fps
            else:
                if due:
                    self.seq += 1
                    if self.next_due < t - 1 / fps:      # the first, or after a gap
                        self.next_due = t
                    self.next_due += 1 / fps
                    self.frames.append(t)
                    while self.frames and self.frames[0] < t - 5:
                        self.frames.pop(0)
                    if self.video is not None:
                        try:
                            self.video.encode(frame, t)
                        except Exception as exc:       # no encoder, or it failed
                            broken, self.video = self.video, None
                            if hasattr(broken, 'close'):
                                broken.close()
                            self.sending = False
                            self.note = f'H.264: {exc}'
                            self.say(self.note)
                            self.settle()
                            changed = True
                    else:
                        image, w, h = self.jpeg.encode(frame)
                        self.send(FRAME, frame_tlvs(self.settings['camera'], self.seq, t, w, h,
                                                    'jpeg', image), channel=VIDEO_CHANNEL)
                        self.count(t, len(image))
                if snap:
                    image, w, h = self.jpeg.encode(frame)
                    snaps, self.snaps = self.snaps, []
                    for ch in snaps:
                        self.send(PICTURE, frame_tlvs(self.settings['camera'], self.seq, t,
                                                      w, h, 'jpeg', image), channel=ch)
                    self.say(f"snapshot: {w}x{h}, {len(image) // 1024} KB")
                    self.settle()
                    changed = True
        if changed:
            self.send_state()

    def count(self, t: float, n: int) -> None:
        self.sent.append((t, n))
        while self.sent and self.sent[0][0] < t - 5:
            self.sent.pop(0)

    def on_segment(self, init: bytes, video: bytes, start: float, w: int, h: int,
                   mime: str) -> None:
        """A whole H.264 segment from the encoder (called inside on_frame or close)."""
        self.segments += 1
        self.send(SEGMENT, segment_tlvs(self.settings['camera'], self.segments, start,
                                        self.settings['segment'], w, h, mime, init, video), channel=VIDEO_CHANNEL)
        self.count(time.time(), len(video))

    # ── messages ──────────────────────────────────────────────────────────────

    def refuse(self, why: str, channel: int = 1) -> None:
        self.note = why
        self.say(f"refused: {why}")
        self.send_state(channel)

    def start(self, new: dict) -> None:
        why = check(new)
        if why:
            return self.refuse(why)
        with self.lock:
            reopen = self.source is not None and any(
                new.get(k, self.settings[k]) != self.settings[k] for k in DEFAULTS)
            if new.get('device', self.settings['device']) != self.settings['device']:
                self.silent = 0
            if new.get('mic', self.settings['mic']) != self.settings['mic']:
                self.mic_gone, self.look_at = '', 0.0
            self.settings.update(new)
            self.note, self.again_at, self.fails = self.silence(), 0.0, 0
            if reopen:
                self.close()
            self.mic_note = ''
            if not self.sending:
                self.seq, self.dropped, self.sent, self.frames = 0, 0, [], []
                self.segments = 0
            self.sending = True
            self.settle()
            self.say(f"starting: {self.settings['device']}, {self.settings['width']} wide, "
                     f"{self.settings['fps']} fps, quality {self.settings['quality']}")
        self.send_state()

    def close(self) -> None:
        src, self.source = self.source, None
        if src is not None:
            src.stop()
            self.last_source = src
            self.leaving.append((src, time.time() + STOP_WAIT))
        video, self.video = self.video, None
        if video is not None:
            video.close()                      # the last segment goes too

    def stop(self) -> None:
        with self.lock:
            self.sending, self.note, self.again_at, self.fails, self.silent = False, '', 0.0, 0, 0
            self.settle()
            self.say(f"off after {self.seq} frames")
        self.send_state()

    def change(self, new: dict) -> None:
        why = check(new)
        if why:
            return self.refuse(why)
        with self.lock:
            differs = [k for k in DEFAULTS if new.get(k, self.settings[k]) != self.settings[k]]
            if 'mic' in differs or 'sound' in differs:
                self.mic_note = ''          # try the new one at once
                self.mic_gone, self.look_at = '', 0.0
            if 'device' in differs:
                self.silent = 0
            self.settings.update(new)
            self.note = self.silence()
            if self.source is not None and any(k in REOPEN for k in differs):
                self.close()
                self.settle()
            elif self.source is not None and differs:
                self.encoders()             # the camera stays open
                self.settle_mic()
            elif self.again_at:
                self.again_at = time.time()     # with the new settings, at once
        self.send_state()

    def snapshot(self, channel: int) -> None:
        with self.lock:
            self.snaps.append(channel)
            self.snap_until = time.time() + SNAP_WAIT
            self.settle()

    def tick(self) -> None:
        """Once a second: give up a camera that opened but sends no pictures
        (a camera that is stuck waits for ever inside FFmpeg), and a Snapshot
        the camera never answered."""
        if self.is_stuck() and self.renew is not None:
            return self.renew(self.to_resume())
        if self.look_for_camera() or self.look_for_mic():
            return
        with self.lock:
            now = time.time()
            if self.again_at and now >= self.again_at and self.source is None:
                self.again_at, self.sending = 0.0, True
                self.settle()                       # the note stays until it works
            stuck = (self.source is not None and self.sending
                     and now - max(self.opened_at, self.last_t) > OPEN_WAIT)
            src = self.source if stuck else None
        if stuck:
            src.stop()
            self.silent += 1
            self.ended(src, self.silence())
            with self.lock:
                self.leaving.append((src, time.time() + STUCK_WAIT))
        with self.lock:
            idle, said = time.time() - self.mic_at, self.mic_note
            if self.mic is None and self.mic_note and idle > MIC_RETRY:
                self.mic_note = ''                  # try it again
                self.settle_mic()
                self.mic_note = self.mic_note or said   # until it is heard
            elif (self.mic is not None and not self.mic_note and idle > MIC_QUIET
                  and not (self.own_sound() and self.state != 'on')):
                self.mic_note = ('no sound is coming from the camera: see if it is on in the '
                                 'camera\'s own settings' if self.own_sound() else
                                 'nothing has come from the microphone: check that it is '
                                 'plugged in and that UMM may use it')
            changed = self.mic_note != said
        if changed:
            self.send_state()
        with self.lock:
            late = self.snaps and time.time() > self.snap_until
            if late:
                snaps, self.snaps = self.snaps, []
                self.note = 'the camera gave no picture for the Snapshot'
                self.settle()
        if late:
            for ch in snaps:
                self.send_state(ch)

    def look_for_camera(self) -> bool:
        """The same for a camera that could not be opened, as look_for_mic()."""
        with self.lock:
            now, name = time.time(), self.settings['device']
            if (sys.platform != 'darwin' or self.renew is None or self.source is not None
                    or not self.again_at or name == 'test' or now < self.look_camera_at):
                return False
            self.look_camera_at = now + CAMERA_LOOK
        if network.find(name) is not None:
            return False
        known = list_devices()[0]
        if has_camera(name, known):
            return False                        # this process can open it: tick() will
        fresh = fresh_devices()
        if fresh is None:
            return False
        with self.lock:
            if self.settings['device'] != name or self.source is not None or not self.again_at:
                return False                    # changed meanwhile
            changed = (self.cameras, self.mics) != fresh
            self.cameras, self.mics = fresh     # what its tab offers
            there = has_camera(name, fresh[0])
            if there:                           # opened at once by the new one
                was = {**self.to_resume(), 'sending': True, 'again_at': 0.0, 'fails': 0,
                       'why': 'the camera is connected now'}
        if there:
            self.renew(was)
            return True
        if changed:
            self.send_state()
        return False

    def look_for_mic(self) -> bool:
        """On a Mac, a microphone that could not be opened may have been plugged
        in since this process started, and then only a new one can open it.  True
        when this agent is starting itself afresh for that."""
        with self.lock:
            now, name = time.time(), self.settings['mic']
            if (sys.platform != 'darwin' or self.renew is None or self.mic is not None
                    or not self.mic_note or now < self.look_at or self.own_sound()):
                return False
            self.look_at = now + MIC_LOOK
        known, fresh = list_devices()[1], fresh_devices()
        if fresh is None:
            return False
        there = has_mic(name, fresh[1])
        with self.lock:
            if self.settings['mic'] != name or not self.mic_note:
                return False                    # changed meanwhile
            self.cameras, self.mics = fresh     # what its tab offers
            # one seen to be missing is opened by nothing but a new process either
            afresh = there and (bool(self.mic_gone) or not has_mic(name, known))
            if not afresh:
                said = self.mic_note
                self.mic_gone = '' if there else (
                    'no microphone is connected' if name == 'default' else
                    f'the microphone "{name}" is not connected')
                self.mic_note = self.mic_gone or said
                changed = self.mic_note != said
            else:
                was = {**self.to_resume(), 'why': 'the microphone is connected now'}
                self.sending = False
                src = self.source
                self.close()                    # let go of the camera first
        if afresh:
            if getattr(src, 'thread', None) is not None:
                src.thread.join(CLOSE_WAIT)
            self.renew(was)
            return True
        if changed:
            self.say(f'no sound: {self.mic_note}')
            self.send_state()
        return False

    def is_stuck(self) -> bool:
        """Is a camera closed a while ago still waiting inside FFmpeg?  Nothing
        can stop that thread.  It keeps hold of the camera, so that every later
        try sticks too, and a processor busy: only a new process is free of it."""
        with self.lock:
            self.leaving = [(s, t) for s, t in self.leaving
                            if getattr(s, 'thread', None) is not None and s.thread.is_alive()]
            return any(time.time() > t for _, t in self.leaving)

    def to_resume(self) -> dict:
        with self.lock:
            return {'settings': self.settings, 'sending': self.sending, 'note': self.note,
                    'again_at': self.again_at, 'fails': self.fails, 'seq': self.seq,
                    'silent': self.silent}

    def resume(self, was: dict) -> None:
        """Carry on where the process before this one was."""
        with self.lock:
            self.settings.update(was['settings'])
            self.note, self.fails, self.seq = was['note'], was['fails'], was['seq']
            self.again_at, self.sending = was['again_at'], was['sending']
            self.silent = was['silent']
            self.settle()
        self.send_state()

    def send_state(self, channel: int = 1) -> None:
        with self.lock:
            if self.cameras is None:
                self.cameras, self.mics = list_devices()
            found, wrong = network.load()
            now = time.time()
            recent = [(t, n) for t, n in self.sent if t >= now - 5]
            span = (now - recent[0][0]) if len(recent) > 1 else 0
            fr = [t for t in self.frames if t >= now - 5]
            fspan = (fr[-1] - fr[0]) if len(fr) > 1 else 0
            doc = {'settings': dict(self.settings), 'note': self.note,
                   'again': bool(self.again_at),
                   'name': self.name, 'node': self.node,
                   'cameras': self.cameras, 'dropped': self.dropped,
                   'segments': self.segments, 'sound': self.sound_state(),
                   'mics': self.mics,
                   'network': [c.name for c in found.values()], 'network_note': '. '.join(wrong),
                   'encoder': (getattr(self.video, 'encoder', '') or '' if self.video is not None else
                               'mjpeg' if self.state != 'off' else ''),
                   'fps': round((len(fr) - 1) / fspan, 1) if fspan else 0,
                   'kbps': round(sum(n for _, n in recent) * 8 / 1000 / span) if span else 0}
            tlvs = [CHAR.make_tlv(self.state, meta=META_STATE),
                    INT.make_tlv(self.settings['camera'], meta=INT_META_INDEX),
                    INT.make_tlv(self.seq, meta=META_SEQ),
                    JSON.make_tlv(json.dumps(doc))]
        self.send(CAMERA_STATE, tlvs, channel=channel)

    def for_me(self, f: dict) -> bool:
        """Whether a message is for this camera: every camera on the router
        receives it, whichever one it names."""
        number = f.get(('Int', INT_META_INDEX))
        if number is not None and number != self.settings['camera']:
            return False
        name, _, node = f.get(('Char', CHAR_META_TO), '').partition('@')
        return ((not name or name.lower() == self.name.lower())
                and (not node or not self.node or node.lower() == self.node.lower()))

    def on_start(self, msg) -> None:
        f = fields(msg)
        if self.for_me(f):
            self.start(settings_from(f))

    def on_stop(self, msg) -> None:
        if self.for_me(fields(msg)):
            self.stop()

    def on_settings(self, msg) -> None:
        f = fields(msg)
        if self.for_me(f):
            self.change(settings_from(f))

    def on_status(self, msg) -> None:
        if self.for_me(fields(msg)):
            self.send_state(reply_channel(msg, 1))

    def on_snapshot(self, msg) -> None:
        if self.for_me(fields(msg)):
            self.snapshot(reply_channel(msg, 1))


# ── capability ────────────────────────────────────────────────────────────────

def capability(mtype: int, name: str):
    from umm.capability import make_capability, SubtypeSpec, TLVSpec as T
    which = [T(2, 'Int', 'Only for the camera with this number (left out: every camera).',
               meta=INT_META_INDEX, required=False, minimum=0),
             T(8, 'Char', 'Only for this camera agent: its name, or NAME@MACHINE.',
               meta=CHAR_META_TO, required=False)]
    sets = [T(2, 'Int', 'The camera number its frames carry (default 1).', meta=META_CAMERA,
              required=False, minimum=0),
            T(8, 'Char', 'The camera: default, a device or its name, or test (a moving '
                         'test picture).', meta=META_DEVICE, required=False),
            T(2, 'Int', 'Width of the pictures (the height keeps the camera\'s shape).',
              unit='px', meta=META_WIDTH, required=False, minimum=160, maximum=3840),
            T(2, 'Int', 'Frames a second.', meta=META_FPS, required=False, minimum=1,
              maximum=30),
            T(2, 'Int', 'JPEG quality, 1 (smallest) to 100 (best).', meta=META_QUALITY,
              required=False, minimum=1, maximum=100),
            T(8, 'Char', 'jpeg: a Frame for each picture; h264: a Segment of video about '
                         'each second, a tenth of the size.', meta=META_CODEC, required=False),
            T(2, 'Int', 'H.264: segment length.', unit='ms', meta=META_DURATION,
              required=False, minimum=250, maximum=10000),
            T(2, 'Int', 'H.264: bitrate.', unit='kbit/s', meta=META_BITRATE, required=False,
              minimum=100, maximum=20000),
            T(7, 'Bool', 'H.264: the microphone\'s sound in the Segments too.',
              meta=META_SOUND, required=False),
            T(8, 'Char', 'The microphone: default, a device, or test (a beep each second).',
              meta=META_MIC, required=False)]
    frame = frame_specs()
    return make_capability(
        what='Camera', instance=name, mtype=mtype,
        description='Sends what a camera sees as Frame messages, each one whole JPEG '
                    'picture, or as H.264 Segments of about a second each, with sound '
                    'if asked. Start and Stop '
                    'run it; Snapshot takes one picture.',
        subtypes=[
            SubtypeSpec(START, 'Start', 'Open the camera and send frames. Settings given '
                        'here change them, as Settings does.', 'in', input_tlvs=which + sets),
            SubtypeSpec(STOP, 'Stop', 'Stop sending, and close the camera.', 'in',
                        input_tlvs=which),
            SubtypeSpec(SETTINGS, 'Settings', 'Change the settings, until the agent '
                        'restarts (keep them in [startup.camera]).', 'in', input_tlvs=which + sets),
            SubtypeSpec(CAMERA_STATUS, 'CameraStatus', 'Ask what it is doing.', 'in',
                        input_tlvs=which, response_subtype=CAMERA_STATE),
            SubtypeSpec(CAMERA_STATE, 'CameraState', 'What it is doing, on every change.',
                        'out', output_tlvs=[
                            T(8, 'Char', 'off, starting or on.', meta=META_STATE),
                            frame[0], frame[1],
                            T(18, 'JSON', 'settings, name and node (its machine), note, cameras, mics, fps, kbps, dropped, '
                                          'sound (its state, level, and why not).')]),
            SubtypeSpec(SNAPSHOT, 'Snapshot', 'Take one picture now (opening the camera '
                        'for it if it is off).', 'in', input_tlvs=which,
                        response_subtype=PICTURE),
            SubtypeSpec(PICTURE, 'Picture', 'The picture a Snapshot asked for.', 'out',
                        responds_to=SNAPSHOT, output_tlvs=frame),
            SubtypeSpec(FRAME, 'Frame', 'One picture, while it is on (jpeg).', 'out',
                        output_tlvs=frame),
            SubtypeSpec(SEGMENT, 'Segment', 'About a second of video, while it is on (h264): '
                        'one fragment of an MP4, from a keyframe, with the start-up part '
                        'it needs.', 'out', output_tlvs=segment_specs()),
        ])


def command_line() -> list:
    """What this program was started with, after the Python."""
    if hasattr(sys, 'orig_argv'):                   # Python 3.10 and later
        return sys.orig_argv[1:]
    spec = getattr(sys.modules['__main__'], '__spec__', None)
    return (['-m', spec.name] if spec else sys.argv[:1]) + sys.argv[1:]


def main() -> None:
    p = standard_parser('UMM Camera Agent: sends what a camera sees as messages',
                        default_type=MT_CAMERA, default_name='Camera')
    p.add_argument('--quiet', action='store_true', help='don\'t print as it goes')
    args = parse_standard(p)

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    cam = Camera(agent, args.type, args.quiet)
    cam.name, cam.node = args.name, os.environ.get('UMM_NODE', '')

    def stop(*_):
        try:
            cam.stop()
        except Exception:
            pass
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    renewing = threading.Event()

    def renew(was: dict) -> None:
        """This program again, in place of itself: the same process id, so the
        supervisor sees nothing, and a Mac still lets it use the camera."""
        renewing.set()
        print(f"[CAMERA] {was.get('why') or 'the camera is stuck'}: starting afresh", flush=True)
        agent.disconnect()
        os.execve(sys.executable, [sys.executable] + command_line(),
                  {**os.environ, RESUME: json.dumps(was)})

    was = os.environ.pop(RESUME, '')
    if sys.platform != 'win32':            # there, it would be another process
        cam.renew = renew
    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, capability(args.type, args.name))
    for sub, cb in ((START, cam.on_start), (STOP, cam.on_stop), (SETTINGS, cam.on_settings),
                    (SNAPSHOT, cam.on_snapshot)):
        agent.register(mtype=args.type, subtype=sub, callback=cb)
    agent.register_request(args.type, CAMERA_STATUS, cam.on_status)     # the app bus and SERVICE

    def ticker():
        while True:
            time.sleep(1)
            cam.tick()

    threading.Thread(target=ticker, daemon=True).start()
    print(f"[CAMERA] {args.name} (mtype {args.type}): ready, camera closed; waiting for "
          f"Camera,Start", flush=True)
    if was:
        cam.resume(json.loads(was))
    try:
        agent.run()
    except KeyboardInterrupt:
        pass
    if renewing.is_set():
        time.sleep(30)                     # until renew() has replaced this
    cam.stop()


if __name__ == '__main__':
    main()
