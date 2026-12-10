"""The Pinggy tunnel and its grants through network loss and reboots: fake DNS, loopback sockets."""
import asyncio
import json
import os
from pathlib import Path
import socket
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from request_gateway.pinggy import tunnel as external_tunnel
from request_gateway.pinggy.entry import EntryError, PinggyEntry
from request_gateway.pinggy.tunnel import PinggyTunnel


class Routes:
    """The route provider as the entry asks it: one listed route."""
    def route(self, route_id):
        if route_id == 'fixture':
            return dict(id='fixture', exit_ip='8.8.8.8', proxy_url='http://fixture@127.0.0.1:18888', ends_at=None)
        return None


class ExternalRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def tunnel(self):
        tunnel = PinggyTunnel(self.root/'pinggy', 18887, {})
        tunnel.process = SimpleNamespace(poll=lambda: None)
        tunnel.host, tunnel.port = 'fixture.pinggy.io', 1234
        return tunnel

    def hub(self):
        return PinggyEntry({}, self.root, routes=Routes())

    async def healthy(self, tunnel):
        with patch.object(tunnel, '_probe_endpoint', new=AsyncMock(return_value=None)):
            self.assertTrue(await tunnel.refresh_health())

    @staticmethod
    async def grant(hub, *domains):
        return await hub.grant({'route': 'fixture', 'domains': list(domains)})

    def test_destination_is_pro_with_the_token_and_there_is_no_free_fallback(self):
        tunnel = PinggyTunnel(self.root/'pinggy', 18887, {})
        with patch.object(external_tunnel.subprocess, 'Popen') as popen:
            with self.assertRaisesRegex(RuntimeError, 'pinggy_token_missing'):
                tunnel.start()
        popen.assert_not_called()
        self.assertEqual(PinggyTunnel(self.root, 18887, {'token': 'fixture'}).destination(),
                         'fixture+tcp@pro.pinggy.io')
        with patch.dict(os.environ, {'PINGGY_TOKEN': 'fixture-token'}):
            hub = self.hub()
        self.assertEqual(hub.config['token'], 'fixture-token')
        self.assertNotIn('fixture-token', json.dumps(hub.status(), default=str))

    async def test_live_process_without_endpoint_proof_is_not_ready(self):
        tunnel = self.tunnel()
        self.assertFalse(tunnel.ready(), 'a live SSH process is not endpoint readiness')
        self.assertTrue(tunnel.alive())

    async def test_dns_failure_blocks_new_grants_and_recovers_same_endpoint(self):
        hub = self.hub()
        tunnel = hub.tunnel = self.tunnel()
        await self.healthy(tunnel)
        issued = await self.grant(hub, 'example.org')
        grant = hub.grants[issued['grant_id']]
        class Writer:
            def close(inner):
                self.fail('transient health closed active writer')
        writer = Writer()
        grant.writers.add(writer)
        original = (tunnel.process, tunnel.host, tunnel.port, grant.ends)
        with patch.object(tunnel, '_probe_endpoint', new=AsyncMock(return_value='external_dns_unavailable')):
            self.assertFalse(await tunnel.refresh_health())
        self.assertTrue(tunnel.alive())
        self.assertFalse(tunnel.ready())
        with self.assertRaises(EntryError) as caught:
            await self.grant(hub, 'another.example')
        self.assertEqual(caught.exception.code, 'external_bridge_unavailable')
        self.assertIs(hub.grants[grant.id], grant)
        with patch.object(hub, 'restart_external', new=AsyncMock()) as restart:
            async def failed_health():
                hub.stop_event.set()
                return False
            with patch.object(tunnel, 'refresh_health', new=AsyncMock(side_effect=failed_health)):
                await asyncio.wait_for(hub.external_loop(), 1)
            restart.assert_not_awaited()
        self.assertIs(hub.grants[grant.id], grant)
        await self.healthy(tunnel)
        self.assertEqual((tunnel.process, tunnel.host, tunnel.port, grant.ends), original)

    async def test_old_endpoint_file_cannot_restore_ready_or_grant_after_boot(self):
        directory = self.root/'pinggy'
        directory.mkdir()
        (directory/'endpoint.json').write_text(json.dumps(dict(host='old.pinggy.io', port=1234)))
        hub = self.hub()
        hub.tunnel = PinggyTunnel(directory, 18887, {})
        self.assertFalse(hub.tunnel.alive())
        self.assertFalse(hub.tunnel.ready())
        self.assertIsNone(hub.tunnel.host)
        self.assertFalse(hub.grants)
        with self.assertRaises(EntryError) as caught:
            await self.grant(hub, 'example.org')
        self.assertEqual(caught.exception.code, 'external_bridge_unavailable')

    async def test_health_freshness_uses_monotonic_time(self):
        tunnel = self.tunnel()
        await self.healthy(tunnel)
        tunnel._health_checked -= 24
        self.assertTrue(tunnel.ready())
        tunnel._health_checked -= 7
        self.assertFalse(tunnel.ready())

    async def test_operator_health_budget_accepts_valid_407_after_three_seconds(self):
        self.assertEqual(external_tunnel.HEALTH_TIMEOUT_SECONDS, 10.0)
        self.assertEqual(external_tunnel.HEALTH_FRESHNESS_SECONDS, 30.0)
        tunnel = self.tunnel()
        async def delayed_head(*args):
            await asyncio.sleep(3.2)
            return b'HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm="VPN Hub"\r\n\r\n'
        reader = SimpleNamespace(readuntil=AsyncMock(side_effect=delayed_head))
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), close=Mock(), wait_closed=AsyncMock())
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 1234))]
        with patch.object(asyncio.get_running_loop(), 'getaddrinfo', new=AsyncMock(return_value=addresses)), \
                patch('asyncio.open_connection', new=AsyncMock(return_value=(reader, writer))):
            # The same delayed, valid response fails the old 3s deadline, then
            # succeeds within the new production budget without masking failure.
            with patch.object(external_tunnel, 'HEALTH_TIMEOUT_SECONDS', 3.0):
                self.assertFalse(await asyncio.wait_for(tunnel.refresh_health(), 5))
            self.assertEqual(tunnel.health_error, 'external_endpoint_timeout')
            self.assertTrue(await asyncio.wait_for(tunnel.refresh_health(), 5))
        self.assertIsNone(tunnel.health_error)
        self.assertEqual(writer.close.call_count, 2)

    async def test_health_snapshot_is_safe_and_reports_unchecked_ready_stale_and_dead(self):
        tunnel = self.tunnel()
        self.assertEqual(tunnel.health_status(), dict(ready=False, alive=True,
            error='external_endpoint_unchecked', age_seconds=None, checking=False))
        await self.healthy(tunnel)
        ready = tunnel.health_status()
        self.assertEqual(set(ready), {'ready', 'alive', 'error', 'age_seconds', 'checking'})
        self.assertTrue(ready['ready'])
        self.assertTrue(ready['alive'])
        self.assertIsNone(ready['error'])
        self.assertGreaterEqual(ready['age_seconds'], 0)
        self.assertFalse(ready['checking'])
        checked = tunnel._health_checked
        tunnel._health_checked -= 31
        self.assertEqual(tunnel.health_status()['error'], 'external_endpoint_stale')
        self.assertIsNone(tunnel.health_error, 'snapshot must not mutate last probe outcome')
        tunnel._health_checked = checked
        tunnel.process = SimpleNamespace(poll=lambda: 1)
        dead = tunnel.health_status()
        self.assertFalse(dead['alive'])
        self.assertFalse(dead['ready'])
        self.assertEqual(dead['error'], 'external_bridge_unavailable')
        self.assertNotIn('fixture.pinggy.io', json.dumps(dead))
        self.assertNotIn('1234', json.dumps(dead))

    async def test_health_snapshot_preserves_failure_and_filters_unrecognized_error(self):
        tunnel = self.tunnel()
        await self.healthy(tunnel)
        with patch.object(tunnel, '_probe_endpoint', new=AsyncMock(return_value='external_dns_unavailable')):
            self.assertFalse(await tunnel.refresh_health())
        failed = tunnel.health_status()
        self.assertTrue(failed['alive'])
        self.assertFalse(failed['ready'])
        self.assertEqual(failed['error'], 'external_dns_unavailable')
        for raw_error in ('private hostname credentials diagnostic', {'private': 'detail'}):
            tunnel.health_error = raw_error
            filtered = tunnel.health_status()
            self.assertEqual(filtered['error'], 'external_endpoint_unreachable')
            self.assertNotIn('private', json.dumps(filtered))
            self.assertEqual(tunnel.health_error, raw_error)

    async def test_health_snapshot_reports_running_probe_and_changed_endpoint(self):
        tunnel = self.tunnel()
        entered, finish = asyncio.Event(), asyncio.Event()
        async def probe():
            entered.set()
            await finish.wait()
            return None
        with patch.object(tunnel, '_probe_endpoint', new=AsyncMock(side_effect=probe)):
            task = asyncio.create_task(tunnel.refresh_health())
            try:
                await entered.wait()
                self.assertTrue(tunnel.health_status()['checking'])
            finally:
                finish.set()
                await task
        self.assertFalse(tunnel.health_status()['checking'])
        tunnel.port += 1
        changed = tunnel.health_status()
        self.assertFalse(changed['ready'])
        self.assertEqual(changed['error'], 'external_endpoint_unchecked')

    async def test_probe_requires_hub_407_and_sends_no_credentials_or_target_request(self):
        hub = self.hub()
        # The tunnel forwards to the entry.
        server = await asyncio.start_server(hub.entry, '127.0.0.1', 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        tunnel = self.tunnel()
        address = server.sockets[0].getsockname()
        resolve = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', address)])
        with patch.object(asyncio.get_running_loop(), 'getaddrinfo', new=resolve), \
                patch.object(hub, 'route', new=AsyncMock()) as route:
            self.assertTrue(await tunnel.refresh_health())
            route.assert_not_awaited()
        self.assertFalse(hub.grants)
        resolve.assert_awaited_once_with(tunnel.host, tunnel.port, type=socket.SOCK_STREAM)

    async def test_system_dns_failure_is_safe_and_no_fallback_is_attempted(self):
        tunnel = self.tunnel()
        failure = socket.gaierror(11001, 'private resolver diagnostic')
        resolve = AsyncMock(side_effect=failure)
        with patch.object(asyncio.get_running_loop(), 'getaddrinfo', new=resolve), \
                patch('asyncio.open_connection', new=AsyncMock()) as connect:
            self.assertFalse(await tunnel.refresh_health())
        self.assertEqual(tunnel.health_error, 'external_dns_unavailable')
        self.assertNotIn('private', tunnel.health_error)
        resolve.assert_awaited_once()
        connect.assert_not_awaited()

    async def test_simultaneous_refreshes_share_one_probe(self):
        tunnel = self.tunnel()
        entered, finish = asyncio.Event(), asyncio.Event()
        async def probe():
            entered.set()
            await finish.wait()
            return None
        with patch.object(tunnel, '_probe_endpoint', new=AsyncMock(side_effect=probe)) as check:
            tasks = [asyncio.create_task(tunnel.refresh_health()) for _ in range(2)]
            try:
                await entered.wait()
                await asyncio.sleep(0)
                check.assert_awaited_once()
            finally:
                finish.set()
            self.assertEqual(await asyncio.gather(*tasks), [True, True])

    async def test_dns_timeout_keeps_one_resolver_and_opens_no_socket(self):
        tunnel = self.tunnel()
        entered, finish = asyncio.Event(), asyncio.Event()
        async def resolve(*args, **kwargs):
            entered.set()
            await finish.wait()
            return []
        resolver = None
        with patch.object(asyncio.get_running_loop(), 'getaddrinfo', new=AsyncMock(side_effect=resolve)) as lookup, \
                patch('asyncio.open_connection', new=AsyncMock()) as connect, \
                patch('request_gateway.pinggy.tunnel.HEALTH_TIMEOUT_SECONDS', .02):
            try:
                self.assertFalse(await asyncio.wait_for(tunnel.refresh_health(), .5))
                await entered.wait()
                resolver = tunnel._health_resolver
                self.assertFalse(resolver.done())
                self.assertFalse(await asyncio.wait_for(tunnel.refresh_health(), .5))
                lookup.assert_awaited_once()
                connect.assert_not_awaited()
            finally:
                finish.set()
                if resolver is not None:
                    await resolver
            self.assertFalse(await tunnel.refresh_health())
            lookup.assert_awaited_once()

    async def test_response_timeout_and_cancellation_close_owned_connection(self):
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                tunnel = self.tunnel()
                entered = asyncio.Event()
                async def read(*args):
                    entered.set()
                    await asyncio.Event().wait()
                reader = SimpleNamespace(readuntil=AsyncMock(side_effect=read))
                writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), close=Mock(), wait_closed=AsyncMock())
                addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 1234))]
                with patch.object(asyncio.get_running_loop(), 'getaddrinfo', new=AsyncMock(return_value=addresses)), \
                        patch('asyncio.open_connection', new=AsyncMock(return_value=(reader, writer))), \
                        patch('request_gateway.pinggy.tunnel.HEALTH_TIMEOUT_SECONDS', .05):
                    task = asyncio.create_task(tunnel.refresh_health())
                    await asyncio.wait_for(entered.wait(), .5)
                    if cancelled:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    else:
                        self.assertFalse(await asyncio.wait_for(task, .5))
                writer.close.assert_called_once()
                writer.wait_closed.assert_awaited_once()
                self.assertTrue(tunnel._health_task.done())
                self.assertFalse(tunnel.ready())
                sent = writer.write.call_args.args[0].lower()
                self.assertNotIn(b'proxy-authorization', sent)

    async def test_unrelated_http_response_is_not_external_readiness(self):
        for response in (b'HTTP/1.1 200 OK\r\n\r\n',
                b'HTTP/1.1 407 Proxy Error\r\nProxy-Authenticate: Basic realm="different"\r\n\r\n'):
            tunnel = self.tunnel()
            reader = SimpleNamespace(readuntil=AsyncMock(return_value=response))
            writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), close=Mock(), wait_closed=AsyncMock())
            addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 1234))]
            with patch.object(asyncio.get_running_loop(), 'getaddrinfo', new=AsyncMock(return_value=addresses)), \
                    patch('asyncio.open_connection', new=AsyncMock(return_value=(reader, writer))):
                self.assertFalse(await tunnel.refresh_health())
            self.assertEqual(tunnel.health_error, 'external_endpoint_not_proxy')
            writer.close.assert_called_once()

    async def test_ssh_exit_restarts_the_tunnel_and_keeps_its_grants(self):
        hub = self.hub()
        tunnel = hub.tunnel = self.tunnel()
        await self.healthy(tunnel)
        external = await self.grant(hub, 'example.org')
        tunnel.process = SimpleNamespace(poll=lambda: 1)
        async def restart():
            hub.stop_event.set()
        with patch.object(hub, 'restart_external', new=AsyncMock(side_effect=restart)) as replacement:
            await asyncio.wait_for(hub.external_loop(), 1)
        replacement.assert_awaited_once()
        # Only a new address ends grants.
        self.assertIn(external['grant_id'], hub.grants)

    async def test_restart_ends_grants_only_on_a_new_address(self):
        def starting(host):
            def start(tunnel):
                tunnel.process = SimpleNamespace(poll=lambda: None, terminate=lambda: None,
                                                 wait=lambda timeout=None: 0)
                tunnel.host, tunnel.port = host, 1234
            return start
        for host, kept in (('persistent.a.pinggy.link', True), ('new.run.pinggy-free.link', False)):
            with self.subTest(host=host):
                hub = self.hub()
                with patch.object(PinggyTunnel, '_probe_endpoint', new=AsyncMock(return_value=None)):
                    with patch.object(PinggyTunnel, 'start', new=starting('persistent.a.pinggy.link')):
                        await hub.restart_external()
                    external = await self.grant(hub, 'example.org')
                    with patch.object(PinggyTunnel, 'start', new=starting(host)):
                        await hub.restart_external()
                self.assertEqual(external['grant_id'] in hub.grants, kept)
                self.assertTrue(hub.tunnel.ready())

    async def test_offline_start_failure_then_new_start_recovers_without_hub_restart(self):
        hub = self.hub()
        attempts = 0
        def start(tunnel):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError('private offline detail')
            tunnel.process = SimpleNamespace(poll=lambda: None)
            tunnel.host, tunnel.port = 'recovered.pinggy.io', 1234
        with patch.object(PinggyTunnel, 'start', new=start), \
                patch.object(PinggyTunnel, '_probe_endpoint', new=AsyncMock(return_value=None)):
            with self.assertRaises(OSError):
                await hub.restart_external()
            self.assertFalse(hub.tunnel.ready())
            self.assertFalse(hub.status()['external_ready'])
            self.assertFalse(hub.grants)
            await hub.restart_external()
            self.assertTrue(hub.status()['external_ready'])
            grant = await self.grant(hub, 'example.org')
        self.assertEqual(attempts, 2)
        self.assertEqual(grant['exit_ip'], '8.8.8.8')
        self.assertTrue(grant['external_proxy_url'].endswith('@recovered.pinggy.io:1234'))

    async def test_unexpected_probe_failure_is_safe_and_next_refresh_can_recover(self):
        tunnel = self.tunnel()
        with patch.object(tunnel, '_probe_endpoint', new=AsyncMock(side_effect=RuntimeError('private detail'))):
            self.assertFalse(await tunnel.refresh_health())
        self.assertEqual(tunnel.health_error, 'external_endpoint_unreachable')
        await self.healthy(tunnel)


if __name__ == '__main__': unittest.main()
