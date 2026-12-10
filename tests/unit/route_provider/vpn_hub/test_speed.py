import unittest
from unittest.mock import patch, MagicMock

from request_gateway.route_provider.vpn_hub.speed import bandwidth


class SpeedTests(unittest.TestCase):
    def test_bandwidth_counts_real_body_and_upload(self):
        session = MagicMock()
        download = session.get.return_value.__enter__.return_value
        download.iter_content.return_value = [bytes(32768), bytes(32768)]
        session.post.return_value.raise_for_status.return_value = None
        with patch('request_gateway.route_provider.vpn_hub.speed.requests.Session') as factory:
            factory.return_value.__enter__.return_value = session
            result = bandwidth('http://127.0.0.1:18080', 65536, 65536)
        self.assertIsNone(result['error'])
        self.assertEqual(result['download_bytes'], 65536)
        self.assertEqual(result['upload_bytes'], 65536)
        self.assertGreater(result['download_mbps'], 0)
        self.assertGreater(result['upload_mbps'], 0)
        self.assertFalse(session.trust_env)

    def test_partial_download_is_not_reported_as_success(self):
        session = MagicMock()
        session.get.return_value.__enter__.return_value.iter_content.return_value = [bytes(1024)]
        with patch('request_gateway.route_provider.vpn_hub.speed.requests.Session') as factory:
            factory.return_value.__enter__.return_value = session
            result = bandwidth('http://127.0.0.1:18080', 65536, 0)
        self.assertIsNone(result['download_mbps'])
        self.assertEqual(result['error'], 'ValueError')

    def test_oversized_sample_rejected_before_network(self):
        with patch('request_gateway.route_provider.vpn_hub.speed.requests.Session') as factory:
            with self.assertRaises(ValueError):
                bandwidth('http://127.0.0.1:18080', 100 * 1024 * 1024)
            factory.assert_not_called()


if __name__ == '__main__':
    unittest.main()
