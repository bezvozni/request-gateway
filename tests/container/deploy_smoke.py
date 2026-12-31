"""What a deploy does to the containers of the real compose.yaml, with stub images.

    python tests/container/deploy_smoke.py

The unit tests replace Docker with a fake; this script runs ``deployment`` against Docker
Compose itself, since the harm a partial deploy did came from Compose: it removed
containers it does not know. Every service runs one small image that answers its health
check. The stack has its own project name, ports, volumes, private folder and network in
place of the route provider's, and everything is removed at the end. No provider, route,
key or site is involved.

It checks by container id which services a deploy replaced: a start without the route
provider's network, which moves nothing, a partial deploy, ``--force``,
a start that fails halfway with its automatic rollback, a gateway that never gets healthy,
a full deploy, which removes the provider's containers an older release left in the
project, and a rollback.
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from deployment import DeployError  # noqa: E402
from deployment.images import SERVICES  # noqa: E402
from deployment.manager import DeployManager  # noqa: E402
from deployment.system import DeploySystem  # noqa: E402

BASE = 'python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1'
PORTS = {'GATEWAY_PORT': 28890, 'PINGGY_API_PORT': 28886}
LISTEN = {'pinggy': 18886, 'gateway': 18890}
STUB = '''
import http.server, json, signal, sys
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
port, healthy = int(sys.argv[1]), sys.argv[2] == '1'
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if healthy else 503)
        self.end_headers()
        self.wfile.write(json.dumps({'ok': healthy, 'draining': False, 'ready': True, 'routes': []}).encode())
    def log_message(self, *_):
        pass
http.server.ThreadingHTTPServer(('0.0.0.0', port), Handler).serve_forever()
'''


def docker(*args, check=True, text=None):
    done = subprocess.run(['docker', *args], input=text, capture_output=True, text=True, encoding='utf-8', check=False)
    if check and done.returncode:
        raise RuntimeError(f'docker {" ".join(args[:3])}: {done.stderr[-800:]}')
    return done.stdout.strip()


def build(registry, service, tag, *, healthy=True, starts=True):
    """A stub of ``service``. compose.yaml's own command for the gateway runs
    ``opentelemetry-instrument``, so the stub stands in for that program."""
    run = f'exec python /stub.py {LISTEN[service]} {int(healthy)}'
    # Docker refuses to start a container whose user is not in its image. A missing program
    # would not do: init runs it, and Compose reports a started container.
    user = '' if starts else 'USER missing\n'
    dockerfile = (f'FROM {BASE}\nLABEL release={tag}\n'
                  f'RUN printf %s {STUB.encode().hex()} | python -c '
                  '"import sys; open(\'/stub.py\', \'wb\').write(bytes.fromhex(sys.stdin.read()))"\n'
                  f'RUN printf \'#!/bin/sh\\n{run}\\n\' > /stub.sh && chmod 755 /stub.sh\n'
                  f'ENTRYPOINT ["/stub.sh"]\n{user}')
    docker('build', '-q', '-t', f'{registry}/{service}:{tag}', '-', text=dockerfile)


class Stack:
    def __init__(self, private):
        self.name = f'rg-deploy-smoke-{uuid.uuid4().hex[:8]}'
        self.registry = f'{self.name}.invalid'
        self.network = f'{self.name}-routes'
        settings = {**PORTS, 'IMAGE_REGISTRY': self.registry, 'ROUTES_NETWORK': self.network,
                    'OTEL_SDK_DISABLED': 'true'}
        (private / '.env').write_text(''.join(f'{k}={v}\n' for k, v in settings.items()), encoding='utf-8')
        self.system = DeploySystem(project=self.name, private_dir=private)
        self.manager = DeployManager(self.system, logger=lambda line: print('   ', line, flush=True))

    def images(self):
        jobs = [(service, tag, {}) for service in SERVICES for tag in ('v1', 'v2')]
        jobs += [('gateway', 'sick', {'healthy': False}), ('pinggy', 'broken', {'starts': False})]
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda job: build(self.registry, job[0], job[1], **job[2]), jobs))

    def deploy(self, release, *services, timeout=60.0, **options):
        return self.manager.deploy(release=release, services=services or None, pull=False,
                                   health_timeout=timeout, gateway_grace=10, **options)

    def containers(self):
        return {service: info['container_id'] for service, info in self.system.inspect_running().items()}

    def release_of(self, service):
        return self.system.inspect_running()[service]['configured_image'], docker(
            'inspect', '-f', '{{index .Config.Labels "release"}}', self.containers()[service])

    def expect(self, name, replaced, action, error=None):
        print(f'{name}...', flush=True)
        before = self.containers()
        try:
            action()
        except DeployError as raised:
            if error is None or error not in str(raised):
                raise
        else:
            assert error is None, f'{name}: no DeployError'
        after = self.containers()
        moved = {service for service in SERVICES if before[service] != after[service]}
        assert moved == set(replaced), f'{name}: replaced {sorted(moved)}, expected {sorted(replaced)}'
        states = {service: info['state'] for service, info in self.system.inspect_running().items()}
        assert set(states.values()) == {'running'}, f'{name}: {states}'

    def remove(self):
        self.system.compose('down', '-v', '--remove-orphans', '-t', '2', check=False)
        docker('rm', '-f', f'{self.name}-neighbour', check=False)
        docker('network', 'rm', self.network, check=False)
        images = docker('images', '-q', '--filter', f'reference={self.registry}/*').split()
        if images:
            docker('rmi', '-f', *set(images), check=False)


def main():
    with tempfile.TemporaryDirectory() as folder:
        stack = Stack(Path(folder))
        neighbour = f'{stack.name}-neighbour'
        try:
            print('stub images...', flush=True)
            stack.images()
            print('no network of the route provider...', flush=True)
            try:
                stack.deploy('v1')
            except DeployError as error:
                assert stack.network in str(error), error
            else:
                raise AssertionError('the stack started without the route provider')
            assert not any(stack.containers().values()), 'a service started without its network'
            docker('network', 'create', stack.network)
            stack.expect('first start', SERVICES, lambda: stack.deploy('v1'))
            # A container of the same project that compose.yaml does not name, as the route
            # provider's of a release from before it had its own repository.
            docker('run', '-d', '--name', neighbour, '--label', f'com.docker.compose.project={stack.name}',
                   '--label', 'com.docker.compose.service=neighbour', '--label', 'com.docker.compose.oneoff=False',
                   '--label', 'com.docker.compose.config-hash=0',
                   f'{stack.registry}/pinggy:v1')

            def neighbour_runs():
                return docker('inspect', '-f', '{{.State.Running}}', neighbour, check=False) == 'true'

            stack.expect('only gateway', {'gateway'}, lambda: stack.deploy('v2', 'gateway'))
            stack.expect('only pinggy', {'pinggy'}, lambda: stack.deploy('v2', 'pinggy'))
            stack.expect('only pinggy, forced', {'pinggy'}, lambda: stack.deploy('v2', 'pinggy', force=True))
            stack.expect('nothing to do', (), lambda: stack.deploy('v2', 'pinggy'))
            before, gateway = stack.manager.load_state(), stack.containers()['gateway']
            print('a start that fails, and its rollback...', flush=True)
            try:
                stack.deploy('broken', 'pinggy')
            except DeployError as error:
                assert 'rolled back' in str(error), error
            else:
                raise AssertionError('a broken pinggy was deployed')
            assert stack.containers()['gateway'] == gateway, 'the rollback reached the gateway'
            assert stack.release_of('pinggy')[1] == 'v2', 'pinggy did not go back'
            assert stack.manager.load_state() == before, 'a failed deploy changed the record'
            stack.expect('a gateway that never gets healthy', (), lambda: stack.deploy('sick', 'gateway', timeout=5.0),
                         error='the old gateway keeps serving')
            assert neighbour_runs(), 'a partial deploy removed a container it does not know'
            stack.expect('the whole stack', SERVICES, lambda: stack.deploy('v1'))
            assert not neighbour_runs(), 'a full deploy left an orphan'
            stack.expect('rollback', SERVICES,
                         lambda: stack.manager.rollback(health_timeout=60.0, gateway_grace=10))
            assert docker('network', 'inspect', '-f', '{{len .Containers}}', stack.network) == '2'
        finally:
            stack.remove()
    print('deploy smoke ok')


if __name__ == '__main__':
    main()
