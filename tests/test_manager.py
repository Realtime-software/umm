"""
The UMM Manager's server (umm_manager.py, design stage 2).

    python3 -m unittest tests.test_manager -v

- Only this machine's own address, with the token, may use the API: a wrong
  or missing token, a foreign Host (DNS rebinding) or a foreign Origin is
  refused.
- Status is runumm --json status; actions run runumm and report its output;
  only known agents and groups may be named, never options; agents that run
  in a terminal are not started from here; one action at a time.
- The log can be followed for one agent.
"""

import http.client
import io
from contextlib import redirect_stdout
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import umm_manager  # noqa: E402

CONF = """
[settings]
port = 59997
log_dir = {d}/logs

[agent.router]
module = umm.router
after  = manual
group  = core

[agent.lister]
module     = umm.modules.parser
after      = manual
foreground = true
group      = tools

[agent.sleeper]
module = {d}/sleep.sh
binary = true
after  = manual
group  = tools

[agent.needy]
module = {d}/sleep.sh
binary = true
after  = manual
needs  = program:umm-no-such-program=umm-no-such-package

[startup.lights]
Relay,RelayRequest Msg{{2000,103}} Msg{{5100,101 Int[index] 0 Bool true}}

[stop.lights]
5100,101 Int[index] 0 Bool false
"""


from umm.tools.needs import Installer               # noqa: E402
APT = Installer('apt', ['apt-get', 'install', '-y'], sudo=True)     # as on Ubuntu


class ManagerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = Path(tempfile.mkdtemp(prefix='ummmgr'))
        (cls.d / 'logs').mkdir()
        (cls.d / 'umm.conf').write_text(CONF.format(d=cls.d))
        sh = cls.d / 'sleep.sh'
        sh.write_text('#!/bin/sh\nsleep 30\n')
        sh.chmod(0o755)
        log = cls.d / 'logs' / 'umm_test.log'
        log.write_text('2026-12-03 10:00:00  [sleeper       ]  hello\n'
                       '2026-12-03 10:00:01  [router        ]  other\n')
        (cls.d / 'logs' / 'current').write_text(str(log))
        os.environ['UMM_MANAGER_PREFS'] = str(cls.d / 'prefs.json')     # not the user's
        cls.srv, cls.token = umm_manager.make_server(ROOT, config=str(cls.d / 'umm.conf'))
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        os.environ.pop('UMM_MANAGER_PREFS', None)
        shutil.rmtree(cls.d, ignore_errors=True)

    def req(self, method, path, body=None, token=True, host=None, origin=None):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=60)
        h = {'Host': host or f'127.0.0.1:{self.port}'}
        if token:
            h['X-UMM-Token'] = self.token if token is True else token
        if origin:
            h['Origin'] = origin
        data = None
        if body is not None:
            data = json.dumps(body)
            h['Content-Type'] = 'application/json'
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        try:
            return r.status, json.loads(raw)
        except ValueError:
            return r.status, raw

    def test_page_is_served(self):
        code, body = self.req('GET', '/', token=False)
        self.assertEqual(code, 200)
        self.assertIn(b'UMM Manager', body)
        # the agents' panels are on its Agents page now, not a link away
        self.assertIn(b'id="pframe"', body)
        self.assertNotIn(b'data-web="/agents"', body)
        st = self.req('GET', '/api/status')[1]
        self.assertEqual(st['gui_host'], 'localhost')

    def test_head_answers_for_the_page(self):
        # Ubuntu opens the address with gio, which asks with HEAD first
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=60)
        c.request('HEAD', '/#token=x', headers={'Host': f'127.0.0.1:{self.port}'})
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        self.assertTrue(r.getheader('Content-Type').startswith('text/html'))
        self.assertGreater(int(r.getheader('Content-Length')), 0)
        self.assertEqual(r.read(), b'')
        c.close()
        for path, host, want in (('/api/status', None, 404), ('/', 'evil.example', 403)):
            c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=60)
            c.request('HEAD', path, headers={'Host': f'{host or "127.0.0.1"}:{self.port}'})
            r = c.getresponse()
            self.assertEqual((path, r.status), (path, want))
            self.assertEqual(r.read(), b'')
            c.close()

    def test_linux_opens_a_web_browser_not_the_html_app(self):
        from unittest import mock

        def run_says(name):
            return mock.patch.object(umm_manager.subprocess, 'run', return_value=mock.Mock(stdout=name + '\n'))
        have = lambda *names: (lambda b: f'/usr/bin/{b}' if b in names else None)
        # the desktop's default browser, by its desktop entry
        with run_says('firefox_firefox.desktop'):
            self.assertEqual(umm_manager.linux_browser(have('gtk-launch', 'chromium')),
                             ['gtk-launch', 'firefox_firefox.desktop'])
        # no default named (a fresh Ubuntu): the first browser found, never xdg-open
        with run_says(''):
            self.assertEqual(umm_manager.linux_browser(have('xdg-open', 'gio', 'chromium')),
                             ['chromium'])
            self.assertIsNone(umm_manager.linux_browser(have('xdg-open', 'gio')))
        with mock.patch.object(umm_manager.subprocess, 'run', side_effect=OSError):
            self.assertEqual(umm_manager.linux_browser(have('firefox')), ['firefox'])

    def test_api_needs_the_token(self):
        self.assertEqual(self.req('GET', '/api/status', token=False)[0], 403)
        self.assertEqual(self.req('GET', '/api/status', token='guess')[0], 403)
        self.assertEqual(self.req('POST', '/api/run', {'action': 'start'}, token=False)[0], 403)

    def test_foreign_host_and_origin_are_refused(self):
        self.assertEqual(self.req('GET', '/', host=f'evil.example:{self.port}')[0], 403)
        self.assertEqual(self.req('GET', '/api/status', host=f'evil.example:{self.port}')[0], 403)
        self.assertEqual(self.req('GET', '/api/status', origin='http://evil.example')[0], 403)
        self.assertEqual(self.req('GET', '/api/status',
                                  origin=f'http://localhost:{self.port}')[0], 200)

    def test_status(self):
        code, st = self.req('GET', '/api/status')
        self.assertEqual(code, 200)
        self.assertEqual({a['name'] for a in st['agents']}, {'router', 'lister', 'sleeper', 'needy'})
        self.assertFalse(st['router']['running'])
        self.assertTrue(next(a for a in st['agents'] if a['name'] == 'lister')['foreground'])

    def test_router_check(self):
        import socket
        code, d = self.req('POST', '/api/router-check', {'host': '127.0.0.1', 'port': '5300'})
        self.assertEqual((code, d), (200, {'here': True, 'answers': False}))
        code, d = self.req('POST', '/api/router-check', {'host': 'no-such-host.invalid', 'port': 5300})
        self.assertEqual((code, d), (200, {'here': False, 'answers': False}))
        self.assertEqual(self.req('POST', '/api/router-check', {'host': 'x', 'port': 'y'})[0], 400)

    def test_windows_and_closing_one(self):
        class Win:
            gone = False

            def destroy(self):
                self.gone = True
        w, path = Win(), '/agents?embed=1&agent=timer&mtype=2'
        umm_manager.WEB_WINDOWS[path] = w
        self.addCleanup(umm_manager.WEB_WINDOWS.pop, path, None)
        self.assertEqual(self.req('GET', '/api/windows'), (200, {'open': [path]}))
        self.assertEqual(self.req('POST', '/api/close-web', {'path': path}), (200, {'closed': True}))
        self.assertTrue(w.gone)
        self.assertEqual(self.req('GET', '/api/windows'), (200, {'open': []}))
        self.assertEqual(self.req('POST', '/api/close-web', {'path': path}), (200, {'closed': False}))

    def test_the_window_lets_a_file_be_saved(self):
        import types
        from unittest import mock
        lib = types.ModuleType('webview')
        lib.settings = {'ALLOW_DOWNLOADS': False}
        with mock.patch.dict(sys.modules, {'webview': lib}), mock.patch.object(sys, 'platform', 'linux'):
            umm_manager.window_downloads()
            self.assertTrue(lib.settings['ALLOW_DOWNLOADS'])
            del lib.settings                       # an older window library has none
            umm_manager.window_downloads()

    def test_a_page_that_ends_is_loaded_again_but_not_for_ever(self):
        ended = []
        self.assertEqual([umm_manager.may_reload(ended, t) for t in (0, 5, 10, 15, 80)],
                         [True, True, True, False, True])

    def test_the_open_windows_for_the_agents_menu(self):
        calls = []

        class Win:
            def restore(self):
                calls.append('restore')

            def show(self):
                calls.append('show')
        a = '/agents?embed=1&agent='
        paths = ['', a + 'timer&mtype=2&node=pi', a + 'timer&mtype=2&node=mac', a + 'Camera%202']
        for p in paths:
            umm_manager.WEB_WINDOWS[p] = Win()
            self.addCleanup(umm_manager.WEB_WINDOWS.pop, p, None)
        self.assertEqual([label for _, label in umm_manager.web_window_list()],
                         ['Camera 2', 'timer (mac)', 'timer (pi)', 'UMM Console'])
        self.assertTrue(umm_manager.bring_forward(paths[1]))
        self.assertEqual(calls, ['restore', 'show'])
        self.assertFalse(umm_manager.bring_forward(a + 'closed'))

    def test_message_only_group(self):
        # a group of messages only is in the status, for its card, and may be started
        st = self.req('GET', '/api/status')[1]
        g = next(g for g in st['groups'] if g['name'] == 'lights')
        self.assertEqual((g['agents'], g['startup_messages'], g['stop_messages']), ([], 1, 2))
        self.assertIsNone(self.srv.RequestHandlerClass.runumm.check('start', 'lights'))
        self.assertIsNone(self.srv.RequestHandlerClass.runumm.check('stop', 'lights'))
        # the page makes a card of it, with both buttons
        page = self.req('GET', '/', token=False)[1]
        self.assertIn(b'function msgCard', page)

    def test_only_known_targets_and_no_terminal_agents(self):
        code, d = self.req('POST', '/api/run', {'action': 'start', 'target': '--debug'})
        self.assertEqual(code, 400)
        self.assertIn('no agent or group', d['error'])
        self.assertEqual(self.req('POST', '/api/run', {'action': 'rm'})[0], 400)
        code, d = self.req('POST', '/api/run', {'action': 'start', 'target': 'lister'})
        self.assertEqual(code, 400)
        self.assertIn('runs in a terminal', d['error'])

    def wait_job(self):
        end = time.time() + 60
        while time.time() < end:
            job = self.req('GET', '/api/job')[1]['job']
            if not job['running']:
                return job
            time.sleep(0.2)
        self.fail('job never ended')

    def test_start_and_stop_an_agent(self):
        code, d = self.req('POST', '/api/run', {'action': 'start', 'target': 'sleeper'})
        self.assertEqual(code, 200, d)
        # one action at a time
        self.assertEqual(self.req('POST', '/api/run', {'action': 'stop',
                                                       'target': 'sleeper'})[0], 409)
        job = self.wait_job()
        self.assertEqual(job['code'], 0, job)
        self.assertTrue(any('started' in l for l in job['lines']), job['lines'])
        st = self.req('GET', '/api/status')[1]
        self.assertEqual(next(a for a in st['agents'] if a['name'] == 'sleeper')['state'],
                         'running')
        self.req('POST', '/api/run', {'action': 'stop', 'target': 'sleeper'})
        self.assertEqual(self.wait_job()['code'], 0)
        st = self.req('GET', '/api/status')[1]
        self.assertEqual(next(a for a in st['agents'] if a['name'] == 'sleeper')['state'],
                         'stopped')

    def test_log_for_one_agent(self):
        code, d = self.req('GET', '/api/log?agent=sleeper&lines=50')
        self.assertEqual(code, 200)
        self.assertTrue(d['lines'])
        self.assertTrue(all('[sleeper' in l for l in d['lines']), d['lines'])
        self.assertEqual(self.req('GET', '/api/log?agent=nobody')[0], 400)

    # ── agents that run in a terminal ────────────────────────────────────────

    def test_terminal_only_for_terminal_agents(self):
        code, d = self.req('POST', '/api/terminal', {'target': 'sleeper'})
        self.assertEqual(code, 400)
        self.assertIn('background', d['error'])
        self.assertEqual(self.req('POST', '/api/terminal', {'target': 'nobody'})[0], 400)
        self.assertEqual(self.req('POST', '/api/terminal', {'target': 'tools'})[0], 400)
        self.assertEqual(self.req('POST', '/api/terminal', {'target': 'lister'},
                                  token=False)[0], 403)

    def test_needs_says_what_is_missing(self):
        code, d = self.req('GET', '/api/needs?target=needy')
        self.assertEqual(code, 200, d)
        self.assertEqual([m['package'] for m in d['missing']], ['umm-no-such-package'])
        self.assertEqual(d['missing'][0]['agents'], ['needy'])
        self.assertEqual(d['auto_install'], 'ask')
        code, d = self.req('GET', '/api/needs?target=sleeper')
        self.assertEqual(d['missing'], [])
        self.assertEqual(self.req('GET', '/api/needs?target=nobody')[0], 400)

    def test_setup_finishes_in_a_terminal(self):
        # Set up everything as a job has nobody to type sudo's password: the
        # job says so, and the same setup can run again in a terminal
        rn = self.runumm_here()
        launched = []
        r = rn.terminal('', system='darwin', setup='setup-all',
                        launch=lambda argv, **kw: launched.append(argv))
        self.assertEqual(r['command'], './runumm setup all')
        self.assertIn(' setup all\n', Path(launched[0][3]).read_text())
        with self.assertRaises(ValueError):
            rn.terminal('', system='darwin', setup='rm', launch=lambda argv, **kw: None)
        job = {'lines': [], 'running': True, 'code': None, 'sudo': False}
        rn._run_job(job, [sys.executable, '-c', "print('[ERR]  sudo needs a password, and there is nobody')"])
        self.assertTrue(job['sudo'])
        job = {'lines': [], 'running': True, 'code': None, 'sudo': False}
        rn._run_job(job, [sys.executable, '-c', "print('fine')"])
        self.assertFalse(job['sudo'])

    def test_install_job_and_terminal(self):
        rn = self.runumm_here()
        self.assertIsNone(rn.check('install', 'needy'))
        self.assertIn('no agent', rn.check('install', 'nobody'))
        launched = []
        r = rn.terminal('needy', system='darwin', install=True,
                        launch=lambda argv, **kw: launched.append(argv))
        self.assertEqual(r['command'], './runumm needs needy --install')
        text = Path(launched[0][3]).read_text()
        self.assertIn(' needs needy --install\n', text)
        self.assertIn('Start in the UMM Manager', text)

    def runumm_here(self, python=sys.executable):
        """A Runumm that knows the test's agents, writing its scripts in the
        test folder."""
        rn = umm_manager.Runumm(ROOT, sys.executable, str(self.d / 'umm.conf'))
        rn.status()
        rn._status_at = time.time() + 3600      # keep that status
        rn.folder, rn.python = self.d, python
        return rn

    def test_terminal_script_and_launch(self):
        rn = self.runumm_here('/usr/bin/python3')
        launched = []
        os.environ['UMM_RESTRICTED_MODE'] = "OPEN"
        try:
            r = rn.terminal('lister', system='darwin',
                            launch=lambda argv, **kw: launched.append((argv, kw)))
        finally:
            del os.environ['UMM_RESTRICTED_MODE']
        self.assertTrue(r['opened'])
        self.assertEqual(r['command'], './runumm start lister')
        argv, kw = launched[0]
        self.assertEqual(argv[:3], ['open', '-a', 'Terminal'])
        script = Path(argv[3])
        self.assertEqual(script, self.d / '.pids' / 'terminal-lister.command')
        text = script.read_text()
        self.assertIn(f"cd {self.d}", text)
        self.assertIn("export UMM_RESTRICTED_MODE=OPEN", text)
        self.assertIn("--config", text)
        self.assertIn(" start lister\n", text)
        self.assertIn("read _", text)
        self.assertTrue(os.access(script, os.X_OK))

    def test_terminal_with_options(self):
        """Options for one start go after '--', each quoted: the shell runs none of them."""
        rn = self.runumm_here('/usr/bin/python3')
        launched = []
        r = rn.terminal('lister', system='darwin', launch=lambda argv, **kw: launched.append(argv),
                        options='--project "my dir/tank.conf" --channel 1; rm -rf ~')
        self.assertEqual(r['command'], "./runumm start lister -- --project 'my dir/tank.conf' "
                                       "--channel '1;' rm -rf '~'")
        text = Path(launched[0][3]).read_text()
        self.assertIn(' needs needy --install\n', text)
        self.assertIn('Start in the UMM Manager', text)

    def runumm_here(self, python=sys.executable):
        """A Runumm that knows the test's agents, writing its scripts in the
        test folder."""
        rn = umm_manager.Runumm(ROOT, sys.executable, str(self.d / 'umm.conf'))
        rn.status()
        rn._status_at = time.time() + 3600      # keep that status
        rn.folder, rn.python = self.d, python
        return rn

    def test_terminal_script_and_launch(self):
        rn = self.runumm_here('/usr/bin/python3')
        launched = []
        os.environ['UMM_RESTRICTED_MODE'] = "OPEN"
        try:
            r = rn.terminal('lister', system='darwin',
                            launch=lambda argv, **kw: launched.append((argv, kw)))
        finally:
            del os.environ['UMM_RESTRICTED_MODE']
        self.assertTrue(r['opened'])
        self.assertEqual(r['command'], './runumm start lister')
        argv, kw = launched[0]
        self.assertEqual(argv[:3], ['open', '-a', 'Terminal'])
        script = Path(argv[3])
        self.assertEqual(script, self.d / '.pids' / 'terminal-lister.command')
        text = script.read_text()
        self.assertIn(f"cd {self.d}", text)
        self.assertIn("export UMM_RESTRICTED_MODE=OPEN", text)
        self.assertIn("--config", text)
        self.assertIn(" start lister\n", text)
        self.assertIn("read _", text)
        self.assertTrue(os.access(script, os.X_OK))

    def test_terminal_with_options(self):
        """Options for one start go after '--', each quoted: the shell runs none of them."""
        rn = self.runumm_here('/usr/bin/python3')
        launched = []
        r = rn.terminal('lister', system='darwin', launch=lambda argv, **kw: launched.append(argv),
                        options='--project "my dir/tank.conf" --channel 1; rm -rf ~')
        self.assertEqual(r['command'], "./runumm start lister -- --project 'my dir/tank.conf' "
                                       "--channel '1;' rm -rf '~'")
        text = Path(launched[0][3]).read_text()
        self.assertIn(" start lister -- --project 'my dir/tank.conf' --channel '1;' rm -rf '~'\n", text)
        self.assertIn("has stopped", text)            # still the agent's own finish line
        # typographic quotes count as plain ones; a quote left open is refused
        self.assertEqual(umm_manager.agent_options('--project \u201ca b.conf\u201d'),
                         ['--project', 'a b.conf'])
        with self.assertRaises(ValueError):
            rn.terminal('lister', system='darwin', launch=lambda *a, **k: None, options='--x "open')
        with self.assertRaises(ValueError):
            umm_manager.agent_options('--name a&b', 'win32')
        self.assertEqual(umm_manager.agent_options('  '), [])

    def test_agent_help(self):
        rn = self.runumm_here()
        with self.assertRaises(ValueError):
            rn.agent_help('nobody')

    def test_windows_script(self):
        rn = self.runumm_here('C:\\Python\\python.exe')
        launched = []
        r = rn.terminal('lister', system='win32', launch=lambda argv, **kw: launched.append(argv))
        self.assertEqual(r['command'], 'runumm.cmd start lister')
        text = (self.d / '.pids' / 'terminal-lister.cmd').read_text()
        self.assertIn('cd /d', text)
        self.assertIn('start lister', text)
        self.assertIn('/k', launched[0])

    def test_terminal_commands(self):
        sh = Path('/u/.pids/terminal-parser.sh')
        has = lambda *names: (lambda n: n if n in names else None)
        argv = umm_manager.terminal_argv
        self.assertIsNone(argv('linux', sh, 'UMM parser', env={}, which=has('xterm')))
        x = {'DISPLAY': ':0'}
        self.assertEqual(argv('linux', sh, 'UMM parser', env=x, which=has('gnome-terminal', 'xterm')),
                         ['gnome-terminal', '--title', 'UMM parser', '--', 'sh', str(sh)])
        self.assertEqual(argv('linux', sh, 'UMM parser', env=x, which=has('lxterminal')),
                         ['lxterminal', '--title', 'UMM parser', '-e', f'sh {sh}'])
        self.assertEqual(argv('linux', sh, 'T', env={'WAYLAND_DISPLAY': 'w', 'TERMINAL': 'foot'},
                              which=has('foot', 'xterm')), ['foot', '-e', 'sh', str(sh)])
        self.assertIsNone(argv('linux', sh, 'T', env=x, which=has()))
        # Fedora Workstation has only Ptyxis
        self.assertEqual(argv('linux', sh, 'T', env={'WAYLAND_DISPLAY': 'w'}, which=has('ptyxis')),
                         ['ptyxis', '--new-window', '-x', f'sh {sh}'])
        self.assertEqual(argv('win32', sh, 'UMM parser', which=has('wt'))[:2], ['wt', 'new-tab'])
        self.assertEqual(argv('win32', sh, 'UMM parser', which=has())[:4],
                         ['cmd', '/c', 'start', 'UMM parser'])

    def test_no_desktop_gives_the_command(self):
        rn = self.runumm_here()
        old = {k: os.environ.pop(k) for k in ('DISPLAY', 'WAYLAND_DISPLAY') if k in os.environ}
        try:
            r = rn.terminal('lister', system='linux', launch=lambda *a, **k: self.fail('launched'))
        finally:
            os.environ.update(old)
        self.assertFalse(r['opened'])
        self.assertEqual(r['command'], './runumm start lister')

    def test_foreground_agent_has_a_pid_file(self):
        """runumm start of a terminal agent notes its pid (exec keeps it), so
        status shows it running and runumm stop stops it."""
        import subprocess
        conf = self.d / 'fg.conf'
        conf.write_text(CONF.format(d=self.d) + f"""
[agent.waiter]
module     = {self.d}/sleep.sh
binary     = true
after      = manual
foreground = true
""")
        cmd = [sys.executable, str(ROOT / 'umm_ctl.py'), '--config', str(conf)]
        p = subprocess.Popen(cmd + ['start', 'waiter'], cwd=str(ROOT), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            end, st = time.time() + 20, None
            while time.time() < end:
                st = json.loads(subprocess.run(cmd + ['--json', 'status'], cwd=str(ROOT),
                                               capture_output=True, text=True).stdout)
                w = next(a for a in st['agents'] if a['name'] == 'waiter')
                if w['state'] == 'running':
                    break
                time.sleep(0.3)
            self.assertEqual(w['state'], 'running', w)
            self.assertEqual(w['pid'], p.pid)          # exec kept the pid
            subprocess.run(cmd + ['stop', 'waiter'], cwd=str(ROOT), capture_output=True)
            p.wait(timeout=15)
            st = json.loads(subprocess.run(cmd + ['--json', 'status'], cwd=str(ROOT),
                                           capture_output=True, text=True).stdout)
            self.assertEqual(next(a for a in st['agents'] if a['name'] == 'waiter')['state'],
                             'stopped')
        finally:
            if p.poll() is None:
                p.kill()

    # ── stage 3: setup, the window, launchers ────────────────────────────────

    def test_setup_jobs(self):
        rn = self.runumm_here()
        seen = []
        rn._run_job = lambda job, argv: (seen.append(argv), job.update(running=False))
        rn.run('setup')
        self.assertEqual(seen[-1][-2:], ['setup', '--defaults'])
        rn.run('setup-all')
        self.assertEqual(seen[-1][-2:], ['setup', 'all'])
        rn.run('install-window')
        self.assertEqual(seen[-1][2:4], ['--install-window', '--folder'])
        with self.assertRaises(ValueError):
            rn.run('setup', 'router')
        self.assertEqual(self.req('POST', '/api/run', {'action': 'setup', 'target': 'x'})[0], 400)

    def test_setup_check_and_manager_info(self):
        code, d = self.req('GET', '/api/setup')
        self.assertEqual(code, 200)
        self.assertTrue(any('Python packages' in l for l in d['lines']), d['lines'])
        code, m = self.req('GET', '/api/manager')
        self.assertEqual(code, 200)
        self.assertFalse(m['window'])
        for k in ('webview', 'display', 'system', 'window_python'):
            self.assertIn(k, m)
        self.assertEqual(self.req('GET', '/api/setup', token=False)[0], 403)

    def test_console_python(self):
        d = self.d / 'pyw'
        d.mkdir(exist_ok=True)
        (d / 'pythonw.exe').write_text('')
        self.assertEqual(umm_manager.console_python(str(d / 'pythonw.exe')), str(d / 'pythonw.exe'))
        (d / 'python.exe').write_text('')
        self.assertEqual(umm_manager.console_python(str(d / 'pythonw.exe')), str(d / 'python.exe'))
        self.assertEqual(umm_manager.console_python('/usr/bin/python3'), '/usr/bin/python3')

    def test_desktop_entry(self):
        old = os.environ.get('XDG_DATA_HOME')
        os.environ['XDG_DATA_HOME'] = str(self.d / 'xdg')
        try:
            import contextlib, io
            with contextlib.redirect_stdout(io.StringIO()):
                umm_manager.install_desktop(Path('/opt/my umm'))
            text = (self.d / 'xdg' / 'applications' / 'umm-manager.desktop').read_text()
        finally:
            if old is None:
                del os.environ['XDG_DATA_HOME']
            else:
                os.environ['XDG_DATA_HOME'] = old
        self.assertIn('Exec="/opt/my umm/umm_manager/umm-manager"', text)
        self.assertIn('Path=/opt/my umm', text)
        self.assertIn('Terminal=false', text)

    def test_runumm_manager_opens_this_systems_launcher(self):
        import argparse
        from unittest import mock
        import umm_ctl

        def run(words, platform, env=None, rc=None):
            calls = []
            def execv(prog, argv):
                calls.append(('exec', argv))
                raise SystemExit(0)
            class P:
                def __init__(self, argv, **kw): calls.append(('spawn', argv, kw))
                def wait(self, t):
                    if rc is None:
                        raise subprocess.TimeoutExpired('x', t)
                    return rc
            args = argparse.Namespace(command=words[0], config='umm.conf')
            got = None
            with mock.patch.object(sys, 'argv', ['umm_ctl.py', *words]), \
                    mock.patch.object(umm_ctl.sys, 'platform', platform), \
                    mock.patch.object(umm_ctl, 'UMM_ROOT', self.d), \
                    mock.patch.dict(os.environ, env or {}, clear=True), \
                    mock.patch.object(umm_ctl.os, 'execv', execv), \
                    mock.patch.object(umm_ctl.subprocess, 'Popen', P), \
                    mock.patch('sys.stdout'), mock.patch('sys.stderr'):
                try:
                    got = umm_ctl.cmd_manager(args)
                except SystemExit:
                    pass
            return got, calls[0]

        import subprocess
        script = str(self.d / 'umm_manager' / 'umm-manager')
        self.assertEqual(run(['manager'], 'darwin')[1], ('exec', ['/bin/sh', script]))
        self.assertEqual(run(['umm-manager', '--no-browser', '--port', '8790'], 'linux',
                             env={'DISPLAY': ':0'})[1],
                         ('exec', ['/bin/sh', script, '--no-browser', '--port', '8790']))
        self.assertEqual(run(['manager'], 'linux')[1][0], 'exec')          # no screen: here
        got, call = run(['manager'], 'linux', env={'DISPLAY': ':0'})
        self.assertEqual((got, call[0], call[1]), (0, 'spawn', ['/bin/sh', script]))
        self.assertTrue(call[2]['start_new_session'])
        self.assertEqual(run(['manager'], 'linux', env={'DISPLAY': ':0'}, rc=3)[0], 1)
        # Windows' branch: pathlib cannot make a Windows path here, so the text
        src = (ROOT / 'umm_ctl.py').read_text(encoding='utf-8')
        self.assertIn("UMM_ROOT / 'UMM Manager for Windows.cmd'", src)
        self.assertTrue((ROOT / 'UMM Manager for Windows.cmd').is_file())

    def test_older_desktop_entry_is_refreshed(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {'XDG_DATA_HOME': str(self.d / 'xdg2')}):
            path = umm_manager.desktop_entry_path()
            here, other = Path('/opt/my umm'), Path('/opt/other')
            self.assertFalse(umm_manager.refresh_desktop(here))      # none: none is made
            self.assertFalse(path.exists())
            path.parent.mkdir(parents=True)
            path.write_text('[Desktop Entry]\nExec="/opt/my umm/umm-manager"\n')
            self.assertFalse(umm_manager.refresh_desktop(other))     # another folder's
            self.assertTrue(umm_manager.refresh_desktop(here))
            self.assertIn('Exec="/opt/my umm/umm_manager/umm-manager"', path.read_text())
            self.assertFalse(umm_manager.refresh_desktop(here))      # already done

    def test_window_install_on_windows_runs_python(self):
        rn = self.runumm_here('C:/py/python.exe')
        try:
            rn.terminal('', system='win32', window=True, launch=lambda argv, **kw: None)
        except (OSError, AttributeError):
            pass                                  # opening it needs Windows itself
        text = (self.d / '.pids' / 'terminal-window.cmd').read_text()
        self.assertIn('C:/py/python.exe', text)
        self.assertIn('umm_manager.py', text)
        self.assertIn('--install-window', text)

    def test_one_manager_per_folder(self):
        f = self.d / 'one'
        f.mkdir(exist_ok=True)
        self.assertIsNone(umm_manager.running_manager(f))
        note = umm_manager.note_manager(f, self.port, self.token)
        self.assertEqual(oct(note.stat().st_mode & 0o777), '0o600')
        self.assertEqual(umm_manager.running_manager(f),
                         f"http://127.0.0.1:{self.port}/#token={self.token}")
        umm_manager.note_manager(f, self.port, 'stale')          # a Manager long gone
        self.assertIsNone(umm_manager.running_manager(f))

    @unittest.skipIf(sys.platform == 'win32', 'sh and SIGTERM')
    def test_an_older_manager_makes_way(self):
        import subprocess
        f = self.d / 'older'
        f.mkdir(exist_ok=True)
        # a stand-in for a Manager running older code: answers /api/job
        srv, token = umm_manager.make_server(ROOT, config=str(self.d / 'umm.conf'))
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        sleeper = subprocess.Popen(['sleep', '30'])
        try:
            note = umm_manager.note_manager(f, port, token)
            d = json.loads(note.read_text())
            self.assertFalse(umm_manager.end_older_manager(f))          # same code: kept
            d.update(pid=sleeper.pid, code='older')
            note.write_text(json.dumps(d))
            srv_down = threading.Timer(0.5, srv.shutdown)               # it goes when killed
            srv_down.start()
            self.assertTrue(umm_manager.end_older_manager(f, wait=5))
            self.assertIsNotNone(sleeper.wait(timeout=5))               # it was sent SIGTERM
        finally:
            sleeper.kill()
            srv.server_close()

    @unittest.skipIf(sys.platform == 'win32', 'the shell launchers')
    def test_launcher_prefers_the_folders_venv(self):
        import subprocess
        f = self.d / 'launch'
        (f / '.venv' / 'bin').mkdir(parents=True, exist_ok=True)
        (f / 'umm_manager').mkdir()
        shutil.copy(ROOT / 'umm_manager' / 'umm-manager', f / 'umm_manager' / 'umm-manager')
        (f / 'umm_manager.py').write_text('import sys; print("RAN", *sys.argv[1:])\n')
        vpy = f / '.venv' / 'bin' / 'python3'
        vpy.write_text(f'#!/bin/sh\necho VENV\nexec "{sys.executable}" "$@"\n')
        vpy.chmod(0o755)
        out = subprocess.run(['sh', str(f / 'umm_manager' / 'umm-manager'), '--browser'], capture_output=True,
                             text=True, timeout=30).stdout
        self.assertIn('VENV', out)
        self.assertIn('RAN --browser', out)
        vpy.unlink()                                  # no .venv: python3 from PATH
        out = subprocess.run(['sh', str(f / 'umm_manager' / 'umm-manager')], capture_output=True,
                             text=True, timeout=30).stdout
        self.assertNotIn('VENV', out)
        self.assertIn('RAN', out)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS only')
    def test_launcher_opens_the_app_from_a_terminal(self):
        import pty
        import subprocess
        f = self.d / 'a folder'
        (f / '.venv' / 'bin').mkdir(parents=True)
        (f / 'UMM Manager for Mac.app').mkdir()
        (f / 'bin').mkdir()
        (f / 'umm_manager').mkdir()
        shutil.copy(ROOT / 'umm_manager' / 'umm-manager', f / 'umm_manager' / 'umm-manager')
        (f / 'umm_manager.py').write_text('import sys; print("RAN", *sys.argv[1:])\n')
        vpy = f / '.venv' / 'bin' / 'python3'
        vpy.write_text('#!/bin/sh\ncase "$*" in *webview*) exit ${NO_WEBVIEW:-0};; esac\n'
                       f'exec "{sys.executable}" "$@"\n')
        vpy.chmod(0o755)
        opener = f / 'bin' / 'open'                   # stands in for macOS's
        opener.write_text('#!/bin/sh\nfor a in "$@"; do echo "OPEN<$a>"; done\nexit ${OPEN_FAILS:-0}\n')
        opener.chmod(0o755)

        def run(*args, **env):
            e = {k: v for k, v in os.environ.items()
                 if not k.startswith(('UMM_', 'SSH_'))}
            e.update(env, PATH=f"{f / 'bin'}:{os.environ['PATH']}")
            fd, tty = pty.openpty()
            p = subprocess.Popen(['/bin/sh', str(f / 'umm_manager' / 'umm-manager'), *args], env=e,
                                 stdin=tty, stdout=tty, stderr=tty)
            os.close(tty)
            out = b''
            while True:
                try:
                    got = os.read(fd, 4096)
                except OSError:
                    break
                if not got:
                    break
                out += got
            p.wait(30)
            os.close(fd)
            return out.decode()

        out = run(UMM_RESTRICTED_MODE='OPEN', UMM_NOTE='two "words" $HOME `id`')
        self.assertIn('OPEN<UMM_RESTRICTED_MODE=OPEN>', out)
        self.assertIn('OPEN<UMM_NOTE=two "words" $HOME `id`>', out)
        self.assertIn(f"OPEN<{f / 'UMM Manager for Mac.app'}>", out)
        self.assertNotIn('RAN', out)
        # run here instead: with an option, over SSH, with no app window
        # installed, or when the app does not open
        for args, env in ((('--terminal',), {}), (('--browser',), {}),
                          ((), {'SSH_CONNECTION': 'a b'}), ((), {'NO_WEBVIEW': '1'})):
            out = run(*args, **env)
            self.assertIn('RAN', out, (args, env))
            self.assertNotIn('OPEN<', out, (args, env))
        self.assertRegex(run(OPEN_FAILS='1'), r'RAN\s*$')
        (f / 'UMM Surveillance for Mac.app').mkdir()
        self.assertIn(f"OPEN<{f / 'UMM Surveillance for Mac.app'}>", run('--surveillance'))
        self.assertRegex(run('--surveillance', OPEN_FAILS='1'), r'RAN --surveillance\s*$')
        (f / 'UMM Manager for Mac.app').rmdir()
        self.assertNotIn('OPEN<', run())

    def test_launchers_are_there(self):
        for name in ('Manager', 'Surveillance'):
            with self.subTest(name):
                self.launchers(name)

    def launchers(self, name):
        app = ROOT / f'UMM {name} for Mac.app' / 'Contents'
        exe = app / 'MacOS' / f'UMM {name}'
        self.assertTrue(exe.exists())
        if sys.platform != 'win32':
            self.assertTrue(os.access(exe, os.X_OK))
            self.assertTrue(os.access(ROOT / 'umm_manager' / 'umm-manager', os.X_OK))
            self.assertTrue(os.access(ROOT / f'UMM {name} for Linux and Pi', os.X_OK))
        import plistlib
        info = plistlib.loads((app / 'Info.plist').read_bytes())
        self.assertEqual(info['CFBundleExecutable'], f'UMM {name}')
        self.assertEqual(info['CFBundleIconFile'], 'AppIcon')
        self.assertEqual((app / 'Resources' / 'AppIcon.icns').read_bytes()[:4], b'icns')
        self.assertEqual((ROOT / 'umm_manager' / ('icon.png' if name == 'Manager' else 'surveillance.png')).read_bytes()[1:4], b'PNG')
        # a compiled program that runs the script, so that macOS asks to let
        # it use the folder (a script app is refused without asking)
        self.assertEqual(exe.read_bytes()[:4], bytes.fromhex('cafebabe'))   # universal
        self.assertIn(b'Resources/launch.sh', exe.read_bytes())
        self.assertIn('exec "$DIR/umm_manager/umm-manager"', (app / 'Resources' / 'launch.sh').read_text())
        for why in ('DocumentsFolder', 'Camera', 'Microphone', 'LocalNetwork'):
            self.assertIn(f'NS{why}UsageDescription', info)
        self.assertTrue((app / '_CodeSignature' / 'CodeResources').exists())
        cmd = (ROOT / f'UMM {name} for Windows.cmd').read_bytes()
        self.assertIn(b'\r\n', cmd)
        self.assertNotIn(b'\n', cmd.replace(b'\r\n', b''))    # CRLF throughout
        self.assertIn(b'pythonw', cmd)
        for text in ((app / 'Resources' / 'launch.sh').read_text(), cmd.decode(),
                     (ROOT / f'UMM {name} for Linux and Pi').read_text()):
            self.assertEqual('--surveillance' in text, name == 'Surveillance')

    def test_surveillance_page(self):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        c.request('GET', '/surveillance')
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        self.assertIn(b'UMM Surveillance', r.read())
        c.close()
        self.assertEqual(self.req('GET', '/api/surveillance', token='no')[0], 403)
        for body in ({'do': 'zap'}, {'do': 'choose'}, {'do': 'choose', 'agents': []},
                     {'do': 'choose', 'agents': ['--json']}, {'do': 'choose', 'agents': ['a b']},
                     {'do': 'add'}, {'do': 'add', 'device': ' '}, {'do': 'add', 'device': '-x'},
                     {'do': 'add', 'device': 'a\nb'}, {'do': 'remove', 'camera': '2'}):
            self.assertEqual(self.req('POST', '/api/surveillance', body)[0], 400, body)
        # with no window: the address of this Manager's own page, UMM running or not
        code, r = self.req('POST', '/api/open-web', {'path': '/surveillance'})
        self.assertEqual((code, r['window']), (200, False))
        self.assertTrue(r['url'].startswith(f'http://127.0.0.1:{self.port}/surveillance#token='))
        # with one: the UMM Surveillance app, not a window of the Manager's
        with mock.patch.dict(umm_manager.WINDOW, {'open': True}), mock.patch.object(umm_manager, 'open_app') as app:
            self.assertTrue(umm_manager.open_web(mock.Mock(folder=self.d, config=None), '/surveillance')['window'])
        app.assert_called_once_with(self.d, 'Surveillance')
        self.assertEqual(self.req('POST', '/api/front', {})[1], {'window': False})

    def test_listening_is_remembered(self):
        rn = umm_manager.Runumm(self.d, sys.executable)
        self.assertEqual(rn.listening(), [])
        rn.listen(2, True), rn.listen(1, True)
        rn.listen(1, False)
        self.assertEqual(umm_manager.Runumm(self.d, sys.executable).listening(), [2])
        for bad in ('2', True, -1, None):
            self.assertRaises(ValueError, rn.listen, bad, True)
        (self.d / '.pids' / 'surveillance-listen.json').write_text('no')
        self.assertEqual(rn.listening(), [])

    def test_turning_surveillance_off_asks_first(self):
        rn = umm_manager.Runumm(ROOT, sys.executable, str(self.d / 'umm.conf'))

        def answers(said):
            with mock.patch.object(rn, 'command', lambda *w: [sys.executable, '-c', f'print("starting"); print({said!r})']), \
                    mock.patch.object(rn, 'surveillance_do', return_value={'id': 1}) as do:
                return rn.surveillance_off()['answer'], do.called
        self.assertEqual(answers('{"answer": "off", "why": ""}'), ('off', True))
        self.assertEqual(answers('{"answer": "on", "why": ""}'), ('on', False))
        for said in ('{"answer": null, "why": "no screen"}', 'Traceback'):       # then the page asks
            self.assertEqual(answers(said), (None, False))

    def test_surveillance_and_the_manager_can_both_be_open(self):
        f = self.d / 'both'
        f.mkdir(exist_ok=True)
        umm_manager.note_manager(f, self.port, self.token, 'surveillance')
        self.assertIsNone(umm_manager.running_manager(f))
        self.assertEqual(umm_manager.running_manager(f, 'surveillance'),
                         f"http://127.0.0.1:{self.port}/surveillance#token={self.token}")

    def test_surveillance_is_watched_only_while_someone_looks(self):
        rn = umm_manager.Runumm(ROOT)
        said = "import sys, time, json\nprint('starting')\nwhile 1:\n print(json.dumps({'on': True}), flush=True); time.sleep(.05)"
        rn.command = lambda *a: [sys.executable, '-c', said]
        until = time.time() + 10
        while not rn.surveillance()['report'] and time.time() < until:
            time.sleep(0.05)
        self.assertEqual(rn.surveillance()['report'], {'on': True})
        self.assertLess(rn.surveillance()['age'], 5)
        proc, rn._watch_asked = rn._watch, 0.0
        for _ in range(100):
            if proc.stdin.closed:
                break
            time.sleep(0.05)
        self.assertTrue(proc.stdin.closed)                # which is what ends the real one
        proc.kill()

    # ── stage 4: settings, mode, password, copies ────────────────────────────

    def local(self) -> Path:
        return self.d / 'umm.local.conf'

    def test_settings_are_written_checked_and_kept(self):
        self.local().write_text('# mine\n[settings]\nport = 59997   # the test router\n')
        code, r = self.req('POST', '/api/set', {'changes': {'gui_port': '59111', 'router_id': '3.4'}})
        self.assertEqual((code, r['code']), (200, 0), r)
        text = self.local().read_text()
        self.assertIn('# mine', text)
        self.assertIn('port = 59997   # the test router', text)
        self.assertIn('gui_port = 59111', text)
        self.assertTrue((self.d / 'umm.local.conf.bak').exists())
        show = self.req('GET', '/api/show')[1]
        self.assertEqual(show['settings']['gui_port'], 59111)
        # a value runumm cannot read is not saved
        code, r = self.req('POST', '/api/set', {'changes': {'port': 'lots'}})
        self.assertNotEqual(r['code'], 0)
        self.assertTrue(any('Not saved' in l for l in r['lines']), r['lines'])
        self.assertIn('port = 59997', self.local().read_text())
        # empty: back to umm.conf's value
        r = self.req('POST', '/api/set', {'changes': {'gui_port': ''}})[1]
        self.assertEqual(r['code'], 0, r)
        self.assertNotIn('gui_port', self.local().read_text())
        # what runumm set may be given
        for bad in ({'changes': {'--debug': '1'}}, {'changes': {'port': '1\nx = 2'}},
                    {'changes': {'startup.radio.x': '1'}}, {'changes': {}}):
            code, r = self.req('POST', '/api/set', bad)
            self.assertTrue(code == 400 or r.get('code'), (bad, code, r))

    def test_another_copy_of_an_agent(self):
        code, r = self.req('POST', '/api/copy', {'source': 'sleeper', 'name': 'sleeper-2',
                                                 'mtype': '1601', 'group': 'tools'})
        self.assertEqual(r['code'], 0, r)
        st = self.req('GET', '/api/status')[1]
        c = next(a for a in st['agents'] if a['name'] == 'sleeper-2')
        self.assertEqual((c['copy_of'], c['mtype'], c['groups'], c['manual']),
                         ('sleeper', 1601, ['tools'], True))
        r = self.req('POST', '/api/copy', {'source': 'sleeper', 'name': 'sleeper-3', 'mtype': '1601'})[1]
        self.assertNotEqual(r['code'], 0)
        self.assertTrue(any("sleeper-2's" in l for l in r['lines']), r['lines'])
        r = self.req('POST', '/api/copy', {'source': 'router', 'name': 'router-2', 'mtype': '1602'})[1]
        self.assertNotEqual(r['code'], 0)
        self.assertEqual(self.req('POST', '/api/copy', {'source': 'sleeper', 'name': '--x',
                                                        'mtype': '1603'})[0], 400)
        # only copies are removed
        self.assertNotEqual(self.req('POST', '/api/uncopy', {'name': 'sleeper'})[1]['code'], 0)
        r = self.req('POST', '/api/uncopy', {'name': 'sleeper-2'})[1]
        self.assertEqual(r['code'], 0, r)
        st = self.req('GET', '/api/status')[1]
        self.assertFalse(any(a['name'] == 'sleeper-2' for a in st['agents']))
        self.assertNotIn('sleeper-2', self.local().read_text() if self.local().exists() else '')

    def upload(self, data: bytes, name='demo.zip'):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=60)
        c.request('POST', '/api/library-upload', body=data,
                  headers={'Host': f'127.0.0.1:{self.port}', 'X-UMM-Token': self.token,
                           'Content-Type': 'application/zip', 'X-File-Name': name})
        r = c.getresponse()
        return r.status, json.loads(r.read())

    def test_add_from_library(self):
        from tests.test_library import make_zip, entry_files
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        z = make_zip(tmp, entry_files(), mac=True)
        # the token is needed; a file that is not a zip is refused
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=60)
        c.request('POST', '/api/library-upload', body=b'PK', headers={'Host': f'127.0.0.1:{self.port}'})
        self.assertEqual(c.getresponse().status, 403)
        self.assertEqual(self.upload(b'not a zip', 'x.txt')[0], 400)
        code, u = self.upload(z.read_bytes())
        self.assertEqual(code, 200, u)
        up = u['upload']
        self.assertTrue((self.d / '.pids' / 'incoming' / f'{up}.zip').is_file(),
                        'kept beside the confs, not in the UMM folder')
        # what it is, before anything is written
        code, rep = self.req('GET', f'/api/library-check?upload={up}')
        self.assertEqual(code, 200, rep)
        self.assertTrue(rep['ok'], rep)
        self.assertEqual(rep['entry']['name'], 'demo')
        self.assertEqual(rep['startups'], ['demo'])
        self.assertIn('demo/demo.py', [f['path'] for f in rep['files']])
        self.assertFalse(any('__MACOSX' in f['path'] or 'DS_Store' in f['path'] for f in rep['files']))
        self.assertFalse((self.d / 'library').exists())
        r = self.req('GET', f'/api/library-file?upload={up}&name=demo/demo.py')[1]
        self.assertEqual(r['text'], "print('demo')\n")
        self.assertEqual(self.req('GET', f'/api/library-file?upload={up}&name=nope')[0], 400)
        self.assertEqual(self.req('GET', '/api/library-check?upload=../../etc')[0], 400)
        # added: its agent is in the status, marked as the library's
        r = self.req('POST', '/api/library-add', {'upload': up})[1]
        self.assertEqual(r['code'], 0, r)
        self.assertFalse((self.d / '.pids' / 'incoming' / f'{up}.zip').exists(), 'let go once added')
        st = self.req('GET', '/api/status')[1]
        ag = [a for a in st['agents'] if a.get('library') == 'demo']
        self.assertTrue(ag, st['agents'])
        self.assertTrue((self.d / 'library' / 'demo' / 'entry.conf').is_file())
        # removed: out of the confs, folder moved aside
        r = self.req('POST', '/api/library-remove', {'name': 'demo'})[1]
        self.assertEqual(r['code'], 0, r)
        st = self.req('GET', '/api/status')[1]
        self.assertFalse(any(a.get('library') for a in st['agents']))
        self.assertFalse((self.d / 'library' / 'demo').exists())
        self.assertTrue(any((self.d / 'library' / '.removed').iterdir()))
        self.assertEqual(self.req('POST', '/api/library-remove', {'name': '--x'})[0], 400)
        # one never added is let go on Cancel
        up = self.upload(z.read_bytes())[1]['upload']
        self.req('POST', '/api/library-cancel', {'upload': up})
        self.assertFalse((self.d / '.pids' / 'incoming' / f'{up}.zip').exists())

    def test_console_password_goes_by_stdin(self):
        code, r = self.req('POST', '/api/console-password', {'password': 'short'})
        self.assertNotEqual(r['code'], 0)
        code, r = self.req('POST', '/api/console-password', {'password': 'a good long one'})
        self.assertEqual(r['code'], 0, r)
        text = self.local().read_text()
        self.assertRegex(text, 'console_password = (scrypt|pbkdf2):')
        self.assertNotIn('a good long one', text)
        self.assertNotIn('a good long one', ' '.join(r['lines']))
        st = self.req('GET', '/api/status')[1]
        self.assertTrue(st['mode']['console']['password_set'])
        self.assertEqual(self.req('POST', '/api/console-password', {'off': True})[1]['code'], 0)
        self.assertNotIn('console_password', self.local().read_text())

    @unittest.skipIf(os.environ.get('UMM_RESTRICTED_MODE') or sys.platform == 'win32',
                     'the mode is fixed here')
    def test_mode_choice_is_the_managers(self):
        code, r = self.req('POST', '/api/mode', {'mode': 'open'})
        self.assertEqual(code, 200, r)
        self.assertEqual(json.loads((self.d / 'prefs.json').read_text())['mode'], 'open')
        self.assertEqual(self.req('GET', '/api/status')[1]['mode']['mode'], 'open')
        self.assertEqual(self.req('GET', '/api/manager')[1]['chosen_mode'], 'open')
        self.req('POST', '/api/mode', {'mode': 'restricted'})
        self.assertEqual(self.req('GET', '/api/status')[1]['mode']['mode'], 'restricted')
        self.assertEqual(self.req('POST', '/api/mode', {'mode': 'wide'})[0], 400)

    def test_edit_local_opens_the_file(self):
        rn = self.runumm_here()
        opened = []
        if sys.platform != 'win32':
            d = rn.edit_local(launch=lambda argv: opened.append(argv))
            self.assertEqual(d['file'], str(self.d / 'umm.local.conf'))
            self.assertEqual(opened[0][-1], str(self.d / 'umm.local.conf'))

    # -- the Files page --------------------------------------------------------

    def test_files_are_listed_and_only_those_read(self):
        code, d = self.req('GET', '/api/files')
        self.assertEqual(code, 200)
        names = [f['name'] for f in d['files']]
        self.assertEqual(names[:2], [str(self.d / 'umm.conf'), str(self.d / 'umm.local.conf')])
        self.assertIn('cmd.allow', names)
        self.assertNotIn('identities.conf', names)
        allow = next(f for f in d['files'] if f['name'] == 'cmd.allow')
        self.assertIn('umm_cmd', allow['what'])
        self.assertFalse(allow['checked'])
        code, f = self.req('GET', '/api/file?name=cmd.allow')
        self.assertEqual(code, 200)
        self.assertIn('umm_ms', f['text'])
        for bad in ('../umm_ctl.py', 'umm_ctl.py', '/etc/passwd', 'identities.conf'):
            self.assertEqual(self.req('GET', '/api/file?name=' + bad)[0], 400, bad)
        self.assertEqual(self.req('POST', '/api/file', {'name': 'umm_ctl.py', 'text': 'x',
                                                        'stamp': ''})[0], 400)

    def test_conf_is_saved_only_if_runumm_can_use_it(self):
        rn = umm_manager.Runumm(ROOT, sys.executable, str(self.d / 'umm.conf'))
        local = self.d / 'umm.local.conf'
        local.write_text('[settings]\nauto_install = no\n')
        name = str(local)
        try:
            f = rn.read_file(name)
            r = rn.save_file(name, '[settings]\nauto_install = yes\n', f['stamp'])
            self.assertTrue(r['saved'])
            self.assertEqual(local.read_text(), '[settings]\nauto_install = yes\n')
            self.assertEqual((self.d / 'umm.local.conf.bak').read_text(),
                             '[settings]\nauto_install = no\n')
            r = rn.save_file(name, '[settings]\nauto_install = maybe\n', r['stamp'])
            self.assertFalse(r['saved'])
            self.assertTrue(r['errors'])
            self.assertEqual(local.read_text(), '[settings]\nauto_install = yes\n')
            self.assertEqual((self.d / 'umm.local.conf.bak').read_text(),     # as it was
                             '[settings]\nauto_install = no\n')
        finally:
            local.unlink()
            (self.d / 'umm.local.conf.bak').unlink(missing_ok=True)

    def test_a_file_changed_on_disk_is_not_overwritten(self):
        folder = Path(tempfile.mkdtemp(prefix='ummfiles'))
        try:
            (folder / 'x.allow').write_bytes(b'# x.allow - test patterns\r\nls\r\n')
            rn = umm_manager.Runumm(folder)
            self.assertEqual([f['name'] for f in rn.files()['files']][2:], ['x.allow'])
            self.assertEqual(rn.files()['files'][2]['what'], 'test patterns')
            f = rn.read_file('x.allow')
            self.assertEqual(f['text'], '# x.allow - test patterns\nls\n')
            r = rn.save_file('x.allow', f['text'] + 'df\n', f['stamp'])
            self.assertTrue(r['saved'])
            self.assertEqual((folder / 'x.allow').read_bytes(),
                             b'# x.allow - test patterns\r\nls\r\ndf\r\n')   # its line ends
            (folder / 'x.allow').write_text('changed elsewhere\n')
            with self.assertRaises(RuntimeError):
                rn.save_file('x.allow', 'mine\n', r['stamp'])
            self.assertEqual((folder / 'x.allow').read_text(), 'changed elsewhere\n')
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_an_agents_settings_file_is_offered_from_its_example(self):
        folder = Path(tempfile.mkdtemp(prefix='ummex'))
        try:
            (folder / 'notify.conf.example').write_text(
                '# notify.conf.example - settings for umm_notify\n[email]\nuser = you\n')
            (folder / 'umm.local.conf.example').write_text('[settings]\nrouter_id = 1.1\n')
            rn = umm_manager.Runumm(folder)
            files = {f['name']: f for f in rn.files()['files']}
            self.assertIn('notify.local.conf', files)
            self.assertNotIn('notify.conf.example', files)
            n = files['notify.local.conf']
            self.assertFalse(n['exists'])
            self.assertEqual(n['example'], 'notify.conf.example')
            self.assertEqual(n['what'], 'settings for umm_notify')
            f = rn.read_file('notify.local.conf')
            self.assertFalse(f['exists'])
            self.assertIn('user = you', f['text'])            # the example, to fill in
            self.assertEqual(rn.read_file('umm.local.conf')['text'], '')     # not its examples
            r = rn.save_file('notify.local.conf', f['text'], f['stamp'])   # unchanged: made
            self.assertTrue(r['saved'])
            self.assertIn('user = you', (folder / 'notify.local.conf').read_text())
            if os.name == 'posix':                            # it will hold passwords
                self.assertEqual((folder / 'notify.local.conf').stat().st_mode & 0o777, 0o600)
            self.assertTrue(rn.read_file('notify.local.conf')['exists'])
            made = next(x for x in rn.files()['files'] if x['name'] == 'notify.local.conf')
            self.assertEqual(made['what'], 'settings for umm_notify')     # not the example's name
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    # -- jobs that go on, and groups of terminal agents ------------------------

    def test_a_job_that_goes_on_can_be_stopped(self):
        rn = umm_manager.Runumm(self.d)
        job = {'id': 1, 'title': 'start forever', 'running': True, 'code': None,
               'lines': [], 'started': time.time(), 'node': None}
        rn._job = job
        t = threading.Thread(target=rn._run_job, args=(job, [
            sys.executable, '-u', '-c', 'import time\nwhile True:\n print("x")\n time.sleep(0.001)']))
        t.start()
        deadline = time.time() + 10
        while len(job['lines']) < 5 and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(rn.stop_job(), {'stopped': True})
        t.join(10)
        self.assertFalse(job['running'])
        self.assertIn('[Manager] stopped', job['lines'])
        self.assertLessEqual(len(job['lines']), 2 * umm_manager.LOG_LINES_MAX + 1)
        with self.assertRaises(ValueError):
            rn.stop_job()                                 # nothing running now

    def test_a_group_of_terminal_agents_is_not_started_as_a_job(self):
        from unittest import mock
        rn = umm_manager.Runumm(self.d)
        known = {'tools': {'group': True, 'name': 'tools', 'agents': ['p', 's']},
                 'p': {'name': 'p', 'foreground': True}, 's': {'name': 's', 'foreground': True},
                 'mixed': {'group': True, 'name': 'mixed', 'agents': ['p', 'q']},
                 'q': {'name': 'q'}}
        with mock.patch.object(rn, 'known_targets', return_value=known):
            self.assertIn('Open in Terminal', rn.check('start', 'tools'))
            self.assertIsNone(rn.check('stop', 'tools'))
            self.assertIsNone(rn.check('start', 'mixed'))      # runumm skips p, starts q

    def test_closing_the_window_asks_while_umm_runs(self):
        rn = umm_manager.Runumm(self.d)
        asked, closed = [], []
        ask = lambda: asked.append(1)                       # noqa: E731
        saved = dict(umm_manager.CLOSE)
        try:
            umm_manager.CLOSE.update(ok=False, asked=0.0, now=lambda: closed.append(1))
            rn._last_status = {'agents': [{'name': 'router', 'state': 'stopped'}]}
            self.assertTrue(umm_manager.window_closing(rn, ask, now=1000.0))   # nothing runs
            rn._last_status = {'agents': [{'name': 'router', 'state': 'running'}]}
            self.assertFalse(umm_manager.window_closing(rn, ask, now=1000.0))  # asks
            time.sleep(0.1)
            self.assertEqual(asked, [1])
            self.assertTrue(umm_manager.window_closing(rn, ask, now=1010.0))   # closed again
            self.assertEqual(umm_manager.close_answer('cancel'), {'closing': False})
            self.assertFalse(umm_manager.window_closing(rn, ask, now=1020.0))  # asks again
            self.assertEqual(umm_manager.close_answer('close'), {'closing': True})
            time.sleep(0.6)
            self.assertEqual(closed, [1])
            self.assertTrue(umm_manager.window_closing(rn, ask, now=1030.0))   # it may now
            with self.assertRaises(ValueError):
                umm_manager.close_answer('maybe')
        finally:
            umm_manager.CLOSE.clear()
            umm_manager.CLOSE.update(saved)

    def test_window_is_offered_once_and_can_be_declined(self):
        from unittest import mock
        rn = self.runumm_here()
        with mock.patch.object(umm_manager, 'has_module', return_value=False), \
                mock.patch.object(umm_manager, 'has_display', return_value=True):
            self.assertTrue(rn.manager_info()['offer_window'])
            umm_manager.BROWSER_CHOSEN['yes'] = True
            try:
                self.assertFalse(rn.manager_info()['offer_window'])
            finally:
                umm_manager.BROWSER_CHOSEN['yes'] = False
            self.assertEqual(self.req('POST', '/api/window-offer', {'answer': 'no'})[0], 200)
            self.assertFalse(rn.manager_info()['offer_window'])
        umm_manager.save_prefs(window_offer=None)

    def test_opened_again_while_in_the_browser(self):
        rn = mock.Mock(folder=Path(__file__).resolve().parent)
        for ready, chosen, window in ((True, False, True), (False, False, False), (True, True, False)):
            with mock.patch.object(umm_manager, 'venv_python', return_value=Path(sys.executable)), \
                    mock.patch.object(umm_manager, 'window_ready', return_value=ready), \
                    mock.patch.dict(umm_manager.BROWSER_CHOSEN, {'yes': chosen}), \
                    mock.patch.object(umm_manager, 'reopen_in_window') as move, \
                    mock.patch.object(umm_manager, 'open_in_browser') as page:
                umm_manager.opened_again(rn, 'http://x', 'surveillance')
            self.assertEqual((move.called, page.called), (window, not window))
            if window:
                move.assert_called_with(rn, 'surveillance')

    def test_ready_made_window_packages(self):
        mac = umm_manager.window_packages('darwin')
        self.assertEqual(mac[-1], 'pywebview')
        self.assertIn('pyobjc-core', mac[0].split('=')[1].split(','))
        self.assertTrue(mac[0].startswith('--only-binary='))
        for other in ('linux', 'win32'):
            self.assertEqual(umm_manager.window_packages(other), ['pywebview'])

    def test_linux_window_needs_webkit(self):
        from unittest import mock
        py = sys.executable
        with mock.patch.object(umm_manager, 'has_module', return_value=True), \
                mock.patch.object(umm_manager, 'has_webkit', return_value=False):
            self.assertFalse(umm_manager.window_ready(py, 'linux'))     # pywebview alone
            self.assertTrue(umm_manager.window_ready(py, 'darwin'))
        folder = Path(tempfile.mkdtemp(prefix='ummwin'))
        try:
            (folder / '.venv' / 'bin').mkdir(parents=True)
            (folder / '.venv' / 'bin' / 'python3').symlink_to(py)
            out = io.StringIO()
            with mock.patch.object(umm_manager.sys, 'platform', 'linux'), \
                    mock.patch('umm.tools.needs.installer', return_value=APT), \
                    mock.patch.object(umm_manager, 'has_webkit', return_value=False), \
                    mock.patch.object(umm_manager.subprocess, 'run') as run, \
                    redirect_stdout(out):
                self.assertEqual(umm_manager.install_window(folder, ask=False), 1)
            # nobody to type the password: no sudo (python -c 'import pip' is fine)
            self.assertFalse([c for c in run.call_args_list if c.args[0][0] == 'sudo'])
            self.assertIn('gir1.2-webkit2-4.1', out.getvalue())
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_setup_brings_the_window_on_linux(self):
        from unittest import mock
        with mock.patch.object(umm_manager, 'has_display', return_value=True):
            self.assertEqual(umm_manager.setup_args('setup', 'linux'), ['setup', '--defaults', '--window'])
            self.assertEqual(umm_manager.setup_args('setup-all', 'linux'), ['setup', 'all', '--window'])
            self.assertEqual(umm_manager.setup_args('setup', 'darwin'), ['setup', '--defaults'])
            umm_manager.save_prefs(window_offer='no')            # declined: the browser it is
            try:
                self.assertEqual(umm_manager.setup_args('setup', 'linux'), ['setup', '--defaults'])
            finally:
                umm_manager.save_prefs(window_offer=None)
        with mock.patch.object(umm_manager, 'has_display', return_value=False):
            self.assertEqual(umm_manager.setup_args('setup', 'linux'), ['setup', '--defaults'])

    def test_window_packages_follow_the_installer(self):
        from unittest import mock
        from umm.tools.needs import Installer
        dnf = Installer('dnf', ['dnf', 'install', '-y'], sudo=True)
        with mock.patch('umm.tools.needs.installer', return_value=dnf):
            self.assertEqual(umm_manager.linux_window_command(ensurepip=True),
                             ['sudo', 'dnf', 'install', '-y', 'python3-gobject', 'webkit2gtk4.1'])
        with mock.patch('umm.tools.needs.installer', return_value=APT):
            self.assertEqual(umm_manager.linux_window_command(ensurepip=False)[-3:],
                             ['python3-gi', 'gir1.2-webkit2-4.1', 'python3-venv'])
        with mock.patch('umm.tools.needs.installer', return_value=None):
            self.assertIsNone(umm_manager.linux_window_command())
            self.assertIn('package manager', umm_manager.linux_window_packages())

    def test_linux_window_needs_venv_support(self):
        # a fresh Ubuntu: WebKit there, but no ensurepip (python3-venv)
        from unittest import mock
        folder = Path(tempfile.mkdtemp(prefix='ummwin'))
        try:
            out = io.StringIO()
            with mock.patch.object(umm_manager.sys, 'platform', 'linux'), \
                    mock.patch('umm.tools.needs.installer', return_value=APT), \
                    mock.patch.object(umm_manager, 'has_webkit', return_value=True), \
                    mock.patch.object(umm_manager, 'has_module', return_value=False), \
                    mock.patch.object(umm_manager.subprocess, 'run') as run, \
                    redirect_stdout(out):
                self.assertFalse(umm_manager.linux_window_ready(folder))
                self.assertEqual(umm_manager.install_window(folder, ask=False), 1)
            run.assert_not_called()                       # nobody to type the password
            self.assertIn('python3-venv', out.getvalue())
            self.assertFalse((folder / '.venv').exists())
            # a venv it could not finish is not left for the launcher to use
            vpy = folder / '.venv' / 'bin' / 'python3'

            def half_made(cmd, **kw):
                vpy.parent.mkdir(parents=True, exist_ok=True)
                vpy.write_text('')
                return mock.Mock(returncode=1)
            with mock.patch.object(umm_manager.sys, 'platform', 'linux'), \
                    mock.patch.object(umm_manager, 'linux_window_ready', return_value=True), \
                    mock.patch.object(umm_manager, 'has_module', return_value=False), \
                    mock.patch.object(umm_manager.subprocess, 'run', side_effect=half_made), \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(umm_manager.install_window(folder, ask=False), 1)
            self.assertFalse((folder / '.venv').exists())
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_window_install_in_a_terminal(self):
        rn = self.runumm_here('/usr/bin/python3')
        launched = []
        r = rn.terminal('', system='linux', window=True,
                        launch=lambda argv, **kw: launched.append(argv))
        if not r['opened']:                     # no terminal program on this machine
            self.assertEqual(r['command'], './runumm manager --install-window')
            return
        self.assertTrue(launched)
        script = self.d / '.pids' / 'install-window.sh'
        self.assertIn('umm-manager --install-window', script.read_text())
        self.assertIn('read _', script.read_text())

    def test_file_stamp_follows_the_disk(self):
        folder = Path(tempfile.mkdtemp(prefix='ummstamp'))
        try:
            (folder / 'a.conf').write_text('one\n')
            rn = umm_manager.Runumm(folder)
            f = rn.read_file('a.conf')
            self.assertEqual(rn.file_stamp('a.conf')['stamp'], f['stamp'])
            (folder / 'a.conf').write_text('two\n')         # as a text editor would
            self.assertNotEqual(rn.file_stamp('a.conf')['stamp'], f['stamp'])
            with self.assertRaises(ValueError):
                rn.file_stamp('../x.conf')
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_web_pages_open_in_the_browser_without_a_window(self):
        was = umm_manager.console_state            # whether or not UMM runs here now
        umm_manager.console_state = lambda rn: {'up': True, 'why': ''}
        self.addCleanup(setattr, umm_manager, 'console_state', was)
        code, d = self.req('POST', '/api/open-web', {'path': '/agents'})
        self.assertEqual(code, 200)
        self.assertFalse(d['window'])                  # no window here: the page opens it
        self.assertRegex(d['url'], r'^http://localhost:\d+/agents$')
        self.assertEqual(self.req('POST', '/api/open-web', {'path': '/etc'})[0], 400)
        # a page that a group links to, and only that one
        mine = 'http://localhost:8080/till'
        self.assertEqual(self.req('POST', '/api/open-web', {'path': mine})[0], 400)
        with mock.patch.object(umm_manager, 'group_links', return_value={mine: 'My shop'}):
            self.assertEqual(self.req('POST', '/api/open-web', {'path': mine})[1], {'window': False, 'url': mine})
            self.assertEqual(self.req('POST', '/api/open-web', {'path': mine + '/x'})[0], 400)
        # one agent's panel, for Own window; nothing else after the address
        code, d = self.req('POST', '/api/open-web', {'path': '/agents?embed=1&agent=timer&mtype=2'})
        self.assertEqual(code, 200, d)
        self.assertRegex(d['url'], r'^http://localhost:\d+/agents\?embed=1&agent=timer&mtype=2$')
        # the demos' own pages, which the Agents page links for their groups
        for page in ('/chess', '/tank', '/conveyor', '/feed'):
            self.assertEqual(self.req('POST', '/api/open-web', {'path': page})[0], 200, page)
        # an agent whose mtype is its module's own: no mtype
        self.assertEqual(self.req('POST', '/api/open-web', {'path': '/agents?embed=1&agent=cmd-console'})[0], 200)
        self.assertEqual(self.req('POST', '/api/open-web',
                                  {'path': '/agents?embed=1&agent=camera&mtype=5510&node=my%20pi'})[0], 200)
        for bad in ('/agents?embed=1&agent=t&mtype=x', '/agents?embed=1&agent=t&mtype=2&x=1',
                    '/agents?embed=1&agent=<b>&mtype=2', '//evil.example/agents?embed=1&agent=t&mtype=2'):
            self.assertEqual(self.req('POST', '/api/open-web', {'path': bad})[0], 400, bad)
        self.assertEqual(umm_manager.webview_storage(), self.d / 'webview')   # beside the prefs

    def test_reopen_in_the_window(self):
        called = threading.Event()
        was = umm_manager.REOPEN['do']
        names = []
        umm_manager.REOPEN['do'] = lambda rn, *name: (names.append(name), called.set())
        try:
            for body, name in (({}, ()), ({'surveillance': True}, ('surveillance',))):
                called.clear()
                self.assertEqual(self.req('POST', '/api/reopen', body)[0], 200)
                self.assertTrue(called.wait(5))
                self.assertEqual(names[-1], name)
        finally:
            umm_manager.REOPEN['do'] = was


class ConsoleStateTest(unittest.TestCase):
    """console_state: the web console's port answers or not, and why not."""
    class Fake:
        def __init__(self, folder, port, python=sys.executable, running=True):
            self.folder = folder
            self.port = port
            self.python = python
            self.running = running
        def status(self):
            return {'gui_port': self.port, 'gui_host': 'localhost', 'log_dir': 'logs',
                    'router': {'running': self.running}}

    def setUp(self):
        import socket, tempfile
        self.d = Path(tempfile.mkdtemp(prefix='umm-cs-'))
        s = socket.socket(); s.bind(('localhost', 0)); self.free = s.getsockname()[1]; s.close()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_up(self):
        import socket
        srv = socket.socket(); srv.bind(('localhost', 0)); srv.listen(1)
        try:
            c = umm_manager.console_state(self.Fake(self.d, srv.getsockname()[1]))
            self.assertTrue(c['up'])
        finally:
            srv.close()

    def test_websockets_missing(self):
        (self.d / 'logs' / 'umm_gui').mkdir(parents=True)
        (self.d / 'logs' / 'umm_gui' / 'server.log').write_text(
            'ERROR: websockets module not found.\n       Install it with:  ./runumm setup\n')
        c = umm_manager.console_state(self.Fake(self.d, self.free))
        self.assertFalse(c['up'])
        self.assertTrue(c['setup'])
        self.assertIn('Set up everything', c['why'])
        with self.assertRaisesRegex(ValueError, 'websockets'):
            umm_manager.open_web(self.Fake(self.d, self.free), '/agents')

    def test_it_stopped(self):
        log = self.d / 'logs' / 'umm_gui' / 'server.log'
        log.parent.mkdir(parents=True)
        usual = 'UMM Router ->  localhost:5300\nEach browser tab connects as its own UMM agent.\n\n'
        log.write_text(usual)
        why = umm_manager.console_state(self.Fake(self.d, self.free))['why']
        self.assertIn('starts it again by itself', why)
        self.assertNotIn('browser tab', why)
        log.write_text(usual + 'OSError: the port is taken\n')
        self.assertIn('ends: OSError: the port is taken',
                      umm_manager.console_state(self.Fake(self.d, self.free))['why'])

    def test_no_log(self):
        c = umm_manager.console_state(self.Fake(self.d, self.free))
        self.assertFalse(c['up'])
        self.assertIn(str(self.free), c['why'])

    def test_not_set_up(self):
        # a fresh copy: no .venv, and a Python without websockets
        fake = self.Fake(self.d, self.free, python='/usr/bin/false', running=False)
        c = umm_manager.console_state(fake)
        self.assertFalse(c['up'])
        self.assertTrue(c['setup'])
        self.assertIn('not set up yet', c['why'])
        self.assertTrue(umm_manager.needs_setup(fake))

    def test_not_running(self):
        c = umm_manager.console_state(self.Fake(self.d, self.free, running=False))
        self.assertFalse(c['up'])
        self.assertFalse(c.get('setup'))
        self.assertIn('Start UMM', c['why'])


class StubRunumm(umm_manager.Runumm):
    """runumm answers made up here: this machine is node 'mac', and the
    router has 'mac' and 'pi' on it."""
    def __init__(self, found):
        super().__init__(ROOT, python=sys.executable)
        self.found, self.argv = found, None

    def json(self, what, timeout=30):
        if what == 'status':
            return {'node': 'mac', 'main': True, 'router': {'running': True}, 'agents': []}
        return list(self.found)

    def _run_job(self, job, argv):
        self.argv = argv
        job['running'], job['code'] = False, 0


PI = {'node': 'pi', 'host': 'raspberrypi', 'release': '1.3.4',
      'report': {'node': 'pi', 'mode': 'restricted', 'groups': [{'name': 'house', 'agents': ['relays']}],
                 'agents': [{'name': 'relays', 'state': 'stopped', 'mtype': 1300},
                            {'name': 'monitor', 'state': 'stopped', 'foreground': True}]}}


class NodesInManagerTest(unittest.TestCase):
    """The Manager's view of the other nodes (stage 2 of the nodes design):
    runumm --json nodes, asked in the background; this machine left out;
    a node that stops answering kept, with when it was last heard from;
    Start / Stop / Restart sent with runumm --node, for that node's own
    agents and groups only."""

    def setUp(self):
        fd, self.prefs = tempfile.mkstemp(suffix='.json')
        os.close(fd)
        os.environ['UMM_MANAGER_PREFS'] = self.prefs
        me = {'node': 'mac', 'host': umm_manager.socket.gethostname(), 'report': {}}
        self.rn = StubRunumm([me, PI])

    def tearDown(self):
        os.environ.pop('UMM_MANAGER_PREFS', None)
        os.unlink(self.prefs)

    def nodes(self):
        self.rn.nodes(fresh=True)
        end = time.time() + 10
        while self.rn._nodes_busy and time.time() < end:
            time.sleep(0.05)
        return self.rn.nodes()

    def test_other_nodes_and_not_this_one(self):
        d = self.nodes()
        self.assertEqual(d['here'], 'mac')
        self.assertEqual([e['node'] for e in d['nodes']], ['pi'])
        self.assertTrue(d['nodes'][0]['answering'])
        seen = d['nodes'][0]['seen']
        self.rn.found = []                           # pi stops answering
        d = self.nodes()
        self.assertFalse(d['nodes'][0]['answering'])
        self.assertEqual(d['nodes'][0]['seen'], seen)

    def test_a_renamed_node_is_forgotten(self):
        # a machine whose node name changed (macOS changes its host name with
        # the network) answers under the new name: the old one is not kept
        # as a node gone quiet; nor is this machine under an old name
        here = socket.gethostname()
        old_self = {'node': 'mac-old', 'host': here, 'release': '1.3.4', 'report': {'agents': []}}
        self.rn.found = [PI, old_self]
        self.assertEqual([e['node'] for e in self.nodes()['nodes']], ['mac-old', 'pi'])
        self.rn.found = [{**PI, 'node': 'pi4'}]          # pi renamed; this machine's old name quiet
        self.assertEqual([e['node'] for e in self.nodes()['nodes']], ['pi4'])

    def test_remove_a_quiet_node_from_the_list(self):
        self.nodes()
        with self.assertRaises(ValueError):          # pi answers: it would be back
            self.rn.forget_node('pi', 'raspberrypi')
        self.rn.found = []                           # pi gone for good
        self.assertFalse(self.nodes()['nodes'][0]['answering'])
        self.assertEqual(self.rn.forget_node('pi', 'raspberrypi'), {'forgotten': 'pi'})
        self.assertEqual(self.nodes()['nodes'], [])
        with self.assertRaises(ValueError):
            self.rn.forget_node('pi', 'raspberrypi')
        self.rn.found = [PI]                         # it answers again: back
        self.assertEqual([e['node'] for e in self.nodes()['nodes']], ['pi'])

    def test_actions_on_another_node(self):
        self.nodes()
        job = self.rn.run('start', 'relays', node='pi')
        self.assertEqual(job['title'], '--node pi start relays')
        self.assertEqual(self.rn.argv[-4:], ['--node', 'pi', 'start', 'relays'])
        self.rn.run('stop', 'house', node='pi')               # a group of pi's
        self.assertEqual(self.rn.argv[-4:], ['--node', 'pi', 'stop', 'house'])
        job = self.rn.run('start', None, node='pi')            # pi's default agents
        self.assertEqual(self.rn.argv[-3:], ['--node', 'pi', 'start'])
        self.assertEqual(job['title'], '--node pi start')
        for action, target, node, says in [
                ('start', 'relays', 'gamma', "no node named 'gamma'"),
                ('start', 'nothing', 'pi', "no agent or group named 'nothing' on pi"),
                ('start', '--debug', 'pi', 'no agent or group'),
                ('start', 'monitor', 'pi', 'runs in a terminal'),
                ('setup', None, 'pi', 'not for another node'),
                ('restart', None, 'pi', 'needs an agent or group'),
                ('start', 'relays', '-x', 'not a node name')]:
            with self.assertRaises(ValueError) as cm:
                self.rn.run(action, target, node=node)
            self.assertIn(says, str(cm.exception), (action, target, node))



from unittest import mock  # noqa: E402


class EditorTest(unittest.TestCase):
    """A file in the user's text editor: on Windows, Notepad when nothing is
    set to edit its kind of file (.conf, .allow), as on a new Windows."""

    def test_windows_falls_back_to_notepad(self):
        import umm_manager
        calls = []

        def no_editor(path, verb):
            raise OSError(1155, 'No application is associated with the specified file')
        with mock.patch.object(umm_manager.sys, 'platform', 'win32'):
            umm_manager.open_in_editor('C:/UMM/cmd.allow', launch=calls.append,
                                       startfile=no_editor)
        self.assertEqual(calls, [['notepad.exe', 'C:/UMM/cmd.allow']])

    def test_windows_uses_the_set_editor(self):
        import umm_manager
        calls, opened = [], []
        with mock.patch.object(umm_manager.sys, 'platform', 'win32'):
            umm_manager.open_in_editor('C:/UMM/notes.txt', launch=calls.append,
                                       startfile=lambda p, v: opened.append((p, v)))
        self.assertEqual((calls, opened), ([], [('C:/UMM/notes.txt', 'edit')]))


if __name__ == '__main__':
    unittest.main()
