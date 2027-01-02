"""
media/camera/recording_viewer.py
================================
Recording Viewer Agent - goes back through what the camera recorder has
recorded, and plays it, on a web page: http://localhost:8911/

mtype = 5518  (RecordingViewer)

It has nothing to do with watching a camera live, which is the camera viewer's
(viewer.py): either works without the other.  It opens no files.  It asks
whoever keeps the recordings (Query, to 5515), here or on another computer,
and fetches a recording a few seconds at a time as the page plays it: see
recordings.py.  The page is recordings.html; it unlocks those that are
encrypted itself (unlock.js), so this agent never has the password.

    python3 -m media.camera.recording_viewer [--http 8911]
"""

from __future__ import annotations

import json
import re
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent
from umm.capability import make_capability, register_capability_handler
from umm.cli import standard_parser, parse_standard, apply_permanent
from media.camera.common import MT_REC_VIEWER
from media.camera.recordings import Recordings, NotThere, PAGE

COMPAT = Path(__file__).resolve().parents[2] / 'umm_gui' / 'compat.js'
UNLOCK = Path(__file__).with_name('unlock.js')


def handler(rec: Recordings):
    """What answers a browser, from these recordings."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, body: bytes, kind: str, status: int = 200, more=()) -> None:
            self.send_response(status)
            for name, value in more:
                self.send_header(name, value)
            self.send_header('Content-Type', kind)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def ranged(self, body: bytes) -> None:
            """A small video: Safari asks for parts of it, and plays no other."""
            want = re.fullmatch(r'bytes=(\d+)-(\d*)', self.headers.get('Range') or '')
            a, b = 0, len(body)
            if want and int(want[1]) < b:
                a, b = int(want[1]), min(b, int(want[2] or b) + 1)
            self.send_response(206 if want else 200)
            self.send_header('Content-Type', 'video/mp4')
            self.send_header('Accept-Ranges', 'bytes')
            if want:
                self.send_header('Content-Range', f'bytes {a}-{b - 1}/{len(body)}')
            self.send_header('Cache-Control', 'max-age=600')
            self.send_header('Content-Length', str(b - a))
            self.end_headers()
            self.wfile.write(body[a:b])

        def do_GET(self):
            url = urlparse(self.path)
            query = parse_qs(url.query)
            key = (query.get('key') or [''])[0]
            number = lambda name: int((query.get(name) or ['0'])[0])
            try:
                if url.path == '/':
                    self.reply(PAGE.encode(), 'text/html; charset=utf-8')
                elif url.path == '/compat.js':       # for older browsers
                    self.reply(COMPAT.read_bytes(), 'application/javascript; charset=utf-8')
                elif url.path == '/unlock.js':
                    self.reply(UNLOCK.read_bytes(), 'application/javascript; charset=utf-8')
                elif url.path == '/recordings.json':
                    self.reply(json.dumps(rec.list(known='known' in query)).encode(), 'application/json')
                elif url.path == '/kept.json':
                    self.reply(json.dumps(rec.kept()).encode(), 'application/json')
                elif url.path == '/recording.json':
                    self.reply(json.dumps(rec.info(key)).encode(), 'application/json')
                elif url.path == '/recording/init':
                    self.reply(rec.opened(key)['init'], 'video/mp4')
                elif url.path == '/recording/part':
                    data, end = rec.part(key, number('from'))
                    self.reply(data, 'video/mp4', more=(('X-Ends', str(end)),))
                elif url.path == '/recording/still':
                    self.ranged(rec.still(key, number('at')))
                elif url.path == '/recording.mp4':
                    pieces = rec.whole(key)
                    first = next(pieces)             # it is there, before saying so
                    self.send_response(200)
                    self.send_header('Content-Type', 'video/mp4')
                    self.send_header('Content-Disposition',
                                     f'attachment; filename="{rec.file_name(key)}"')
                    self.end_headers()
                    self.wfile.write(first)
                    for piece in pieces:
                        self.wfile.write(piece)
                else:
                    self.send_error(404)
            except NotThere as exc:
                self.reply(json.dumps({'error': str(exc)}).encode(), 'application/json', 503)
            except ValueError:
                self.send_error(400)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    return Handler


def capability(mtype: int, url: str):
    return make_capability(
        what='RecordingViewer', instance=url, mtype=mtype,
        description='Goes back through the cameras\' recordings, and plays them with their '
                    'sound.' + (f' Watch at {url}' if url else ''),
        subtypes=[])


def main() -> None:
    p = standard_parser('UMM Recording Viewer Agent: goes back through recordings on a web page',
                        default_type=MT_REC_VIEWER, default_name='RecordingViewer')
    p.add_argument('--http', type=int, default=8911, help='port for the web page (default 8911)')
    p.add_argument('--http-host', default='127.0.0.1',
                   help='address for the web page (default 127.0.0.1, this machine only)')
    args = parse_standard(p)

    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name, agent_mtype=args.type)
    apply_permanent(agent, args)
    recordings = Recordings(agent)
    try:
        server = ThreadingHTTPServer((args.http_host, args.http), handler(recordings))
    except OSError as exc:
        # exit 0: restarting would meet the same port, so runumm leaves it stopped
        print(f"[RECORDINGS] cannot open the web page on port {args.http}: {exc.strerror}. "
              f"Another may be using it: give this one --http with another port", flush=True)
        sys.exit(0)
    server.daemon_threads = True

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    host = 'localhost' if args.http_host in ('127.0.0.1', '0.0.0.0', '') else args.http_host
    url = f"http://{host}:{args.http}/"
    register_capability_handler(agent, capability(args.type, url))
    recordings.listen()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[RECORDINGS] {args.name} (mtype {args.type}): see them at {url}", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
