"""Psiphon routes in their own container: independent console tunnel-core clients,
each with its own state folder, region and port, and an adapter that adds a client
for every region Psiphon offers beyond them (``regions.py``).

  PSIPHON_COUNT         the container's own clients, 0..65 (default: 20)
  PSIPHON_REGIONS       egress regions cycled across them; an empty item means any
                        region (default: ",DE,NL,US,GB,CA,FR,SG,JP,CH")
  PSIPHON_MAX           clients in all, with the ones the adapter adds, 0..65
                        (default: 65). Psiphon serves about 60 tunnels per client IP,
                        so more clients add no new exits.
  PSIPHON_FIND_SECONDS  how often the adapter looks for offered regions (default:
                        3600; 0: no adapter)
"""
import json
from pathlib import Path

from request_gateway.route_provider.providers import supervisor
from request_gateway.route_provider.providers.psiphon import regions as offered
from request_gateway.shared.env import env_int

PROVIDER = 'psiphon'
BASE_CONFIG = Path(__file__).with_name('config.json')
REGIONS = ',DE,NL,US,GB,CA,FR,SG,JP,CH'
FIRST_PORT = offered.FIRST_PORT


def build(env, where):
    plan = supervisor.Plan(start_gap=0.15)
    count = env_int(env, 'PSIPHON_COUNT', 20, 0, offered.MAX_CLIENTS)
    maximum = env_int(env, 'PSIPHON_MAX', offered.MAX_CLIENTS, 0, offered.MAX_CLIENTS)
    interval = env_int(env, 'PSIPHON_FIND_SECONDS', offered.FIND_SECONDS, 0, 7 * 86400)
    base = json.loads(BASE_CONFIG.read_text(encoding='utf-8'))
    regions = [item.strip().upper() for item in env.get('PSIPHON_REGIONS', REGIONS).split(',')]
    for index in range(count):
        name = f'psiphon-{index:02d}'
        port = FIRST_PORT + index
        plan.clients.append(offered.client(where, base, name, port, regions[index % len(regions)]))
        plan.routes.append({'id': name, 'upstream': f'http://{where.host}:{port}'})
    if count and interval and maximum > count:
        plan.adapter = offered.PsiphonRegions(
            where, base, own_regions=regions[:count], own_count=count, maximum=maximum, interval=interval)
    return plan


if __name__ == '__main__':
    raise SystemExit(supervisor.main(PROVIDER, 'psiphon', build))
