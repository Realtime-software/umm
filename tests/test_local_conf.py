"""
umm.local.conf: a machine's own settings laid over umm.conf.

    python3 -m unittest tests.test_local_conf -v

runumm reads umm.conf, then umm.local.conf beside it if present.  A key in
the overlay replaces the same key in the same section; a new section is
added; everything else stays.  --local-conf FILE picks another overlay and
--no-local-conf ignores it.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import umm_ctl                                      # noqa: E402

BASE = textwrap.dedent("""\
    [settings]
    router    = localhost
    port      = 5300
    router_id = 9.9
    gui_port  = 8765

    [agent.router]
    module    = umm.router
    group     = core
    after     = -

    [agent.bridge-pi]
    module    = umm.modules.bridge
    group     = bridge
    after     = manual
    name      = BridgePi
    restart   = always
""")

LOCAL = textwrap.dedent("""\
    [settings]
    router_id = 1.1

    [agent.bridge-pi]
    options   = --router-b 10.0.0.7:5400
    after     = router

    [agent.mine]
    module    = examples.mine
    after     = manual
""")


class LocalConfTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.conf = self.dir / 'umm.conf'
        self.conf.write_text(BASE)
        # Keep the caller's environment out of it
        self._env = {k: os.environ.pop(k) for k in list(os.environ)
                     if k == 'UMM_ROUTER_ID' or k == 'UMM_ROUTER' or k.startswith('UMM_BRIDGE_')}

    def tearDown(self):
        os.environ.update(self._env)
        self.tmp.cleanup()

    def load(self, **kw):
        args = SimpleNamespace(config=str(self.conf), local_conf=kw.get('local_conf'),
                               no_local_conf=kw.get('no_local_conf', False))
        return umm_ctl.load_config(args)

    def test_no_overlay(self):
        cfg = self.load()
        self.assertEqual(cfg.router_id, '9.9')
        self.assertEqual([f.name for f in cfg.config_files], ['umm.conf'])
        self.assertIsNone(umm_ctl._bridge_target(cfg, cfg.agents['bridge-pi']))

    def test_overlay_found_and_merged(self):
        (self.dir / 'umm.local.conf').write_text(LOCAL)
        cfg = self.load()
        self.assertEqual([f.name for f in cfg.config_files], ['umm.conf', 'umm.local.conf'])
        self.assertEqual(cfg.router_id, '1.1')            # replaced
        self.assertEqual(cfg.port, 5300)                  # kept
        b = cfg.agents['bridge-pi']
        self.assertEqual(b.module, 'umm.modules.bridge')  # kept from umm.conf
        self.assertEqual(b.display_name, 'BridgePi')
        self.assertEqual(b.after, 'router')               # replaced
        self.assertFalse(b.is_manual)
        self.assertEqual(umm_ctl._bridge_target(cfg, b), '10.0.0.7:5400')
        self.assertIn('mine', cfg.agents)                 # added
        self.assertIn(b, cfg.get_auto())                  # now starts with the rest

    def test_no_local_conf_flag(self):
        (self.dir / 'umm.local.conf').write_text(LOCAL)
        cfg = self.load(no_local_conf=True)
        self.assertEqual(cfg.router_id, '9.9')
        self.assertNotIn('mine', cfg.agents)

    def test_named_overlay(self):
        (self.dir / 'umm.local.conf').write_text(LOCAL)
        lab = self.dir / 'lab.conf'
        lab.write_text("[settings]\nrouter_id = 3.4\n")
        cfg = self.load(local_conf=str(lab))
        self.assertEqual(cfg.router_id, '3.4')
        self.assertNotIn('mine', cfg.agents)             # umm.local.conf not read

    def test_missing_named_overlay_is_an_error(self):
        with self.assertRaises(SystemExit):
            self.load(local_conf=str(self.dir / 'nope.conf'))

    def test_overlay_follows_config_name(self):
        other = self.dir / 'plant-b.conf'
        other.write_text(BASE)
        (self.dir / 'plant-b.local.conf').write_text("[settings]\nrouter_id = 2.2\n")
        (self.dir / 'umm.local.conf').write_text(LOCAL)
        args = SimpleNamespace(config=str(other), local_conf=None, no_local_conf=False)
        self.assertEqual(umm_ctl.load_config(args).router_id, '2.2')

    def test_env_still_wins(self):
        (self.dir / 'umm.local.conf').write_text(LOCAL)
        os.environ['UMM_ROUTER_ID'] = '7.7'
        try:
            self.assertEqual(self.load().router_id, '7.7')
        finally:
            del os.environ['UMM_ROUTER_ID']

    def test_bridge_options_beat_env(self):
        (self.dir / 'umm.local.conf').write_text(LOCAL)
        os.environ['UMM_BRIDGE_PI'] = '10.9.9.9:5300'
        try:
            cfg = self.load()
            self.assertEqual(umm_ctl._bridge_target(cfg, cfg.agents['bridge-pi']), '10.0.0.7:5400')
        finally:
            del os.environ['UMM_BRIDGE_PI']

    def test_runumm_show_names_both_files(self):
        (self.dir / 'umm.local.conf').write_text(LOCAL)
        env = {k: v for k, v in os.environ.items()
               if not (k.startswith('UMM_BRIDGE_') or k in ('UMM_ROUTER_ID', 'UMM_ROUTER'))}
        out = subprocess.run([sys.executable, str(ROOT / 'umm_ctl.py'), '--config', str(self.conf), 'show'],
                             capture_output=True, text=True, env=env).stdout
        self.assertIn('Config:    umm.conf + umm.local.conf', out)
        self.assertIn('ID: 1.1', out)
        self.assertIn('BridgePi                 → 10.0.0.7:5400', out)


class ShippedExampleTest(unittest.TestCase):
    """umm.local.conf.example, applied to the real umm.conf, does what it says."""

    def test_example_applies(self):
        saved = {k: os.environ.pop(k) for k in list(os.environ)
                 if k == 'UMM_ROUTER_ID' or k.startswith('UMM_BRIDGE_')}
        try:
            cfg = umm_ctl.parse_config(ROOT / 'umm.conf', ROOT / 'umm.local.conf.example')
        finally:
            os.environ.update(saved)
        self.assertEqual(cfg.router_id, '1.1')
        b = cfg.agents['bridge-pi']
        self.assertEqual(b.after, 'supervisor')
        self.assertEqual(umm_ctl._bridge_target(cfg, b), '192.168.1.50:5300')
        self.assertIn('router', cfg.agents)          # the rest of umm.conf is intact


class ConfigMistakeTest(unittest.TestCase):
    """A mistake in a config file is one line saying where and what — not a traceback."""

    def run_validate(self, local_text):
        d = Path(tempfile.mkdtemp())
        (d / 'umm.conf').write_text('[settings]\nport = 5300\n')
        (d / 'umm.local.conf').write_text(local_text)
        return subprocess.run([sys.executable, str(ROOT / 'umm_ctl.py'), '--config',
                               str(d / 'umm.conf'), 'validate'],
                              capture_output=True, text=True, timeout=60)

    def test_section_twice(self):
        r = self.run_validate('[settings]\nrouter_id = 1.2\n\n[settings]\ngui_host = all\n')
        self.assertEqual(r.returncode, 1)
        self.assertIn('umm.local.conf, line 4: [settings] appears twice', r.stdout + r.stderr)
        self.assertNotIn('Traceback', r.stdout + r.stderr)

    def test_key_twice(self):
        r = self.run_validate('[settings]\nrouter_id = 1.2\nrouter_id = 1.3\n')
        self.assertIn("'router_id' is set twice in [settings]", r.stdout + r.stderr)

    def test_notify_settings_in_the_wrong_file(self):
        # a recipient here would be ignored: say where it goes instead
        r = self.run_validate('[recipient.me]\nemail = you@example.com\nvia = email\n')
        self.assertEqual(r.returncode, 1)
        out = r.stdout + r.stderr
        self.assertIn('[recipient.me] is a Notify setting: it goes in notify.local.conf', out)
        self.assertNotIn('Traceback', out)

    def test_no_section(self):
        r = self.run_validate('oops\n[settings]\n')
        self.assertIn('before the first [section] heading', r.stdout + r.stderr)


if __name__ == '__main__':
    unittest.main()
