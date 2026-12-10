"""Trust bootstrap before the route provider admits anyone; it starts no provider."""
import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from request_gateway.route_provider.vpn_hub.server import VPNHub


class BootstrapIOTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    async def test_run_prepares_trust_before_proxy_or_api_admission(self):
        hub = VPNHub({'providers': [], 'proxy_port': 0, 'api_port': 0}, self.root/'cold')
        entered, release, bound = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def prepare():
            entered.set()
            await release.wait()
        proxy = SimpleNamespace(close=Mock(), wait_closed=AsyncMock())
        async def bind(*args, **kwargs):
            bound.set()
            return proxy
        with patch('request_gateway.route_provider.vpn_hub.server.prepare_tls_context', new=AsyncMock(side_effect=prepare)), \
                patch('asyncio.start_server', new=AsyncMock(side_effect=bind)) as listen, \
                patch.object(hub, 'ensure_api_listener', new=AsyncMock()) as api:
            running = asyncio.create_task(hub.run())
            try:
                await asyncio.wait_for(entered.wait(), 1)
                listen.assert_not_awaited()
                api.assert_not_awaited()
                release.set()
                await asyncio.wait_for(bound.wait(), 1)
            finally:
                release.set()
                hub.stop_event.set()
                await running
        listen.assert_awaited_once()
        api.assert_awaited_once()


if __name__ == '__main__': unittest.main()
