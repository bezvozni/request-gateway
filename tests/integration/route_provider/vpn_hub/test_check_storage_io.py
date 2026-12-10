"""Owned checks snapshots and file writes, isolated from real providers/state."""
import asyncio
from copy import deepcopy
import json
import socket
import time
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from request_gateway.route_provider.vpn_hub.server import VPNHub, Provider

from tests.support.hub import settle_check_save


class CheckStorageIOTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.hub = VPNHub({'providers': [{'id': 'fixture', 'upstream': 'http://127.0.0.1:1'}]},
                          Path(self.temp.name))
        self.provider = self.hub.providers['fixture']
        self.addAsyncCleanup(settle_check_save, self.hub)
        self.provider.speed = {'samples': [{'fixture': 1}]}
        self.target = self.hub.state/'checks.json'
        self.pending = self.hub.state/'checks.tmp'
        self.target.write_text('{"old":true}')
        app = web.Application()
        app.router.add_route('*', '/{path:.*}', self.hub.api)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.proxy = await asyncio.start_server(self.hub.proxy, '127.0.0.1', 0)
        self.addAsyncCleanup(self.proxy.wait_closed)
        self.addCleanup(self.proxy.close)

    async def save(self):
        # Keep the old synchronous implementation exercisable for red proof.
        result = self.hub.save_checks()
        if result is not None:
            await result

    async def assert_network_responds(self):
        response = await asyncio.wait_for(self.client.get('/v1/routes'), 1)
        self.assertEqual(response.status, 200)
        reader, writer = await asyncio.wait_for(asyncio.open_connection(
            '127.0.0.1', self.proxy.sockets[0].getsockname()[1]), 1)
        try:
            writer.write(b'CONNECT fixture.invalid:443 HTTP/1.1\r\nHost: fixture.invalid\r\n\r\n')
            await writer.drain()
            self.assertIn(b' 407 ', await asyncio.wait_for(reader.readline(), 1))
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_large_snapshot_serves_api_before_all_routes_are_copied(self):
        entered = threading.Event()
        copied, observed = [], {}
        count = 32

        class SlowReport(dict):
            def __deepcopy__(report, memo):
                copied.append(report['route'])
                entered.set()
                # Model expensive per-route history without real provider I/O.
                time.sleep(.002)
                return deepcopy(dict(report), memo)

        for index in range(count):
            provider = Provider({'id': f'copy-{index}', 'upstream': 'http://127.0.0.1:1'})
            provider.speed = SlowReport(route=index)
            self.hub.providers[provider.id] = provider

        def request():
            connection = None
            try:
                if not entered.wait(2):
                    raise TimeoutError('snapshot never started')
                connection = socket.create_connection((self.client.host, self.client.port), timeout=2)
                connection.sendall(b'GET /v1/routes HTTP/1.1\r\nHost: fixture\r\nConnection: close\r\n\r\n')
                response = connection.recv(1)
                observed['copies_at_response'] = len(copied)
                while chunk := connection.recv(4096):
                    response += chunk
                observed['status'] = int(response.split(b'\r\n', 1)[0].split()[1])
            except BaseException as error:
                observed['error'] = type(error).__name__
            finally:
                if connection is not None:
                    connection.close()

        controller = threading.Thread(target=request)
        controller.start()
        try:
            await self.save()
            await asyncio.to_thread(controller.join, 3)
        finally:
            entered.set()
            controller.join(3)
        self.assertFalse(controller.is_alive())
        self.assertNotIn('error', observed)
        self.assertEqual(observed['status'], 200)
        self.assertLess(observed['copies_at_response'], count,
                        'the routes list waited for the entire pool history copy')
        self.assertEqual(len(json.loads(self.target.read_text())), count+1)

    async def test_changes_during_snapshot_are_flushed_before_waiters_finish(self):
        original_copy, original_write = deepcopy, self.hub._write_checks
        writes, waiters = [], []
        changed = False

        def mutate():
            self.provider.speed['samples'][0]['fixture'] = 2
            waiters.append(asyncio.create_task(self.save()))

        def copy(value):
            nonlocal changed
            result = original_copy(value)
            if not changed:
                changed = True
                asyncio.get_running_loop().call_soon(mutate)
            return result

        def write(saved):
            writes.append(saved)
            original_write(saved)

        with patch('request_gateway.route_provider.vpn_hub.check_store.deepcopy', side_effect=copy), \
                patch.object(self.hub, '_write_checks', side_effect=write):
            await self.save()
            await asyncio.gather(*waiters)
        saved = json.loads(self.target.read_text())['fixture']
        self.assertEqual(saved['speed']['samples'][0]['fixture'], 2)
        self.assertEqual(writes[0]['fixture']['speed']['samples'][0]['fixture'], 1)

    async def test_provider_membership_change_during_snapshot_is_saved(self):
        original_copy = deepcopy
        changed = False

        def mutate():
            del self.hub.providers['fixture']
            provider = Provider({'id': 'replacement', 'upstream': 'http://127.0.0.1:1'})
            provider.speed = {'samples': [2]}
            self.hub.providers[provider.id] = provider

        def copy(value):
            nonlocal changed
            result = original_copy(value)
            if not changed:
                changed = True
                asyncio.get_running_loop().call_soon(mutate)
            return result

        with patch('request_gateway.route_provider.vpn_hub.check_store.deepcopy', side_effect=copy):
            await self.save()
        self.assertEqual(set(json.loads(self.target.read_text())), {'replacement'})

    async def test_blocked_checks_write_keeps_api_and_proxy_responsive(self):
        entered, release = threading.Event(), threading.Event()
        original = Path.write_text
        def blocked(path, *args, **kwargs):
            if path == self.pending:
                entered.set()
                release.wait(4)
            return original(path, *args, **kwargs)
        bailout = threading.Timer(2.5, release.set)
        bailout.start()
        try:
            with patch.object(Path, 'write_text', new=blocked):
                saving = asyncio.create_task(self.save())
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    self.assertFalse(release.is_set(), 'checks write blocked event loop until bailout')
                    await self.assert_network_responds()
                    self.assertFalse(release.is_set(), 'network handling waited for the write')
                    self.assertFalse(saving.done())
                finally:
                    release.set()
                    await saving
        finally:
            release.set()
            bailout.cancel()
            bailout.join()

    async def test_nested_snapshot_is_independent_and_waiters_coalesce_latest(self):
        entered, release = threading.Event(), threading.Event()
        second_entered, second_release = threading.Event(), threading.Event()
        snapshots, threads, copied_on = [], [], []
        self.provider.speed = {'durations': [1]}
        original = self.hub._write_checks
        def copy_on_loop(value):
            copied_on.append(threading.get_ident())
            return deepcopy(value)
        def write(saved):
            threads.append(threading.get_ident())
            gate = release if not snapshots else second_release
            (entered if not snapshots else second_entered).set()
            if not gate.wait(4):
                raise TimeoutError('fixture writer gate')
            snapshots.append(deepcopy(saved))
            original(saved)
        tasks = []
        with patch.object(self.hub, '_write_checks', side_effect=write), \
                patch('request_gateway.route_provider.vpn_hub.check_store.deepcopy', side_effect=copy_on_loop):
            tasks.append(asyncio.create_task(self.save()))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                self.provider.speed['durations'][0] = 2
                tasks.extend(asyncio.create_task(self.save()) for _ in range(8))
                await asyncio.sleep(0)
                self.assertEqual(len(copied_on), 1, 'waiters queued independent large copies')
                release.set()
                self.assertTrue(await asyncio.to_thread(second_entered.wait, 2))
                self.assertTrue(all(not task.done() for task in tasks), 'save returned before latest write')
            finally:
                release.set()
                second_release.set()
                await asyncio.gather(*tasks)
        self.assertEqual(len(snapshots), 2)
        self.assertEqual([s['fixture']['speed']['durations'][0] for s in snapshots], [1, 2])
        self.assertEqual(copied_on, [threading.get_ident()]*2)
        self.assertTrue(all(thread != threading.get_ident() for thread in threads))
        self.assertEqual(json.loads(self.target.read_text()), snapshots[-1])

    async def test_cancel_waits_atomic_replace_even_when_shutdown_is_admitted(self):
        entered, release = threading.Event(), threading.Event()
        original = Path.replace
        def replace(path, destination):
            if path == self.pending:
                entered.set()
                if not release.wait(4):
                    raise TimeoutError('fixture replace gate')
            return original(path, destination)
        with patch.object(Path, 'replace', new=replace):
            saving = asyncio.create_task(self.save())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                saving.cancel()
                await asyncio.sleep(.02)
                self.assertFalse(saving.done(), 'cancel abandoned a live file writer')
                self.assertEqual(json.loads(self.target.read_text()), {'old': True})
                self.assertEqual((await self.client.post('/v1/shutdown')).status, 200)
                await self.assert_network_responds()
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await saving
        self.assertEqual(json.loads(self.target.read_text())['fixture']['speed'], self.provider.speed)
        self.assertFalse(self.pending.exists())
        self.assertEqual(self.hub.check_storage_io.pending, 0)
        before = self.target.read_bytes()
        await asyncio.sleep(.02)
        self.assertEqual(self.target.read_bytes(), before)

    async def test_failed_replace_keeps_old_file_then_retries(self):
        original = Path.replace
        def fail(path, destination):
            if path == self.pending:
                raise OSError('fixture replace failed')
            return original(path, destination)
        with patch.object(Path, 'replace', new=fail):
            with self.assertRaises(OSError):
                await self.save()
        self.assertEqual(json.loads(self.target.read_text()), {'old': True})
        self.assertEqual(json.loads(self.pending.read_text())['fixture']['speed'], self.provider.speed)
        await self.save()
        self.assertEqual(json.loads(self.target.read_text())['fixture']['speed'], self.provider.speed)
        self.assertFalse(self.pending.exists())

    async def test_stop_flushes_accepted_latest_but_admits_no_new_periodic_writes(self):
        entered, release = threading.Event(), threading.Event()
        original, writes = self.hub._write_checks, []
        def write(saved):
            if not writes:
                entered.set()
                if not release.wait(4):
                    raise TimeoutError('fixture writer gate')
            writes.append(saved)
            original(saved)
        tasks = []
        with patch.object(self.hub, '_write_checks', side_effect=write):
            first = asyncio.create_task(self.save())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                self.provider.speed['samples'][0]['fixture'] = 2
                tasks.append(asyncio.create_task(self.save()))
                await asyncio.sleep(0)
                revision = self.hub._check_save_revision
                self.hub.stop_event.set()
                tasks.extend(asyncio.create_task(self.save()) for _ in range(3))
                first.cancel()
                await asyncio.sleep(.02)
                self.assertFalse(first.done())
                self.assertEqual(self.hub._check_save_revision, revision)
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await first
                await asyncio.gather(*tasks)
            await self.save()
        self.assertEqual(len(writes), 2)
        self.assertEqual(json.loads(self.target.read_text())['fixture']['speed']['samples'][0]['fixture'], 2)
        self.assertEqual(self.hub.check_storage_io.pending, 0)


if __name__ == '__main__': unittest.main()
