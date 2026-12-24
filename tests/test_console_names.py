"""
The console reads its names again when a names file or a conf changes, so a
new agent's messages show by name without restarting it (umm_gui/server.py).
"""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    from umm_gui import server
except SystemExit:                       # no websockets module
    server = None
from umm.core.meta import meta_registry  # noqa: E402
from umm.core.tlv import TLV_INT         # noqa: E402


@unittest.skipIf(server is None, 'the console needs the websockets module')
class ConsoleNamesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        (self.dir / 'umm.conf').write_text('[settings]\nport = 5300\n')
        self.project = self.dir / 'project.conf'
        self.project.write_text('[names]\n5100 Oven\n[meta]\nInt 1900 heat\n')
        was = server._names._mtype, server._names._subtype, meta_registry._table
        self.addCleanup(lambda: (setattr(server._names, '_mtype', was[0]),
                                 setattr(server._names, '_subtype', was[1]),
                                 setattr(meta_registry, '_table', was[2])))
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.dir)
        for p in (mock.patch.object(server, '_NAMES_ROOT', self.dir),
                  mock.patch.dict(os.environ, {'UMM_CONFIG': str(self.dir / 'umm.conf')})):
            p.start()
            self.addCleanup(p.stop)
        server.use_names(*server.read_names())

    def test_read_and_replaced(self):
        self.assertEqual(server._names.mtype_name(5100), 'Oven')
        self.assertEqual(meta_registry.name(TLV_INT, 1900), 'heat')
        self.project.write_text('[names]\n5101 Kiln\n')
        server.use_names(*server.read_names())
        self.assertEqual(server._names.mtype_name(5101), 'Kiln')
        self.assertEqual(server._names.mtype_name(5100), '5100')     # taken out
        self.assertIsNone(meta_registry.name(TLV_INT, 1900))
        self.assertEqual(meta_registry.name(TLV_INT, 3), 'count')    # UMM's own stay

    def test_the_key_sees_each_change(self):
        keys = [server.names_key()]
        for name, text in (('project.conf', '[names]\n'), ('umm_names.conf', '5102 Fan\n'),
                           ('umm.conf', '[settings]\nport = 5301\n'),
                           ('library/fan/names.conf', '[names]\n')):
            path = self.dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            keys.append(server.names_key())
        self.assertEqual(len(set(keys)), 5)

    def test_open_pages_are_told_and_a_bad_file_changes_nothing(self):
        gui = server.GUIServer('localhost', 5300, 8765)
        told = []

        class Page:
            async def send(self, text):
                told.append(json.loads(text))
        gui._clients = {Page(): None}

        async def run():
            task = asyncio.ensure_future(gui.watch_names(0.02))
            await asyncio.sleep(0.2)
            self.assertEqual(told, [])                       # nothing changed
            self.project.write_bytes(b'[names]\n5103 \xff\xfe\n')
            await asyncio.sleep(0.2)
            self.assertEqual(told, [])
            self.assertEqual(server._names.mtype_name(5100), 'Oven')
            self.project.write_text('[names]\n5103 Lamp\n5103 101 On\n')
            for _ in range(100):
                if told:
                    break
                await asyncio.sleep(0.05)
            task.cancel()
        with self.assertLogs(server.logger, 'WARNING'):
            asyncio.run(run())
        self.assertEqual(told[0]['type'], 'names')
        self.assertEqual(told[0]['names']['mtypes']['5103'], 'Lamp')


if __name__ == '__main__':
    unittest.main()
