"""Proton routes in their own container: one wireproxy per WireGuard config.

  WIREPROXY_CONFIG_DIR  folder with the private *.conf files (default: /config/wireproxy)

A config is copied to /tmp (tmpfs) with its SOCKS5 listener moved to
0.0.0.0:<port>, so the route provider can reach it over the compose network, and
without IPv6 interface addresses or IPv6 DNS servers (``ipv4_only``): the route
provider observes and lists a route's IPv4 exit, so the tunnel must not reach
dual-stack sites over IPv6 from another address (#14).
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


def _ipv4_items(value):
    return [item.strip() for item in value.split(',') if item.strip() and ':' not in item]


def ipv4_only(text):
    """Return the wireproxy INI text without IPv6 entries in [Interface] Address and DNS.

    A tunnel with an IPv6 address reaches dual-stack sites from that address, not from
    the IPv4 exit the route provider observes and pins sessions to. A config with no
    IPv4 address left is returned unchanged: it could not run on IPv4 at all.
    """
    lines = text.splitlines()
    out, in_interface, changed = [], False, False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith('[') and stripped.endswith(']'):
            in_interface = stripped.lower() == '[interface]'
            out.append(line)
            continue
        match = re.match(r'(?i)^(address|dns)\s*=(.*)$', stripped) if in_interface else None
        if match is None:
            out.append(line)
            continue
        key, value = match.group(1), match.group(2)
        kept = _ipv4_items(value)
        if kept == [item.strip() for item in value.split(',') if item.strip()]:
            out.append(line)
        elif kept:
            out.append(f'{key} = {", ".join(kept)}')
            changed = True
        elif key.lower() == 'dns':
            changed = True      # IPv6 DNS servers only: drop the line
        else:
            return text         # IPv6 addresses only: leave the config as it is
    return '\n'.join(out) + '\n' if changed else text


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
            files={runtime: bind_socks(ipv4_only(source.read_text(encoding='utf-8')), port)},
        ))
        plan.routes.append({'id': name, 'upstream': f'socks5://{where.host}:{port}'})
    return plan


if __name__ == '__main__':
    raise SystemExit(supervisor.main(PROVIDER, 'proton', build))
