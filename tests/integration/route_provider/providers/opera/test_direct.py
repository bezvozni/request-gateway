"""Opera direct adapter: one process, route chosen by proxy username, shared registrations."""
import asyncio
import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from request_gateway.route_provider.providers.opera import direct


class FakeClock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value


class CredentialTests(unittest.IsolatedAsyncioTestCase):
    async def test_reuses_slot_until_lifetime_then_renews(self):
        clock, calls = FakeClock(), []
        def exporter():
            calls.append(1)
            return f'login{len(calls)}', 'secret'
        pool = direct.Credentials(2, exporter, clock)
        first = await pool.get('77.111.244.42')
        self.assertEqual(await pool.get('77.111.244.42'), first)
        self.assertEqual(len(calls), 1)
        clock.value += direct.CREDENTIAL_LIFETIME + 1
        self.assertNotEqual(await pool.get('77.111.244.42'), first)
        self.assertEqual(len(calls), 2)

    async def test_stale_value_renews_once_and_failure_backs_off(self):
        clock, calls = FakeClock(), []
        def exporter():
            calls.append(1)
            if len(calls) > 1:
                raise RuntimeError('opera_registration_failed')
            return 'login', 'secret'
        pool = direct.Credentials(1, exporter, clock)
        value = await pool.get('77.111.244.42')
        # A rejected (407) value triggers renewal; a failed renewal keeps the
        # still-fresh value and does not retry inside the backoff minute.
        self.assertEqual(await pool.get('77.111.244.42', stale=value), value)
        self.assertEqual(await pool.get('77.111.244.42', stale=value), value)
        self.assertEqual(len(calls), 2)

    async def test_no_credential_and_failure_raises_connection_error(self):
        def exporter():
            raise RuntimeError('opera_registration_failed')
        pool = direct.Credentials(1, exporter, FakeClock())
        with self.assertRaises(ConnectionError):
            await pool.get('77.111.244.42')
        with self.assertRaises(ConnectionError):
            await pool.get('77.111.244.42')

    def test_route_names_round_trip(self):
        self.assertEqual(direct.route_address(direct.route_name('77.111.244.42')), '77.111.244.42')
        with self.assertRaises(ValueError):
            direct.route_address('not-an-ip')


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name) / 'endpoints.json'
        self.file.write_text(json.dumps(['77.111.244.42', '77.111.246.18']))
        pool = direct.Credentials(1, lambda: ('login', 'secret'), FakeClock())
        self.adapter = direct.Adapter(direct.Endpoints(self.file), pool)
        self.opened, self.reject = [], set()
        # Stand-in for an Opera server: echo the chosen exit after CONNECT.
        async def echo(reader, writer):
            data = await reader.read(100)
            writer.write(self.current.encode() + b'|' + data)
            await writer.drain()
            writer.close()
        self.upstream = await asyncio.start_server(echo, '127.0.0.1', 0)
        self.addAsyncCleanup(self.upstream.wait_closed)
        self.addCleanup(self.upstream.close)
        port = self.upstream.sockets[0].getsockname()[1]
        async def opener(address, auth, host, port_, context):
            self.opened.append((address, auth, host, port_))
            self.current = address
            reader, writer = await asyncio.open_connection('127.0.0.1', port)
            return reader, writer, b'502' if address in self.reject else b'200'
        self.adapter.opener = opener
        self.server = await asyncio.start_server(self.adapter.proxy, '127.0.0.1', 0)
        self.addAsyncCleanup(self.server.wait_closed)
        self.addCleanup(self.server.close)

    async def request(self, user):
        reader, writer = await asyncio.open_connection('127.0.0.1', self.server.sockets[0].getsockname()[1])
        auth = base64.b64encode(f'{user}:'.encode()).decode()
        writer.write(f'CONNECT example.com:443 HTTP/1.1\r\nProxy-Authorization: Basic {auth}\r\n\r\n'.encode())
        await writer.drain()
        status = await asyncio.wait_for(reader.readline(), 5)
        body = b''
        if b' 200 ' in status:
            await reader.readline()
            writer.write(b'ping')
            await writer.drain()
            body = await asyncio.wait_for(reader.read(100), 5)
        writer.close()
        return status, body

    async def test_username_selects_exit(self):
        with patch.object(direct, 'public_destination', return_value=None):
            status, body = await self.request('77-111-246-18')
        self.assertIn(b' 200 ', status)
        self.assertEqual(body, b'77.111.246.18|ping')
        self.assertEqual(self.opened[0][0], '77.111.246.18')
        self.assertTrue(self.opened[0][1].startswith('Basic '))

    async def test_unknown_route_is_refused_without_upstream(self):
        with patch.object(direct, 'public_destination', return_value=None):
            status, _ = await self.request('10-0-0-1')
        self.assertIn(b' 502 ', status)
        self.assertEqual(self.opened, [])

    async def test_any_route_sticks_and_skips_a_failing_server(self):
        self.reject.add('77.111.244.42')
        with patch.object(direct, 'public_destination', return_value=None):
            _, body = await self.request('any')
            _, again = await self.request('any')
        self.assertEqual(body, b'77.111.246.18|ping')
        self.assertEqual(again, b'77.111.246.18|ping')
        self.assertEqual(self.adapter.sticky, '77.111.246.18')

    async def test_endpoint_file_reload_admits_new_route(self):
        with patch.object(direct, 'public_destination', return_value=None):
            refused, _ = await self.request('77-111-247-34')
            self.file.write_text(json.dumps(['77.111.247.34']))
            import os
            os.utime(self.file, ns=(1, 1))
            admitted, _ = await self.request('77-111-247-34')
        self.assertIn(b' 502 ', refused)
        self.assertIn(b' 200 ', admitted)


if __name__ == '__main__':
    unittest.main()
