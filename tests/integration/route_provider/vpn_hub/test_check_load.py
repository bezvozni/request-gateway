"""Routine health checks must not cost a bandwidth sample and a file rewrite each."""
import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from request_gateway.route_provider.vpn_hub.server import VPNHub

from tests.support.hub import settle_check_save


class CheckLoadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.hub = VPNHub({'providers': [{'id': 'fixture', 'upstream': 'http://127.0.0.1:1'}],
                           'checks_save_interval': 0.3, 'speed_interval': 1800},
                          Path(self.temp.name))
        self.provider = self.hub.providers['fixture']
        self.addAsyncCleanup(settle_check_save, self.hub)
        self.provider.exit_ip = '198.51.100.7'

    def test_speed_due_only_when_stale_failed_or_ip_changed(self):
        p = self.provider
        p.speed = None
        self.assertTrue(self.hub.speed_due(p))
        p.speed = {'measured_at': time.time(), 'exit_ip': '198.51.100.7', 'error': None}
        self.assertFalse(self.hub.speed_due(p))
        p.speed['error'] = 'TimeoutError'
        self.assertTrue(self.hub.speed_due(p))
        p.speed = {'measured_at': time.time() - 1801, 'exit_ip': '198.51.100.7', 'error': None}
        self.assertTrue(self.hub.speed_due(p))
        p.speed = {'measured_at': time.time(), 'exit_ip': '203.0.113.9', 'error': None}
        self.assertTrue(self.hub.speed_due(p))

    async def test_check_connection_skips_fresh_speed_sample(self):
        p = self.provider
        p.speed = {'measured_at': time.time(), 'exit_ip': '198.51.100.7', 'error': None}
        async def healthy(provider):
            provider.healthy = True
        with patch.object(self.hub, 'check', healthy), \
             patch.object(self.hub, '_connection_bandwidth') as bandwidth:
            await self.hub.check_connection(p)
        bandwidth.assert_not_called()

    async def test_routine_saves_are_coalesced_and_explicit_save_is_immediate(self):
        writes = []
        original = self.hub._write_checks
        def counted(saved):
            writes.append(time.monotonic())
            original(saved)
        with patch.object(self.hub, '_write_checks', counted):
            for _ in range(20):
                self.hub.schedule_check_save()
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            self.assertLessEqual(len(writes), 2)
            started = time.monotonic()
            await asyncio.wait_for(self.hub.save_checks(), 1)
            self.assertLess(time.monotonic() - started, 0.25)
            self.assertTrue((self.hub.state/'checks.json').exists())
            task = self.hub._check_save_task
            if task is not None:
                await asyncio.wait_for(task, 2)
        self.assertIn('fixture', json.loads((self.hub.state/'checks.json').read_text()))

    async def test_pending_routine_save_flushes_on_stop(self):
        self.hub._check_saved_at = time.monotonic()
        self.hub.checks_written = False
        self.hub.config['checks_save_interval'] = 60
        self.hub.schedule_check_save()
        await asyncio.sleep(0.05)
        self.assertFalse((self.hub.state/'checks.json').exists())
        self.hub.stop_event.set()
        await asyncio.wait_for(self.hub._check_save_task, 2)
        self.assertTrue((self.hub.state/'checks.json').exists())


class RelayCounterTests(unittest.IsolatedAsyncioTestCase):
    async def test_relay_counts_both_directions(self):
        from request_gateway.route_provider.network import relay
        async def echo(reader, writer):
            data = await reader.read(100)
            writer.write(data * 2)
            await writer.drain()
            writer.close()
        server = await asyncio.start_server(echo, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]
        async def front(reader, writer):
            remote_reader, remote_writer = await asyncio.open_connection('127.0.0.1', port)
            await relay(reader, writer, remote_reader, remote_writer, self.counter)
            writer.close()
        self.counter = {}
        proxy = await asyncio.start_server(front, '127.0.0.1', 0)
        reader, writer = await asyncio.open_connection('127.0.0.1', proxy.sockets[0].getsockname()[1])
        writer.write(b'hello')
        await writer.drain()
        self.assertEqual(await asyncio.wait_for(reader.read(100), 2), b'hellohello')
        writer.close()
        await asyncio.sleep(0.1)
        proxy.close(); server.close()
        self.assertEqual(self.counter, {'up': 5, 'down': 10})


if __name__ == '__main__':
    unittest.main()
