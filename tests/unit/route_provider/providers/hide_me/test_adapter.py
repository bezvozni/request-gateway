import unittest
from unittest.mock import patch

from request_gateway.route_provider.providers.hide_me.adapter import Adapter


class HideMeTests(unittest.IsolatedAsyncioTestCase):
    async def test_refreshes_expired_endpoint_without_static_fallback(self):
        adapter = Adapter('USA')
        first = dict(name='USA', host='8.8.8.8', port=10000, ttl=60)
        second = dict(first, port=10001)
        with patch('request_gateway.route_provider.providers.hide_me.adapter.servers', side_effect=[[first], [second]]) as fetch:
            self.assertEqual((await adapter.current())['port'], 10000)
            self.assertEqual((await adapter.current())['port'], 10000)
            adapter.expires = 0
            self.assertEqual((await adapter.current())['port'], 10001)
            self.assertEqual(fetch.call_count, 2)

    async def test_missing_region_fails_closed(self):
        adapter = Adapter('USA')
        with patch('request_gateway.route_provider.providers.hide_me.adapter.servers', return_value=[]):
            with self.assertRaises(ConnectionError):
                await adapter.current()


if __name__ == '__main__':
    unittest.main()
