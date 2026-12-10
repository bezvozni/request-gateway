"""What the WARP container runs."""
from pathlib import Path
import tempfile
import unittest

from request_gateway.route_provider.providers import supervisor
from request_gateway.route_provider.providers.warp import container


class WarpContainerTests(unittest.TestCase):
    def test_config_is_copied_for_usque_and_served_as_one_route(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / 'config.json'
            source.write_bytes(b'{"private": "fake"}')
            plan = container.build({'WARP_CONFIG_PATH': str(source)}, supervisor.place('warp', {}))
        self.assertEqual(plan.routes, [{'id': 'warp', 'upstream': 'http://warp:18350'}])
        self.assertEqual(plan.clients[0].files, {container.RUNTIME: b'{"private": "fake"}'})
        self.assertEqual(plan.clients[0].command[-2:], ['-c', str(container.RUNTIME)])

    def test_no_config_means_no_routes(self):
        plan = container.build({'WARP_CONFIG_PATH': '/no/such/config.json'}, supervisor.place('warp', {}))
        self.assertEqual((plan.clients, plan.routes), ([], []))


if __name__ == '__main__':
    unittest.main()
