import asyncio
import base64
import ipaddress
import socket
import ssl
import threading
from urllib.parse import unquote, urlsplit

from request_gateway.shared.domains import under_any


_tls_context = None
_tls_context_lock = threading.Lock()


def _prepare_tls_context():
    global _tls_context
    with _tls_context_lock:
        if _tls_context is None:
            # Publish only a fully initialized context. Probes share it read-only;
            # a failed factory leaves the next caller able to retry initialization.
            _tls_context = ssl.create_default_context()
        return _tls_context


async def prepare_tls_context():
    """Prepare the process's default client context before admitting traffic."""
    if _tls_context is not None:
        return _tls_context
    # Windows trust-store loading can hold the GIL even from a worker. Bootstrap
    # calls this before binding; later probes reuse the unmodified context.
    return await asyncio.to_thread(_prepare_tls_context)


HEADERS_SECONDS = 20   # an answer's head, the CONNECT answer of an upstream proxy included


async def headers(reader):
    return await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), HEADERS_SECONDS)


async def close(writer):
    if writer is not None:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), 2)
        except (OSError, asyncio.TimeoutError):
            pass


async def public_destination(host, port, allowed=()):
    host = host.rstrip('.').lower()
    if not host or port not in (80, 443):
        raise ValueError('denied_destination')
    if allowed and not under_any(host, allowed):
        raise ValueError('denied_destination')
    addresses = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM), 10)
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise ValueError('denied_destination')


async def open_upstream(upstream, host, port):
    parsed = urlsplit(upstream)
    reader, writer = await asyncio.wait_for(asyncio.open_connection(parsed.hostname, parsed.port), 15)
    try:
        if parsed.scheme == 'http':
            extra = ''
            if parsed.username is not None:
                credentials = unquote(parsed.username) + ':' + unquote(parsed.password or '')
                auth = base64.b64encode(credentials.encode()).decode()
                extra = f'Proxy-Authorization: Basic {auth}\r\n'
            writer.write((f'CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n' + extra + '\r\n').encode())
            await writer.drain()
            response = await headers(reader)
            if response.split(b'\r\n', 1)[0].split()[1] != b'200':
                raise ConnectionError('upstream_connect_rejected')
        elif parsed.scheme in ('socks5', 'socks5h'):
            if parsed.username:
                raise ValueError('upstream_socks_auth_not_supported')
            writer.write(b'\x05\x01\x00')
            await writer.drain()
            if await reader.readexactly(2) != b'\x05\x00':
                raise ConnectionError('upstream_socks_auth_rejected')
            name = host.encode('idna')
            if len(name) > 255:
                raise ValueError('hostname_too_long')
            writer.write(b'\x05\x01\x00\x03' + bytes([len(name)]) + name + port.to_bytes(2, 'big'))
            await writer.drain()
            reply = await reader.readexactly(4)
            if reply[:2] != b'\x05\x00':
                raise ConnectionError('upstream_socks_connect_rejected')
            if reply[3] == 1:
                await reader.readexactly(4)
            elif reply[3] == 4:
                await reader.readexactly(16)
            elif reply[3] == 3:
                await reader.readexactly((await reader.readexactly(1))[0])
            else:
                raise ConnectionError('upstream_socks_bad_reply')
            await reader.readexactly(2)
        else:
            raise ValueError('unsupported_upstream_scheme')
        return reader, writer
    except BaseException:
        await close(writer)
        raise


async def observe_ip(upstream):
    writer = None
    try:
        # Finish context initialization before opening a transport, so a cancelled
        # caller cannot leave a late probe behind when the worker finishes.
        context = await prepare_tls_context()
        reader, writer = await open_upstream(upstream, 'api.ipify.org', 443)
        await asyncio.wait_for(writer.start_tls(context, server_hostname='api.ipify.org'), 15)
        writer.write(b'GET / HTTP/1.1\r\nHost: api.ipify.org\r\nConnection: close\r\n\r\n')
        await writer.drain()
        head = await headers(reader)
        if head.split(b'\r\n', 1)[0].split()[1] != b'200':
            raise ConnectionError('ip_probe_http_error')
        fields = {}
        for line in head.decode('latin-1').split('\r\n')[1:]:
            if ':' in line:
                key, value = line.split(':', 1)
                fields[key.lower()] = value.strip().lower()
        if 'chunked' in fields.get('transfer-encoding', ''):
            chunks = []
            while True:
                line = await asyncio.wait_for(reader.readline(), 15)
                size = int(line.split(b';', 1)[0].strip(), 16)
                if not size:
                    break
                if sum(map(len, chunks)) + size > 1024:
                    raise ValueError('ip_probe_response_too_large')
                chunks.append(await asyncio.wait_for(reader.readexactly(size), 15))
                if await reader.readexactly(2) != b'\r\n':
                    raise ValueError('invalid_chunk')
            body = b''.join(chunks)
        elif 'content-length' in fields:
            size = int(fields['content-length'])
            if not 0 < size <= 1024:
                raise ValueError('ip_probe_response_too_large')
            body = await asyncio.wait_for(reader.readexactly(size), 15)
        else:
            body = await asyncio.wait_for(reader.read(1025), 15)
        address = ipaddress.ip_address(body.decode().strip())
        if not address.is_global:
            raise ValueError('non_public_egress')
        return str(address)
    finally:
        await close(writer)


async def pipe(reader, writer, counter=None, key=None):
    while data := await reader.read(65536):
        if counter is not None:
            counter[key] = counter.get(key, 0) + len(data)
        writer.write(data)
        await writer.drain()


async def relay(client_reader, client_writer, remote_reader, remote_writer, counter=None):
    # counter, when given, accumulates client payload bytes as 'up'/'down'.
    tasks = [asyncio.create_task(pipe(client_reader, remote_writer, counter, 'up')),
             asyncio.create_task(pipe(remote_reader, client_writer, counter, 'down'))]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
