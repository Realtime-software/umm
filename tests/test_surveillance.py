"""runumm surveillance: which agents, what turning it on changes, and what it
says is wrong (umm_ctl, media/camera/surveillance.py)."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import umm_ctl
from media.camera import surveillance as S

ROOT = Path(__file__).resolve().parent.parent
GROUP = {'camera', 'camera-viewer', 'observer', 'camera-recorder', 'recording-files',
         'recording-viewer', 'camera-control', 'camera-alarm', 'camera-notify', 'speaker', 'notify'}


class SettingsTest(unittest.TestCase):

    def read(self, text=''):
        with tempfile.TemporaryDirectory() as d:
            local = Path(d) / 'umm.local.conf'
            local.write_text(text)
            with mock.patch.dict('os.environ', {'UMM_ROUTER': ''}):
                return umm_ctl.parse_config(ROOT / 'umm.conf', local)

    def ours(self, cfg):
        return {a.name for a in cfg.agents.values() if a.surveillance}

    def test_off_changes_nothing(self):
        for text in ('', '[surveillance]\non = no\n'):
            cfg = self.read(text)
            self.assertFalse(cfg.surveillance_on)
            self.assertEqual(self.ours(cfg), GROUP)
            self.assertTrue(cfg.agents['camera'].is_manual)
            self.assertNotIn('Camera,Start', cfg.agents['camera'].startup_messages)

    def test_on_it_starts_with_umm_and_turns_the_camera_on(self):
        cfg = self.read('[surveillance]\non = yes\n')
        self.assertLessEqual(GROUP, {a.name for a in cfg.get_auto()})
        self.assertEqual(cfg.agents['camera'].startup_messages[-2:],
                         ['Camera,Settings Char[codec] "h264"', 'Camera,Start'])
        self.assertTrue(cfg.agents['camera'].lines_to_send[-1].startswith('@to '))
        self.assertTrue(cfg.agents['video'].is_manual)

    def test_your_own_settings_are_kept(self):
        cfg = self.read('[surveillance]\non = yes\n[startup.camera]\n'
                        'Camera,Settings Char[codec] "jpeg"\nCamera,Start\n')
        self.assertEqual(cfg.agents['camera'].startup_messages,
                         ['Camera,Settings Char[codec] "jpeg"', 'Camera,Start'])

    def test_which_agents(self):
        self.assertEqual(self.ours(self.read('[surveillance]\nwithout = camera, Observer\n')),
                         GROUP - {'camera', 'observer'})
        self.assertEqual(self.ours(self.read('[surveillance]\nagents = camera RecordingFiles\n')),
                         {'camera', 'recording-files'})
        # a machine that uses another's router has only its camera
        self.assertEqual(self.ours(self.read('[settings]\nrouter = 192.0.2.7\n')), {'camera'})

    def test_a_name_that_is_no_agent(self):
        cfg = self.read('[surveillance]\nagents = camera telescope\non = yes\n')
        self.assertTrue(any('telescope' in i and i.startswith('ERROR') for i in cfg.validate()))


GOOD = {
    'cameras': {'a': {'number': 1, 'state': 'on', 'name': 'Camera', 'node': 'pi', 'note': '',
                      'settings': {'codec': 'h264', 'sound': True}, 'sound': {'state': 'on'}}},
    'observer': {'on': True, 'cameras': [{'camera': 1, 'state': 'live'}],
                 'watches': [{'cause': 'movement', 'camera': None, 'area': 'picture'},
                             {'cause': 'sound', 'camera': None, 'area': 'sound'}]},
    'recorder': {'cameras': [{'camera': 1, 'live': True, 'state': 'ready'}]},
    'files': [{'settings': {'folder': '~/umm/Recordings'}, 'recordings': 2, 'bytes': 3000000}],
    'controls': {'5516': {'state': 'RUNNING', 'settings': [
        {'name': 'camera', 'value': '1'}, {'name': 'cause', 'value': 'both'}]}}}


class ReportTest(unittest.TestCase):

    def said(self, change, **kw):
        got = copy.deepcopy(GOOD)
        change(got)
        rep = S.report(got, **kw)
        return rep['ok'], ' '.join(t for _, t in S.lines(rep))

    def test_all_well(self):
        ok, text = self.said(lambda g: None)
        self.assertTrue(ok)
        self.assertIn('Camera 1 (Camera on pi): on, watched, and recorded', text)

    def test_what_stops_it(self):
        cam = lambda g: g['cameras']['a']                              # noqa: E731
        control = lambda g, i: g['controls']['5516']['settings'][i]    # noqa: E731
        for change, words in (
                (lambda g: cam(g).update(state='off', note='no camera found.'), 'It is off: no camera found.'),
                (lambda g: cam(g)['settings'].update(codec='jpeg'), 'sends JPEG'),
                (lambda g: cam(g)['sound'].update(state='failed'), 'microphone is not working'),
                (lambda g: g['cameras'].update(b=cam(g)), '2 cameras have the number 1'),
                (lambda g: g['cameras'].clear(), 'No camera answers'),
                (lambda g: g.update(observer=None), 'Observer does not answer'),
                (lambda g: g['observer'].update(on=False), 'Observer is stopped'),
                (lambda g: g['observer'].update(cameras=[]), 'Observer is not receiving'),
                (lambda g: g.update(recorder=None), 'CameraRecorder does not answer'),
                (lambda g: g['recorder'].update(cameras=[]), 'CameraRecorder is not receiving'),
                (lambda g: g.update(files=[]), 'Nothing is keeping'),
                (lambda g: g['controls'].clear(), 'CameraControl does not answer'),
                (lambda g: control(g, 0).update(value='2'), 'No CameraControl is set to camera 1'),
                (lambda g: control(g, 1).update(value='off'), 'CameraControl is off'),
                (lambda g: g['observer'].update(watches=[]), 'cannot report')):
            ok, text = self.said(change)
            self.assertFalse(ok, words)
            self.assertIn(words, text)

    def test_what_does_not(self):
        ok, text = self.said(lambda g: g['cameras']['a']['settings'].update(sound=False))
        self.assertTrue(ok)
        self.assertIn('only movement', text)
        self.assertTrue(self.said(lambda g: g.update(files=[]), database=True)[0])

    def test_asked_again_it_lets_go_of_its_subscriptions(self):
        agent = mock.Mock()
        agent.register.side_effect = range(100)
        S.ask(agent, wait=0)
        self.assertEqual(agent.unregister.call_count, agent.register.call_count)


if __name__ == '__main__':
    unittest.main()
