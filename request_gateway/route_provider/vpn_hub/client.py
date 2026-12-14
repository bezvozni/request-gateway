"""Client of the route provider's API: routes for anyone who asks, nothing held.

``next`` gives the next route, ``routes`` lists them, ``route`` reads one, ``watch``
follows the list as it changes. A route is used through its ``proxy_url`` for as
long as the client likes; nothing is renewed or released. The solver's way into a route
is the pinggy service's grant, not this API.
"""
import http.client
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from request_gateway.shared import http_json
from request_gateway.shared.env import tcp_port

DEFAULT_API_URL = 'http://127.0.0.1:18889'


def _proxy_address(url, host, port=None):
    """The same proxy URL at another host and, if given, another port; its user name stays."""
    parts = urlsplit(url)
    if not parts.hostname:
        return url
    port = port or parts.port
    userinfo, _, _ = parts.netloc.rpartition('@')
    address = f'{host}:{port}' if port else host
    return urlunsplit(parts._replace(netloc=f'{userinfo}@{address}' if userinfo else address))


def _port(value):
    if value in (None, ''):
        return None
    number = tcp_port(value)
    if number is None:
        raise ValueError('vpn_hub_proxy_port_invalid')
    return number


class VPNHubClient:
    """Route provider API client. ``VPN_HUB_URL`` moves it off 127.0.0.1, e.g. to
    http://routes:18889 from the gateway's container.

    A route's ``proxy_url`` is what a client on the provider's host uses: 127.0.0.1 and
    the published proxy port. A client that reaches the API at another host gets
    the URL at that host; ``VPN_HUB_PROXY_PORT`` also sets its port, e.g. 18888, the
    port the proxy listens on inside the Compose network. The provider's own URL then
    stays in ``host_proxy_url`` for whoever hands the route on to the host."""

    def __init__(self, api_url=None, *, proxy_port=None):
        self.api_url = (api_url or os.environ.get('VPN_HUB_URL') or DEFAULT_API_URL).rstrip('/')
        host = urlsplit(self.api_url).hostname
        self.proxy_host = None if host in (None, '127.0.0.1', 'localhost', '::1') else host
        self.proxy_port = _port(proxy_port or os.environ.get('VPN_HUB_PROXY_PORT'))
        self.opener = http_json.opener()

    def _relocate(self, value):
        if self.proxy_host is None:
            return value
        if isinstance(value, dict):
            relocated = {k: self._relocate(v) for k, v in value.items()}
            if isinstance(value.get('proxy_url'), str):
                relocated['proxy_url'] = _proxy_address(value['proxy_url'], self.proxy_host, self.proxy_port)
                relocated['host_proxy_url'] = value['proxy_url']
            return relocated
        if isinstance(value, list):
            return [self._relocate(v) for v in value]
        return value

    def call(self, method, path, payload=None, *, timeout=50, template=None):
        """``template``: the path with ``{id}`` for an id, which names the call's span."""
        return self._relocate(http_json.call(self.opener, method, self.api_url + path, payload, timeout=timeout,
                                             template=template or path))

    # --- routes ----------------------------------------------------------------
    def next(self, *, exclude=(), domains=(), source=None):
        """The next route, or the provider's refusal at once: ``503
        no_healthy_provider`` (with ``Retry-After: 5``) when no listed route is left once
        ``exclude`` is applied, ``400`` for a malformed request.

        ``exclude``: route ids, services or exit IPs not to give. ``domains``: what the
        client will open; it only picks the source (Google: Tor first). ``source``:
        'vpn' or 'tor' to name one."""
        payload = {'exclude': sorted(set(exclude)), 'domains': list(domains)}
        if source is not None:
            payload['source'] = source
        return self.call('POST', '/v1/routes/next', payload)

    def routes(self):
        """``{"ready": bool, "routes": [...]}``: the routes that carry traffic now."""
        return self.call('GET', '/v1/routes', timeout=5)

    def watch(self, *, stop=None, timeout=45, retry_seconds=2):
        """Follow the route table as it changes. Yields ``(kind, data)``:

        - ``("snapshot", {"version", "ready", "routes"})`` first, and again after every
          reconnect: the whole table, as ``routes()`` gives it;
        - ``("added" | "changed", {"version", "route"})``, ``("removed", {"version", "id"})``
          and ``("ready", {"version", "ready"})``: one change each, the version one up;
        - ``("lost", {"error"})`` when the connection ends. The table you hold may be
          stale until the next snapshot.

        It connects again by itself, ``retry_seconds`` apart. The provider sends a heartbeat
        every 15 s, so a connection silent for ``timeout`` seconds counts as dead. ``stop``
        (a ``threading.Event``) ends the generator at the next line or heartbeat."""
        while stop is None or not stop.is_set():
            try:
                yield from self._watch_once(stop, timeout)
                error = 'closed'
            except (OSError, ValueError, http.client.HTTPException) as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                error = type(exc).__name__
            if stop is not None and stop.is_set():
                return
            yield 'lost', {'error': error}
            if stop is not None:
                if stop.wait(retry_seconds):
                    return
            else:
                time.sleep(retry_seconds)

    def _watch_once(self, stop, timeout):
        """One connection to ``/v1/routes/watch``: its events, until it ends."""
        request = urllib.request.Request(self.api_url + '/v1/routes/watch',
                                         headers={'Accept': 'text/event-stream'})
        with self.opener.open(request, timeout=timeout) as response:
            kind, data = None, []
            for raw in response:
                if stop is not None and stop.is_set():
                    return
                line = raw.decode('utf-8').rstrip('\r\n')
                if not line:
                    if data:
                        yield kind or 'message', self._relocate(json.loads('\n'.join(data)))
                    kind, data = None, []
                elif line.startswith(':'):
                    continue  # a heartbeat
                else:
                    field, _, value = line.partition(':')
                    value = value[1:] if value.startswith(' ') else value
                    if field == 'event':
                        kind = value
                    elif field == 'data':
                        data.append(value)

    def route(self, route_id):
        """One listed route, or None when it is not listed (gone or unhealthy)."""
        try:
            return self.call('GET', '/v1/routes/' + quote(route_id, safe=''), timeout=10,
                             template='/v1/routes/{id}')
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            exc.close()
            return None

    # --- the provider itself ------------------------------------------------------------
    def status(self):
        return self.call('GET', '/v1/status')

    def capacity(self):
        """The route provider's coverage by provider, without IPs.

        Every catalogued provider is listed: this package's provider folders and the Hub's
        own catalog, plus any provider that sends routes. ``state`` says which it is:
        ``sending`` (its container sent its list since the route provider started) or
        ``silent`` (no container sends: not deployed, or stopped). A silent provider's
        counts are None, unknown rather than zero; a sending one with no healthy exit has
        zeros. Unique exits are counted once across providers in the totals. ``lifetime``:
        how long the provider's routes live, as the Hub saw it."""
        status = self.status()
        lifetimes = status.get('lifetimes') or {}
        sending = set(status.get('pushed') or ())
        rows = {}
        for row in status['providers']:
            rows.setdefault(row['service'], []).append(row)
        sending |= set(rows)
        catalogued = {entry['id'] for entry in (*status.get('catalog', ()), *provider_catalog())}

        def counts(found):
            healthy = {r['exit_ip'] for r in found if r['healthy'] and r['exit_ip']}
            listed = {r['exit_ip'] for r in found if r.get('listed') and r['exit_ip']}
            return {'configured_routes': len(found), 'healthy_unique_ips': len(healthy),
                    'listed_unique_ips': len(listed)}

        def service(name):
            if name not in sending:
                return {'state': 'silent', **dict.fromkeys(counts(()), None), 'lifetime': None}
            return {'state': 'sending', **counts(rows.get(name, ())), 'lifetime': lifetimes.get(name)}

        return {**counts(status['providers']),
                'services': {name: service(name) for name in sorted(catalogued | sending)}}

    def check(self, provider='all', bandwidth=False, download_bytes=2097152, upload_bytes=262144):
        return self.call('POST', '/v1/checks', dict(provider=provider, bandwidth=bandwidth,
            download_bytes=download_bytes, upload_bytes=upload_bytes))

    def stop(self):
        return self.call('POST', '/v1/shutdown', {})


def provider_catalog():
    """The ``provider.json`` of each folder in ``route_provider/providers``: the
    route provider's image may not carry them, so its own catalog can be empty."""
    entries = []
    for info in sorted((Path(__file__).resolve().parents[1] / 'providers').glob('*/provider.json')):
        try:
            entries.append(json.loads(info.read_text(encoding='utf-8')))
        except (OSError, ValueError):
            continue
    return [entry for entry in entries if isinstance(entry, dict) and isinstance(entry.get('id'), str)]


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['status', 'capacity', 'routes', 'watch', 'next', 'stop', 'check'])
    parser.add_argument("--provider", default="all")
    parser.add_argument("--bandwidth", action="store_true")
    args = parser.parse_args()
    client = VPNHubClient()
    if args.command == 'watch':
        # One JSON line per event, until interrupted.
        try:
            for kind, data in client.watch():
                print(json.dumps({'event': kind, **data}, ensure_ascii=False), flush=True)
        except KeyboardInterrupt:
            pass
        return
    if args.command == 'check':
        result = client.check(args.provider, args.bandwidth)
    else:
        result = getattr(client, args.command)()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
