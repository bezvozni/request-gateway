"""Trust-store construction must not block Hub's event loop or leak a probe."""
import asyncio
import ssl
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

from request_gateway.route_provider import network
from request_gateway.route_provider.network import observe_ip


class TLSContextIOTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # A process cache is deliberately shared by production loops, but each
        # isolated test owns its factory and must not retain another test's value.
        self.context_patch = patch.object(network, '_tls_context', None, create=True)
        self.context_patch.start()
        self.addCleanup(self.context_patch.stop)

    def connection(self):
        reader = Mock()
        reader.readuntil = AsyncMock(return_value=b'HTTP/1.1 200 OK\r\nContent-Length: 7\r\n\r\n')
        reader.readexactly = AsyncMock(return_value=b'8.8.8.8')
        writer = Mock()
        writer.start_tls, writer.drain, writer.wait_closed = AsyncMock(), AsyncMock(), AsyncMock()
        return reader, writer

    async def test_concurrent_and_sequential_probes_reuse_one_default_context(self):
        entered, release = threading.Event(), threading.Event()
        context = object()
        def factory():
            entered.set()
            release.wait(2)
            return context
        reader, writer = self.connection()
        with patch('request_gateway.route_provider.network.open_upstream', new=AsyncMock(return_value=(reader, writer))), \
                patch('request_gateway.route_provider.network.ssl.create_default_context', side_effect=factory) as create:
            probes = [asyncio.create_task(observe_ip('http://127.0.0.1:1')) for _ in range(4)]
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                release.set()
                self.assertEqual(await asyncio.gather(*probes), ['8.8.8.8'] * 4)
                self.assertEqual(await observe_ip('http://127.0.0.1:1'), '8.8.8.8')
            finally:
                release.set()
                await asyncio.gather(*probes, return_exceptions=True)
        create.assert_called_once_with()
        self.assertEqual(writer.start_tls.await_count, 5)
        for call in writer.start_tls.await_args_list:
            self.assertIs(call.args[0], context)
            self.assertEqual(call.kwargs, {'server_hostname': 'api.ipify.org'})

    async def test_failed_initialization_can_be_retried_without_opening_transport(self):
        context = object()
        reader, writer = self.connection()
        with patch('request_gateway.route_provider.network.open_upstream', new=AsyncMock(return_value=(reader, writer))) as connect, \
                patch('request_gateway.route_provider.network.ssl.create_default_context', side_effect=[OSError('trust_store_failed'), context]) as create:
            with self.assertRaisesRegex(OSError, 'trust_store_failed'):
                await observe_ip('http://127.0.0.1:1')
            connect.assert_not_awaited()
            self.assertEqual(await observe_ip('http://127.0.0.1:1'), '8.8.8.8')
            self.assertEqual(await observe_ip('http://127.0.0.1:1'), '8.8.8.8')
        self.assertEqual(create.call_count, 2)

    async def test_prepare_preserves_native_default_certificate_verification(self):
        context = await asyncio.to_thread(ssl.create_default_context)
        original = (context.check_hostname, context.verify_mode, context.verify_flags,
                    context.options, context.cert_store_stats())
        reader, writer = self.connection()
        with patch('request_gateway.route_provider.network.ssl.create_default_context', return_value=context) as create, \
                patch('request_gateway.route_provider.network.open_upstream', new=AsyncMock(return_value=(reader, writer))):
            self.assertIs(await network.prepare_tls_context(), context)
            self.assertEqual(await observe_ip('http://127.0.0.1:1'), '8.8.8.8')
            self.assertIs(await network.prepare_tls_context(), context)
        create.assert_called_once_with()
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual((context.check_hostname, context.verify_mode, context.verify_flags,
                          context.options, context.cert_store_stats()), original)

    async def test_cancelled_prewarm_finishes_only_cache_and_opens_no_late_transport(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        context = object()
        def factory():
            entered.set()
            release.wait(2)
            finished.set()
            return context
        with patch('request_gateway.route_provider.network.open_upstream', new=AsyncMock()) as connect, \
                patch('request_gateway.route_provider.network.ssl.create_default_context', side_effect=factory) as create:
            prewarm = asyncio.create_task(network.prepare_tls_context())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                prewarm.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await prewarm
                release.set()
                self.assertTrue(await asyncio.to_thread(finished.wait, 2))
                self.assertIs(await network.prepare_tls_context(), context)
                connect.assert_not_awaited()
            finally:
                release.set()
                await asyncio.gather(prewarm, return_exceptions=True)
        create.assert_called_once_with()

    async def test_blocked_trust_store_leaves_event_loop_available_for_proxy_health(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        context = object()
        factory_threads = []
        main_thread = threading.get_ident()
        def factory():
            factory_threads.append(threading.get_ident())
            entered.set()
            release.wait(2)
            finished.set()
            return context
        async def health():
            if not await asyncio.to_thread(entered.wait, 2):
                raise AssertionError('factory_not_started')
            available_while_loading = not finished.is_set()
            release.set()
            return available_while_loading
        reader, writer = self.connection()
        with patch('request_gateway.route_provider.network.open_upstream', new=AsyncMock(return_value=(reader, writer))), \
                patch('request_gateway.route_provider.network.ssl.create_default_context', side_effect=factory) as create:
            probe = asyncio.create_task(observe_ip('http://127.0.0.1:1'))
            heartbeat = asyncio.create_task(health())
            try:
                self.assertEqual(await probe, '8.8.8.8')
                self.assertTrue(await heartbeat)
            finally:
                release.set()
                await asyncio.gather(probe, heartbeat, return_exceptions=True)
        create.assert_called_once_with()
        self.assertNotEqual(factory_threads, [main_thread])
        writer.start_tls.assert_awaited_once_with(context, server_hostname='api.ipify.org')
        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()

    async def test_cancel_during_context_construction_never_opens_transport_or_sends_target_request(self):
        entered, release = threading.Event(), threading.Event()
        def factory():
            entered.set()
            release.wait(2)
            return object()
        reader, writer = self.connection()
        with patch('request_gateway.route_provider.network.open_upstream', new=AsyncMock(return_value=(reader, writer))) as connect, \
                patch('request_gateway.route_provider.network.ssl.create_default_context', side_effect=factory):
            probe = asyncio.create_task(observe_ip('http://127.0.0.1:1'))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                probe.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await probe
                connect.assert_not_awaited()
                writer.start_tls.assert_not_awaited()
                writer.write.assert_not_called()
            finally:
                release.set()
                await asyncio.gather(probe, return_exceptions=True)
                # Cancelled to_thread work finishes independently. Join the
                # single-flight loader before this test restores the cache.
                await network.prepare_tls_context()

    async def test_cancel_during_handshake_closes_open_transport_before_any_target_get(self):
        entered = asyncio.Event()
        reader, writer = self.connection()
        async def handshake(*args, **kwargs):
            entered.set()
            await asyncio.Future()
        writer.start_tls.side_effect = handshake
        with patch('request_gateway.route_provider.network.open_upstream', new=AsyncMock(return_value=(reader, writer))), \
                patch('request_gateway.route_provider.network.ssl.create_default_context', return_value=object()):
            probe = asyncio.create_task(observe_ip('http://127.0.0.1:1'))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                probe.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await probe
            finally:
                await asyncio.gather(probe, return_exceptions=True)
        writer.write.assert_not_called()
        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
