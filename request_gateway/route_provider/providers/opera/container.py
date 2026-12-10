"""Opera routes in their own container: regional opera-proxy clients and the
multi-exit pool (``direct.py``, one process for many exit IPs), whose exits its
adapter keeps and finds (``exits.py``).

  OPERA_REGIONS              regions of the regional clients (default: EU,AM,AS)
  OPERA_DIRECT_ENABLED       1/0: run the multi-exit pool (default: 1)
  OPERA_DIRECT_PORT          pool listen port (default: 18080)
  OPERA_DIRECT_CREDENTIALS   credential slots of the pool, 1..32 (default: 4)
  OPERA_DIRECT_ENDPOINTS     exits to start from, JSON (default: /config/opera-endpoints.json if present)
  OPERA_DIRECT_SCAN_PREFIXES /24 prefixes the adapter scans for exits
                             (default: 77.111.244,77.111.245,77.111.246,77.111.247; empty: no scan)
  OPERA_DIRECT_SCAN_SECONDS  how often it scans (default: 21600; 0: only while it knows no exit)
"""
from pathlib import Path

from request_gateway.route_provider.providers import supervisor
from request_gateway.route_provider.providers.opera import exits
from request_gateway.shared.env import env_bool, env_int, env_list

PROVIDER = 'opera'
MOUNTED_ENDPOINTS = Path('/config/opera-endpoints.json')


def given_exits(env, where):
    """The exits to start from: the configured file, the mounted one, the ones found before."""
    custom = env.get('OPERA_DIRECT_ENDPOINTS', '').strip()
    paths = [Path(custom) if custom else None, MOUNTED_ENDPOINTS, where.state_dir / 'opera-endpoints.json']
    return sorted({item for path in paths if path is not None for item in exits.read_endpoints(path)})


def build(env, where):
    plan = supervisor.Plan()
    for index, region in enumerate(item.upper() for item in env_list(env, 'OPERA_REGIONS', 'EU,AM,AS')):
        port = 18081 + index
        name = f'opera-{region.lower()}'
        plan.clients.append(supervisor.Client(
            name=name,
            command=['opera-proxy', '-country', region, '-bind-address', f'0.0.0.0:{port}'],
            log=where.logs / f'{name}.log',
        ))
        plan.routes.append({'id': name, 'upstream': f'http://{where.host}:{port}'})

    if not env_bool(env, 'OPERA_DIRECT_ENABLED', True):
        return plan
    given = given_exits(env, where)
    prefixes = env.get('OPERA_DIRECT_SCAN_PREFIXES', exits.SCAN_PREFIXES).strip()
    if not given and not prefixes:
        return plan
    plan.adapter = exits.OperaExits(
        where, given=given, prefixes=prefixes,
        interval=env_int(env, 'OPERA_DIRECT_SCAN_SECONDS', exits.SCAN_SECONDS, 0, 7 * 86400),
        port=env_int(env, 'OPERA_DIRECT_PORT', 18080, 1, 65535),
        credentials=env_int(env, 'OPERA_DIRECT_CREDENTIALS', 4, 1, 32),
    )
    return plan


if __name__ == '__main__':
    raise SystemExit(supervisor.main(PROVIDER, 'opera', build))
