"""UMM Player: its page, what it may read and write on Linux, what opens .ummv
files there, and the Mac's app."""
import base64
import http.client
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from media.camera import locked, player as P  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(os.path.realpath(t.name))
        day = self.dir / 'Recordings' / '2027-01-02'
        day.mkdir(parents=True)
        for name in ('camera-1 10-00-00 hand.mp4', 'camera-1 11-00-00 hand.ummv', '._camera-1.ummv', 'notes.txt'):
            (day / name).write_bytes(name.encode() * 10)
        self.day = day


class PlayerTest(Base):
    def setUp(self):
        super().setUp()
        self.me = P.Player([self.dir / 'Recordings'])
        srv = self.me.serve()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.port = srv.server_address[1]

    def ask(self, method, path, body=None, token=True, **headers):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        if token and method == 'POST':
            headers['X-UMM-Token'] = self.me.token
        c.request(method, path, body, {k.replace('_', '-'): v for k, v in headers.items()})
        r = c.getresponse()
        out = r.status, r.read()
        c.close()
        return out

    def do(self, **d):
        return json.loads(self.ask('POST', '/do', json.dumps(d))[1])

    def test_only_the_recordings_it_was_opened_with(self):
        files = self.do(what='ready')['files']
        self.assertEqual([f['name'] for f in files], ['camera-1 10-00-00 hand.mp4', 'camera-1 11-00-00 hand.ummv'])
        self.assertEqual(self.ask('GET', files[1]['url'])[1], (self.day / files[1]['name']).read_bytes())
        self.assertEqual(len(self.ask('GET', files[1]['url'] + '&first=5')[1]), 5)
        for path in ('/file/2', '/file/-1', '/file/x', '/../x', '/file/' + str(self.day / 'notes.txt')):
            self.assertEqual(self.ask('GET', f'{path}?token={self.me.token}')[0], 404, path)

    def test_only_for_its_own_page(self):
        self.assertIn(b'UMM Player', self.ask('GET', f'/?token={self.me.token}')[1])
        for path in ('/', '/?token=x', '/file/0'):
            self.assertEqual(self.ask('GET', path)[0], 403)
        self.assertEqual(self.ask('GET', f'/?token={self.me.token}', Host='elsewhere.example')[0], 403)
        self.assertEqual(self.ask('POST', '/do', '{"what":"ready"}', token=False)[0], 403)

    def test_saving_where_a_dialog_said(self):
        self.me.window = object()
        out = self.dir / 'out'
        out.mkdir()
        (out / 'a.mp4').write_bytes(b'there already')
        self.me.dialog = lambda kind, name='': [str(out)]
        to = self.do(what='where', names=['a.mp4', '../../a.mp4', 'b.mp4'])['to']
        for n, parts in zip(to, ((b'1', b'2'), (b'3',), (b'4',))):
            for i, part in enumerate(parts):
                self.assertEqual(self.do(what='write', to=n, data=base64.b64encode(part).decode(),
                                         first=i == 0, last=i == len(parts) - 1), {})
        self.assertEqual({f.name: f.read_bytes() for f in out.iterdir()},
                         {'a.mp4': b'there already', 'a 2.mp4': b'12', 'a 3.mp4': b'3', 'b.mp4': b'4'})
        self.assertIn('why', self.do(what='write', to=to[0], data='', first=True, last=True))    # once
        self.assertIn('why', self.do(what='write', to=99, data='', first=True, last=True))
        self.me.dialog = lambda kind, name='': []
        self.assertEqual(self.do(what='where', names=['a.mp4']), {})                             # Cancel


class AssociateTest(Base):
    def run_(self, cmd, **k):
        self.ran.append(cmd)
        return mock.Mock(stdout=self.default if 'query' in cmd else b'')

    def associate(self, folder, default=b''):
        self.ran, self.default = [], default
        with mock.patch.dict(os.environ, XDG_DATA_HOME=str(self.dir)), \
                mock.patch.object(P.shutil, 'which', lambda c: '/usr/bin/' + c):
            return P.associate(folder, run=self.run_)

    def umm(self, name):
        (self.dir / name / 'umm_manager').mkdir(parents=True)
        (self.dir / name / 'umm_manager' / 'player.png').touch()
        return self.dir / name

    def test_opens_ummv_files_once_set(self):
        a, b = self.umm('UMM 100% "A"'), self.umm('B')
        self.assertIn('.ummv', self.associate(a))
        self.assertIn(['xdg-mime', 'default', P.ENTRY, P.MIME], self.ran)
        app = (self.dir / 'applications' / P.ENTRY)
        self.assertIn('/UMM 100%% \\\\"A\\\\"/umm_manager/umm-manager" --player %F', app.read_text())
        self.assertIn('pattern="*.ummv"', (self.dir / 'mime/packages/umm-recording.xml').read_text())
        self.assertIsNone(self.associate(a))                   # nothing to do
        self.assertEqual(self.ran, [])
        self.assertIsNone(self.associate(b))                   # the first one's, while it is there
        (a / 'umm_manager' / 'player.png').unlink()
        self.assertIsNotNone(self.associate(b, b'other.desktop'))
        self.assertIn(str(b), app.read_text())
        self.assertNotIn(['xdg-mime', 'default', P.ENTRY, P.MIME], self.ran)     # someone's choice stays


APP = ROOT / 'UMM Player for Mac.app' / 'Contents'


@unittest.skipUnless(APP.is_dir(), 'the Mac app is not in this copy')
class MacAppTest(unittest.TestCase):
    APP = APP

    def test_it_has_this_page_and_opens_ummv_files(self):
        self.assertEqual((self.APP / 'Resources' / 'player.html').read_text(encoding='utf-8'), locked.opener(),
                         'run umm_manager/build_macos_app.sh')
        info = plistlib.loads((self.APP / 'Info.plist').read_bytes())
        kind = info['UTExportedTypeDeclarations'][0]
        self.assertEqual(kind['UTTypeTagSpecification']['public.filename-extension'], ['ummv'])
        ranks = {d['LSItemContentTypes'][0]: d['LSHandlerRank'] for d in info['CFBundleDocumentTypes']}
        self.assertEqual(ranks, {kind['UTTypeIdentifier']: 'Owner', 'public.mpeg-4': 'None', 'public.folder': 'None'})
        exe = self.APP / 'MacOS' / 'UMM Player'
        self.assertEqual(exe.read_bytes()[:4], bytes.fromhex('cafebabe'))        # universal
        self.assertNotIn(b'UMM_PLAYER_TEST', exe.read_bytes())
        if sys.platform != 'win32':
            self.assertTrue(os.access(exe, os.X_OK))
            self.assertTrue(os.access(ROOT / 'UMM Player for Linux and Pi', os.X_OK))

    @unittest.skipUnless(sys.platform == 'darwin', 'a Mac')
    def test_its_signature(self):
        self.assertEqual(subprocess.run(['codesign', '--verify', '--strict', str(self.APP.parent)],
                                        capture_output=True).returncode, 0)


if __name__ == '__main__':
    unittest.main()
