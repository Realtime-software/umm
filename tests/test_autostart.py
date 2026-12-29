"""Surveillance that starts by itself and keeps the computer awake
(umm/tools/autostart.py, runumm surveillance autostart / resume / keep)."""
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import umm_ctl                                                             # noqa: E402
from umm.tools import autostart as A                                       # noqa: E402

FOLDER = Path('/Users/me/My "50%" $UMM')


class FilesTest(unittest.TestCase):
    """What is written for each system, on any of them."""

    def test_mac(self):
        p = plistlib.loads(A.login_text(FOLDER, 'umm.conf', 'OPEN', 'darwin'))
        self.assertTrue(p['RunAtLoad'])
        self.assertEqual(p['ProgramArguments'][-1], str(FOLDER / A.APP))
        self.assertNotIn(str(FOLDER), p['ProgramArguments'][2])     # not part of the script

    def test_windows(self):
        text = A.login_text(FOLDER, 'umm.conf', 'OPEN', 'win32').decode()
        self.assertIn('50%%', text)
        self.assertIn('at-login"\r\n', text)
        self.assertEqual(text.count('\n'), text.count('\r\n'))

    def test_linux(self):
        text = A.login_text(FOLDER, '/x/umm.conf', 'RESTRICTED', 'linux').decode()
        self.assertIn('ExecStart="/Users/me/My \\"50%%\\" $$UMM/runumm" --config "/x/umm.conf" surveillance resume\n', text)
        self.assertIn('WorkingDirectory=/Users/me/My "50%%" $UMM\n', text)
        self.assertIn('Environment=UMM_RESTRICTED_MODE=RESTRICTED\n', text)


@unittest.skipUnless(os.name == 'posix', 'HOME')
class OnOffTest(unittest.TestCase):

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.folder = Path(d.name) / 'UMM'
        (self.folder / A.APP).mkdir(parents=True)
        for p in (mock.patch.dict('os.environ', {'HOME': d.name}),
                  mock.patch.object(A.sys, 'platform', 'darwin'),
                  mock.patch.object(A, 'obstacles', lambda: ['x'])):
            p.start()
            self.addCleanup(p.stop)
        A._state['at'] = 0.0

    def test_on_and_off(self):
        self.assertEqual(A.state(self.folder), {'on': False, 'other': None, 'obstacles': []})
        A.turn_on(self.folder, 'umm.conf', 'OPEN')
        self.assertEqual(A.state(self.folder), {'on': True, 'other': None, 'obstacles': ['x']})
        self.assertEqual(A.state(Path('/other'))['other'], str(self.folder))
        A.turn_off()
        A.turn_off()
        self.assertFalse(A.login_file().exists())
        self.assertFalse(A.state(self.folder)['on'])

    def test_the_mode_is_kept_right(self):
        A.keep_right(self.folder, 'umm.conf', 'OPEN')
        self.assertFalse(A.is_on(self.folder))                 # it turns nothing on
        A.turn_on(self.folder, 'umm.conf', 'OPEN')
        A.keep_right(self.folder, 'umm.conf', 'RESTRICTED')
        self.assertEqual(A._note()['mode'], 'RESTRICTED')

    def test_the_mark_login_leaves(self):
        self.assertIsNone(A.take_mark(self.folder))
        A.turn_on(self.folder, 'umm.conf', 'OPEN')
        A._mark_path().touch()
        self.assertIsNone(A.take_mark(Path('/other')))         # another folder's
        self.assertEqual(A.take_mark(self.folder)['mode'], 'OPEN')
        self.assertIsNone(A.take_mark(self.folder))            # once
        A._mark_path().touch()
        os.utime(A._mark_path(), (time.time() - 9999,) * 2)
        self.assertIsNone(A.take_mark(self.folder))            # left from long ago


@unittest.skipIf(sys.platform == 'win32', 'processes')
class AwakeTest(unittest.TestCase):

    def test_held_and_released(self):
        a = A.Awake()
        by, held = a.hold(), None
        self.assertEqual(len(by), len(a.held))
        held = list(a.held)
        self.assertTrue(all(p.poll() is None for p in held))
        a.release()
        self.assertTrue(all(p.poll() is not None for p in held))
        if sys.platform == 'darwin':
            self.assertEqual(by, ['caffeinate'])

    @unittest.skipUnless(sys.platform == 'darwin', 'caffeinate')
    def test_it_ends_with_the_program(self):
        """However that ends."""
        code = ('import sys,time; from umm.tools import autostart as A\n'
                'a=A.Awake(); a.hold(); print(a.held[0].pid, flush=True); time.sleep(60)')
        p = subprocess.Popen([sys.executable, '-c', code], cwd=str(ROOT), stdout=subprocess.PIPE)
        pid = int(p.stdout.readline())
        os.kill(pid, 0)
        p.kill()
        p.wait()
        p.stdout.close()
        for _ in range(50):
            if subprocess.run(['ps', '-p', str(pid)], stdout=subprocess.DEVNULL).returncode:
                return
            time.sleep(0.1)
        self.fail('caffeinate goes on')


class KeeperTest(unittest.TestCase):

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        self.local = self.dir / 'umm.local.conf'
        self.running = False
        for p in (mock.patch.dict('os.environ', {'UMM_ROUTER': ''}),
                  mock.patch.object(umm_ctl, '_local_path', lambda cfg: self.local),
                  mock.patch.object(umm_ctl.AgentDef, 'status', lambda a: 'running' if self.running else 'stopped'),
                  mock.patch.object(umm_ctl.time, 'sleep', self.sleep),
                  mock.patch.object(umm_ctl, '_tell_back', lambda *a: self.told.append(a[1])),
                  mock.patch('builtins.print')):
            p.start()
            self.addCleanup(p.stop)
        self.sleeps, self.told, self.calls, self.then = 0, [], [], {}

    def sleep(self, s):
        self.sleeps += 1
        if self.sleeps > 60:
            raise RuntimeError('it goes on for ever')
        self.then.get(self.sleeps, lambda: None)()

    def cfg(self, text):
        self.local.write_text(text)
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf', self.local)
        cfg.pid_dir = self.dir
        again = umm_ctl._read_again

        def read(c):
            new = again(c)
            new.pid_dir = self.dir
            return new
        p = mock.patch.object(umm_ctl, '_read_again', read)
        p.start()
        self.addCleanup(p.stop)
        return cfg

    def start(self, argv, **kw):
        self.calls.append((argv, kw['env'].get('UMM_KEEPER')))
        self.running = True
        return 0

    def keep(self, cfg, resume):
        awake = mock.Mock()
        awake.hold.return_value = ['test']
        with mock.patch.object(A, 'Awake', lambda: awake), mock.patch.object(A, 'keep_right'), \
                mock.patch.object(umm_ctl.subprocess, 'call', self.start):
            self.assertEqual(umm_ctl._surveillance_keep(cfg, resume), 0)
        awake.release.assert_called_once()

    def test_ends_when_umm_is_stopped(self):
        self.running = True
        self.then = {3: lambda: setattr(self, 'running', False)}
        self.keep(self.cfg('[surveillance]\non = yes\n'), False)
        self.assertEqual(self.calls, [])                       # it is not started again
        self.assertFalse((self.dir / 'surveillance-keep.json').exists())

    def test_ends_when_turned_off(self):
        self.running = True
        self.then = {2: lambda: self.local.write_text('[surveillance]\non = no\n# changed\n')}
        self.keep(self.cfg('[surveillance]\non = yes\n'), False)
        self.assertLess(self.sleeps, 5)

    def test_after_a_power_cut(self):
        cfg = self.cfg('[surveillance]\non = yes\n')
        (self.dir / 'surveillance-keep.json').write_text(json.dumps({'state': 'on', 'at': 1000.0}))
        self.then = {3: lambda: setattr(self, 'running', False)}
        self.keep(cfg, True)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0][-2:], ['surveillance', 'start'])
        self.assertEqual(self.calls[0][1], '1')
        self.assertEqual(self.told, [1000.0])

    def test_one_that_joins_waits_for_the_main_computer(self):
        cfg = self.cfg('[settings]\nrouter = 192.0.2.7\n[surveillance]\non = yes\n')
        answers = iter([False, False, True])
        with mock.patch.object(umm_ctl, '_port_open', lambda *a, **k: next(answers)):
            self.then = {2: lambda: self.assertEqual(self.calls, []),
                         5: lambda: setattr(self, 'running', False)}
            self.keep(cfg, True)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.told, [])

    def test_a_new_camera_is_set_up_once_if_no_window_does(self):
        cfg, cams, asked = self.cfg('[surveillance]\non = yes\n'), [], set()
        call = mock.Mock(return_value=0)
        with mock.patch.object(umm_ctl, '_surveillance_now', lambda c: {'cameras': cams}), \
                mock.patch.object(umm_ctl.subprocess, 'call', call):
            cams[:] = [{'camera': 1, 'state': 'on', 'no_control': False, 'new': False},
                       {'camera': 2, 'state': 'on', 'no_control': True, 'new': True},
                       {'camera': 3, 'state': 'missing', 'no_control': True}]
            seen = umm_ctl._new_cameras(cfg, set(), asked)
            self.assertEqual((seen, call.call_count), ({2}, 0))          # the window may do it
            seen = umm_ctl._new_cameras(cfg, seen, asked)
            self.assertEqual(call.call_args[0][0][-2:], ['surveillance', 'controls'])
            umm_ctl._new_cameras(cfg, umm_ctl._new_cameras(cfg, seen, asked), asked)
            self.assertEqual(call.call_count, 1)                         # once
            joined = self.cfg('[settings]\nrouter = 192.0.2.7\n[surveillance]\non = yes\nagents = camera\n')
            self.assertEqual(umm_ctl._new_cameras(joined, {2}, set()), set())
            self.assertEqual(call.call_count, 1)

    def test_off_nothing_is_started(self):
        self.keep(self.cfg('[surveillance]\non = no\n'), True)
        self.assertEqual(self.calls, [])

    def test_only_one(self):
        cfg = self.cfg('[surveillance]\non = yes\n')
        first = umm_ctl._keeper_lock(cfg)
        self.assertIsNotNone(first)
        self.assertIsNone(umm_ctl._keeper_lock(cfg, wait=0))
        first.close()
        umm_ctl._keeper_lock(cfg, wait=0).close()


@unittest.skipIf(sys.platform == 'win32', 'no groups there')
class CameraGroupsTest(unittest.TestCase):
    def test_who_may_use_the_camera_with_nobody_logged_in(self):
        from umm.tools import autostart
        members = {'video': ['ann'], 'audio': []}

        def group(name):
            return mock.Mock(gr_mem=members[name], gr_gid=1)
        with mock.patch('grp.getgrnam', group), mock.patch('pwd.getpwnam', return_value=mock.Mock(pw_gid=1000)):
            with mock.patch.object(Path, 'glob', return_value=iter(['/dev/video0'])):
                self.assertEqual(autostart._camera_groups('ann'), ['audio'])
            with mock.patch.object(Path, 'glob', return_value=iter(['/dev/video0'])):
                self.assertEqual(autostart._camera_groups('bob'), ['video', 'audio'])
            with mock.patch.object(Path, 'glob', return_value=iter([])):
                self.assertEqual(autostart._camera_groups('bob'), [])


if __name__ == '__main__':
    unittest.main()
