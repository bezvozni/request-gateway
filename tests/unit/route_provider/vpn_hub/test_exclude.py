"""Clients may exclude routes by id, service or exit IP: the Hub need not know why."""
from pathlib import Path
import tempfile
import unittest

from request_gateway.route_provider.vpn_hub.server import VPNHub, VPNHubError


class ExcludeTests(unittest.TestCase):
    """What a client excludes is never given, and the Hub is not told why (D-118, D-154)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        providers = [{'id': 'proton-a', 'service': 'proton', 'upstream': 'http://127.0.0.1:1'},
                     {'id': 'opera-a', 'service': 'opera', 'upstream': 'http://127.0.0.1:2'},
                     {'id': 'hide-me-switzerland', 'service': 'hide_me', 'upstream': 'http://127.0.0.1:3'}]
        self.hub = VPNHub({'providers': providers}, Path(self.temp.name))
        for index, provider in enumerate(self.hub.providers.values()):
            provider.healthy, provider.exit_ip = True, f'198.51.100.{index + 1}'

    def test_excluded_service_route_and_exit_ip_are_never_given(self):
        given = {self.hub.next_listed_route('vpn', frozenset({'proton', 'hide-me-switzerland'}))['id'] for _ in range(6)}
        self.assertEqual(given, {'opera-a'})
        given = {self.hub.next_listed_route('vpn', frozenset({'198.51.100.2'}))['id'] for _ in range(6)}
        self.assertEqual(given, {'proton-a', 'hide-me-switzerland'})

    def test_everything_excluded_is_no_healthy_provider(self):
        with self.assertRaises(VPNHubError) as raised:
            self.hub.next_listed_route('vpn', frozenset({'proton', 'opera', 'hide_me'}))
        self.assertEqual(raised.exception.args[0], 'no_healthy_provider')

    def test_parameters_validate(self):
        plain = VPNHub.route_parameters({'domains': ['freelancehunt.com']})
        self.assertEqual(plain, {'domains': ('freelancehunt.com',), 'exclude': frozenset(),
                                 'source': None})
        # ``external`` (a grant for the solver) is the pinggy service's: ignored.
        parsed = VPNHub.route_parameters({'domains': ['www.upwork.com'], 'external': 'yes',
                                          'exclude': ['opera-ip-77-111-246-53', '77.111.246.53']})
        self.assertEqual(parsed['exclude'], frozenset({'opera-ip-77-111-246-53', '77.111.246.53'}))
        self.assertNotIn('external', parsed)
        for bad in ('proton', [1], ['a b'], ['x'] * 257):
            with self.subTest(bad=bad), self.assertRaises(VPNHubError):
                VPNHub.route_parameters({'exclude': bad})
        for bad in ({'domains': ['a/b']}, {'source': 'Tor!'}, []):
            with self.subTest(bad=bad), self.assertRaises(VPNHubError):
                VPNHub.route_parameters(bad)


if __name__ == '__main__':
    unittest.main()
