"""hide.me's adapter: one ``adapter.py`` process per location, and new locations
as hide.me's server list offers them.

The container starts with ``HIDE_ME_COUNTRIES``. Every ``HIDE_ME_FIND_SECONDS`` (half
an hour) this adapter reads the list the browser extension uses (``adapter.servers``)
and adds up to ``MAX_NEW`` locations it does not serve yet, up to ``HIDE_ME_MAX`` in
all. A location keeps its port for as long as the container keeps its state, since found
locations come after the configured ones, in the order they were found.
"""
from pathlib import Path
import re
import sys

from request_gateway.route_provider.providers import finding, supervisor

PROVIDER = 'hide_me'
ADAPTER = Path(__file__).with_name('adapter.py')
FIRST_PORT = 18250
# About 25 MiB per location (93 MiB for three, 08.12.2026): eight fit the container's 256 MiB.
MAX_LOCATIONS = 8
MAX_NEW = 2
FIND_SECONDS = 1800


def slug(country, index=0):
    return re.sub(r'[^a-z0-9]+', '-', country.lower()).strip('-') or f'loc-{index}'


def offered_locations():
    from request_gateway.route_provider.providers.hide_me.adapter import servers
    return sorted({row['name'] for row in servers()})


class HideMeLocations(finding.Finder):
    """Serve the configured locations and add the ones hide.me's list offers."""

    def __init__(self, where, countries, *, maximum=MAX_LOCATIONS, interval=FIND_SECONDS,
                 offered=offered_locations, **options):
        super().__init__(PROVIDER, where.state_dir, interval=interval, **options)
        self.where = where
        self.countries = list(dict.fromkeys(countries))
        self.maximum = maximum
        self.offered = offered

    def valid(self, item):
        return isinstance(item, str) and len(item) <= 80 and re.search('[a-z0-9]', item.lower()) is not None

    def known(self):
        return self.locations()

    def locations(self):
        """The configured locations, then the found ones, one per name, within the maximum."""
        seen, result = set(), []
        for country in [*self.countries, *self.found_now()]:
            name = slug(country, len(result))
            if name not in seen:
                seen.add(name)
                result.append(country)
        return result[:self.maximum]

    def look(self):
        serving = {slug(country) for country in self.locations()}
        room = self.maximum - len(serving)
        fresh = [name for name in self.offered() if self.valid(name) and slug(name) not in serving]
        return fresh[:max(0, min(MAX_NEW, room))]

    def serving(self):
        return [(f'hide-me-{slug(country, index)}', FIRST_PORT + index, country)
                for index, country in enumerate(self.locations())]

    def clients(self):
        return [supervisor.Client(
            name=name,
            command=[sys.executable, '-X', 'utf8', '-B', str(ADAPTER),
                     '--host', '0.0.0.0', '--country', country, '--port', str(port)],
            log=self.where.logs / f'{name}.log',
        ) for name, port, country in self.serving()]

    def routes(self):
        return [{'id': name, 'upstream': f'http://{self.where.host}:{port}'} for name, port, _ in self.serving()]
