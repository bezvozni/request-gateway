"""What the Psiphon container runs: direct clients only, no chains through Opera,
and a client for each region Psiphon offers beyond them."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from request_gateway.route_provider.providers import supervisor
from request_gateway.route_provider.providers.psiphon import container, regions


def notice(offered):
    return json.dumps({'data': {'regions': offered}, 'noticeType': 'AvailableEgressRegions',
                       'timestamp': '2026-12-08T07:38:51.795Z'})


class PsiphonContainerTests(unittest.TestCase):
    where = supervisor.place('psiphon', {})

    def test_each_client_has_its_own_port_state_and_region_cycled_from_the_list(self):
        plan = container.build({'PSIPHON_COUNT': '3', 'PSIPHON_REGIONS': ',de'}, self.where)
        self.assertEqual([r['id'] for r in plan.routes], ['psiphon-00', 'psiphon-01', 'psiphon-02'])
        self.assertEqual(plan.routes[1], {'id': 'psiphon-01', 'upstream': 'http://psiphon:18101'})
        configs = [json.loads(next(iter(c.files.values()))) for c in plan.clients]
        self.assertEqual([c['LocalHttpProxyPort'] for c in configs], [18100, 18101, 18102])
        self.assertEqual([c.get('EgressRegion') for c in configs], [None, 'DE', None])
        self.assertTrue(all(c['ListenInterface'] == 'any' and 'UpstreamProxyURL' not in c for c in configs))
        home = self.where.state_dir / 'psiphon-01'
        self.assertEqual(plan.clients[1].command,
                         ['psiphon', '-config', str(home / 'config.json'), '-dataRootDirectory', str(home)])
        self.assertGreater(plan.start_gap, 0)

    def test_there_are_no_chained_clients_even_if_the_old_setting_is_left_in_env(self):
        plan = container.build({'PSIPHON_COUNT': '2', 'PSIPHON_VIA_OPERA_COUNT': '18'}, self.where)
        self.assertEqual(len(plan.clients), 2)
        self.assertFalse(any('op' in r['id'].split('-') for r in plan.routes))

    def test_zero_clients_and_the_count_ceiling(self):
        empty = container.build({'PSIPHON_COUNT': '0'}, self.where)
        self.assertEqual((empty.routes, empty.adapter), ([], None))
        full = container.build({'PSIPHON_COUNT': '500'}, self.where)
        self.assertEqual((len(full.routes), full.adapter), (65, None))


class PsiphonRegionsTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.where = supervisor.Place('psiphon', 'http://routes:18889', Path(self.root.name) / 'state')
        self.where.logs.mkdir(parents=True)

    def write_log(self, name, *lines):
        (self.where.logs / f'{name}.log').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    def test_offered_regions_are_the_latest_notice_of_each_client(self):
        self.write_log('psiphon-00', notice(['AT', 'DE']), 'not json', notice(['DE', 'NL', 'xx', 7]))
        self.write_log('psiphon-01', notice(['SE']), '{"noticeType": "Tunnels"}')
        self.write_log('other', notice(['JP']))
        self.assertEqual(regions.offered_regions(self.where.logs), ['DE', 'NL', 'SE'])

    def test_the_adapter_adds_a_client_per_offered_region_no_own_client_asks_for(self):
        self.write_log('psiphon-00', notice(['AT', 'BE', 'DE', 'NL', 'SE']))
        plan = container.build({'PSIPHON_COUNT': '2', 'PSIPHON_REGIONS': 'de,nl', 'PSIPHON_MAX': '5'}, self.where)
        adapter = plan.adapter
        # It waits for the clients to connect and log what Psiphon offers.
        self.assertFalse(adapter.due(adapter.clock() + 60))
        self.assertTrue(adapter.due(adapter.clock() + regions.FIRST_LOOK))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(adapter.look_once(), ['AT', 'BE', 'SE'])
        self.assertEqual(adapter.routes(), [
            {'id': 'psiphon-at', 'upstream': 'http://psiphon:18102'},
            {'id': 'psiphon-be', 'upstream': 'http://psiphon:18103'},
            {'id': 'psiphon-se', 'upstream': 'http://psiphon:18104'},
        ])
        config = json.loads(next(iter(adapter.clients()[2].files.values())))
        self.assertEqual((config['EgressRegion'], config['LocalHttpProxyPort']), ('SE', 18104))
        self.assertEqual(len(supervisor.plan_routes(plan)), 5)

    def test_the_adapter_stays_within_the_maximum_and_keeps_what_it_found(self):
        self.write_log('psiphon-00', notice(['AT', 'BE', 'SE']))
        plan = container.build({'PSIPHON_COUNT': '2', 'PSIPHON_REGIONS': 'de', 'PSIPHON_MAX': '3'}, self.where)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(plan.adapter.look_once(), ['AT'])
            self.assertEqual(plan.adapter.look_once(), [])
        again = container.build({'PSIPHON_COUNT': '2', 'PSIPHON_REGIONS': 'de', 'PSIPHON_MAX': '3'}, self.where)
        self.assertEqual([r['id'] for r in again.adapter.routes()], ['psiphon-at'])
        # More own clients leave less room: a found region waits for it.
        crowded = container.build({'PSIPHON_COUNT': '3', 'PSIPHON_REGIONS': 'de', 'PSIPHON_MAX': '4'}, self.where)
        self.assertEqual([r['upstream'] for r in crowded.adapter.routes()], ['http://psiphon:18103'])

    def test_no_adapter_without_an_interval(self):
        self.assertIsNone(container.build({'PSIPHON_FIND_SECONDS': '0'}, self.where).adapter)


if __name__ == '__main__':
    unittest.main()
