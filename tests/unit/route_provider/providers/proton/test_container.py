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

    def test_ipv6_interface_addresses_and_dns_are_dropped(self):
        text = ('[Interface]\nPrivateKey = fake\nAddress = 10.2.0.2/32, 2a07:b944::2:2/128\n'
                'DNS = 10.2.0.1, 2a07:b944::2:1\n\n[Peer]\nAllowedIPs = 0.0.0.0/0, ::/0\n'
                'Endpoint = 192.0.2.10:51820\n')
        out = container.ipv4_only(text)
        self.assertIn('Address = 10.2.0.2/32\n', out)
        self.assertIn('DNS = 10.2.0.1\n', out)
        self.assertNotIn('2a07', out)
        self.assertIn('AllowedIPs = 0.0.0.0/0, ::/0', out)   # the peer is left as it is
        self.assertIn('Endpoint = 192.0.2.10:51820', out)

    def test_ipv4_configs_and_ipv6_only_ones_are_left_unchanged(self):
        ipv4 = '[Interface]\nPrivateKey = fake\nAddress = 10.2.0.2/32\nDNS = 10.2.0.1\n'
        self.assertEqual(container.ipv4_only(ipv4), ipv4)
        only6 = '[Interface]\nPrivateKey = fake\nAddress = 2a07:b944::2:2/128\nDNS = 2a07:b944::2:1\n'
        self.assertEqual(container.ipv4_only(only6), only6)
        dns6 = '[Interface]\nAddress = 10.2.0.2/32\nDNS = 2a07:b944::2:1\n[Socks5]\n'
        self.assertEqual(container.ipv4_only(dns6), '[Interface]\nAddress = 10.2.0.2/32\n[Socks5]\n')

    def test_the_runtime_copy_has_no_ipv6_address(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / 'nl93.conf').write_text(
                '[Interface]\nPrivateKey = fake\nAddress = 10.2.0.2/32, 2a07:b944::2:2/128\n', encoding='utf-8')
            plan = container.build({'WIREPROXY_CONFIG_DIR': root}, supervisor.place('proton', {}))
        content = next(iter(plan.clients[0].files.values()))
        self.assertIn('Address = 10.2.0.2/32\n', content)
        self.assertNotIn('2a07', content)
        self.assertIn('BindAddress = 0.0.0.0:18300', content)

    def test_no_config_folder_means_no_routes(self):
        plan = container.build({'WIREPROXY_CONFIG_DIR': '/no/such/folder'}, supervisor.place('proton', {}))
        self.assertEqual((plan.clients, plan.routes), ([], []))


if __name__ == '__main__':
    unittest.main()
