"""A managed solve against the route provider and pinggy APIs on loopback.

Split from ``tests/unit/human_emulator/test_session.py``: this class opens real
loopback servers, the rest of that file runs on fakes.
"""
import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from aiohttp import web
from aiohttp.test_utils import TestServer

from request_gateway.human_emulator.errors import SolverError
from request_gateway.pinggy.client import PinggyClient
from request_gateway.pinggy.entry import PinggyEntry
from request_gateway.route_provider.vpn_hub import VPNHubClient
from request_gateway.route_provider.vpn_hub.server import VPNHub

from tests.unit.human_emulator.test_session import http_for, managed, solver


class HubHTTPIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_apis_managed_lifecycle_and_a_refused_grant(self):
        # Routes from the route provider, the grant from the pinggy service.
        with tempfile.TemporaryDirectory() as directory:
            hub = VPNHub({'providers': [{'id': 'fixture', 'upstream': 'http://127.0.0.1:25000'}]}, directory)
            hub.providers['fixture'].healthy = True
            hub.providers['fixture'].exit_ip = '8.8.8.8'
            app = web.Application()
            app.router.add_route('*', '/{path:.*}', hub.api)
            async with TestServer(app) as server:
                client = VPNHubClient(str(server.make_url('')).rstrip('/'))
                entry = PinggyEntry({}, Path(directory) / 'pinggy', routes=client)
                entry.tunnel = Mock(host='bridge.example', port=1234)
                entry.tunnel.ready.return_value = True
                entry_app = web.Application()
                entry_app.router.add_route('*', '/{path:.*}', entry.api)
                entry_server = TestServer(entry_app)
                await entry_server.start_server()
                self.addAsyncCleanup(entry_server.close)
                grants = PinggyClient(str(entry_server.make_url('')).rstrip('/'))
                paid = solver()
                # The session manager holds the route; ManagedSession solves on it.
                taken = await asyncio.to_thread(client.next, domains=paid.domains)
                self.assertEqual(taken['id'], 'fixture')
                session = managed(paid, grants=grants, route=taken, http=http_for(taken))
                await session.solve_async('https://upwork.com/')
                external = paid.solve.call_args.args[1]
                self.assertTrue(external.endswith('@bridge.example:1234'))
                # The grant ended with the solve.
                self.assertFalse(entry.grants)
                await asyncio.to_thread(session.close)
                self.assertIsNotNone(hub.route('fixture'))
                entry.tunnel.ready.return_value = False
                refused_solver = solver()
                refused = managed(refused_solver, grants=grants, route=taken, http=http_for(taken))
                with self.assertRaisesRegex(SolverError, '^external_bridge_unavailable$'):
                    await refused.solve_async('https://upwork.com/')
                refused_solver.solve.assert_not_called()
                self.assertFalse(entry.grants)


if __name__ == '__main__':
    unittest.main()
