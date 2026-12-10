"""Every provider container is wired the same way end to end.

A provider that deploy.py knows must have its own folder with a Dockerfile and a
launcher, a compose service with limits, the route provider's address to send its
routes to and a healthcheck on its ready mark, and an image CI builds and
publishes. Tor is a provider like them.
"""
from pathlib import Path
import re
import unittest

import deploy
from request_gateway.route_provider import providers

from tests.support import ROOT

PROVIDERS_DIR = Path(providers.__file__).resolve().parent
COMPOSE = (ROOT / 'compose.yaml').read_text(encoding='utf-8')
WORKFLOW = (ROOT / '.github' / 'workflows' / 'session-provider.yml').read_text(encoding='utf-8')
DOCKERIGNORE = (ROOT / '.dockerignore').read_text(encoding='utf-8')


def compose_service(name):
    match = re.search(rf'^  {re.escape(name)}:\n(.*?)(?=^  \S|^\S)', COMPOSE, re.M | re.S)
    if not match:
        raise AssertionError(f'compose.yaml has no service {name}')
    return match.group(1)


class ProviderLayoutTests(unittest.TestCase):
    def test_every_provider_is_wired_from_its_folder_to_the_route_provider(self):
        for service in deploy.PROVIDERS:
            folder = service.replace('-', '_')
            with self.subTest(service=service):
                dockerfile = PROVIDERS_DIR / folder / 'Dockerfile'
                self.assertTrue(dockerfile.is_file())
                self.assertTrue((PROVIDERS_DIR / folder / 'container.py').is_file())
                self.assertIn(f'providers.{folder}.container', dockerfile.read_text(encoding='utf-8'))
                block = compose_service(service)
                self.assertIn(f'/{service}:', block)
                self.assertIn(f'providers/{folder}/Dockerfile', block)
                self.assertIn(f'PROVIDER_HOST: {service}', block)
                self.assertIn('cpus:', block)
                self.assertIn('mem_limit:', block)
                self.assertIn('ROUTES_URL: http://routes:18889', block)
                self.assertIn('"/tmp/provider.ready"', block)
                self.assertIn(f'- name: {service}\n', WORKFLOW)
                self.assertEqual(deploy.SERVICE_REPOS[service], service)

    def test_every_module_a_provider_image_runs_is_copied_into_it(self):
        # Images copy their files one by one: a module left out, such as an adapter,
        # stops the container at its start, after CI built it green.
        import ast
        import fnmatch
        package = 'request_gateway/route_provider'
        ignore = [line.strip() for line in DOCKERIGNORE.splitlines() if line.strip() and not line.startswith('#')]

        def in_context(path):
            allowed = False
            for pattern in ignore:
                negated = pattern.startswith('!')
                if fnmatch.fnmatch(path, pattern.lstrip('!')):
                    allowed = negated
            return allowed

        def module_file(name):
            path = ROOT / Path(*name.split('.'))
            return None if path.is_dir() else path.with_suffix('.py')

        def imported(path):
            names = set()
            for node in ast.walk(ast.parse((ROOT / path).read_text(encoding='utf-8'))):
                if isinstance(node, ast.Import):
                    names |= {alias.name for alias in node.names}
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    names.add(node.module)
                    names |= {f'{node.module}.{alias.name}' for alias in node.names}
            files = set()
            for name in names:
                if name.startswith('request_gateway.'):
                    file = module_file(name)
                    if file is not None and file.is_file():
                        files.add(file.relative_to(ROOT).as_posix())
            return files

        for service in deploy.PROVIDERS:
            folder = service.replace('-', '_')
            dockerfile = (PROVIDERS_DIR / folder / 'Dockerfile').read_text(encoding='utf-8')
            copied = {path.replace('${RP}', package) for path in re.findall(r'\$\{RP\}/\S+\.py', dockerfile)}
            # The helpers every layer shares, copied by a glob.
            copied |= {path.relative_to(ROOT).as_posix()
                       for pattern in re.findall(r'request_gateway/shared/\S+\.py', dockerfile)
                       for path in ROOT.glob(pattern) if in_context(path.relative_to(ROOT).as_posix())}
            with self.subTest(service=service):
                self.assertIn(f'{package}/providers/{folder}/container.py', copied)
                for path in sorted(copied):
                    self.assertTrue(in_context(path), f'.dockerignore leaves out {path}')
                    self.assertEqual(imported(path) - copied, set(), f'{path} imports what the image lacks')

    def test_every_image_is_named_after_its_service_in_the_repositorys_packages(self):
        # A repository's workflow token may push only to that repository's packages, so
        # CI publishes ghcr.io/<owner>/<repository>/<service>; compose, deploy.py and
        # .env.example must pull the same names.
        self.assertEqual(deploy.DEFAULT_REGISTRY, 'ghcr.io/bezvozni/request-gateway')
        self.assertIn('images: ghcr.io/${{ github.repository }}/${{ matrix.name }}\n', WORKFLOW)
        env_example = (ROOT / '.env.example').read_text(encoding='utf-8')
        # Each publish-matrix entry builds its service's own Dockerfile, the one compose builds.
        published = dict(re.findall(r'^ {10}- name: (\S+)\n {12}dockerfile: (\S+)\n', WORKFLOW, re.M))
        self.assertEqual(set(published), set(deploy.SERVICES))
        self.assertIn(f'\nIMAGE_REGISTRY={deploy.DEFAULT_REGISTRY}\n', env_example)
        for service in deploy.SERVICES:
            with self.subTest(service=service):
                image = f'image: ${{IMAGE_REGISTRY:-{deploy.DEFAULT_REGISTRY}}}/{service}:${{RELEASE:-latest}}\n'
                self.assertIn(image, compose_service(service))
                built = re.search(r'\n      dockerfile: (\S+)\n', compose_service(service)).group(1)
                self.assertEqual(published[service], built)
                self.assertEqual(deploy.SERVICE_REPOS[service], service)

    def test_opera_pool_finds_the_opera_proxy_its_image_installs(self):
        # direct.py registers the pool's credentials with opera-proxy. Without this
        # path it looked beside itself, and every opera-ip route answered 502 (07.12.2026).
        dockerfile = (PROVIDERS_DIR / 'opera' / 'Dockerfile').read_text(encoding='utf-8')
        binary = re.search(r'OPERA_PROXY_BINARY=(\S+)', dockerfile).group(1)
        self.assertIn(f'-o {binary}', dockerfile)
        self.assertIn(f'chmod 755 {binary}', dockerfile)
        self.assertIn('BINARY.is_file()', WORKFLOW)

    def test_tor_is_a_provider_like_the_others(self):
        block = compose_service('tor')
        self.assertIn('<<: *provider', block)
        self.assertIn('PROVIDER_HOST: tor', block)
        self.assertIn('ROUTES_URL: http://routes:18889', block)
        self.assertIn('"/tmp/provider.ready"', block)
        dockerfile = (ROOT / 'request_gateway/route_provider/tor/Dockerfile').read_text(encoding='utf-8')
        self.assertIn('request_gateway.route_provider.tor.container', dockerfile)
        self.assertIn('tor.container --plan', WORKFLOW)
        self.assertIn('- name: tor\n', WORKFLOW)
        self.assertEqual(deploy.SERVICE_REPOS['tor'], 'tor')

    def test_the_route_provider_waits_for_no_provider_and_reads_no_files(self):
        # The providers send their routes: updating one never restarts routes, and
        # routes has no shared volume or list of files to read them from.
        self.assertNotIn('depends_on', compose_service('routes'))
        for text in (COMPOSE, WORKFLOW):
            self.assertNotIn('/run/providers', text)
            self.assertNotIn('provider-routes', text)
            self.assertNotIn('VPN_HUB_EXTERNAL_PROVIDERS_FILES', text)
            self.assertNotIn('TOR_PROXY_URL', text)

    def test_the_route_provider_takes_the_plan_of_every_provider(self):
        import contextlib
        import importlib
        import io
        import os
        import tempfile
        from unittest.mock import patch
        from request_gateway.route_provider.providers import supervisor
        from request_gateway.route_provider.vpn_hub.server import VPNHub
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            (root / 'wg').mkdir()
            (root / 'wg' / 'us.conf').write_text('[Interface]\nPrivateKey = fake\n', encoding='utf-8')
            (root / 'warp.json').write_text('{}', encoding='utf-8')
            env = {'OPERA_REGIONS': 'EU', 'OPERA_DIRECT_ENABLED': '0', 'PSIPHON_COUNT': '2',
                   'HIDE_ME_COUNTRIES': 'Netherlands', 'WIREPROXY_CONFIG_DIR': str(root / 'wg'),
                   'WARP_CONFIG_PATH': str(root / 'warp.json')}
            with patch.dict(os.environ, {'VPN_HUB_ALLOW_PRIVATE_UPSTREAMS': '1'}):
                hub = VPNHub({'providers': []}, root=root / 'hub')
            ids = set()
            for service in deploy.PROVIDERS:
                folder = service.replace('-', '_')
                launcher = importlib.import_module(
                    f'request_gateway.route_provider.providers.{folder}.container')
                plan = launcher.build(env, supervisor.place(service, {'STATE_DIR': str(root / service)}))
                routes = supervisor.plan_routes(plan)
                self.assertTrue(routes, service)
                # What the supervisor sends: the provider's name is its folder's.
                saving = patch.object(hub, 'schedule_check_save')
                with patch.object(hub, 'watch_route'), saving, contextlib.redirect_stdout(io.StringIO()):
                    hub.apply_pushed_routes(folder, routes)
                ids |= {route['id'] for route in routes}
        self.assertEqual(set(hub.providers), ids)
        self.assertEqual({p.service for p in hub.providers.values()},
                         {service.replace('-', '_') for service in deploy.PROVIDERS})

    def test_no_single_tunnels_container_or_chain_is_left(self):
        for text in (COMPOSE, WORKFLOW, DOCKERIGNORE):
            self.assertNotIn('docker/tunnels', text)
            self.assertNotIn('PSIPHON_VIA_OPERA', text)
        self.assertNotIn('tunnels', deploy.SERVICES)
        self.assertFalse((ROOT / 'docker' / 'tunnels').exists())

    def test_only_the_providers_in_use_have_folders(self):
        folders = {p.name for p in PROVIDERS_DIR.iterdir() if p.is_dir() and not p.name.startswith('__')}
        self.assertFalse({'geph', 'hola'} & folders)


if __name__ == '__main__':
    unittest.main()
