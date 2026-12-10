"""Time the route provider's work on its own loop, for a pool of N routes.

Offline and repeatable: the Hub gets N healthy routes of three services on a local
fixture, with 20 route lives per service, as a running Hub has after a while.
Nothing connects anywhere. Prints the median and the worst time of each operation:

- ``next_route``: one handout, what every new session asks for;
- ``stream refresh``: the table comparison the route stream runs every second;
- ``save_checks``: the coalesced save of the check results, at most every 15 s.

    python -X utf8 -B ci/bench_routes.py --routes 200 1000 3000
"""
import argparse
import asyncio
import collections
import os
import platform
from pathlib import Path
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from request_gateway.route_provider.vpn_hub.route_stream import RouteStream  # noqa: E402
from request_gateway.route_provider.vpn_hub.server import VPNHub  # noqa: E402

SERVICES = ('psiphon', 'opera', 'proton')


def fixture(root, count):
    """A Hub with ``count`` healthy routes and 20 lives per service; it never starts."""
    items = [dict(id=f'r-{i}', service=SERVICES[i % len(SERVICES)],
                  upstream=f'http://127.0.0.1:{20000 + i % 9000}',
                  discovery_exit_ip=f'10.{i // 65536}.{i // 256 % 256}.{i % 256}')
             for i in range(count)]
    hub = VPNHub({'providers': items, 'checks_save_interval': 0}, Path(root))
    now = time.time()
    for i, route in enumerate(hub.providers.values()):
        route.healthy, route.initialized = True, True
        route.exit_ip, route.latency_ms, route.checked_at = route.config['discovery_exit_ip'], 50 + i % 400, now
        route.speed = {'download_mbps': 12.5, 'upload_mbps': 3.1, 'error': None, 'measured_at': now}
    for service in SERVICES:
        hub.lifetimes.lives[service] = collections.deque([30.0 * k for k in range(1, 21)], maxlen=20)
    return hub


async def timed(operation, repeat):
    samples = []
    for _ in range(repeat):
        started = time.perf_counter()
        result = operation()
        if asyncio.iscoroutine(result):
            await result
        samples.append((time.perf_counter() - started) * 1000)
    return statistics.median(samples), max(samples)


async def measure(count, repeat):
    with tempfile.TemporaryDirectory() as root:
        hub = fixture(root, count)
        stream = RouteStream(hub.observed_routes)
        stream.refresh()
        try:
            return {'next_route': await timed(lambda: hub.next_route({}), repeat),
                    'stream refresh': await timed(stream.refresh, repeat),
                    'save_checks': await timed(hub.save_checks, max(2, repeat // 10))}
        finally:
            hub.stop_event.set()
            await hub.save_checks()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--routes', type=int, nargs='+', default=[200, 1000, 3000])
    parser.add_argument('--repeat', type=int, default=100)
    arguments = parser.parse_args(argv)
    print(f'Python {platform.python_version()}, {platform.system()} {platform.machine()}, {os.cpu_count()} CPUs')
    for count in arguments.routes:
        for name, (median, worst) in asyncio.run(measure(count, arguments.repeat)).items():
            print(f'{count:6} routes  {name:15} median {median:8.3f} ms  max {worst:8.3f} ms')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
