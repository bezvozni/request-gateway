"""What the Proton container runs."""
from pathlib import Path
import tempfile
import unittest

from request_gateway.route_provider.providers import supervisor
from request_gateway.route_provider.providers.proton import container


class ProtonContainerTests(unittest.TestCase):
    def test_socks_listener_moves_to_the_container_interface(self):
        text = '[Interface]\nPrivateKey = fake\n\n[Socks5]\nBindAddress = 127.0.0.1:18292\n'
        out = container.bind_socks(text, 18300)
        self.assertIn('BindAddress = 0.0.0.0:18300', out)
        self.assertNotIn('127.0.0.1:18292', out)
        self.assertTrue(container.bind_socks('[Interface]\nPrivateKey = fake\n', 18301)
                        .endswith('[Socks5]\nBindAddress = 0.0.0.0:18301\n'))

    def test_one_wireproxy_per_config_with_its_runtime_copy(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            (folder / 'US 136.conf').write_text('[Interface]\nPrivateKey = fake\n', encoding='utf-8')
            (folder / 'nl.conf').write_text('[Interface]\nPrivateKey = fake\n', encoding='utf-8')
            (folder / 'notes.txt').write_text('ignored', encoding='utf-8')
            plan = container.build({'WIREPROXY_CONFIG_DIR': root}, supervisor.place('proton', {}))
        self.assertEqual(plan.routes, [
            {'id': 'proton-us-136', 'upstream': 'socks5://proton:18300'},
            {'id': 'proton-nl', 'upstream': 'socks5://proton:18301'},
        ])
        runtime, content = next(iter(plan.clients[0].files.items()))
        self.assertEqual(plan.clients[0].command, ['wireproxy', '-c', str(runtime)])
        self.assertIn('BindAddress = 0.0.0.0:18300', content)

    def test_no_config_folder_means_no_routes(self):
        plan = container.build({'WIREPROXY_CONFIG_DIR': '/no/such/folder'}, supervisor.place('proton', {}))
        self.assertEqual((plan.clients, plan.routes), ([], []))


if __name__ == '__main__':
    unittest.main()
