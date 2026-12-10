"""One process for many Opera routes.

opera-proxy registers a device and prints credentials that every Opera
sec-tunnel server accepts; each server is a distinct exit IP. This adapter
keeps a few such credentials and serves every endpoint on one loopback port.
The route is chosen by the proxy username: http://77-111-244-42:route@127.0.0.1:PORT
(requests sends no proxy credentials without a password, hence ":route")
exits through 77.111.244.42. No per-route process, no per-route registration.

Credentials live only in this process's memory; they are never written to
disk, logs or the endpoint file.
"""
import argparse
import asyncio
import base64
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parents[3]  # the repository root: holds the request_gateway package
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

from request_gateway.route_provider.network import close, headers, public_destination, relay  # noqa: E402

# OPERA_PROXY_BINARY points a Linux container at its own opera-proxy build.
BINARY = Path(os.environ.get('OPERA_PROXY_BINARY') or ROOT / ('opera-proxy.exe' if os.name == 'nt' else 'opera-proxy'))
PEER = 'eu0.sec-tunnel.com'  # servers present *.sec-tunnel.com without SNI routing
CREDENTIAL_LIFETIME = 3 * 3600  # opera-proxy itself refreshes every 4 h
EXPORT = re.compile(r'^#?proxy https://([^:@/]+):([^@/]+)@', re.M)


def export_credential(region='EU', timeout=60):
    """Run one opera-proxy registration and return (login, password)."""
    response = subprocess.run([str(BINARY), '-country', region, '-dp-export', '-init-retries', '3',
        '-init-retry-interval', '10s', '-timeout', '20s'], capture_output=True, text=True,
        timeout=timeout)
    match = EXPORT.search(response.stdout or '')
    if response.returncode or not match:
        raise RuntimeError('opera_registration_failed')
    return match.group(1), match.group(2)


def route_name(address):
    return str(ipaddress.IPv4Address(address)).replace('.', '-')


def route_address(name):
    return str(ipaddress.IPv4Address(name.replace('-', '.')))


class Credentials:
    """A small pool of registrations; each endpoint sticks to one slot."""

    def __init__(self, size, exporter=export_credential, now=time.monotonic):
        self.slots = [None] * max(1, size)  # (auth_header, obtained_at)
        self.locks = [asyncio.Lock() for _ in self.slots]
        self.failed_at = [0.0] * len(self.slots)
        self.exporter, self.now = exporter, now

    def slot(self, address):
        digest = hashlib.sha256(address.encode()).digest()
        return int.from_bytes(digest[:4], 'big') % len(self.slots)

    async def get(self, address, stale=None):
        index = self.slot(address)
        async with self.locks[index]:
            current = self.slots[index]
            fresh = current and self.now() - current[1] < CREDENTIAL_LIFETIME
            if fresh and current[0] != stale:
                return current[0]
            # One registration attempt per slot per minute, whatever the load.
            if self.now() - self.failed_at[index] < 60:
                if current:
                    return current[0]
                raise ConnectionError('opera_registration_backoff')
            try:
                login, password = await asyncio.to_thread(self.exporter)
            except Exception:
                self.failed_at[index] = self.now()
                if current and fresh:
                    return current[0]
                raise ConnectionError('opera_registration_failed') from None
            value = 'Basic ' + base64.b64encode(f'{login}:{password}'.encode()).decode()
            self.slots[index] = (value, self.now())
            return value

    def ready(self):
        return sum(1 for item in self.slots if item)


class Endpoints:
    """Allowed exit addresses, re-read when the file changes."""

    def __init__(self, path):
        self.path, self.mtime, self.allowed = Path(path), None, set()

    def get(self):
        try:
            mtime = self.path.stat().st_mtime_ns
        except OSError:
            return self.allowed
        if mtime != self.mtime:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            self.allowed = {str(ipaddress.IPv4Address(item)) for item in data
                            if ipaddress.ip_address(item).is_global}
            self.mtime = mtime
        return self.allowed


async def open_opera(address, auth, host, port, context):
    reader, writer = await asyncio.wait_for(asyncio.open_connection(
        address, 443, ssl=context, server_hostname=PEER), 15)
    try:
        writer.write((f'CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n'
                      f'Proxy-Authorization: {auth}\r\n\r\n').encode())
        await writer.drain()
        head = await asyncio.wait_for(headers(reader), 20)
        status = head.split(b'\r\n', 1)[0].split()[1]
        return reader, writer, status
    except BaseException:
        await close(writer)
        raise


class Adapter:
    def __init__(self, endpoints, credentials):
        self.endpoints, self.credentials = endpoints, credentials
        self.context = ssl.create_default_context()
        self.sticky = None  # current exit of the 'any' health route
        self.opener = open_opera

    async def connect(self, address, host, port):
        auth = await self.credentials.get(address)
        remote_reader, remote, status = await self.opener(address, auth, host, port, self.context)
        if status == b'407':
            # The registration expired early: renew this slot once and retry.
            await close(remote)
            auth = await self.credentials.get(address, stale=auth)
            remote_reader, remote, status = await self.opener(address, auth, host, port, self.context)
        if status != b'200':
            await close(remote)
            raise ConnectionError('opera_connect_rejected')
        return remote_reader, remote

    async def connect_any(self, host, port):
        # The adapter's own health route: stays on one exit while it works, so
        # one bad server never makes the Hub restart the adapter for all routes.
        allowed = sorted(self.endpoints.get(), key=ipaddress.IPv4Address)
        if not allowed:
            raise ConnectionError('no_endpoints')
        start = allowed.index(self.sticky) if self.sticky in allowed else 0
        for address in (allowed[(start + step) % len(allowed)] for step in range(min(5, len(allowed)))):
            try:
                result = await self.connect(address, host, port)
            except (OSError, ConnectionError, asyncio.TimeoutError, IndexError, ValueError):
                continue
            self.sticky = address
            return result
        raise ConnectionError('no_working_endpoint')

    async def proxy(self, reader, writer):
        remote = None
        established = False
        try:
            raw = await asyncio.wait_for(headers(reader), 30)
            lines = raw.decode('latin-1').split('\r\n')
            method, target, _ = lines[0].split(' ', 2)
            if method != 'CONNECT':
                raise ValueError('connect_required')
            values = {}
            for line in lines[1:]:
                if ':' in line:
                    key, value = line.split(':', 1)
                    values[key.strip().lower()] = value.strip()
            scheme, _, token = values.get('proxy-authorization', '').partition(' ')
            if scheme.lower() != 'basic':
                raise ValueError('route_required')
            name = base64.b64decode(token, validate=True).decode().split(':', 1)[0]
            destination = urlsplit('//' + target)
            host, port = destination.hostname, destination.port or 443
            await public_destination(host, port)
            if name == 'any':
                remote_reader, remote = await self.connect_any(host, port)
            else:
                address = route_address(name)
                if address not in self.endpoints.get():
                    raise ValueError('unknown_route')
                remote_reader, remote = await self.connect(address, host, port)
            writer.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            await writer.drain()
            established = True
            await asyncio.wait_for(relay(reader, writer, remote_reader, remote), 3600)
        except Exception:
            if not established:
                writer.write(b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                try:
                    await writer.drain()
                except OSError:
                    pass
        finally:
            await close(remote)
            await close(writer)


async def scan(networks, auth, workers=48):
    """Return addresses in networks (a.b.c prefixes) that accept the credential."""
    context = ssl.create_default_context()
    semaphore = asyncio.Semaphore(workers)

    async def probe(address):
        async with semaphore:
            try:
                _, writer, status = await open_opera(address, auth, 'api.ipify.org', 443, context)
            except Exception:
                return None
            await close(writer)
            return address if status == b'200' else None

    addresses = [f'{net}.{i}' for net in networks for i in range(1, 255)]
    return sorted(filter(None, await asyncio.gather(*map(probe, addresses))),
                  key=ipaddress.IPv4Address)


async def run(port, endpoint_file, slots, host='127.0.0.1'):
    adapter = Adapter(Endpoints(endpoint_file), Credentials(slots))
    server = await asyncio.start_server(adapter.proxy, host, port)
    async with server:
        await server.serve_forever()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--host', default='127.0.0.1',
                        help='listen address; a container serving Hub over its network uses 0.0.0.0')
    parser.add_argument('--endpoints', default=str(ROOT / 'direct_endpoints.json'))
    parser.add_argument('--credentials', type=int, default=4)
    parser.add_argument('--scan', help='comma-separated a.b.c prefixes; print accepting addresses')
    args = parser.parse_args()
    if args.scan:
        login, password = export_credential()
        auth = 'Basic ' + base64.b64encode(f'{login}:{password}'.encode()).decode()
        print(json.dumps(asyncio.run(scan(args.scan.split(','), auth))))
        return
    if not 1 <= args.credentials <= 32:
        parser.error('credentials 1..32')
    asyncio.run(run(args.port, args.endpoints, args.credentials, args.host))


if __name__ == '__main__':
    main()
