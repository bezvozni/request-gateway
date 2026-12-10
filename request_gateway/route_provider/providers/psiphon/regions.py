"""Psiphon's adapter: a client for every egress region Psiphon offers.

Every Psiphon client logs the regions Psiphon's servers offer (the
``AvailableEgressRegions`` notice). The container's own clients cycle
``PSIPHON_REGIONS``; this adapter adds one client for each offered region none of
them asks for, up to ``PSIPHON_MAX`` clients in all. Psiphon serves about 60 tunnels
per client IP, so more clients add no exit (30.11.2026); 65 is the ceiling.

It first looks two minutes after the start, once the clients have connected and
logged the notice, then every ``PSIPHON_FIND_SECONDS`` (an hour).
"""
import json
from pathlib import Path
import re

from request_gateway.route_provider.providers import finding, supervisor

PROVIDER = 'psiphon'
FIRST_PORT = 18100
MAX_CLIENTS = 65
FIRST_LOOK = 120.0
FIND_SECONDS = 3600
LOG_TAIL = 131072
REGION = re.compile(r'[A-Z]{2}')


def client_config(base, port, region):
    config = dict(base, ClientPlatform='Linux', ListenInterface='any',
                  LocalHttpProxyPort=port, DisableLocalSocksProxy=True)
    config.pop('UpstreamProxyURL', None)
    if region:
        config['EgressRegion'] = region
    else:
        config.pop('EgressRegion', None)
    return config


def client(where, base, name, port, region):
    """One Psiphon client: its own port, state folder and region."""
    home = where.state_dir / name
    config = home / 'config.json'
    return supervisor.Client(
        name=name,
        command=['psiphon', '-config', str(config), '-dataRootDirectory', str(home)],
        cwd=home,
        log=where.logs / f'{name}.log',
        files={config: json.dumps(client_config(base, port, region), indent=2) + '\n'},
    )


def offered_regions(logs):
    """The regions in the latest ``AvailableEgressRegions`` notice of each client log."""
    regions = set()
    for path in sorted(Path(logs).glob('psiphon-*.log')):
        try:
            with path.open('rb') as stream:
                stream.seek(max(0, path.stat().st_size - LOG_TAIL))
                lines = stream.read().decode('utf-8', errors='replace').splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if 'AvailableEgressRegions' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get('noticeType') != 'AvailableEgressRegions':
                continue
            offered = (row.get('data') or {}).get('regions')
            if isinstance(offered, list):
                regions.update(item for item in offered if isinstance(item, str) and REGION.fullmatch(item))
                break
    return sorted(regions)


class PsiphonRegions(finding.Finder):
    """Add a client for each offered region the container's own clients do not ask for."""

    def __init__(self, where, base, *, own_regions, own_count, maximum=MAX_CLIENTS,
                 interval=FIND_SECONDS, first=FIRST_LOOK, **options):
        super().__init__(PROVIDER, where.state_dir, interval=interval, first=first, **options)
        self.where, self.base = where, base
        self.own_regions = {region for region in own_regions if region}
        self.own_count = own_count
        self.room = max(0, min(MAX_CLIENTS, maximum) - own_count)

    def valid(self, item):
        return isinstance(item, str) and REGION.fullmatch(item) is not None

    def look(self):
        known = self.known()
        missing = [region for region in offered_regions(self.where.logs)
                   if region not in self.own_regions and region not in known]
        return missing[:max(0, self.room - len(known))]

    def serving(self):
        """(route id, port, region) for each found region that has room."""
        return [(f'psiphon-{region.lower()}', FIRST_PORT + self.own_count + index, region)
                for index, region in enumerate(self.known()[:self.room])]

    def clients(self):
        return [client(self.where, self.base, name, port, region) for name, port, region in self.serving()]

    def routes(self):
        return [{'id': name, 'upstream': f'http://{self.where.host}:{port}'} for name, port, _ in self.serving()]
