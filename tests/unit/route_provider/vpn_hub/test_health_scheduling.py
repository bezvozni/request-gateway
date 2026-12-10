"""Isolation and progress regressions for the automatic health checker.

The route provider starts no client and restarts none: it only checks routes."""
import asyncio
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

from request_gateway.route_provider.vpn_hub import health
from request_gateway.route_provider.vpn_hub.server import VPNHub

from tests.support.hub import settle_check_save


class HealthSchedulingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def hub(self, count=2, workers=2):
        providers = [dict(id=f'route-{i}', service='example',
            upstream=f'http://127.0.0.1:{22000+i}') for i in range(count)]
        hub = VPNHub({'providers': providers, 'check_workers': workers}, self.root)
        hub.save_checks = AsyncMock()
        self.addAsyncCleanup(settle_check_save, hub)
        for index, provider in enumerate(hub.providers.values()):
            provider.healthy = True
            provider.exit_ip = f'8.8.8.{index+1}'
        return hub

    async def clean_tasks(self, hub, tasks):
        hub.stop_event.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def test_slow_bandwidth_does_not_serialize_other_combined_checks(self):
        hub = self.hub()
        first, second = hub.providers.values()
        started = asyncio.Event()
        observed_second = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        async def observe(upstream):
            if upstream == second.upstream:
                observed_second.set()
            return first.exit_ip if upstream == first.upstream else second.exit_ip

        def speed(upstream, *_args):
            if upstream == first.upstream:
                loop.call_soon_threadsafe(started.set)
                release.wait(5)
            return dict(download_mbps=1, upload_mbps=1, error=None)

        tasks = []
        try:
            with patch.object(health, 'observe_ip', new=AsyncMock(side_effect=observe)), \
                    patch('request_gateway.route_provider.vpn_hub.speed.bandwidth', side_effect=speed):
                tasks.append(asyncio.create_task(hub.check_connection(first)))
                await asyncio.wait_for(started.wait(), 2)
                tasks.append(asyncio.create_task(hub.check_connection(second)))
                await asyncio.wait_for(observed_second.wait(), 1)
                self.assertFalse(tasks[0].done())
                release.set()
                await asyncio.gather(*tasks)
                self.assertTrue(second.healthy)
                self.assertEqual(second.speed['exit_ip'], second.exit_ip)
        finally:
            release.set()
            await self.clean_tasks(hub, tasks)

    async def test_existing_check_worker_limit_is_preserved(self):
        hub = self.hub(count=4, workers=2)
        entered = asyncio.Event()
        release = asyncio.Event()
        active = maximum = 0

        async def check(provider):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            if active == 2:
                entered.set()
            try:
                await release.wait()
            finally:
                active -= 1

        tasks = []
        try:
            with patch.object(hub, 'check', new=AsyncMock()), \
                    patch.object(hub, 'check_connection', new=AsyncMock(side_effect=check)):
                tasks = [asyncio.create_task(hub.watch_provider(provider))
                    for provider in hub.providers.values()]
                await asyncio.wait_for(entered.wait(), 2)
                await asyncio.sleep(0)
                self.assertEqual(maximum, 2)
                self.assertEqual(active, 2)
        finally:
            release.set()
            await self.clean_tasks(hub, tasks)

    async def test_a_new_routes_first_check_does_not_wait_behind_routine_checks(self):
        hub = self.hub(workers=1)
        first, second = hub.providers.values()
        busy, listed, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def routine(provider):
            busy.set()
            await release.wait()

        async def check(provider):
            if provider is second:
                listed.set()

        tasks = []
        try:
            with patch.object(hub, 'check', new=AsyncMock(side_effect=check)), \
                    patch.object(hub, 'check_connection', new=AsyncMock(side_effect=routine)):
                tasks.append(asyncio.create_task(hub.watch_provider(first)))
                await asyncio.wait_for(busy.wait(), 2)
                tasks.append(asyncio.create_task(hub.watch_provider(second)))
                await asyncio.wait_for(listed.wait(), 1)
                self.assertTrue(second.initialized)
        finally:
            release.set()
            await self.clean_tasks(hub, tasks)

    async def test_transient_cycle_error_does_not_permanently_kill_watcher(self):
        hub = self.hub(count=1)
        provider = next(iter(hub.providers.values()))

        class FastInterval(asyncio.Event):
            async def wait(self):
                if self.is_set():
                    return True
                raise asyncio.TimeoutError

        hub.stop_event = FastInterval()
        calls = 0

        async def check(current):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError('isolated persistence failure')
            self.assertFalse(current.healthy)
            self.assertEqual(current.error, 'OSError')
            self.assertEqual(current.checked_at, 0)
            self.assertTrue(current.initialized)
            current.healthy, current.error = True, None
            hub.stop_event.set()

        with patch.object(hub, 'check', new=AsyncMock()), \
                patch.object(hub, 'check_connection', new=AsyncMock(side_effect=check)):
            await hub.watch_provider(provider)
        self.assertEqual(calls, 2)
        self.assertTrue(provider.healthy)

    async def test_cancellation_waits_for_owned_bandwidth_worker(self):
        hub = self.hub(count=1)
        provider = next(iter(hub.providers.values()))
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def speed(*_args):
            loop.call_soon_threadsafe(started.set)
            release.wait(5)
            return dict(download_mbps=1, upload_mbps=1, error=None)

        task = None
        try:
            with patch.object(health, 'observe_ip', new=AsyncMock(return_value=provider.exit_ip)), \
                    patch('request_gateway.route_provider.vpn_hub.speed.bandwidth', side_effect=speed):
                task = asyncio.create_task(hub.check_connection(provider))
                await asyncio.wait_for(started.wait(), 2)
                task.cancel()
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertTrue(provider.checks)
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertFalse(provider.checks)
        finally:
            release.set()
            if task is not None:
                await self.clean_tasks(hub, [task])
