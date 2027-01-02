"""runumm surveillance: which agents, what turning it on changes, and what it
says is wrong (umm_ctl, media/camera/surveillance.py)."""
import contextlib
import copy
import io
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

import umm_ctl
from media.camera import surveillance as S

ROOT = Path(__file__).resolve().parent.parent
os.environ['UMM_RECORDING_KEY'] = os.path.join(tempfile.gettempdir(), 'umm-no-key.json')   # not the one in keys/
GROUP = {'camera', 'camera-viewer', 'observer', 'camera-recorder', 'recording-files',
         'recording-viewer', 'camera-control', 'camera-alarm', 'camera-notify', 'camera-down', 'speaker', 'notify'}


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

    CAMERA_2 = ('[agent.camera-2]\nmodule = media.camera.camera\ngroup = camera surveillance\n'
                'after = manual\nname = Camera-2\ntype = 5510\nseveral = {}\n')

    def test_two_cameras_here(self):
        """They share an mtype, being made to: that is no conflict."""
        on = '[surveillance]\non = yes\n'
        errors = lambda text: [i for i in self.read(on + text).validate()           # noqa: E731
                               if i.startswith('ERROR') and '5510' in i]
        self.assertEqual(errors(self.CAMERA_2.format('yes')), [])
        self.assertEqual(len(errors(self.CAMERA_2.format('no'))), 1)

    def command(self, text, words, rep=None):
        """Run a surveillance command on settings of its own, with nothing
        started or stopped: umm.local.conf after it, and what it would start."""
        with tempfile.TemporaryDirectory() as d:
            local = Path(d) / 'umm.local.conf'
            local.write_text(text)
            with mock.patch.dict('os.environ', {'UMM_ROUTER': ''}), \
                    mock.patch.object(umm_ctl, '_local_path', lambda cfg: local), \
                    mock.patch.object(umm_ctl, '_reload_settings'), \
                    mock.patch.object(umm_ctl, '_surveillance_stop') as stop, \
                    mock.patch.object(umm_ctl.ProcessManager, 'check_router', lambda pm: True), \
                    mock.patch.object(umm_ctl, '_surveillance_now', lambda *a: rep), \
                    mock.patch.object(umm_ctl, 'cmd_start') as start, \
                    contextlib.redirect_stdout(io.StringIO()):
                cfg = umm_ctl.parse_config(ROOT / 'umm.conf', local)
                code = umm_ctl.cmd_surveillance(cfg, words)
                after = umm_ctl.parse_config(ROOT / 'umm.conf', local)
            return (code, local.read_text(), after, [a.name for a in stop.call_args[0][2]] if stop.called else [],
                    start.call_args[1]['only'] if start.called else set())

    def ask(self, answer='', text='pressed', up=True, attached=True, router=''):
        """runumm surveillance ask, with a pretend umm_dialog: what it says,
        the Alerts it sent, and what it started."""
        from umm.modules import dialog as D
        sent = []

        class Agent:
            def __init__(self, **kw): self.on = None
            def connect(self): return True
            def disconnect(self): pass

            def register(self, mtype, subtype, callback): self.on = callback

            def send(self, mtype, subtype, tlvs):
                sent.append((mtype, subtype, [D._plain(t) for t in tlvs if t.type_id == D.TLV_STRING]))
                for b, w in (('Yes', 'pressed'), (answer, text)):      # another program's first
                    data = b''.join(t.encode() for t in D.answer_tlvs(D.Result(b, '', 0, w)))
                    self.on(mock.Mock(tdata=mock.Mock(value=data)))
        out = io.StringIO()
        with mock.patch.dict('os.environ', {'UMM_ROUTER': router}), mock.patch('umm.agent.UMMAgent', Agent), \
                mock.patch.object(umm_ctl, '_port_open', lambda *a: up), \
                mock.patch('media.camera.surveillance.running', lambda *a: [('umm_dialog', 25)] if attached else []), \
                mock.patch.object(umm_ctl.AgentDef, 'state', lambda a: {'state': 'stopped'}), \
                mock.patch.object(umm_ctl, 'DIALOG_WAIT', 0.1), \
                mock.patch.object(umm_ctl, 'cmd_start') as start, contextlib.redirect_stdout(out):
            cfg = umm_ctl.parse_config(ROOT / 'umm.conf', None)
            self.assertEqual(umm_ctl.cmd_surveillance(cfg, ['ask']), 0)
        return json.loads(out.getvalue().strip().splitlines()[-1]), sent, [c[0][1] for c in start.call_args_list]

    def test_asked_before_it_is_turned_off(self):
        said, sent, started = self.ask('Turn it off')
        self.assertEqual((said['answer'], started), ('off', ['dialog']))
        self.assertEqual(sent[0][:2], (25, 101))
        self.assertEqual(sent[0][2][2:4], ['Leave it on', 'Turn it off'])      # Return leaves it on
        self.assertEqual(self.ask('Leave it on')[0]['answer'], 'on')
        self.assertEqual(self.ask('', 'timed out')[0]['answer'], 'on')
        said = self.ask('', 'no screen here')[0]                  # the page asks instead
        self.assertEqual(said, {'answer': None, 'why': 'no screen here'})
        self.assertIsNone(self.ask('Turn it off', attached=False)[0]['answer'])
        self.assertIsNone(self.ask('Turn it off', up=False)[0]['answer'])
        said, sent, started = self.ask('Turn it off', router='192.0.2.1')     # joined to another's router
        self.assertEqual((said['answer'], sent, started), (None, [], []))

    def test_choose(self):
        some = sorted(GROUP - {'camera-alarm', 'speaker'})
        code, text, cfg, stopped, started = self.command('', ['choose', *some])
        self.assertEqual((code, stopped, started), (0, [], set()))        # it is off: only said
        self.assertRegex(text, r'without = (camera-alarm speaker|speaker camera-alarm)\n')
        self.assertFalse(cfg.surveillance_on)
        on = '[surveillance]\non = yes\nwithout = speaker\n'
        code, text, cfg, stopped, started = self.command(on, ['choose', *some, 'speaker'])
        self.assertEqual((code, stopped, started), (0, ['camera-alarm'], {'speaker'}))
        # one more than a joined machine usually has
        code, text, cfg, *_ = self.command('[settings]\nrouter = 192.0.2.7\n', ['choose', 'camera', 'speaker'])
        self.assertIn('agents = camera speaker', text)
        self.assertEqual(self.ours(cfg), {'camera', 'speaker'})
        self.assertEqual(self.command('', ['choose'])[0], 2)
        self.assertEqual(self.command('', ['choose', 'telescope'])[0], 2)

    def test_another_computer(self):
        on = '[surveillance]\non = yes\n'
        two = {'surveillance-bridge', 'other-down'}
        cfg = self.read(on + 'other = 192.0.2.9\n')
        self.assertEqual(self.ours(cfg), GROUP | two)
        self.assertLessEqual(two, {a.name for a in cfg.get_auto()})
        for needs in (True, False):
            with mock.patch.object(umm_ctl, '_lan_needs_terminal', lambda: needs):
                cfg = self.read(on + 'other = 192.0.2.9\n')
                self.assertEqual(cfg.agents['surveillance-bridge'].start_from, 'terminal' if needs else '')
        self.assertEqual(umm_ctl._bridge_target(cfg, cfg.agents['surveillance-bridge']), '192.0.2.9:5300')
        self.assertFalse([i for i in cfg.validate() if i.startswith('ERROR')])
        self.assertEqual(self.ours(self.read(on + 'agents = camera\nother = attic.local:5310\n')), {'camera'} | two)
        # not on one that is joined to another, nor with an address that is none
        self.assertEqual(self.ours(self.read('[settings]\nrouter = 192.0.2.7\n' + on + 'other = 192.0.2.9\n')), {'camera'})
        for bad in ('-x', 'a b', 'mini:0', 'mini:99999', 'http://mini'):
            cfg = self.read(on + f'other = {bad}\n')
            self.assertEqual(self.ours(cfg), GROUP, bad)
            self.assertTrue(any('other' in i for i in cfg.validate() if i.startswith('ERROR')), bad)

    def test_set_up_another_computer(self):
        on = '[surveillance]\non = yes\n'
        two = {'surveillance-bridge', 'other-down'}
        with mock.patch.object(umm_ctl, '_other_cameras', lambda cfg: {'cameras': [5], 'name': 'attic', 'itself': False}):
            code, text, cfg, stopped, started = self.command(on, ['other', '192.0.2.9'])
            self.assertEqual((code, stopped, started), (0, [], two))
            self.assertEqual(cfg.surveillance_other, '192.0.2.9')
            code, _, cfg, stopped, started = self.command(text, ['other', '192.0.2.10'])
            self.assertEqual((code, stopped, started), (0, ['surveillance-bridge'], two))
            code, last, cfg, stopped, started = self.command(text, ['other', 'off'])
            self.assertEqual((code, set(stopped), started, self.ours(cfg)), (0, two, set(), GROUP))
            self.assertNotIn('other', last)
            self.assertEqual(self.command('', ['other', '192.0.2.9'])[4], set())      # it is off: only said
            self.assertEqual(self.command('', ['other', 'a b'])[0], 2)
            self.assertEqual(self.command('[settings]\nrouter = 192.0.2.7\n', ['other', '192.0.2.9'])[0], 1)
        with mock.patch.object(umm_ctl, '_other_cameras', lambda cfg: {'cameras': [], 'name': '', 'itself': True}):
            self.assertEqual(self.command(on, ['other', '192.0.2.9'])[:2], (1, on))

    def test_the_report_on_another_computer(self):
        cfg = self.read('[surveillance]\non = yes\nother = attic\n')

        def report(link, there=(5, 6)):
            rep = {'ok': True, 'router': True, 'problems': [], 'recordings': None,
                   'cameras': [{'camera': 1, 'problems': [], 'notes': [], 'name': 'C', 'node': '', 'mode': 'itself',
                                'for': [], 'with': None, 'sound': False, 'recording': False}]}
            umm_ctl._other_seen.update(of=None)
            with mock.patch.object(umm_ctl, '_other_cameras', lambda c: {'cameras': list(there), 'name': 'attic'}):
                umm_ctl._other_report(cfg, rep, link)
            return rep
        up = {'sides': {'B': {'connected': True}}, 'down_since': None}
        rep = report(up)
        self.assertEqual((rep['ok'], rep['other']['cameras'], rep['problems']), (True, [5, 6], []))
        self.assertIn(('ok', 'The other computer (attic) answers, and its recordings are kept here too: cameras 5, 6'),
                      S.lines(rep))
        rep = report(up, (1, 5))
        self.assertFalse(rep['ok'])
        self.assertIn('has camera 1 too', rep['problems'][0])
        rep = report({'sides': {'B': {'connected': False, 'error': 'No route to host'}}, 'down_since': 1798000000})
        self.assertRegex(rep['problems'][0], r'has not answered since \d\d:\d\d: No route to host\. This one goes on')
        self.assertIn('SurveillanceBridge does not answer', report(None)['problems'][0])

    def test_the_others_cameras_that_can_be_watched(self):
        """Asked of the viewer, which is what shows them."""
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        said = [{'key': 1, 'name': 'Camera 1'}, {'key': 'o5', 'name': 'Camera 5 (on attic)', 'off': True},
                {'key': 'o6', 'name': 'Camera 6 (on attic)', 'off': False}, {'key': 'v1', 'name': 'Video 1'}]

        class Page(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200 if self.path == '/status' else 404)
                self.end_headers()
                self.wfile.write(json.dumps({'cameras': said}).encode())
        server = HTTPServer(('127.0.0.1', 0), Page)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f'http://127.0.0.1:{server.server_address[1]}/'
        self.assertEqual(umm_ctl._others_live(url), [
            {'key': 'o5', 'name': 'Camera 5 (on attic)', 'off': True},
            {'key': 'o6', 'name': 'Camera 6 (on attic)', 'off': False}])
        server.shutdown()
        server.server_close()
        self.assertEqual(umm_ctl._others_live(url), [])

    def test_a_control_for_each_camera(self):
        on = '[surveillance]\non = yes\n'
        rep = {'mtypes': [5526], 'cameras': [
            {'camera': 1, 'no_control': True}, {'camera': 2, 'no_control': True},
            {'camera': 3, 'no_control': False}, {'camera': 4, 'no_control': True}, {'camera': None, 'no_control': True}]}
        code, text, cfg, _, started = self.command(on, ['controls'], rep)
        self.assertEqual((code, started), (0, {'camera-control-2', 'camera-control-4'}))
        self.assertEqual({n: a.name for n, a in umm_ctl._controls(cfg).items()},
                         {1: 'camera-control', 2: 'camera-control-2', 4: 'camera-control-4'})
        types = [a.agent_type for a in umm_ctl._controls(cfg).values()]
        self.assertEqual(len(set(types)), 3)
        self.assertNotIn(5526, types)                    # one running already has it
        self.assertLessEqual({'camera-control-2'}, self.ours(cfg))
        # nothing more the second time, nor when it is off, nor on a machine
        # that is not the one that starts recordings
        self.assertEqual(self.command(text, ['controls'], rep)[1], text)
        for other in ('', on + 'without = camera-control\n', on + '[settings]\nrouter = 192.0.2.7\n'):
            self.assertEqual(self.command(other, ['controls'], rep)[1], other)
        # the agents are named one by one: it is named too
        code, text, cfg, *_ = self.command(on + 'agents = camera camera-control\n', ['controls'], rep)
        self.assertIn('camera-control-4', self.ours(cfg))

    ON = '[surveillance]\non = yes\n'

    @staticmethod
    def cams(**modes):
        """A report: c1='itself', c2=('with', 1), ..."""
        out = []
        for i, (k, v) in enumerate(modes.items()):
            mode, with_ = v if isinstance(v, tuple) else (v, None)
            cause = {'always': 'always', 'never': 'off'}.get(mode, 'both')
            n = int(k[1:])
            out.append({'camera': n, 'state': 'on', 'mode': mode, 'with': with_, 'control': 5516 + 10 * (n - 1),
                        'new': True, 'settings': {'camera': str(n), 'cause': cause, 'with': str(with_ or ''),
                                                  'after': '30'}})
        return {'cameras': out}

    def record(self, text, rep, *words):
        with mock.patch.object(umm_ctl, '_to_agents') as sent:
            code, text, cfg, *_ = self.command(text, ['record', *map(str, words)], rep)
        return code, text, cfg, (sent.call_args[0][1] if sent.called else [])

    def test_when_a_camera_is_recorded(self):
        three = {'mtypes': [], 'cameras': [{'camera': n, 'no_control': n > 1} for n in (1, 2, 3)]}
        text = self.command(self.ON, ['controls'], three)[1]
        rep = self.cams(c1='itself', c2='itself', c3='itself')
        code, text, cfg, sent = self.record(text, rep, 1, 'itself', 'also', 2, 3)
        self.assertEqual((code, cfg.cameras_unwatched), (0, [2, 3]))
        self.assertEqual(sent, [
            '5526,105 Char[name] "with" Char[value] "1"',
            '5536,105 Char[name] "with" Char[value] "1"',
            'Observer,Ignore Int[index] 2', 'Observer,Ignore Int[index] 3'])
        lines = cfg.agents['camera-control-2'].startup_messages
        self.assertEqual(len(lines), 4)                   # each setting once
        self.assertIn('5526,105 Char[name] "cause" Char[value] "both"', lines)
        self.assertEqual({n: a.name for n, a in umm_ctl._controls(cfg).items()},
                         {1: 'camera-control', 2: 'camera-control-2', 3: 'camera-control-3'})
        self.assertIn('Observer,Ignore Int[index] 3', cfg.agents['observer'].startup_messages)
        rep = self.cams(c1='itself', c2=('with', 1), c3=('with', 1))
        # what cannot be
        for words in ((1, 'with', 2), (2, 'with', 3), (2, 'itself', 'also', 1), (2, 'with', 2), (2, 'with', 9),
                      (4, 'always'), (1, 'itself', 'also', 1)):
            with self.subTest(words):
                self.assertEqual(self.record(text, rep, *words)[:2], (1, text))
        for words in ((2, 'sometimes'), (2, 'with'), ('two', 'always'), (2, 'always', 3), (2, 'always', 'also')):
            with self.subTest(words):
                self.assertEqual(self.record(text, rep, *words)[:2], (2, text))
        # 3 on its own again; the ones not said stay as they are
        code, text, cfg, sent = self.record(text, rep, 1, 'always', 'also', 2)
        self.assertEqual(cfg.cameras_unwatched, [2])      # 1 starts 2: it has to be watched
        self.assertEqual(sent, [
            '5516,105 Char[name] "cause" Char[value] "always"',
            '5536,105 Char[name] "with" Char[value] ""',
            'Observer,Ignore Int[index] 3 Bool[on] false'])
        rep = self.cams(c1='always', c2=('with', 1), c3='itself')
        code, text, cfg, sent = self.record(text, rep, 3, 'never')
        self.assertEqual(cfg.cameras_unwatched, [2, 3])
        code, text, cfg, sent = self.record(text, self.cams(c1='always', c2=('with', 1), c3='never'), 3, 'always', 'watched')
        self.assertEqual((cfg.cameras_unwatched, sent[0]), ([2], '5536,105 Char[name] "cause" Char[value] "always"'))
        code, text, cfg, sent = self.record(text, self.cams(c1='always', c2=('with', 1), c3='always'), 1, 'itself')
        self.assertEqual(sent, ['5516,105 Char[name] "cause" Char[value] "both"'])
        self.assertEqual(cfg.cameras_unwatched, [2])
        # how long it goes on
        code, text, cfg, sent = self.record(text, self.cams(c1='itself', c2=('with', 1), c3='always'), 1, 'itself', 'after', 60)
        self.assertEqual((code, sent), (0, ['5516,105 Char[name] "after" Char[value] "60"']))
        self.assertIn('5516,105 Char[name] "after" Char[value] "60"', cfg.agents['camera-control'].startup_messages)
        for words in ((1, 'always', 'after', 5), (1, 'itself', 'after'), (1, 'itself', 'after', 'dark')):
            with self.subTest(words):
                self.assertEqual(self.record(text, rep, *words)[:2], (2, text))
        # a machine that only has a camera is not where it is done
        joined = self.ON + '[settings]\nrouter = 192.0.2.7\n'
        self.assertEqual(self.record(joined, rep, 1, 'always')[:2], (1, joined))

    def test_the_cameras_there_should_be(self):
        rep = {'mtypes': [], 'cameras': [{'camera': 1, 'new': True}, {'camera': 7, 'new': False}, {'camera': 3, 'new': True}]}
        with mock.patch.object(umm_ctl, '_to_agents') as sent:
            _, text, cfg, *_ = self.command(self.ON, ['controls'], rep)
            self.assertEqual(sent.call_args[0][1], ['Observer,Expect Int[index] 1', 'Observer,Expect Int[index] 3'])
            self.assertEqual(cfg.cameras_expected, [1, 3])
            self.assertIn('Observer,Expect Int[index] 3', cfg.agents['observer'].startup_messages)
            self.assertIn('Observer,Listen Int[trigger] 60 Int[countdown] 2', cfg.agents['observer'].startup_messages)
            _, text, cfg, *_ = self.command(text, ['forget', '3'])
            self.assertEqual(sent.call_args[0][1], ['Observer,Expect Int[index] 3 Bool[on] false'])
            self.assertEqual(cfg.cameras_expected, [1])
        self.assertTrue(any('camera numbers' in i for i in self.read('[surveillance]\ncameras = one\n').validate()))

    def test_what_has_to_be_installed(self):
        said = []
        cfg = self.read('[settings]\npython = python3\n')
        gap = mock.Mock()
        gap.need.purpose = 'cameras (runumm setup camera)'
        gap.need.kind = 'setup'
        for web, gaps, missing in ((True, [], []), (False, [gap], ['the web console and the camera viewer', 'cameras']),
                                   (True, [gap], ['cameras'])):
            with mock.patch.object(umm_ctl, '_has_module', return_value=web), \
                    mock.patch.object(umm_ctl, '_find_gaps', return_value=gaps), \
                    mock.patch.object(umm_ctl, 'print_json', said.append):
                code = umm_ctl._surveillance_setup(cfg, ['check'], True)
            self.assertEqual((code, said[-1]['missing']), (1 if missing else 0, missing))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(umm_ctl._surveillance_setup(cfg, ['wrong']), 2)

    def test_linux_system_packages(self):
        cfg = self.read('[settings]\npython = python3\n')
        camera, speech = mock.Mock(), mock.Mock()
        camera.need.kind, camera.need.name = 'setup', 'camera'
        speech.need.kind, speech.need.package_for = 'program', lambda inst: 'espeak-ng'
        from umm.tools import needs
        import umm_manager
        apt = mock.Mock(sudo=True)
        apt.name = 'apt'

        def go(gaps, web, window, venv=False, webkit=False, system='linux', video=True, h264=None):
            with mock.patch.object(umm_ctl.sys, 'platform', system), \
                    mock.patch.object(needs, 'installer', return_value=apt), \
                    mock.patch.object(umm_ctl, 'UMM_ROOT', Path('/nowhere')), \
                    mock.patch.object(umm_ctl, '_whisper_venv_python', return_value=Path('/nowhere/python')), \
                    mock.patch.object(umm_ctl, '_needs_venv_support', return_value=not venv), \
                    mock.patch.object(umm_manager, 'has_display', return_value=True), \
                    mock.patch.object(umm_manager, 'load_prefs', return_value={}), \
                    mock.patch.object(needs, 'has_window_video', return_value=video), \
                    mock.patch.object(needs, 'h264_works', return_value=h264), \
                    mock.patch.object(umm_manager, 'has_webkit', return_value=webkit):
                return umm_ctl._surveillance_packages(cfg, gaps, web, window)
        self.assertEqual(go([camera, speech], True, False), ['python3-venv', 'espeak-ng'])
        self.assertEqual(go([camera, speech], True, True, venv=True)[0], 'espeak-ng')
        self.assertIn('gir1.2-webkit2-4.1', go([], False, True, venv=True))
        self.assertEqual(go([camera], True, True, venv=True, webkit=True), [])
        self.assertEqual(go([camera, speech], True, True, system='darwin'), [])
        # Ubuntu: a window, that plays no H.264
        self.assertEqual(go([], False, False, venv=True, webkit=True, video=False),
                         ['gstreamer1.0-libav', 'gstreamer1.0-plugins-bad'])
        self.assertEqual(go([], False, False, venv=True, video=False), [])         # only a browser
        self.assertEqual(len(go([], False, False, venv=True, video=False, h264=False)), 2)   # which could not either

    def test_whether_the_window_plays_video(self):
        from umm.tools.needs import has_window_video
        with tempfile.TemporaryDirectory() as d:
            lib = Path(d, 'usr/lib/aarch64-linux-gnu/gstreamer-1.0')
            lib.mkdir(parents=True)
            (lib / 'libgstvideoparsersbad.so').touch()
            self.assertFalse(has_window_video(d, lambda: True))
            (lib / 'libgstlibav.so').touch()
            self.assertTrue(has_window_video(d, lambda: True))
            self.assertTrue(has_window_video(d, lambda: None))           # neither could be asked
            self.assertFalse(has_window_video(d, lambda: False))         # Fedora's fake library

    def test_which_libraries_decode_h264(self):
        from umm.tools.needs import h264_works

        def works(cisco=None, ffmpeg=None):
            libs = {}
            if cisco is not None:
                libs['openh264'] = SimpleNamespace(WelsCreateDecoder=lambda p: 0 if cisco else 3,
                                                   WelsDestroyDecoder=lambda p: None)
            if ffmpeg is not None:
                libs['avcodec'] = SimpleNamespace(avcodec_find_decoder_by_name=mock.Mock(return_value=ffmpeg or None))
            return h264_works(lambda n: n if n in libs else None, libs.__getitem__)
        self.assertEqual([works(), works(cisco=False), works(cisco=False, ffmpeg=0), works(cisco=True, ffmpeg=0),
                          works(cisco=False, ffmpeg=99), works(ffmpeg=99)], [None, False, False, True, True, True])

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


class AddTest(unittest.TestCase):
    """runumm surveillance add and remove, with nothing running."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.local = Path(d.name) / 'umm.local.conf'
        self.first = '[surveillance]\non = yes\ncameras = 1\n\n# mine\n[agent.extra]\nmodule = umm.modules.timer\ntype = 5999\nafter = manual\n'
        self.local.write_text(self.first)
        self.cams = [{'camera': 1, 'name': 'Camera', 'node': 'here', 'state': 'on', 'device': 'default',
                      'devices': ['Cam A'], 'mode': 'itself', 'with': None, 'problems': []}]
        for p in (mock.patch.dict('os.environ', {'UMM_ROUTER': ''}),
                  mock.patch.object(umm_ctl, '_surveillance_now', lambda cfg, agent=None: {
                      'router': True, 'node': 'here', 'problems': [], 'cameras': self.cams + self.on(cfg)}),
                  mock.patch.object(umm_ctl, '_reload_settings'), mock.patch.object(umm_ctl, 'cmd_start'),
                  mock.patch.object(umm_ctl, '_surveillance_stop'), mock.patch.object(umm_ctl, '_to_agents')):
            p.start()
            self.addCleanup(p.stop)

    def on(self, cfg):
        return [{'camera': int(a.name[7:]), 'name': a.display_name, 'node': 'here', 'state': 'on', 'new': True,
                 'device': 'x', 'devices': [], 'mode': None, 'with': None, 'no_control': True, 'problems': []}
                for a in cfg.agents.values() if a.name.startswith('camera-') and a.name[7:].isdigit()]

    def run_(self, *words):
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf', self.local)
        with contextlib.redirect_stdout(io.StringIO()) as o, contextlib.redirect_stderr(o):
            return umm_ctl.cmd_surveillance(cfg, list(words)), o.getvalue()

    def test_add_then_remove(self):
        from umm.tools.send import parse_message
        name = 'Cam "50%" \u00ae 2'
        self.assertEqual(self.run_('add', name)[0], 0)
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf', self.local)
        a = cfg.agents['camera-2']
        self.assertTrue(a.surveillance and a.several)
        self.assertEqual((a.agent_type, a.copy_of), (5510, 'camera'))
        line = next(m for m in a.startup_messages if 'Char[device]' in m)
        self.assertIn(name.encode(), [bytes(t.value).rstrip(b'\0') for t in parse_message(line)[2]])
        self.assertIn(2, umm_ctl._controls(cfg))
        self.assertEqual(cfg.cameras_expected, [1, 2])
        self.assertEqual(self.run_('remove', '2')[0], 0)
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf', self.local)
        self.assertEqual(self.local.read_text().split(), self.first.split())
        self.assertNotIn(2, umm_ctl._controls(cfg))

    def test_what_is_refused(self):
        self.cams[0]['device'] = 'front-door'
        for words in (('add',), ('add', 'Front-door'), ('add', 'rtsp://admin:secret@x/1'), ('remove', '9'), ('remove', '1')):
            code, said = self.run_(*words)
            self.assertNotEqual(code, 0, words)
            self.assertNotIn('secret', said)
        self.assertEqual(self.local.read_text(), self.first)

    def test_the_first_camera_goes_and_comes_back(self):
        for how, chosen, left in (('1', '', 'without = camera'), ('first', '', 'without = camera'),
                                  ('1', 'agents = observer camera\n', 'agents = observer'),
                                  ('1', 'without = speaker\n', 'without = speaker camera')):
            with self.subTest(how=how, chosen=chosen):
                first = self.first.replace('cameras = 1\n', 'cameras = 1\n' + chosen) + '\n[startup.camera]\nCamera,Settings Int[fps] 7\n'
                self.local.write_text(first)
                self.cams[0]['first'] = True
                code, said = self.run_('remove', how)
                self.assertEqual(code, 0, said)
                self.assertIn('the only camera', said)
                cfg = umm_ctl.parse_config(ROOT / 'umm.conf', self.local)
                self.assertFalse(cfg.agents['camera'].surveillance)
                self.assertEqual(cfg.cameras_expected, [])
                self.assertIn(left + '\n', self.local.read_text())
                self.assertIn('Int[fps] 7', self.local.read_text())          # kept for its return
                self.assertEqual([x['device'] for x in umm_ctl._cameras_to_add(cfg, []) if not x['network']], ['default'])
                self.cams[0]['new'] = True
                code, said = self.run_('add', 'default')
                self.assertEqual(code, 0, said)
                cfg = umm_ctl.parse_config(ROOT / 'umm.conf', self.local)
                self.assertTrue(cfg.agents['camera'].surveillance)
                self.assertEqual(cfg.cameras_expected, [1])
                self.assertEqual(sorted(self.local.read_text().split()), sorted(first.split()))

    def test_the_only_one_of_a_computer_that_only_sends(self):
        """One that uses the main computer's router has nothing but its camera."""
        self.cams[0]['first'] = True
        with mock.patch.object(umm_ctl, 'router_here', lambda cfg: False):
            code, said = self.run_('remove', '1')
        self.assertEqual(code, 1)
        self.assertIn('turn it off instead', said)
        self.assertEqual(self.local.read_text(), self.first)

    def test_which_can_be_added(self):
        cfg = umm_ctl.parse_config(ROOT / 'umm.conf', self.local)
        cam = {**self.cams[0], 'node': umm_ctl.node_name(cfg), 'devices': ['Cam A', 'Capture screen 0']}
        net = ({'shed': SimpleNamespace(name='Shed')}, [])
        with mock.patch('media.camera.network.load', lambda *a: net):
            may = lambda c: [x['device'] for x in umm_ctl._cameras_to_add(cfg, [c])]    # noqa: E731
            self.assertEqual(may(cam), ['Shed'])                            # the default is the only one
            self.assertEqual(may({**cam, 'device': 'Shed'}), ['Cam A'])
            self.assertEqual(may({**cam, 'devices': ['Cam A', 'Cam B']}), ['Shed', 'Cam A', 'Cam B'])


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
                (lambda g: cam(g)['sound'].update(state='failed', missing=True), 'No microphone is connected: plug it in'),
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
                (lambda g: g['observer'].update(watches=[]), 'does not watch it for anything')):
            ok, text = self.said(change)
            self.assertFalse(ok, words)
            self.assertIn(words, text)

    def two(self, **first):
        """Camera 2 is recorded with camera 1, and not watched."""
        got = copy.deepcopy(GOOD)
        got['cameras']['b'] = {**copy.deepcopy(got['cameras']['a']), 'number': 2}
        for who in ('observer', 'recorder'):
            got[who]['cameras'].append({**got[who]['cameras'][0], 'camera': 2})
        got['observer']['ignored'] = [2]
        got['controls']['5526'] = {'state': 'RUNNING', 'settings': [
            {'name': n, 'value': v} for n, v in (('camera', '2'), ('cause', 'both'), ('with', '1'))]}
        got['cameras']['a'].update(first)
        return got

    def test_recorded_with_another(self):
        rep = S.report(self.two())
        self.assertTrue(rep['ok'])
        one, two = rep['cameras']
        self.assertEqual((one['mode'], one['also'], one['watched']), ('itself', [2], True))
        self.assertEqual((two['mode'], two['with'], two['also'], two['watched']), ('with', 1, [], False))
        self.assertIn('happens on camera 1', S.lines(rep)[1][1])
        two = S.report(self.two(state='off'))['cameras'][1]
        self.assertIn('camera 1, which is not working', two['problems'][0])
        got = self.two()
        got['observer']['ignored'] = [1, 2]
        self.assertIn('does not watch camera 1', S.report(got)['cameras'][1]['problems'][0])

    def test_always_and_never(self):
        for cause, mode, words in (('always', 'always', 'always recorded'), ('off', 'never', 'not recorded')):
            got = copy.deepcopy(GOOD)
            got['controls']['5516']['settings'][1]['value'] = cause
            got['observer']['ignored'] = [1]
            rep = S.report(got)
            self.assertEqual((rep['ok'], rep['cameras'][0]['mode']), (True, mode))
            self.assertIn(words, S.lines(rep)[0][1])

    def test_one_that_should_be_there(self):
        rep = S.report(copy.deepcopy(GOOD), expected=[1, 2])
        self.assertEqual([(c['camera'], c['state'], len(c['problems'])) for c in rep['cameras']],
                         [(1, 'on', 0), (2, 'missing', 1)])
        self.assertFalse(rep['ok'])
        self.assertTrue(S.report(copy.deepcopy(GOOD), on=False, expected=[1, 2])['ok'])

    def test_watched_for_less_than_it_is_recorded_for(self):
        got = copy.deepcopy(GOOD)
        got['observer']['watches'][0]['camera'] = 4       # movement: another camera's only
        rep = S.report(got)
        self.assertTrue(rep['ok'])
        self.assertEqual(rep['cameras'][0]['for'], ['sound'])
        got['cameras']['a']['settings']['sound'] = False
        self.assertIn('only for sound', S.report(got)['cameras'][0]['problems'][0])

    def test_watched_for_sound_only(self):
        got = copy.deepcopy(GOOD)
        self.assertEqual((S.report(got)['cameras'][0]['for'], S.report(got)['cameras'][0]['notes']), (['movement', 'sound'], []))
        got['observer']['skipped'] = [{'camera': 1, 'cause': 'movement'}]
        rep = S.report(got)
        self.assertEqual((rep['ok'], rep['cameras'][0]['for'], rep['cameras'][0]['notes']), (True, ['sound'], []))
        self.assertIn('recorded when there is a sound', S.lines(rep)[0][1])

    def test_a_camera_without_a_control_is_marked(self):
        got = copy.deepcopy(GOOD)
        self.assertFalse(S.report(got)['cameras'][0]['no_control'])
        got['controls']['5516']['settings'][0]['value'] = '2'
        self.assertTrue(S.report(got)['cameras'][0]['no_control'])
        got['controls'].clear()                        # none answers: not known
        self.assertFalse(S.report(got)['cameras'][0]['no_control'])

    def test_where_its_settings_are(self):
        """The camera's own agent and its own CameraControl, for the tabs."""
        got = copy.deepcopy(GOOD)
        got['cameras']['a']['id'] = 12
        got['controls']['5516']['mtype'] = 5516
        got['controls']['5526'] = {'state': 'START', 'mtype': 5526, 'settings': [{'name': 'camera', 'value': '2'}]}
        (cam,) = S.report(got)['cameras']
        self.assertEqual((cam['id'], cam['control']), (12, 5516))
        got['controls']['5516']['settings'][0]['value'] = '3'
        self.assertIsNone(S.report(got)['cameras'][0]['control'])

    def test_the_consoles_address(self):
        cfg = mock.Mock(gui_host='all', gui_port=8765)
        with mock.patch.object(umm_ctl, '_port_open', return_value=True):
            self.assertEqual(umm_ctl._console_page(cfg), 'http://localhost:8765/')
            cfg.gui_host = '192.0.2.4'
            self.assertEqual(umm_ctl._console_page(cfg), 'http://192.0.2.4:8765/')
        with mock.patch.object(umm_ctl, '_port_open', return_value=False):
            self.assertIsNone(umm_ctl._console_page(cfg))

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

    def test_asked_on_the_service_channel(self):
        """What does not answer there is from before it listened: the app bus."""
        from umm.core.messages import UMMMsg
        agent, on, sent = mock.Mock(), {}, []

        def register(mtype, subtype, callback, channel):
            on[mtype, subtype, channel] = callback

        def send(mtype, subtype, tlvs, channel):
            sent.append((mtype, channel))
            new = mtype in (S.MT_OBSERVER, S.MT_CAMERA)
            for who in (1, 2) if mtype == S.MT_CAMERA else (1,):
                if channel == 1 or (new and who == 1):       # camera 2 is an older one
                    m = UMMMsg(mtype=mtype)
                    m.origin.id = who
                    on[mtype, subtype + 1, channel](m)
        agent.register.side_effect, agent.send.side_effect = register, send
        with mock.patch.multiple(S, CAMERA_STATE=S.CAMERA_STATUS + 1, OBS_STATE=S.OBS_STATUS + 1,
                                 REC_STATE=S.REC_STATUS + 1, FILES_STATE=S.FILES_STATUS + 1, ENC_STATE=S.ENC_STATUS + 1):
            got = S.ask(agent, wait=0, there=[S.MT_CAMERA, S.MT_CAMERA, S.MT_OBSERVER, S.MT_RECORDER, 4, None])
        self.assertEqual({mt for mt, ch in sent if ch == 8}, {mt for mt, ch in sent})
        self.assertEqual([mt for mt, ch in sent if ch == 1], [S.MT_CAMERA, S.MT_RECORDER])
        self.assertEqual((len(got['cameras']), got['recorder'], got['encryption']), (2, {}, None))


if __name__ == '__main__':
    unittest.main()
