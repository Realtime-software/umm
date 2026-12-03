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
import json
import os
import shutil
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
"""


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
        cls.srv, cls.token = umm_manager.make_server(ROOT, config=str(cls.d / 'umm.conf'))
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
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
        self.assertEqual({a['name'] for a in st['agents']}, {'router', 'lister', 'sleeper'})
        self.assertFalse(st['router']['running'])
        self.assertTrue(next(a for a in st['agents'] if a['name'] == 'lister')['foreground'])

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


if __name__ == '__main__':
    unittest.main()
