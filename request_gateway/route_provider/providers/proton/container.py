"""Proton routes in their own container: one wireproxy per WireGuard config.

  WIREPROXY_CONFIG_DIR  folder with the private *.conf files (default: /config/wireproxy)

A config is copied to /tmp (tmpfs) with its SOCKS5 listener moved to
0.0.0.0:<port>, so the route provider can reach it over the compose network.
"""
from pathlib import Path
import re

from request_gateway.route_provider.providers import supervisor

PROVIDER = 'proton'
RUNTIME = Path('/tmp/wireproxy')
FIRST_PORT = 18300


def bind_socks(text, port):
    """Return the wireproxy INI text with its [Socks5] section bound to 0.0.0.0:<port>."""
    bind = f'BindAddress = 0.0.0.0:{port}'
    out, in_socks, replaced = [], False, False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith('[') and stripped.endswith(']'):
            if in_socks and not replaced:
                out.append(bind)
                replaced = True
            in_socks = stripped.lower() == '[socks5]'
            out.append(line)
        elif in_socks and re.match(r'(?i)^BindAddress\s*=', stripped):
            out.append(bind)
            replaced = True
        else:
            out.append(line)
    if in_socks and not replaced:
        out.append(bind)
        replaced = True
    if not replaced:
        out.extend(['', '[Socks5]', bind])
    return '\n'.join(out) + '\n'


def build(env, where):
    plan = supervisor.Plan()
    folder = Path(env.get('WIREPROXY_CONFIG_DIR', '').strip() or '/config/wireproxy')
    if not folder.is_dir():
        return plan
    for index, source in enumerate(sorted(folder.glob('*.conf'), key=lambda path: path.name)):
        port = FIRST_PORT + index
        slug = re.sub(r'[^a-z0-9_-]+', '-', source.stem.lower()).strip('-') or f'wg-{index}'
        runtime = RUNTIME / f'{slug}.conf'
        name = f'proton-{slug}'
        plan.clients.append(supervisor.Client(
            name=name,
            command=['wireproxy', '-c', str(runtime)],
            log=where.logs / f'{name}.log',
            files={runtime: bind_socks(source.read_text(encoding='utf-8'), port)},
        ))
        plan.routes.append({'id': name, 'upstream': f'socks5://{where.host}:{port}'})
    return plan


if __name__ == '__main__':
    raise SystemExit(supervisor.main(PROVIDER, 'proton', build))
