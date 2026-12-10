"""hide.me adapter: one local proxy on the temporary SOCKS endpoints of one location.

The endpoints come from the browser extension's server list and live about a minute;
the adapter renews them before they end, with no direct fallback (README.md).
"""
import argparse
import asyncio
import ipaddress
import time
from urllib.parse import urlsplit

import requests

from request_gateway.route_provider.network import close, headers, open_upstream, public_destination, relay

API = 'https://188.166.142.39/servers/list'


def servers():
    with requests.Session() as session:
        session.trust_env = False
        response = session.get(API, timeout=12)
        response.raise_for_status()
        rows = response.json()
    if not isinstance(rows, list) or len(rows) > 200:
        raise ValueError('invalid_official_server_list')
    result = []
    for row in rows:
        address = ipaddress.ip_address(row['host'])
        port = int(row['port'])
        if address.is_global and 0 < port < 65536:
            result.append({'host': str(address), 'port': port, 'name': str(row['name']),
                'ttl': min(60, max(1, int(row.get('ttl', 60))))})
    return result


class Adapter:
    def __init__(self, country):
        self.country = country
        self.endpoint = None
        self.expires = 0
        self.lock = asyncio.Lock()

    async def current(self):
        async with self.lock:
            if time.monotonic() >= self.expires:
                choices = await asyncio.to_thread(servers)
                self.endpoint = next((row for row in choices
                                      if row['name'].casefold() == self.country.casefold()), None)
                if not self.endpoint:
                    raise ConnectionError('region_not_currently_available')
                self.expires = time.monotonic() + max(1, self.endpoint['ttl'] - 5)
            return self.endpoint

    async def proxy(self, reader, writer):
        remote = None
        established = False
        try:
            raw = await headers(reader)
            lines = raw.decode('latin-1').split('\r\n')
            method, target, version = lines[0].split(' ', 2)
            if method != 'CONNECT':
                raise ValueError('connect_required')
            destination = urlsplit('//' + target)
            host, port = destination.hostname, destination.port or 443
            await public_destination(host, port)
            endpoint = await self.current()
            remote_reader, remote = await open_upstream(f"socks5h://{endpoint['host']}:{endpoint['port']}", host, port)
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


async def run(country, port, host='127.0.0.1'):
    adapter = Adapter(country)
    server = await asyncio.start_server(adapter.proxy, host, port)
    async with server:
        await server.serve_forever()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--country', required=True)
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--host', default='127.0.0.1',
                        help='listen address; a container serving Hub over its network uses 0.0.0.0')
    args = parser.parse_args()
    asyncio.run(run(args.country, args.port, args.host))


if __name__ == '__main__':
    main()
