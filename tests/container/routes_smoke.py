"""Boot the shipped routes image without network access, then exercise its route contract:
the route provider stands alone in its image (D-131).

The contract is ``tests/integration/route_provider/vpn_hub/test_direct_routes.py``, run inside
the image. The image carries no tests, so the ``tests`` folder is mounted read-only.

    python3 tests/container/routes_smoke.py request-gateway/routes:ci
"""
import json
from pathlib import Path
import subprocess
import sys
import time
import uuid


TESTS = Path(__file__).resolve().parents[1]
CONTRACT = 'tests.integration.route_provider.vpn_hub.test_direct_routes'
HUB = 'request_gateway.route_provider.vpn_hub'
PUSH = """
import json, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
def put(routes):
    request = urllib.request.Request('http://127.0.0.1:18889/v1/providers/smoke/routes', method='PUT',
        data=json.dumps({'routes': routes}).encode(), headers={'Content-Type': 'application/json'})
    return json.load(opener.open(request, timeout=10))
def configured():
    status = json.load(opener.open('http://127.0.0.1:18889/v1/status', timeout=10))
    return status['pushed'].get('smoke', {}).get('routes'), len(status['providers'])
assert put([{'id': 'smoke-1', 'upstream': 'http://127.0.0.1:9'}])['added'] == 1
assert configured() == (1, 1), configured()
assert put([])['removed'] == 1
assert configured() == (0, 0), configured()
"""


def smoke(image):
    name = f'route-test-{uuid.uuid4().hex}'
    subprocess.run([
        'docker', 'run', '--detach', '--name', name, '--network', 'none', '--read-only',
        '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
        '--tmpfs', '/var/lib/routes/state:uid=10001', '--tmpfs', '/tmp',
        '--mount', f'type=bind,source={TESTS},target=/tmp/tests,readonly', image,
    ], check=True)
    try:
        deadline = time.monotonic() + 45
        while True:
            probe = subprocess.run(
                ['docker', 'exec', name, 'python', '-m', HUB + '.client', 'capacity'],
                capture_output=True, text=True, timeout=12,
            )
            if probe.returncode == 0:
                break
            if time.monotonic() >= deadline:
                subprocess.run(['docker', 'logs', '--tail', '20', name])
                raise RuntimeError('route API did not start')
            time.sleep(1)
        report = json.loads(probe.stdout)
        # The route provider holds no leases: capacity counts what it lists.
        if report['configured_routes'] != 0 or report['listed_unique_ips'] != 0:
            raise RuntimeError('empty route inventory did not start with zero capacity')
        # A provider sends its list: the route provider takes it, and an empty one
        # takes it away again.
        subprocess.run(['docker', 'exec', name, 'python', '-c', PUSH], check=True, timeout=30)
        subprocess.run(['docker', 'exec', name, 'python', '-c',
                        "from pathlib import Path; p=Path('/app'); "
                        "assert all(f.suffix == '.py' and 'state' not in f.parts "
                        "for f in p.rglob('*') if f.is_file()), 'unexpected application file'"], check=True)
        subprocess.run(['docker', 'exec', '--workdir', '/tmp', '-e', 'PYTHONPATH=/app', name,
                        'python', '-m', 'unittest', '-v', CONTRACT], check=True, timeout=45)
    finally:
        subprocess.run(['docker', 'rm', '-f', name], check=True)


if __name__ == '__main__':
    smoke(sys.argv[1])
