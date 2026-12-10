"""The solver entry's proxy: ``PinggyEntry.run`` serves ``entry`` on ``entry_port``.

The Pinggy tunnel forwards each connection from the internet here, on the container's
loopback. A connection gets through only with a grant's user name and password, to a
public address under the grant's domains, while the grant's route is listed with the
exit IP it was granted on. It then goes on to the route's own proxy at the route
provider, with the route id as the user name: the grant's password stays here. A
revoked grant closes its connections; the route provider closes a changed route's.

The request is read, and refused, as the route provider's proxy reads and refuses it
(``shared/http_proxy.py``).
"""
import asyncio
import base64
import hmac

from request_gateway.pinggy.errors import EntryError
from request_gateway.route_provider.network import close, headers, public_destination, relay
from request_gateway.shared.http_proxy import ProxyRequest, refuse


class EntryProxy:
    """The entry of ``PinggyEntry``: its grants, routes and traffic counters."""

    async def entry(self, reader, writer):
        """One connection from the solver's browser: a grant, its domains, its route."""
        remote = grant = None
        connected = False
        try:
            request = ProxyRequest(await headers(reader))
            credentials = request.credentials()
            if credentials is None:
                raise EntryError('proxy_auth_required', 407)
            username, password = credentials
            self.grants.prune()
            grant = self.grants.get(username)
            if grant is None or not hmac.compare_digest(grant.password, password):
                raise EntryError('invalid_grant', 407)
            destination = request.destination()
            if destination is None:
                raise EntryError('invalid_proxy_request', 400)
            host, port, _ = destination
            try:
                await public_destination(host, port, grant.domains)
            except ValueError:
                grant.note_refused(host, port)
                raise
            try:
                route = await self.route(grant.route)
            except Exception:
                raise EntryError('routes_unavailable') from None
            if route is None or route.get('exit_ip') != grant.exit_ip:
                # The route went away or moved: its grants end.
                self.grants.revoke(grant.id)
                raise EntryError('route_unavailable')
            if self.grants.get(grant.id) is not grant:
                raise EntryError('invalid_grant', 407)
            remote_reader, remote = await asyncio.wait_for(asyncio.open_connection(*grant.proxy), 20)
            route_auth = base64.b64encode(f'{grant.route}:'.encode()).decode()
            if request.method == 'CONNECT':
                remote.write((f'CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n'
                              f'Proxy-Authorization: Basic {route_auth}\r\n\r\n').encode('latin-1'))
                await remote.drain()
                answer = await headers(remote_reader)
                status = answer.split(b'\r\n', 1)[0].split(b' ')
                if len(status) < 2 or status[1] != b'200':
                    code = int(status[1]) if len(status) > 1 and status[1].isdigit() else 502
                    raise EntryError('route_refused', 503 if code == 407 else code)
            else:
                remote.write(request.forwarded(request.target, f'Proxy-Authorization: Basic {route_auth}\r\n'))
                await remote.drain()
            if self.grants.get(grant.id) is not grant:
                raise EntryError('invalid_grant', 407)
            grant.writers.update((writer, remote))
            if request.method == 'CONNECT':
                writer.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                await writer.drain()
            connected = True
            counter = self.traffic.setdefault(grant.domains[0], {'up': 0, 'down': 0, 'connections': 0})
            counter['connections'] += 1
            # Relays until a side closes; a revoked grant closes the writers, the route
            # provider closes a changed route's.
            await relay(reader, writer, remote_reader, remote, counter)
        except Exception as exc:
            if not connected:
                status = exc.status if isinstance(exc, EntryError) else 403 if isinstance(exc, ValueError) else 502
                await refuse(writer, status)
        finally:
            await close(remote)
            await close(writer)
            if grant is not None:
                grant.writers.discard(writer)
                grant.writers.discard(remote)
