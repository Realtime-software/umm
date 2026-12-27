"""
description = in [agent.NAME] and [group.NAME]: what each does, in a line,
shown on the UMM Manager's Agents page whether or not it is running.

    python3 -m unittest tests.test_descriptions -v
"""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import umm_ctl                       # noqa: E402
from umm import nodes                # noqa: E402

CONF = """\
[settings]
port     = 5994
log_dir  = {d}/logs
pid_dir  = {d}/pids

[agent.near]
description = Listens nearby
module      = umm.modules.relay
group       = ears
after       = manual
name        = Near
type        = 7001

[agent.plain]
module = umm.modules.relay
after  = manual
name   = Plain

[group.ears]
description = Things that listen
"""


class DescriptionTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.conf = self.dir / 'umm.conf'
        self.conf.write_text(CONF.format(d=self.dir))

    def load(self, conf=None, local=True):
        return umm_ctl.load_config(SimpleNamespace(config=str(conf or self.conf),
                                                   local_conf=None, no_local_conf=not local))

    def test_agents_and_groups_say_what_they_do(self):
        data = umm_ctl.status_data(self.load())
        agents = {a['name']: a['description'] for a in data['agents']}
        groups = {g['name']: g['description'] for g in data['groups']}
        self.assertEqual(agents, {'near': 'Listens nearby', 'plain': ''})
        self.assertEqual(groups['ears'], 'Things that listen')

    def test_umm_local_conf_can_change_one(self):
        (self.dir / 'umm.local.conf').write_text('[agent.near]\ndescription = My own words\n')
        self.assertEqual(self.load().agents['near'].description, 'My own words')

    def test_a_copy_keeps_it(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(umm_ctl.cmd_copy(self.load(), 'near', ['near-2', '7002']), 0)
        self.assertEqual(self.load().agents['near-2'].description, 'Listens nearby')

    def test_every_supplied_agent_and_group_has_one(self):
        data = umm_ctl.status_data(self.load(ROOT / 'umm.conf', local=False))
        without = [x['name'] for x in data['agents'] + data['groups'] + data['services']
                   if not x['description']]
        self.assertEqual(without, [])

    def test_a_node_report_has_the_machines_own(self):
        (self.dir / 'umm.local.conf').write_text(
            '[startup.near]\nRelay,RelayRequest Msg{5001,0,7} Msg{5002,0}\n'
            '[agent.near]\ndescription = My own words   # not the usual ones\n'
            '[agent.mine]\nmodule = umm.modules.relay\nafter = manual\ngroup = shed\n'
            'description = Opens the shed\n[group.shed]\ndescription = The shed\n')
        cfg = self.load()
        me = SimpleNamespace(_ctl=lambda: umm_ctl, config=lambda: cfg, node='x')
        rep = nodes.NodeService.report(me)
        said = lambda what: {x['name']: x['description'] for x in rep[what] if 'description' in x}
        self.assertEqual(said('agents'), {'near': 'My own words', 'mine': 'Opens the shed'})
        self.assertEqual(said('groups'), {'shed': 'The shed'})

    def test_a_node_report_leaves_the_supplied_ones_out(self):
        # it must stay within an older C router's 32 KB message
        cfg = self.load(ROOT / 'umm.conf', local=False)
        me = SimpleNamespace(_ctl=lambda: umm_ctl, config=lambda: cfg, node='x')
        rep = nodes.NodeService.report(me)
        self.assertTrue(rep['agents'] and rep['groups'])
        self.assertFalse([x for x in rep['agents'] + rep['groups'] if 'description' in x])


if __name__ == '__main__':
    unittest.main()
