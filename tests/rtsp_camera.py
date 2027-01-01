"""
tests/rtsp_camera.py
====================
A pretend network camera: RTSP over TCP with a password (Digest), sending an
H.264 test picture and, if asked, a beep each second as 8 kHz A-law sound.
Needs PyAV, and numpy for the sound.
"""

from __future__ import annotations

import base64
import hashlib
import re
import socket
import struct
import threading
import time
from fractions import Fraction


def nals(data: bytes) -> list:
    return [n.rstrip(b'\0') for n in re.split(b'\0\0\0?\1', data) if n.strip(b'\0')]


class RtspCamera:
    def __init__(self, user='admin', password='pa ss/w@rd', sound=True, path='/ch01/1',
                 width=320, height=240, fps=10) -> None:
        self.user, self.password, self.sound, self.path = user, password, sound, path
        self.size, self.fps = (width, height), fps
        self.refused, self.opened = 0, 0        # wrong passwords, and pictures asked for
        self.closing, self.socks = threading.Event(), []
        self.listener = socket.create_server(('127.0.0.1', 0))
        self.port = self.listener.getsockname()[1]
        self.video = self.make_video()
        threading.Thread(target=self.accept, daemon=True).start()

    def make_video(self) -> list:
        """Two seconds of pictures, each a list of NAL units; the first has the
        SPS and PPS."""
        import av
        src = av.open(f'testsrc2=size={self.size[0]}x{self.size[1]}:rate={self.fps}', format='lavfi')
        enc = av.CodecContext.create('libx264', 'w')
        enc.width, enc.height, enc.pix_fmt = *self.size, 'yuv420p'
        enc.time_base, enc.framerate, enc.gop_size = Fraction(1, self.fps), self.fps, self.fps
        enc.options = {'preset': 'ultrafast', 'tune': 'zerolatency'}
        out = []
        for i, frame in enumerate(src.decode(video=0)):
            if i == 2 * self.fps:
                break
            f = frame.reformat(format='yuv420p')
            f.pts, f.time_base = i, Fraction(1, self.fps)
            out += [nals(bytes(p)) for p in enc.encode(f)]
        src.close()
        return out

    def close(self) -> None:
        self.closing.set()
        for s in [self.listener, *self.socks]:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()

    def accept(self) -> None:
        while not self.closing.is_set():
            try:
                s, _ = self.listener.accept()
            except OSError:
                return
            self.socks.append(s)
            threading.Thread(target=self.serve, args=(s,), daemon=True).start()

    def allowed(self, method: str, head: str) -> bool:
        m = re.search(r'Authorization: Digest (.*)', head)
        if not m:
            return False
        got = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
        md5 = lambda t: hashlib.md5(t.encode()).hexdigest()
        want = md5(f"{md5(f'{self.user}:cam:{self.password}')}:N0NCE:{md5(method + ':' + got.get('uri', ''))}")
        if got.get('username') == self.user and got.get('response') == want:
            return True
        self.refused += 1
        return False

    def sdp(self) -> str:
        first = self.video[0]
        sps = next(n for n in first if n[0] & 31 == 7)
        pps = next(n for n in first if n[0] & 31 == 8)
        b64 = lambda b: base64.b64encode(b).decode()
        text = ('v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=cam\r\nt=0 0\r\nm=video 0 RTP/AVP 96\r\n'
                'a=rtpmap:96 H264/90000\r\n'
                f'a=fmtp:96 packetization-mode=1;sprop-parameter-sets={b64(sps)},{b64(pps)}\r\n'
                'a=control:track0\r\n')
        if self.sound:
            text += 'm=audio 0 RTP/AVP 8\r\na=rtpmap:8 PCMA/8000\r\na=control:track1\r\n'
        return text

    def serve(self, s) -> None:
        buf, lock = b'', threading.Lock()
        try:
            while not self.closing.is_set():
                while b'\r\n\r\n' not in buf:
                    d = s.recv(4096)
                    if not d:
                        return
                    buf += d
                    while buf[:1] == b'$' and len(buf) >= 4:        # its RTCP: not wanted
                        buf = buf[4 + struct.unpack('>H', buf[2:4])[0]:]
                head, buf = buf.split(b'\r\n\r\n', 1)
                head = head.decode()
                method, url = head.split(' ')[:2]
                extra, body, code = '', '', '200 OK'
                if method != 'OPTIONS' and not self.allowed(method, head):
                    code, extra = '401 Unauthorized', 'WWW-Authenticate: Digest realm="cam", nonce="N0NCE"\r\n'
                elif method == 'OPTIONS':
                    extra = 'Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN\r\n'
                elif method == 'DESCRIBE' and not url.endswith(self.path):
                    code = '404 Not Found'
                elif method == 'DESCRIBE':
                    body, extra = self.sdp(), 'Content-Type: application/sdp\r\n'
                elif method == 'SETUP':
                    n = 2 if 'track1' in url else 0
                    extra = f'Transport: RTP/AVP/TCP;unicast;interleaved={n}-{n + 1}\r\nSession: 1\r\n'
                elif method == 'PLAY':
                    extra = 'Session: 1\r\n'
                cseq = re.search(r'CSeq: *(\d+)', head).group(1)
                with lock:
                    s.sendall(f'RTSP/1.0 {code}\r\nCSeq: {cseq}\r\n{extra}Content-Length: {len(body)}\r\n\r\n{body}'
                              .encode())
                if method == 'PLAY' and code.startswith('200'):
                    self.opened += 1
                    threading.Thread(target=self.play, args=(s, lock), daemon=True).start()
        except OSError:
            pass

    def play(self, s, lock) -> None:
        seq = [0, 0]

        def packet(ch, kind, stamp, payload, last=True):
            rtp = struct.pack('>BBHII', 0x80, kind | (0x80 if last else 0), seq[ch] & 0xffff,
                              stamp & 0xffffffff, 7 + ch) + payload
            seq[ch] += 1
            with lock:
                s.sendall(b'$' + struct.pack('>BH', ch * 2, len(rtp)) + rtp)
        if self.sound:
            import av
            import numpy
            at = numpy.arange(8000) / 8000
            pcm = (numpy.sin(2 * numpy.pi * 1000 * at) * (at < 0.5) * 12000).astype(numpy.int16)
            enc = av.CodecContext.create('pcm_alaw', 'w')
            enc.sample_rate, enc.layout, enc.format = 8000, 'mono', 's16'
            f = av.AudioFrame.from_ndarray(pcm.reshape(1, -1), format='s16', layout='mono')
            f.sample_rate = 8000
            alaw = b''.join(bytes(p) for p in enc.encode(f))
        t0, i = time.time(), 0
        try:
            while not self.closing.wait(max(0.0, t0 + i / self.fps - time.time())):
                units = self.video[i % len(self.video)]
                for k, n in enumerate(units):
                    last, stamp = k == len(units) - 1, i * 90000 // self.fps
                    if len(n) <= 1400:
                        packet(0, 96, stamp, n, last)
                        continue
                    parts = [n[j:j + 1400] for j in range(1, len(n), 1400)]
                    for j, p in enumerate(parts):           # FU-A
                        flag = (0x80 if j == 0 else 0) | (0x40 if j == len(parts) - 1 else 0)
                        packet(0, 96, stamp, bytes([n[0] & 0xe0 | 28, flag | n[0] & 31]) + p,
                               last and j == len(parts) - 1)
                if self.sound:
                    n = 8000 // self.fps
                    a = (i * n) % 8000
                    packet(1, 8, i * n, alaw[a:a + n])
                i += 1
        except OSError:
            pass
