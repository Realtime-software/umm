"""
media/camera/sound.py
=====================
The camera's sound: a microphone (or a test beep) whose samples carry the
time they were heard, on the same clock as the pictures, and the AAC track
they go into beside the picture.

A microphone counts samples by its own clock, which runs a little fast or
slow of the computer's: a tenth of a second or more in an hour.  A camera may
run for weeks, so its sound is stamped by when it arrives, not by counting
(SoundClock), and the track fills or trims the difference (AacTrack).

The microphone itself is read by the radio's microphone agent's Source
(media/radio/mic.py).
"""

from __future__ import annotations

import collections
import threading
import time
from fractions import Fraction

from media.radio.mic import Source, RATE, BLOCK, linux_mics   # noqa: F401

AAC_FRAME = 1024
SLACK = 0.05           # seconds of rounding and jitter a track leaves alone


class SoundClock:
    """When a block of samples was heard, from when it arrived.  A block can
    arrive late, never early, so the least delay of the last few seconds is
    the true one; it follows the microphone's clock as it drifts."""

    KEEP = 10          # seconds it looks back
    JUMP = 1.0         # further out than this is a break (the computer slept)

    def __init__(self, rate: int = RATE) -> None:
        self.rate, self.count = rate, 0
        self.least = collections.deque(maxlen=self.KEEP)     # [second, least offset]

    def stamp(self, n: int, now: float) -> float:
        """The time the first of n samples, arriving at now, was heard."""
        start = self.count / self.rate
        self.count += n
        return self.at(start, self.count / self.rate, now)

    def at(self, start: float, end: float, now: float) -> float:
        """The time START is, of what ended at END by the sender's clock and
        arrived at NOW."""
        off = now - end
        if self.least and off - min(o for _, o in self.least) > self.JUMP:
            self.least.clear()
        second = int(now)
        if self.least and self.least[-1][0] == second:
            self.least[-1][1] = min(self.least[-1][1], off)
        else:
            self.least.append([second, off])
        return min(o for _, o in self.least) + start


class Microphone:
    """Hands on_sound(samples, level, t) blocks of 50 ms: 16-bit mono samples
    at RATE, their level (0-100, as the microphone agent's) and when the first
    was heard; on_end(self, why) when it stops by itself."""

    SETTLE = 0.5       # seconds until its clock is known; the first blocks come late

    def __init__(self, device: str, on_sound, on_end) -> None:
        self.device, self.on_sound = device, on_sound
        self.clock, self.first = SoundClock(), 0.0
        self.source = Source(device, None, self.block, lambda _src, why: on_end(self, why))

    def start(self) -> None:
        self.source.start()

    def stop(self) -> None:
        self.source.stop()

    def alive(self) -> bool:
        return self.source.thread.is_alive()

    def block(self, pcm: bytes, level: float, _t: float) -> None:
        import numpy
        now = time.time()
        samples = numpy.frombuffer(pcm, dtype=numpy.int16)
        t = self.clock.stamp(len(samples), now)
        self.first = self.first or now
        if now - self.first >= self.SETTLE:
            self.on_sound(samples, level, t)


class TestMicrophone:
    """A tenth of a second's beep on every whole second of the computer's clock."""

    def __init__(self, _device: str, on_sound, _on_end) -> None:
        self.on_sound = on_sound
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stopping.set()

    def alive(self) -> bool:
        return self.thread.is_alive()

    def run(self) -> None:
        import numpy
        t = time.time()
        while not self.stopping.wait(max(0.0, t + BLOCK / RATE - time.time())):
            at = t + numpy.arange(BLOCK) / RATE
            beep = (at % 1.0) < 0.1
            pcm = (numpy.sin(2 * numpy.pi * 1000 * (at % 1.0)) * beep * 8000).astype(numpy.int16)
            self.on_sound(pcm, 85.0 if beep.any() else 0.0, t)
            t += BLOCK / RATE


def microphone(device: str, on_sound, on_end):
    return (TestMicrophone if device == 'test' else Microphone)(device, on_sound, on_end)


class CameraSound:
    """The sound a network camera sends with its pictures: the camera's Source
    gives it here while this is its `sound`.  As Microphone to its caller."""

    def __init__(self, camera, on_sound, on_end) -> None:
        self.device, self.camera = 'default', camera
        self.on_sound, self.on_end = on_sound, on_end
        self.clock, self.first = SoundClock(), 0.0
        self.resampler, self.rest = None, None

    def start(self) -> None:
        self.camera.sound = self

    def stop(self) -> None:
        if getattr(self.camera, 'sound', None) is self:
            self.camera.sound = None

    def feed(self, frame) -> None:
        import av
        import numpy
        if self.resampler is None:
            self.resampler = av.AudioResampler(format='s16', layout='mono', rate=RATE)
            self.rest = numpy.zeros(0, dtype=numpy.int16)
        frame.pts = None                # stamped here, by when it arrives
        now = time.time()
        made = [self.rest] + [f.to_ndarray().reshape(-1) for f in self.resampler.resample(frame)]
        pcm = numpy.concatenate(made)
        whole = len(pcm) // BLOCK * BLOCK
        self.rest = pcm[whole:].copy()
        for i in range(0, whole, BLOCK):
            block = pcm[i:i + BLOCK]
            # the blocks of one frame, and what is left over, all arrive now
            t = self.clock.stamp(BLOCK, now)
            rms = float(numpy.sqrt(numpy.mean((block / 32768.0) ** 2)))
            level = max(0.0, 20 * float(numpy.log10(rms)) + 100) if rms > 0 else 0.0
            self.first = self.first or now
            if now - self.first >= Microphone.SETTLE:
                self.on_sound(block, level, t)


class AacTrack:
    """The sound beside the picture in an MP4: samples given with their times
    (seconds from the start) go into an AAC stream with no gaps in it."""

    def __init__(self, out, rate: int, layout: str, kbps: int) -> None:
        import numpy
        self.np, self.out, self.rate, self.layout = numpy, out, rate, layout
        self.stream = out.add_stream('aac', rate=rate)
        self.stream.codec_context.layout = layout
        self.stream.codec_context.bit_rate = kbps * 1000
        self.channels = 2 if layout == 'stereo' else 1
        self.waiting = numpy.zeros((self.channels, 0), dtype='float32')
        self.fed = 0                    # samples given to the encoder

    def end(self) -> float:
        return (self.fed + self.waiting.shape[1]) / self.rate

    def silence(self, until: float) -> None:
        n = round((until - self.end()) * self.rate)
        if n > 0:
            self.add(self.np.zeros((self.channels, n), dtype='float32'))

    def put(self, samples, t: float) -> None:
        """Float samples (channels, n), the first at time t.  A gap becomes
        silence, and what overlaps is dropped; under SLACK is only rounding."""
        off = t - self.end()
        if off > SLACK:
            self.silence(t)
        elif off < -SLACK:
            samples = samples[:, round(-off * self.rate):]
        if samples.shape[1]:
            self.add(samples)

    def add(self, samples) -> None:
        import av
        self.waiting = self.np.concatenate([self.waiting, samples], axis=1)
        while self.waiting.shape[1] >= AAC_FRAME:
            block, self.waiting = self.waiting[:, :AAC_FRAME], self.waiting[:, AAC_FRAME:]
            f = av.AudioFrame.from_ndarray(self.np.ascontiguousarray(block), format='fltp',
                                           layout=self.layout)
            f.sample_rate, f.pts, f.time_base = self.rate, self.fed, Fraction(1, self.rate)
            self.fed += AAC_FRAME
            self.out.mux(self.stream.encode(f))

    def close(self) -> None:
        self.out.mux(self.stream.encode(None))
