"""What the Opera container runs, and how its adapter keeps the pool's exits."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from request_gateway.route_provider.providers import supervisor
from request_gateway.route_provider.providers.opera import container, exits

SCAN = exits.scan


class OperaContainerTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.where = supervisor.Place('opera', 'http://routes:18889', Path(self.root.name) / 'state')
        mounted = patch.object(container, 'MOUNTED_ENDPOINTS', Path(self.root.name) / 'absent.json')
        mounted.start()
        self.addCleanup(mounted.stop)
        no_scan = patch.object(exits, 'scan', side_effect=AssertionError('no scan expected'))
        no_scan.start()
        self.addCleanup(no_scan.stop)

    def test_regional_clients_serve_one_route_each_on_the_opera_host(self):
        plan = container.build({'OPERA_REGIONS': 'eu, am', 'OPERA_DIRECT_ENABLED': '0'}, self.where)
        self.assertEqual([c.command for c in plan.clients], [
            ['opera-proxy', '-country', 'EU', '-bind-address', '0.0.0.0:18081'],
            ['opera-proxy', '-country', 'AM', '-bind-address', '0.0.0.0:18082'],
        ])
        self.assertEqual(plan.routes, [
            {'id': 'opera-eu', 'upstream': 'http://opera:18081'},
            {'id': 'opera-am', 'upstream': 'http://opera:18082'},
        ])
        self.assertIsNone(plan.adapter)

    def test_pool_serves_every_given_exit_at_once_without_a_scan(self):
        endpoints = Path(self.root.name) / 'endpoints.json'
        endpoints.write_text(json.dumps(['77.111.245.2', '77.111.244.1']), encoding='utf-8')
        plan = container.build({'OPERA_REGIONS': '', 'OPERA_DIRECT_ENDPOINTS': str(endpoints)}, self.where)
        pool = plan.adapter
        self.assertEqual([c.name for c in supervisor.plan_clients(plan)], ['opera-direct'])
        self.assertIn(str(self.where.state_dir / 'opera-endpoints.json'), pool.clients()[0].command)
        self.assertEqual(supervisor.plan_routes(plan)[0], {
            'id': 'opera-ip-77-111-244-1', 'pool': 'opera-pool',
            'upstream': 'http://77-111-244-1:route@opera:18080',
        })
        # The given exits are served before the first scan, which comes at once.
        self.assertTrue(pool.due(pool.clock()))
        pool.write_endpoints()
        written = json.loads((self.where.state_dir / 'opera-endpoints.json').read_text(encoding='utf-8'))
        self.assertEqual(written, ['77.111.244.1', '77.111.245.2'])

    def test_without_exits_or_scan_prefixes_there_is_no_pool(self):
        plan = container.build({'OPERA_REGIONS': 'EU', 'OPERA_DIRECT_SCAN_PREFIXES': ''}, self.where)
        self.assertIsNone(plan.adapter)
        self.assertEqual([c.name for c in supervisor.plan_clients(plan)], ['opera-eu'])

    def test_without_known_exits_the_adapter_scans_at_once_and_runs_the_pool_on_what_it_found(self):
        plan = container.build({'OPERA_REGIONS': ''}, self.where)
        pool = plan.adapter
        self.assertEqual(pool.clients(), [])
        self.assertTrue(pool.due(pool.clock()))
        with patch.object(exits, 'scan', return_value=['77.111.246.3']) as scan, \
                contextlib.redirect_stdout(io.StringIO()):
            pool.look_once()
        scan.assert_called_once_with(exits.SCAN_PREFIXES)
        self.assertEqual([r['id'] for r in supervisor.plan_routes(plan)], ['opera-ip-77-111-246-3'])
        self.assertEqual([c.name for c in pool.clients()], ['opera-direct'])
        written = json.loads((self.where.state_dir / 'opera-endpoints.json').read_text(encoding='utf-8'))
        self.assertEqual(written, ['77.111.246.3'])

    def test_a_later_scan_adds_new_exits_and_keeps_every_known_one(self):
        (self.where.state_dir).mkdir(parents=True)
        (self.where.state_dir / 'opera-endpoints.json').write_text('["77.111.244.1"]', encoding='utf-8')
        plan = container.build({'OPERA_REGIONS': '', 'OPERA_DIRECT_SCAN_SECONDS': '600'}, self.where)
        pool = plan.adapter
        self.assertEqual(pool.interval, 600)
        with patch.object(exits, 'scan', return_value=['77.111.244.9', '10.0.0.1']), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pool.look_once(), ['77.111.244.9'])
        self.assertEqual(pool.known(), ['77.111.244.1', '77.111.244.9'])
        # A restarted container serves both at once: the endpoints file holds them.
        again = container.build({'OPERA_REGIONS': ''}, self.where).adapter
        self.assertEqual(again.known(), ['77.111.244.1', '77.111.244.9'])

    def test_the_pool_keeps_at_most_its_maximum_of_exits(self):
        pool = exits.OperaExits(self.where, given=['77.111.244.1'], maximum=2,
                                scan=lambda _: ['77.111.244.2', '77.111.244.3'])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pool.look_once(), ['77.111.244.2'])
        self.assertEqual(len(pool.routes()), 2)

    def test_scan_runs_the_pool_once_and_reads_its_answer(self):
        class Result:
            def __init__(self, code, stdout='', stderr=''):
                self.returncode, self.stdout, self.stderr = code, stdout, stderr

        with patch.object(exits.subprocess, 'run', return_value=Result(0, '["77.111.244.5"]\n')) as run:
            self.assertEqual(SCAN('77.111.244'), ['77.111.244.5'])
        self.assertEqual(run.call_args.args[0][-2:], ['--scan', '77.111.244'])
        failed = Result(1, stderr='RuntimeError: opera_registration_failed\n')
        with patch.object(exits.subprocess, 'run', return_value=failed):
            with self.assertRaisesRegex(RuntimeError, '^scan exited 1: RuntimeError: opera_registration_failed$'):
                SCAN('77.111.244')


if __name__ == '__main__':
    unittest.main()
