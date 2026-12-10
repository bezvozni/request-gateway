"""A confirmed exit-IP change closes the route's connections; an unknown failure
keeps them. The solver's grants end at the pinggy service, which follows the stream."""
import asyncio
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from request_gateway.route_provider.vpn_hub.server import VPNHub


class EgressRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        config = {'providers': [{'id': 'fixture', 'upstream': 'http://127.0.0.1:1',
                                 'discovery_exit_ip': '8.8.8.8'}]}
        self.hub = VPNHub(config, self.temp.name)
        self.provider = self.hub.providers['fixture']
        self.provider.exit_ip, self.provider.healthy = '8.8.8.8', True

    def attach(self):
        """An open connection on the route."""
        writer = Mock()
        self.provider.writers.add(writer)
        return writer

    async def test_discovery_rejection_of_confirmed_changed_ip_closes_connections(self):
        writer = self.attach()
        generation = self.provider.generation
        with patch('request_gateway.route_provider.vpn_hub.health.observe_ip', new=AsyncMock(return_value='8.8.4.4')):
            await self.hub.check(self.provider)
        self.assertEqual(self.provider.generation, generation+1)
        writer.close.assert_called_once()
        self.assertFalse(self.provider.healthy)
        self.assertIsNone(self.hub.route('fixture'))
        self.assertEqual(self.provider.error, 'ConnectionError')
        self.assertEqual(self.provider.exit_ip, '8.8.4.4')
        self.assertEqual(self.provider.config['discovery_exit_ip'], '8.8.8.8')

    async def test_unknown_probe_timeout_keeps_generation_and_connections(self):
        writer = self.attach()
        generation = self.provider.generation
        with patch('request_gateway.route_provider.vpn_hub.health.observe_ip', new=AsyncMock(side_effect=TimeoutError)):
            await self.hub.check(self.provider)
        self.assertEqual(self.provider.generation, generation)
        self.assertEqual(self.provider.exit_ip, '8.8.8.8')
        writer.close.assert_not_called()
        self.assertFalse(self.provider.healthy)

    async def test_repeated_observation_of_rejected_ip_does_not_invent_another_change(self):
        writer = self.attach()
        generation = self.provider.generation
        with patch('request_gateway.route_provider.vpn_hub.health.observe_ip', new=AsyncMock(return_value='8.8.4.4')):
            await self.hub.check(self.provider)
            await self.hub.check(self.provider)
        self.assertEqual(self.provider.generation, generation+1)
        writer.close.assert_called_once()
        self.assertFalse(self.provider.healthy)

    async def test_accepted_changed_ip_closes_only_what_came_before(self):
        self.provider.config.pop('discovery_exit_ip')
        old_writer = self.attach()
        with patch('request_gateway.route_provider.vpn_hub.health.observe_ip', new=AsyncMock(return_value='8.8.4.4')):
            await self.hub.check(self.provider)
            current_writer = self.attach()
            generation = self.provider.generation
            await self.hub.check(self.provider)
        old_writer.close.assert_called_once()
        self.assertTrue(self.provider.healthy)
        self.assertEqual(self.provider.generation, generation)
        self.assertEqual(self.hub.route('fixture').exit_ip, '8.8.4.4')
        current_writer.close.assert_not_called()

    async def test_overlapping_checks_do_not_close_what_came_after_the_same_change(self):
        self.provider.config.pop('discovery_exit_ip')
        old_writer = self.attach()
        entered = asyncio.Event()
        finish = [asyncio.Event(), asyncio.Event()]
        calls = []
        async def observe(upstream):
            index = len(calls)
            calls.append(upstream)
            if len(calls) == 2:
                entered.set()
            await finish[index].wait()
            return '8.8.4.4'
        with patch('request_gateway.route_provider.vpn_hub.health.observe_ip', new=observe):
            tasks = [asyncio.create_task(self.hub.check(self.provider)) for _ in range(2)]
            try:
                await asyncio.wait_for(entered.wait(), 2)
                finish[0].set()
                await tasks[0]
                current_writer = self.attach()
                generation = self.provider.generation
                finish[1].set()
                await tasks[1]
            finally:
                for event in finish:
                    event.set()
                await asyncio.gather(*tasks, return_exceptions=True)
        self.assertEqual(self.provider.generation, generation)
        current_writer.close.assert_not_called()
        old_writer.close.assert_called_once()


if __name__ == '__main__':
    unittest.main()
