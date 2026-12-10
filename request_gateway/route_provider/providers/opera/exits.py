"""Opera's adapter: the exits of the multi-exit pool (``direct.py``).

Every Opera sec-tunnel server that accepts a registration is an exit, and every exit
is a route of the one ``direct.py`` process. The adapter starts from the exits it was
given (``OPERA_DIRECT_ENDPOINTS``, ``/config/opera-endpoints.json``) and the ones found
before, scans Opera's server ranges while it knows none and again every
``OPERA_DIRECT_SCAN_SECONDS`` (six hours), and writes them all to the endpoints file
``direct.py`` rereads.
"""
import ipaddress
import json
from pathlib import Path
import subprocess
import sys

from request_gateway.route_provider.providers import finding, supervisor
from request_gateway.shared.files import write_atomic

PROVIDER = 'opera'
DIRECT = Path(__file__).with_name('direct.py')
SCAN_PREFIXES = '77.111.244,77.111.245,77.111.246,77.111.247'
SCAN_SECONDS = 21600
SCAN_TIMEOUT = 180
MAX_EXITS = 400


def read_endpoints(path):
    try:
        items = json.loads(Path(path).read_text(encoding='utf-8'))
        return [str(ipaddress.IPv4Address(item)) for item in items] if isinstance(items, list) else []
    except (OSError, ValueError):
        return []


def scan(prefixes):
    """The addresses in ``prefixes`` (a.b.c, comma-separated) that accept a fresh registration."""
    result = subprocess.run(
        [sys.executable, '-X', 'utf8', '-B', str(DIRECT), '--port', '18080', '--scan', prefixes],
        capture_output=True, text=True, timeout=SCAN_TIMEOUT, check=False,
    )
    if result.returncode:
        raise RuntimeError(f'scan exited {result.returncode}: {(result.stderr or "").strip()[-200:]}')
    found = json.loads(result.stdout.strip() or '[]')
    if not isinstance(found, list):
        raise ValueError('scan_output_not_a_list')
    return [str(ipaddress.IPv4Address(item)) for item in found]


def is_exit(item):
    try:
        return isinstance(item, str) and ipaddress.IPv4Address(item).is_global
    except ValueError:
        return False


class OperaExits(finding.Finder):
    """Keep the pool's exits: the given ones, and the ones its scans find."""

    def __init__(self, where, *, given=(), prefixes=SCAN_PREFIXES, interval=SCAN_SECONDS,
                 port=18080, credentials=4, maximum=MAX_EXITS, scan=None, **options):
        super().__init__(PROVIDER, where.state_dir, interval=interval if prefixes else 0, **options)
        self.where = where
        self.given = {item for item in given if is_exit(item)}
        self.prefixes, self.port, self.credentials = prefixes, port, credentials
        self.maximum, self.scan = maximum, scan
        self.endpoints = where.state_dir / 'opera-endpoints.json'

    def valid(self, item):
        return is_exit(item)

    def known(self):
        return sorted({*self.given, *self.found_now()}, key=ipaddress.IPv4Address)[:self.maximum]

    def look(self):
        if not self.prefixes:
            return []
        known = set(self.known())
        fresh = [item for item in (self.scan or scan)(self.prefixes) if item not in known]
        return fresh[:max(0, self.maximum - len(known))]

    def write_endpoints(self):
        write_atomic(self.endpoints, json.dumps(self.known(), indent=2) + '\n', mode=0o644)

    def grew(self, new):
        self.write_endpoints()

    def start(self):
        self.write_endpoints()
        super().start()

    def clients(self):
        if not self.known():
            return []
        return [supervisor.Client(
            name='opera-direct',
            command=[sys.executable, '-X', 'utf8', '-B', str(DIRECT), '--host', '0.0.0.0', '--port', str(self.port),
                     '--endpoints', str(self.endpoints), '--credentials', str(self.credentials)],
            log=self.where.logs / 'opera-direct.log',
        )]

    def routes(self):
        return [{'id': f'opera-ip-{address.replace(".", "-")}', 'pool': 'opera-pool',
                 'upstream': f'http://{address.replace(".", "-")}:route@{self.where.host}:{self.port}'}
                for address in self.known()]
