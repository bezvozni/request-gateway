"""Cloudflare WARP route in its own container: one usque HTTP proxy.

  WARP_CONFIG_PATH  private usque config (default: /config/warp/config.json)

The config is copied to /tmp (tmpfs) because usque writes to it.
"""
from pathlib import Path

from request_gateway.route_provider.providers import supervisor

PROVIDER = 'warp'
RUNTIME = Path('/tmp/warp/config.json')
PORT = 18350


def build(env, where):
    plan = supervisor.Plan()
    source = Path(env.get('WARP_CONFIG_PATH', '').strip() or '/config/warp/config.json')
    if not source.is_file():
        return plan
    plan.clients.append(supervisor.Client(
        name='warp',
        command=['usque', 'http-proxy', '-b', '0.0.0.0', '-p', str(PORT), '-c', str(RUNTIME)],
        log=where.logs / 'warp.log',
        files={RUNTIME: source.read_bytes()},
    ))
    plan.routes.append({'id': 'warp', 'upstream': f'http://{where.host}:{PORT}'})
    return plan


if __name__ == '__main__':
    raise SystemExit(supervisor.main(PROVIDER, 'warp', build))
