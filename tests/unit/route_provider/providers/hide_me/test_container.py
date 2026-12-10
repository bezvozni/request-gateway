"""What the hide.me container runs, and how its adapter adds locations."""
import contextlib
import io
from pathlib import Path
import tempfile
import unittest

from request_gateway.route_provider.providers import supervisor
from request_gateway.route_provider.providers.hide_me import container, locations


class HideMeContainerTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.where = supervisor.Place('hide-me', 'http://routes:18889', Path(self.root.name) / 'state')

    def test_one_adapter_per_location_on_the_hide_me_host(self):
        plan = container.build({'HIDE_ME_COUNTRIES': 'Netherlands, United Kingdom'}, self.where)
        self.assertEqual(supervisor.plan_routes(plan), [
            {'id': 'hide-me-netherlands', 'upstream': 'http://hide-me:18250'},
            {'id': 'hide-me-united-kingdom', 'upstream': 'http://hide-me:18251'},
        ])
        command = supervisor.plan_clients(plan)[1].command
        self.assertEqual(Path(command[4]).name, 'adapter.py')
        self.assertEqual(command[5:], ['--host', '0.0.0.0', '--country', 'United Kingdom', '--port', '18251'])

    def adapter(self, offered, **options):
        return locations.HideMeLocations(self.where, ['Netherlands', 'USA'], offered=lambda: list(offered),
                                         clock=lambda: 0.0, **options)

    def test_a_look_adds_at_most_two_new_locations_after_the_configured_ones(self):
        hide_me = self.adapter(['Canada', 'Germany', 'Netherlands', 'Sweden', 'USA'])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hide_me.look_once(), ['Canada', 'Germany'])
        self.assertEqual([r['id'] for r in hide_me.routes()],
                         ['hide-me-netherlands', 'hide-me-usa', 'hide-me-canada', 'hide-me-germany'])
        self.assertEqual(hide_me.routes()[3]['upstream'], 'http://hide-me:18253')
        # A restarted container serves the found locations on the same ports at once.
        again = self.adapter([])
        self.assertEqual(again.routes(), hide_me.routes())

    def test_the_maximum_caps_the_locations(self):
        hide_me = self.adapter(['Canada', 'Germany'], maximum=3)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hide_me.look_once(), ['Canada'])
            self.assertEqual(hide_me.look_once(), [])
        self.assertEqual(len(hide_me.clients()), 3)

    def test_no_configured_location_means_hide_me_is_off(self):
        plan = container.build({'HIDE_ME_COUNTRIES': ''}, self.where)
        self.assertEqual((supervisor.plan_routes(plan), supervisor.plan_clients(plan)), ([], []))

    def test_without_an_interval_the_configured_locations_are_enough(self):
        plan = container.build({'HIDE_ME_FIND_SECONDS': '0'}, self.where)
        self.assertFalse(plan.adapter.due(1e12))
        self.assertEqual(len(plan.adapter.routes()), 3)


if __name__ == '__main__':
    unittest.main()
