"""Tests for deploy.py and the deployment package: immutable release tracking, the route
provider replaced under a live gateway, failure recovery, the gateway replaced
beside its old container behind the edge, and the CLI run by its path."""
from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession, ClientTimeout, web
from aiohttp.test_utils import TestServer

import yaml

import deploy
from deployment.manager import DEPENDENCIES
from request_gateway.route_provider.vpn_hub import health as hub_health
from request_gateway.route_provider.vpn_hub.client import VPNHubClient
from request_gateway.route_provider.network import headers
from request_gateway.route_provider.vpn_hub.server import VPNHub


def _fake_release(tag: str, suffix: str) -> dict[str, dict]:
    images = {}
    for svc in deploy.SERVICES:
        repo = f'ghcr.io/example/{deploy.SERVICE_REPOS[svc]}'
        digest = f'{repo}@sha256:{suffix * 64}'[: len(repo) + 7 + 64]
        images[svc] = {
            'ref': digest,
            'image_id': f'sha256:{suffix * 64}'[:71],
            'repo_digest': digest,
            'configured_image': f'{repo}:{tag}',
            'state': 'running',
            'health': 'healthy',
            'container_id': f'{svc[:4]}{suffix * 8}'[:12],
        }
    return images


class FakeDeploySystem:
    def __init__(self, root: Path, initial_running: dict[str, dict]):
        self.root = root
        self.private_dir = root
        self.registry = 'ghcr.io/example'
        self.default_release = 'latest'
        self.hub_api = 'http://127.0.0.1:18889'
        self.gateway_api = 'http://127.0.0.1:18890'
        self.running = {svc: dict(info) for svc, info in initial_running.items()}
        self.available_by_release: dict[str, dict[str, dict]] = {}
        self.available_by_ref: dict[str, dict] = {}
        self.events: list[tuple] = []
        self.now_sec = 0.0
        self.pull_error: Exception | None = None
        self.gateway_healthy = True
        self.gateway_unhealthy_on_ref: str | None = None
        self.hub_api_down = False
        self.routes: list[dict] = []
        # The edge and the gateway's containers, for the blue-green path.
        self.edge_running = False
        self.edge_start_error: Exception | None = None
        self.gateway_containers: dict[str, dict] = {}
        if 'gateway' in initial_running:
            gw = initial_running['gateway']
            self.gateway_containers[gw['container_id']] = {'ref': gw['ref'], 'state': gw['state'], 'health': 'healthy'}
        self.new_containers = 0
        # What Compose does beside what it is asked: it recreates a container whose
        # environment changed, dependencies included, and removes orphans.
        self.config = {svc: (info.get('ref'), None) for svc, info in initial_running.items()}
        self.recreated: list[str] = []
        self.orphans = {'neighbour'}
        self.up_fails_at: tuple[str, str] | None = None   # (service, ref) that cannot start
        for info in initial_running.values():
            if info.get('ref'):
                self.available_by_ref[info['ref']] = dict(info)

    def register_release(self, tag: str, images: dict[str, dict]) -> None:
        self.available_by_release[tag] = {svc: dict(info) for svc, info in images.items()}
        for info in images.values():
            self.available_by_ref[info['ref']] = dict(info)

    def sleep(self, seconds: float) -> None:
        self.now_sec += seconds

    def monotonic(self) -> float:
        return self.now_sec

    def now_iso(self) -> str:
        return '2026-12-02T00:00:00+00:00'

    def inspect_running(self) -> dict[str, dict]:
        return {svc: dict(info) for svc, info in self.running.items()}

    def inspect_image(self, image_ref: str) -> dict:
        if image_ref not in self.available_by_ref:
            raise deploy.DeployError(f'image not found locally: {image_ref}')
        return dict(self.available_by_ref[image_ref])

    def pull_release(self, release: str, services: tuple[str, ...] | None = None) -> None:
        self.events.append(('pull', release, services))
        if self.pull_error is not None:
            raise self.pull_error

    def build_release(self, release: str, services: tuple[str, ...] | None = None) -> None:
        self.events.append(('build', release, services))

    def resolve_release_images(self, release: str, services: tuple[str, ...] | None = None) -> dict[str, dict]:
        self.events.append(('resolve', release, services))
        if release not in self.available_by_release:
            raise deploy.DeployError(f'release not found: {release}')
        wanted = services or deploy.SERVICES
        return {svc: dict(self.available_by_release[release][svc]) for svc in wanted}

    def stop_service(self, service: str, timeout: int = 60) -> None:
        self.events.append(('stop', service))
        self.running[service]['state'] = 'exited'
        if service == 'routes':
            self.hub_api_down = True

    def start_service(self, service: str) -> None:
        self.events.append(('start', service))
        self.running[service]['state'] = 'running'
        if service == 'routes':
            self.hub_api_down = False

    def service_running(self, service: str) -> bool:
        if service == deploy.EDGE:
            return self.edge_running
        return self.running.get(service, {}).get('state') == 'running'

    def start_edge(self) -> None:
        self.events.append(('start_edge',))
        if self.edge_start_error is not None:
            raise self.edge_start_error
        self.edge_running = True

    def service_containers(self, service: str, *, running_only: bool = False) -> list[str]:
        assert service == 'gateway'
        return [cid for cid, c in self.gateway_containers.items() if not running_only or c['state'] == 'running']

    def container_state(self, container: str) -> tuple[str, str | None]:
        c = self.gateway_containers.get(container)
        return (c['state'], c['health']) if c else ('missing', None)

    def stop_container(self, container: str, timeout: int) -> None:
        self.events.append(('stop_container', container, timeout))
        self.gateway_containers[container]['state'] = 'exited'

    def remove_container(self, container: str, *, force: bool = False) -> None:
        self.events.append(('rm', container, force))
        del self.gateway_containers[container]
        alive = [(cid, c) for cid, c in self.gateway_containers.items() if c['state'] == 'running']
        if container == self.running['gateway'].get('container_id') and alive:
            cid, c = alive[0]
            self.running['gateway'] = {**self.available_by_ref[c['ref']], 'state': 'running',
                                       'health': c['health'], 'container_id': cid}
            self.gateway_healthy = c['health'] == 'healthy'

    def up_services(
        self,
        services: list[str],
        pinned_images: dict[str, str],
        *,
        release: str,
        no_deps: bool = False,
        scale: dict[str, int] | None = None,
        no_recreate: bool = False,
        force_recreate: bool = False,
        remove_orphans: bool = False,
    ) -> None:
        if remove_orphans:
            self.orphans.clear()
        self.events.append(('up', tuple(services), dict(pinned_images), release, no_deps, scale, no_recreate))
        if scale:
            # Compose with --no-recreate --scale: the running containers stay, one more starts.
            assert no_recreate and services == ['gateway'] and scale['gateway'] == len(self.gateway_containers) + 1
            self.new_containers += 1
            ref = pinned_images['gateway']
            health = 'unhealthy' if ref == self.gateway_unhealthy_on_ref else 'healthy'
            self.gateway_containers[f'gw-new-{self.new_containers}'] = {'ref': ref, 'state': 'running', 'health': health}
            return
        with_deps = list(services)
        if not no_deps and {'pinggy', 'gateway'} & set(services) and 'routes' not in services:
            with_deps.insert(0, 'routes')
        for svc in with_deps:
            ref = pinned_images[svc]
            config = (ref, release if svc in ('routes', 'gateway') else None)
            forced = force_recreate and svc in services
            if not forced and self.config.get(svc) == config and self.service_running(svc):
                continue
            if self.up_fails_at == (svc, ref):
                self.running[svc] = {**self.available_by_ref[ref], 'state': 'created', 'health': None,
                                     'container_id': f'{svc}-failed'}
                raise deploy.DeployError(f'command failed (1): docker compose up: {svc}')
            self.config[svc] = config
            self.recreated.append(svc)
            src = self.available_by_ref[ref]
            self.running[svc] = {**src, 'state': 'running', 'health': 'healthy',
                                 'container_id': f'{svc}-{len(self.recreated)}'}
            if svc == 'routes':
                self.hub_api_down = False
            if svc == 'gateway':
                self.gateway_healthy = (ref != self.gateway_unhealthy_on_ref)
                self.gateway_containers = {self.running['gateway']['container_id']: {
                    'ref': ref, 'state': 'running', 'health': 'healthy' if self.gateway_healthy else 'unhealthy'}}

    def http(self, method: str, url: str, payload: dict | None = None, timeout: float = 10.0) -> tuple[int, object]:
        self.events.append(('http', method, url))
        if url.endswith('/v1/health'):
            if not self.service_running('gateway'):
                return 0, None
            if not self.gateway_healthy:
                return 503, {'ok': False, 'draining': False}
            return 200, {'ok': True, 'sessions': 0, 'draining': False}

        if self.hub_api_down:
            return 0, None

        if url.endswith('/v1/status') and method == 'GET':
            return 200, {'providers': [], 'catalog': []}
        if url.endswith('/v1/routes') and method == 'GET':
            return 200, {'ready': True, 'routes': [dict(r) for r in self.routes]}
        return 404, None

    def hub_calls(self):
        """The route provider's API calls other than the health and status reads."""
        return [e for e in self.events if e[0] == 'http' and e[2].startswith(self.hub_api)
                and not e[2].endswith(('/v1/status', '/v1/routes'))]


class DeployManagerTests(unittest.TestCase):
    """A deploy records exact images, shows drift and rolls back by itself (D-132)."""

    def test_records_immutable_digests_and_previous_release_and_rollback_pins_exact_digests(self):
        v1 = _fake_release('gw-2026.12.01-1', '1')
        v2 = _fake_release('gw-2026.12.02-1', '2')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sys_fake = FakeDeploySystem(root, v1)
            sys_fake.register_release('gw-2026.12.01-1', v1)
            sys_fake.register_release('gw-2026.12.02-1', v2)
            mgr = deploy.DeployManager(system=sys_fake, logger=lambda _: None)

            # Deploy v2 -> records exact v2 digests in current and v1 digests in previous.
            res = mgr.deploy(release='gw-2026.12.02-1', poll_interval=0.1)
            self.assertEqual(res['current']['release'], 'gw-2026.12.02-1')
            self.assertEqual(res['previous']['release'], 'unrecorded')
            for svc in deploy.SERVICES:
                self.assertEqual(res['current']['images'][svc]['ref'], v2[svc]['ref'])
                self.assertEqual(res['previous']['images'][svc]['ref'], v1[svc]['ref'])

            # Status reports zero mismatches.
            st = mgr.status()
            self.assertEqual(st['mismatches'], [])
            self.assertEqual(st['recorded_current']['images']['gateway']['ref'], v2['gateway']['ref'])
            self.assertEqual(st['recorded_previous']['images']['gateway']['ref'], v1['gateway']['ref'])

            # Rollback pins exact v1 immutable digests.
            sys_fake.events.clear()
            rb = mgr.rollback(poll_interval=0.1)
            self.assertEqual(rb['current']['images']['gateway']['ref'], v1['gateway']['ref'])
            self.assertEqual(rb['previous']['images']['gateway']['ref'], v2['gateway']['ref'])
            up_events = [e for e in sys_fake.events if e[0] == 'up']
            # The deploy started the edge: the gateway goes back beside the running one.
            self.assertEqual([e[1] for e in up_events],
                             [tuple(s for s in deploy.START_ORDER if s != 'gateway'), ('gateway',)])
            for up in up_events:
                for svc in deploy.SERVICES:
                    self.assertEqual(up[2][svc], v1[svc]['ref'])

    def test_mismatch_visible_before_any_stop_or_replacement(self):
        v1 = _fake_release('gw-1', 'a')
        v2 = _fake_release('gw-2', 'b')
        drifted_routes = _fake_release('manual', 'f')['routes']
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sys_fake = FakeDeploySystem(root, v1)
            sys_fake.register_release('gw-1', v1)
            sys_fake.register_release('gw-2', v2)
            mgr = deploy.DeployManager(system=sys_fake, logger=lambda _: None)
            mgr.save_state({
                'current': {'release': 'gw-1', 'deployed_at': '2026-12-01T00:00:00+00:00',
                            'images': deploy._strip_runtime_fields(v1)},
                'previous': None,
            })
            # Simulate out-of-band manual container replacement of routes.
            sys_fake.running['routes'] = dict(drifted_routes)
            sys_fake.available_by_ref[drifted_routes['ref']] = dict(drifted_routes)

            st = mgr.status()
            self.assertTrue(any('routes:' in m and drifted_routes['ref'] in m for m in st['mismatches']))

            # With fail_on_mismatch=True, deploy aborts before touching anything.
            sys_fake.events.clear()
            with self.assertRaisesRegex(deploy.DeployError, 'mismatch'):
                mgr.deploy(release='gw-2', fail_on_mismatch=True, poll_interval=0.1)
            self.assertEqual(sys_fake.events, [])

            # Without fail_on_mismatch, drift is logged before deploy and actual live digest is saved in previous.
            logs = []
            mgr.log = logs.append
            res = mgr.deploy(release='gw-2', fail_on_mismatch=False, poll_interval=0.1)
            self.assertTrue(any('DRIFT DETECTED before deploy' in line for line in logs))
            self.assertEqual(res['previous']['images']['routes']['ref'], drifted_routes['ref'])

    def test_deploy_and_rollback_replace_routes_without_a_drain(self):
        """Nobody holds a route (D-154): compose replaces the route provider, nothing
        waits for it, and no client's work is cut short (D-022)."""
        v1 = _fake_release('gw-1', '1')
        v2 = _fake_release('gw-2', '2')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sys_fake = FakeDeploySystem(root, v1)
            sys_fake.register_release('gw-1', v1)
            sys_fake.register_release('gw-2', v2)
            mgr = deploy.DeployManager(system=sys_fake, logger=lambda _: None)

            mgr.deploy(release='gw-2', poll_interval=0.5)
            # Without the edge the old gateway frees the port first.
            idx_stop_gw = sys_fake.events.index(('stop', 'gateway'))
            (up,) = [e for e in sys_fake.events if e[0] == 'up']
            self.assertLess(idx_stop_gw, sys_fake.events.index(up))
            self.assertEqual(up[1], deploy.START_ORDER)
            self.assertNotIn(('stop', 'routes'), sys_fake.events)
            self.assertEqual(sys_fake.hub_calls(), [])

            sys_fake.events.clear()
            mgr.rollback(poll_interval=0.5)
            self.assertNotIn(('stop', 'routes'), sys_fake.events)
            self.assertEqual(sys_fake.hub_calls(), [])
            self.assertEqual(sys_fake.running['routes']['ref'], v1['routes']['ref'])

    def test_status_counts_the_routes_without_listing_their_exit_ips(self):
        v1 = _fake_release('gw-1', '1')
        with tempfile.TemporaryDirectory() as tmp:
            sys_fake = FakeDeploySystem(Path(tmp), v1)
            sys_fake.routes = [{'id': 'warp', 'service': 'warp', 'exit_ip': '203.0.113.7'},
                               {'id': 'tor-198-51-100-5', 'service': 'tor', 'exit_ip': '198.51.100.5'},
                               {'id': 'tor-198-51-100-6', 'service': 'tor', 'exit_ip': '198.51.100.6'}]
            st = deploy.DeployManager(system=sys_fake, logger=lambda _: None).status()
            # By provider, since each sends its own.
            self.assertEqual(st['routes'], {'status_code': 200, 'body': {
                'ready': True, 'routes': 3, 'providers': {'tor': 2, 'warp': 1}}})
            self.assertNotIn('203.0.113.7', json.dumps(st))

    def test_pull_failure_leaves_running_stack_and_state_untouched(self):
        v1 = _fake_release('gw-1', '1')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sys_fake = FakeDeploySystem(root, v1)
            sys_fake.pull_error = deploy.DeployError('registry unauthorized')
            mgr = deploy.DeployManager(system=sys_fake, logger=lambda _: None)
            initial_state = {
                'current': {'release': 'gw-1', 'deployed_at': '2026-12-01T00:00:00+00:00',
                            'images': deploy._strip_runtime_fields(v1)},
                'previous': None,
            }
            mgr.save_state(initial_state)

            with self.assertRaisesRegex(deploy.DeployError, 'registry unauthorized'):
                mgr.deploy(release='gw-2', poll_interval=0.1)

            self.assertEqual([e[0] for e in sys_fake.events], ['pull'])
            self.assertEqual(mgr.load_state(), initial_state)
            self.assertEqual(sys_fake.running['gateway']['state'], 'running')
            self.assertEqual(sys_fake.running['routes']['state'], 'running')

    def test_unhealthy_post_start_rolls_back_to_previous_immutable_images(self):
        v1 = _fake_release('gw-1', '1')
        v2 = _fake_release('gw-2', '2')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sys_fake = FakeDeploySystem(root, v1)
            sys_fake.register_release('gw-1', v1)
            sys_fake.register_release('gw-2', v2)
            sys_fake.gateway_unhealthy_on_ref = v2['gateway']['ref']
            mgr = deploy.DeployManager(system=sys_fake, logger=lambda _: None)
            initial_state = {
                'current': {'release': 'gw-1', 'deployed_at': '2026-12-01T00:00:00+00:00',
                            'images': deploy._strip_runtime_fields(v1)},
                'previous': None,
            }
            mgr.save_state(initial_state)

            with self.assertRaisesRegex(deploy.DeployError, 'rolled back to previous immutable images'):
                mgr.deploy(release='gw-2', health_timeout=1.0, poll_interval=0.5)

            for svc in deploy.SERVICES:
                self.assertEqual(sys_fake.running[svc]['ref'], v1[svc]['ref'])
                self.assertEqual(sys_fake.running[svc]['state'], 'running')
            self.assertEqual(mgr.load_state(), initial_state)

    def test_local_image_id_fallback_and_override_yaml(self):
        rec = deploy._image_record(
            configured_image='ghcr.io/example/request-gateway:dev',
            image_id='sha256:' + 'c' * 64,
            repo_digest=None,
        )
        self.assertEqual(rec['ref'], 'sha256:' + 'c' * 64)
        yaml_text = deploy._format_override_yaml({'gateway': rec['ref']})
        self.assertIn('services:', yaml_text)
        self.assertIn(f'image: "{rec["ref"]}"', yaml_text)

    def test_rollback_falls_back_to_local_image_id_when_repo_digest_missing_locally(self):
        v1 = _fake_release('local', '1')
        v2 = _fake_release('gw-2', '2')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sys_fake = FakeDeploySystem(root, v1)
            sys_fake.register_release('gw-2', v2)
            # Simulate a locally-built v1 image whose synthetic repo_digest is gone,
            # while its immutable image_id remains in the local Docker store.
            for svc in deploy.SERVICES:
                sys_fake.available_by_ref.pop(v1[svc]['ref'], None)
                sys_fake.available_by_ref[v1[svc]['image_id']] = dict(v1[svc])
            mgr = deploy.DeployManager(system=sys_fake, logger=lambda _: None)
            mgr.deploy(release='gw-2', poll_interval=0.1)
            sys_fake.events.clear()
            mgr.rollback(poll_interval=0.1)
            up_events = [e for e in sys_fake.events if e[0] == 'up']
            # The deploy started the edge: the gateway goes back beside the running one.
            self.assertEqual([e[1] for e in up_events],
                             [tuple(s for s in deploy.START_ORDER if s != 'gateway'), ('gateway',)])
            for up in up_events:
                for svc in deploy.SERVICES:
                    self.assertEqual(up[2][svc], v1[svc]['image_id'])

    def test_partial_deploy_only_gateway_leaves_routes_providers_and_tor_untouched(self):
        v1 = _fake_release('gw-1', '1')
        v2 = _fake_release('gw-2', '2')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sys_fake = FakeDeploySystem(root, v1)
            sys_fake.register_release('gw-2', v2)
            mgr = deploy.DeployManager(system=sys_fake, logger=lambda _: None)

            res = mgr.deploy(release='gw-2', services=('gateway',), poll_interval=0.1)
            # Only gateway was pulled, stopped, and started with no_deps=True; routes untouched.
            self.assertIn(('pull', 'gw-2', ('gateway',)), sys_fake.events)
            self.assertNotIn(('stop', 'routes'), sys_fake.events)
            up_events = [e for e in sys_fake.events if e[0] == 'up']
            self.assertEqual(len(up_events), 1)
            self.assertEqual(up_events[0][1], ('gateway',))
            self.assertTrue(up_events[0][4])  # no_deps=True
            # State records new gateway digest and keeps v1 digests for untouched services.
            self.assertEqual(res['current']['images']['gateway']['ref'], v2['gateway']['ref'])
            for svc in (*deploy.PROVIDERS, 'routes', 'pinggy', 'tor'):
                self.assertEqual(res['current']['images'][svc]['ref'], v1[svc]['ref'])

    def test_provider_only_deploy_keeps_the_hub_and_gateway_running(self):
        # The Hub rereads the provider's route file: no drain, no restart.
        v1 = _fake_release('gw-1', '1')
        v2 = _fake_release('gw-2', '2')
        with tempfile.TemporaryDirectory() as tmp:
            sys_fake = FakeDeploySystem(Path(tmp), v1)
            sys_fake.register_release('gw-2', v2)
            mgr = deploy.DeployManager(system=sys_fake, logger=lambda _: None)
            res = mgr.deploy(release='gw-2', services=('psiphon',), poll_interval=0.1)
            self.assertEqual(sys_fake.hub_calls(), [])
            self.assertEqual([e for e in sys_fake.events if e[0] == 'stop'], [])
            up_events = [e for e in sys_fake.events if e[0] == 'up']
            self.assertEqual([e[1] for e in up_events], [('psiphon',)])
            self.assertEqual(res['current']['images']['psiphon']['ref'], v2['psiphon']['ref'])
            for svc in ('routes', 'gateway'):
                self.assertEqual(res['current']['images'][svc]['ref'], v1[svc]['ref'])

    def test_routes_deploy_keeps_the_gateway_running(self):
        # The gateway's sessions keep their routes: the new provider lists them again with
        # the same ids and exit IPs. Nothing is drained, the gateway is not stopped.
        v1 = _fake_release('gw-1', '1')
        v2 = _fake_release('gw-2', '2')
        with tempfile.TemporaryDirectory() as tmp:
            sys_fake = FakeDeploySystem(Path(tmp), v1)
            sys_fake.register_release('gw-2', v2)
            log = []
            mgr = deploy.DeployManager(system=sys_fake, logger=log.append)
            res = mgr.deploy(release='gw-2', services=('routes',), poll_interval=0.1)
            self.assertIn('The gateway keeps running while routes is replaced '
                          '(nobody holds a route: nothing to drain).', log)
            self.assertEqual([e for e in sys_fake.events if e[0] == 'stop'], [])
            self.assertEqual([e[1] for e in sys_fake.events if e[0] == 'up'], [('routes',)])
            self.assertEqual(sys_fake.hub_calls(), [])
            self.assertEqual(res['current']['images']['routes']['ref'], v2['routes']['ref'])
            self.assertEqual(res['current']['images']['gateway']['ref'], v1['gateway']['ref'])

    def test_without_the_edge_routes_and_a_new_gateway_start_together(self):
        v1 = _fake_release('gw-1', '1')
        v2 = _fake_release('gw-2', '2')
        with tempfile.TemporaryDirectory() as tmp:
            sys_fake = FakeDeploySystem(Path(tmp), v1)
            sys_fake.register_release('gw-2', v2)
            mgr = deploy.DeployManager(system=sys_fake, logger=lambda _: None)
            mgr.deploy(release='gw-2', services=('routes', 'gateway'), poll_interval=0.1)
            (up,) = [e for e in sys_fake.events if e[0] == 'up']
            self.assertEqual(up[1], ('routes', 'gateway'))
            self.assertLess(sys_fake.events.index(('stop', 'gateway')), sys_fake.events.index(up))
            self.assertNotIn(('stop', 'routes'), sys_fake.events)

    @staticmethod
    def _single_tunnels_release(suffix):
        """An older running stack: one tunnels container, no provider containers."""
        old = {svc: info for svc, info in _fake_release('gw-1', suffix).items() if svc in ('routes', 'gateway', 'tor')}
        repo = 'ghcr.io/example/request-gateway-tunnels'
        old['tunnels'] = {
            'ref': f'{repo}@sha256:{suffix * 64}', 'image_id': f'sha256:{suffix * 64}',
            'repo_digest': f'{repo}@sha256:{suffix * 64}', 'configured_image': f'{repo}:gw-1',
            'state': 'running', 'health': 'healthy', 'container_id': f'tunn{suffix * 8}',
        }
        return old

    def test_first_deploy_from_one_tunnels_container_starts_every_provider_before_the_hub(self):
        old = self._single_tunnels_release('1')
        new = _fake_release('gw-2', '2')
        with tempfile.TemporaryDirectory() as tmp:
            sys_fake = FakeDeploySystem(Path(tmp), old)
            sys_fake.register_release('gw-2', new)
            mgr = deploy.DeployManager(system=sys_fake, logger=lambda _: None)
            res = mgr.deploy(release='gw-2', poll_interval=0.1)
            up_events = [e for e in sys_fake.events if e[0] == 'up']
            self.assertEqual(len(up_events), 1)
            self.assertEqual(up_events[0][1], deploy.START_ORDER)
            # Routes first: the providers and tor send their routes to it.
            self.assertLess(deploy.START_ORDER.index('routes'),
                            min(deploy.START_ORDER.index(p) for p in (*deploy.PROVIDERS, 'tor')))
            # The solver's entry follows the routes it lets the solver into.
            self.assertLess(deploy.START_ORDER.index('routes'), deploy.START_ORDER.index('pinggy'))
            self.assertLess(deploy.START_ORDER.index('pinggy'), deploy.START_ORDER.index('gateway'))
            self.assertNotIn('tunnels', up_events[0][1])
            for svc in deploy.SERVICES:
                self.assertEqual(res['current']['images'][svc]['ref'], new[svc]['ref'])

    def test_failed_first_deploy_rolls_back_hub_and_gateway_and_keeps_the_new_providers(self):
        old = self._single_tunnels_release('1')
        new = _fake_release('gw-2', '2')
        with tempfile.TemporaryDirectory() as tmp:
            sys_fake = FakeDeploySystem(Path(tmp), old)
            sys_fake.register_release('gw-2', new)
            sys_fake.gateway_unhealthy_on_ref = new['gateway']['ref']
            mgr = deploy.DeployManager(system=sys_fake, logger=lambda _: None)
            with self.assertRaisesRegex(deploy.DeployError, 'rolled back to previous immutable images'):
                mgr.deploy(release='gw-2', health_timeout=1.0, poll_interval=0.5)
            rollback = [e for e in sys_fake.events if e[0] == 'up'][-1]
            # The old tunnels service is not in compose.yaml any more; providers stay on the new images.
            self.assertEqual(rollback[1], ('routes', 'tor', 'gateway'))
            # A release from before the pinggy service has none: pinggy stays on the new image.
            for svc in (*deploy.PROVIDERS, 'pinggy'):
                self.assertEqual(rollback[2][svc], new[svc]['ref'])
            for svc in ('tor', 'routes', 'gateway'):
                self.assertEqual(sys_fake.running[svc]['ref'], old[svc]['ref'])


class PartialDeployTests(unittest.TestCase):
    """``--only`` touches the selected services and no others: with ``--force``, when Compose
    fails halfway and in the automatic rollback (D-132)."""

    def setUp(self):
        self.v1 = _fake_release('gw-1', '1')
        self.v2 = _fake_release('gw-2', '2')
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sys = FakeDeploySystem(Path(tmp.name), self.v1)
        self.sys.register_release('gw-1', self.v1)
        self.sys.register_release('gw-2', self.v2)
        self.sys.edge_running = True
        self.mgr = deploy.DeployManager(system=self.sys, logger=lambda _: None)

    def deploy(self, *services, **options):
        return self.mgr.deploy(release='gw-2', services=services, health_timeout=1.0, poll_interval=0.5, **options)

    def assert_untouched(self, *selected):
        for svc in deploy.SERVICES:
            if svc not in selected:
                self.assertEqual(self.sys.running[svc], self.v1[svc], svc)
        self.assertEqual(self.sys.orphans, {'neighbour'})

    def test_force_recreates_the_selected_service_alone(self):
        self.sys.register_release('gw-2', self.v1)   # the same images under a new tag
        self.deploy('psiphon', force=True)
        self.assertEqual(self.sys.recreated, ['psiphon'])
        self.assert_untouched('psiphon')

    def test_force_on_the_whole_stack_recreates_every_service(self):
        self.sys.register_release('gw-2', self.v1)
        self.mgr.deploy(release='gw-2', force=True, poll_interval=0.1)
        self.assertEqual(set(self.sys.recreated), set(deploy.SERVICES) - {'gateway'})
        self.assertEqual(list(self.sys.gateway_containers), ['gw-new-1'])
        self.assertEqual(self.sys.orphans, set())

    def test_the_solver_entry_does_not_bring_routes_along(self):
        self.deploy('pinggy')
        self.assertEqual(self.sys.recreated, ['pinggy'])
        self.assert_untouched('pinggy')

    def test_a_stopped_service_outside_the_selection_stays_stopped(self):
        self.v1['tor'] = {**self.v1['tor'], 'state': 'exited'}
        self.sys.running['tor'] = dict(self.v1['tor'])
        self.deploy('opera')
        self.assertEqual(self.sys.recreated, ['opera'])
        self.assert_untouched('opera')

    def test_a_stopped_gateway_or_edge_does_not_fail_or_start_with_a_provider(self):
        self.v1['gateway'] = {**self.v1['gateway'], 'state': 'exited'}
        self.sys.running['gateway'] = dict(self.v1['gateway'])
        self.sys.edge_running = False
        self.deploy('opera')
        self.assertFalse(self.sys.edge_running)
        self.assert_untouched('opera')

    def test_a_failed_provider_goes_back_alone_and_the_gateway_is_not_stopped(self):
        self.sys.up_fails_at = ('warp', self.v2['warp']['ref'])
        with self.assertRaisesRegex(deploy.DeployError, 'rolled back'):
            self.deploy('opera', 'warp')
        # opera was replaced before warp failed: both go back, nothing else moves.
        self.assertEqual(self.sys.recreated, ['opera', 'opera', 'warp'])
        for svc in ('opera', 'warp'):
            self.assertEqual((self.sys.running[svc]['ref'], self.sys.running[svc]['state']),
                             (self.v1[svc]['ref'], 'running'))
        self.assertEqual([e for e in self.sys.events if e[0] in ('stop', 'stop_container')], [])
        self.assert_untouched('opera', 'warp')

    def test_a_service_compose_never_reached_is_not_replaced_by_the_rollback(self):
        self.sys.up_fails_at = ('opera', self.v2['opera']['ref'])
        with self.assertRaisesRegex(deploy.DeployError, 'rolled back'):
            self.deploy('opera', 'warp')
        self.assertEqual(self.sys.recreated, ['opera'])
        self.assert_untouched('opera')

    def test_a_failed_full_deploy_leaves_a_gateway_it_had_not_reached(self):
        self.sys.up_fails_at = ('opera', self.v2['opera']['ref'])
        with self.assertRaisesRegex(deploy.DeployError, 'rolled back'):
            self.mgr.deploy(release='gw-2', health_timeout=1.0, poll_interval=0.5)
        self.assertEqual(self.sys.running['gateway'], self.v1['gateway'])
        self.assertEqual({svc: self.sys.running[svc]['ref'] for svc in deploy.SERVICES},
                         {svc: self.v1[svc]['ref'] for svc in deploy.SERVICES})

    def test_a_rollout_cut_short_with_two_gateways_goes_back_to_one(self):
        def refuse(container, timeout):
            raise deploy.DeployError('stop refused')
        self.sys.stop_container = refuse
        with self.assertRaisesRegex(deploy.DeployError, 'rolled back'):
            self.deploy('gateway')
        self.assertIn(('stop', 'gateway'), self.sys.events)
        self.assertEqual(self.sys.running['gateway']['ref'], self.v1['gateway']['ref'])
        self.assertEqual(len(self.sys.gateway_containers), 1)
        self.assert_untouched('gateway')

    def test_the_known_dependencies_are_those_of_compose(self):
        stack = yaml.safe_load((Path(deploy.__file__).resolve().parent / 'compose.yaml').read_text(encoding='utf-8'))
        found = {name for service in stack['services'].values() for name in service.get('depends_on', ())}
        self.assertEqual(found, set(DEPENDENCIES))


class BlueGreenGatewayTests(unittest.TestCase):
    """Behind the edge a new gateway starts beside the old one, which then finishes its work
    (D-022)."""

    def setUp(self):
        self.v1 = _fake_release('gw-1', '1')
        self.v2 = _fake_release('gw-2', '2')
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sys = FakeDeploySystem(Path(tmp.name), self.v1)
        self.sys.register_release('gw-1', self.v1)
        self.sys.register_release('gw-2', self.v2)
        self.sys.edge_running = True
        self.old = self.v1['gateway']['container_id']
        self.mgr = deploy.DeployManager(system=self.sys, logger=lambda _: None)

    def index(self, event):
        return self.sys.events.index(event)

    def scale_ups(self):
        return [e for e in self.sys.events if e[0] == 'up' and e[5]]

    def test_the_new_gateway_starts_and_gets_healthy_before_the_old_one_stops(self):
        res = self.mgr.deploy(release='gw-2', services=('gateway',), poll_interval=0.1)
        (up,) = self.scale_ups()
        self.assertEqual((up[1], up[2]['gateway'], up[4], up[5], up[6]),
                         (('gateway',), self.v2['gateway']['ref'], True, {'gateway': 2}, True))
        self.assertLess(self.index(up), self.index(('stop_container', self.old, deploy.GATEWAY_GRACE)))
        self.assertLess(self.index(('stop_container', self.old, deploy.GATEWAY_GRACE)),
                        self.index(('rm', self.old, False)))
        self.assertNotIn(('stop', 'gateway'), self.sys.events)
        self.assertNotIn(('start_edge',), self.sys.events)
        self.assertEqual(list(self.sys.gateway_containers), ['gw-new-1'])
        self.assertEqual(res['current']['images']['gateway']['ref'], self.v2['gateway']['ref'])

    def test_rollback_replaces_the_gateway_the_same_way(self):
        self.mgr.deploy(release='gw-2', services=('gateway',), poll_interval=0.1)
        self.sys.events.clear()
        res = self.mgr.rollback(poll_interval=0.1, gateway_grace=300)
        (up,) = self.scale_ups()
        self.assertEqual(up[2]['gateway'], self.v1['gateway']['ref'])
        self.assertIn(('stop_container', 'gw-new-1', 300), self.sys.events)
        self.assertNotIn(('stop', 'gateway'), self.sys.events)
        self.assertEqual(res['current']['images']['gateway']['ref'], self.v1['gateway']['ref'])

    def test_a_new_gateway_that_never_gets_healthy_is_removed_and_the_old_one_keeps_serving(self):
        self.sys.gateway_unhealthy_on_ref = self.v2['gateway']['ref']
        with self.assertRaisesRegex(deploy.DeployError, 'the old gateway keeps serving'):
            self.mgr.deploy(release='gw-2', services=('gateway',), health_timeout=5.0, poll_interval=0.5)
        self.assertIn(('rm', 'gw-new-1', True), self.sys.events)
        self.assertEqual([e for e in self.sys.events if e[0] in ('stop', 'stop_container')], [])
        self.assertEqual(len([e for e in self.sys.events if e[0] == 'up']), 1)   # no rollback start
        self.assertEqual(self.sys.running['gateway']['ref'], self.v1['gateway']['ref'])
        self.assertEqual(list(self.sys.gateway_containers), [self.old])
        self.assertIsNone(self.mgr.load_state())

    def test_a_stopped_leftover_gateway_is_removed_before_the_new_one_starts(self):
        self.sys.gateway_containers['gw-left'] = {'ref': self.v1['gateway']['ref'], 'state': 'exited', 'health': None}
        self.mgr.deploy(release='gw-2', services=('gateway',), poll_interval=0.1)
        self.assertLess(self.index(('rm', 'gw-left', False)), self.index(self.scale_ups()[0]))

    def test_routes_is_replaced_under_the_old_gateway_before_the_new_one_starts(self):
        self.mgr.deploy(release='gw-2', services=('routes', 'gateway'), poll_interval=0.1)
        self.assertNotIn(('stop', 'gateway'), self.sys.events)
        self.assertNotIn(('stop', 'routes'), self.sys.events)
        (up,) = self.scale_ups()
        self.assertEqual([e[1] for e in self.sys.events if e[0] == 'up'], [('routes',), ('gateway',)])
        self.assertEqual(self.sys.hub_calls(), [])

    def test_without_the_edge_the_old_gateway_frees_the_port_and_the_edge_starts(self):
        self.sys.edge_running = False
        self.mgr.deploy(release='gw-2', services=('gateway',), poll_interval=0.1)
        self.assertEqual(self.scale_ups(), [])
        up = next(e for e in self.sys.events if e[0] == 'up')
        self.assertLess(self.index(('stop', 'gateway')), self.index(up))
        self.assertLess(self.index(up), self.index(('start_edge',)))
        self.assertTrue(self.sys.edge_running)

    def test_an_edge_that_cannot_start_leaves_the_decision_to_the_health_check(self):
        # A gateway from before the edge still publishes the port: the deploy goes on.
        self.sys.edge_running = False
        self.sys.edge_start_error = deploy.DeployError('port is already allocated')
        res = self.mgr.deploy(release='gw-2', services=('routes', 'gateway'), poll_interval=0.1)
        self.assertIn(('start_edge',), self.sys.events)
        self.assertEqual(res['current']['images']['routes']['ref'], self.v2['routes']['ref'])


class DeployCommandTests(unittest.TestCase):
    """The docker commands behind the blue-green steps."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sys = deploy.DeploySystem(root=Path(tmp.name))
        self.calls = []
        self.sys._run = lambda command, env=None, check=True: (
            self.calls.append(command) or type('R', (), {'stdout': 'abc\n', 'returncode': 0})())

    def test_a_full_pull_names_the_release_images_and_leaves_the_edge(self):
        self.sys.pull_release('gw-2')
        self.assertEqual(self.calls[-1][-len(deploy.SERVICES) - 1:], ['pull', *deploy.SERVICES])

    def test_scale_up_keeps_the_running_container(self):
        self.sys.up_services(['gateway'], {'gateway': 'img@sha256:' + 'a' * 64}, release='gw-2',
                             no_deps=True, scale={'gateway': 2}, no_recreate=True)
        command = self.calls[-1]
        self.assertEqual(command[command.index('up'):],
                         ['up', '-d', '--no-build', '--pull', 'never', '--no-deps',
                          '--no-recreate', '--scale', 'gateway=2', 'gateway'])

    def test_orphans_go_and_containers_are_forced_only_when_asked(self):
        self.sys.up_services(['routes'], {}, release='gw-2', force_recreate=True, remove_orphans=True)
        command = self.calls[-1]
        self.assertEqual(command[command.index('up'):],
                         ['up', '-d', '--no-build', '--pull', 'never', '--remove-orphans', '--force-recreate',
                          'routes'])

    def test_the_edge_is_fetched_only_when_missing(self):
        self.sys.start_edge()
        command = self.calls[-1]
        self.assertEqual(command[command.index('up'):], ['up', '-d', '--no-deps', '--pull', 'missing', 'edge'])

    def test_the_old_gateway_gets_its_grace_and_is_removed(self):
        self.sys.stop_container('abc', timeout=600)
        self.sys.remove_container('abc')
        self.sys.remove_container('def', force=True)
        self.assertEqual(self.calls, [['docker', 'stop', '-t', '600', 'abc'], ['docker', 'rm', 'abc'],
                                      ['docker', 'rm', '-f', 'def']])


class DeployCliTests(unittest.TestCase):
    """deploy.py stays the command line at the repository root, the stack's root (D-132); the
    deployment package does the work."""

    def test_the_stack_root_is_the_folder_of_deploy_py(self):
        # Compose takes .env and config/ from there, whatever the working directory (D-132).
        self.assertEqual(deploy.DeploySystem().root, Path(deploy.__file__).resolve().parent)

    def test_the_cli_runs_by_its_absolute_path_from_another_folder(self):
        # Deploys run it so from the production checkout: deployment/ must come from beside it.
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run([sys.executable, '-X', 'utf8', '-B', str(Path(deploy.__file__).resolve()),
                                     '--help'], cwd=tmp, capture_output=True, text=True, encoding='utf-8',
                                    timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('{status,deploy,rollback}', result.stdout)

    def _main(self, argv, *, checkout, report=None):
        """deploy.main with the checkout at ``checkout`` and a stub manager; returns
        (exit code, the stub, stderr)."""
        real = deploy.DeploySystem
        with patch.object(deploy, 'DeploySystem', lambda **kw: real(root=checkout, **kw)), \
                patch.object(deploy, 'DeployManager') as manager, \
                patch('sys.stdout', new_callable=io.StringIO), \
                patch('sys.stderr', new_callable=io.StringIO) as err:
            manager.return_value.deploy.return_value = {'current': {'release': 'gw-2'}, 'previous': None}
            manager.return_value.status.return_value = report or {
                'recorded_current': None, 'recorded_previous': None, 'running': {}, 'mismatches': [],
                'gateway_health': {'status_code': 200, 'body': {'ok': True}},
                'routes': {'status_code': 200, 'body': {}}}
            code = deploy.main(argv)
        return code, manager, err.getvalue()

    def test_deploy_and_rollback_refuse_a_checkout_without_env(self):
        # A deploy once ran from a worktree with no .env: every service started without
        # keys and looked healthy. Now nothing starts.
        with tempfile.TemporaryDirectory() as tmp:
            for command in ('deploy', 'rollback'):
                with self.subTest(command=command):
                    code, manager, err = self._main([command], checkout=Path(tmp))
                    self.assertEqual(code, 2)
                    manager.assert_not_called()
                    self.assertIn('no .env', err)
            code, manager, _ = self._main(['status'], checkout=Path(tmp))
            self.assertEqual(code, 0)
            manager.assert_called_once()

    def test_allow_missing_env_runs_a_checkout_on_the_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, manager, _ = self._main(['deploy', '--allow-missing-env'], checkout=Path(tmp))
        self.assertEqual(code, 0)
        manager.return_value.deploy.assert_called_once()

    def test_a_private_folder_without_env_is_refused_for_every_command(self):
        # A wrong --private-dir: Compose would fail on its env file, and status would show an
        # empty stack as healthy. --allow-missing-env does not lift it.
        with tempfile.TemporaryDirectory() as tmp:
            checkout, private = Path(tmp) / 'checkout', Path(tmp) / 'private'
            checkout.mkdir()
            private.mkdir()
            (checkout / '.env').write_text('RELEASE=gw-1\n', encoding='utf-8')
            for argv in (['status'], ['deploy'], ['deploy', '--allow-missing-env'], ['rollback']):
                with self.subTest(argv=argv):
                    code, manager, err = self._main(['--private-dir', str(private), *argv], checkout=checkout)
                    self.assertEqual(code, 2)
                    manager.assert_not_called()
                    self.assertIn('no .env in the private folder', err)

    def test_a_missing_private_folder_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, manager, err = self._main(['--private-dir', str(Path(tmp) / 'absent'), 'status'],
                                            checkout=Path(tmp))
        self.assertEqual(code, 2)
        manager.assert_not_called()
        self.assertIn('does not exist', err)

    def test_a_private_folder_with_env_runs_and_warns_without_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout, private = Path(tmp) / 'checkout', Path(tmp) / 'private'
            checkout.mkdir()
            private.mkdir()
            (private / '.env').write_text('RELEASE=gw-1\n', encoding='utf-8')
            code, manager, err = self._main(['--private-dir', str(private), 'deploy'], checkout=checkout)
        self.assertEqual(code, 0)
        self.assertEqual(manager.call_args.args[0].private_dir, private.resolve())
        self.assertIn('no config/', err)


class PrivateFolderTests(unittest.TestCase):
    """The stack's private files may lie outside the checkout (D-132): Compose gets that
    .env and CONFIG_DIR, and the deploy's record and override go there too."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'checkout'
        self.private = Path(tmp.name) / 'private'
        self.root.mkdir()
        self.private.mkdir()
        self.calls = []

    def _system(self, **kwargs):
        system = deploy.DeploySystem(root=self.root, **kwargs)

        def run(command, env=None, check=True):
            self.calls.append((command, dict(env or {}), sorted(p.name for p in system.private_dir.iterdir())))
            return type('R', (), {'stdout': '', 'returncode': 0})()

        system._run = run
        return system

    def test_without_a_private_folder_compose_reads_the_checkout(self):
        self._system().pull_release('gw-2')
        command, env, _ = self.calls[-1]
        self.assertNotIn('--env-file', command)
        self.assertNotIn('CONFIG_DIR', env)

    def test_a_private_folder_gives_compose_its_env_file_and_config(self):
        self._system(private_dir=self.private).pull_release('gw-2')
        command, env, _ = self.calls[-1]
        self.assertEqual(command[:6], ['docker', 'compose', '-p', 'request-gateway',
                                       '--env-file', str(self.private.resolve() / '.env')])
        self.assertEqual(env['CONFIG_DIR'], (self.private.resolve() / 'config').as_posix())
        self.assertEqual(env['RELEASE'], 'gw-2')

    def test_the_override_is_written_in_the_private_folder_and_removed(self):
        system = self._system(private_dir=self.private)
        system.up_services(['gateway'], {'gateway': 'img@sha256:' + 'a' * 64}, release='gw-2')
        command, _, private_files = self.calls[-1]
        self.assertIn(str(self.private.resolve() / deploy.OVERRIDE_FILENAME), command)
        self.assertEqual(private_files, [deploy.OVERRIDE_FILENAME])
        self.assertEqual(list(self.private.iterdir()), [])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_the_settings_and_the_record_come_from_the_private_folder(self):
        (self.private / '.env').write_text('IMAGE_REGISTRY=registry.example/rg\nRELEASE=gw-7\n', encoding='utf-8')
        (self.root / '.env').write_text('IMAGE_REGISTRY=wrong.example\n', encoding='utf-8')
        # The shell's own values would win over both files.
        with patch.dict('os.environ'):
            for name in ('IMAGE_REGISTRY', 'RELEASE'):
                os.environ.pop(name, None)
            system = self._system(private_dir=self.private)
        self.assertEqual((system.registry, system.default_release), ('registry.example/rg', 'gw-7'))
        self.assertEqual(deploy.DeployManager(system).state_path, self.private.resolve() / deploy.STATE_FILENAME)

    def test_every_config_mount_follows_config_dir(self):
        compose = (Path(deploy.__file__).resolve().parent / 'compose.yaml').read_text(encoding='utf-8')
        mounts = [line.strip() for line in compose.splitlines() if ':/config' in line]
        self.assertEqual(len(mounts), 3)
        for line in mounts:
            self.assertEqual(line, '- ${CONFIG_DIR:-./config}:/config:ro')


class LiveRoutesIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_route_given_before_deploy_carries_bytes_after_deploy_and_rollback(self):
        """Real route provider HTTP API + proxy (D-022, D-154): a route given before
        the deploy carries bytes after it and after the rollback, through the same proxy URL.

        Nothing is drained or restored: the new provider lists the same route once its
        check sees the exit IP again, and until then answers that it does not list it."""
        target = '1.1.1.1'
        bytes_served = 0

        async def upstream(reader, writer):
            nonlocal bytes_served
            try:
                await headers(reader)
                writer.write(b'HTTP/1.1 200 OK\r\n\r\n')
                await writer.drain()
                await headers(reader)
                bytes_served += 1
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nalive')
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        with tempfile.TemporaryDirectory() as root_str:
            root = Path(root_str)
            async with await asyncio.start_server(upstream, '127.0.0.1', 0) as origin:
                origin_port = origin.sockets[0].getsockname()[1]

                def make_hub(*, checked):
                    h = VPNHub({'providers': [{'id': 'fixture', 'upstream': f'http://127.0.0.1:{origin_port}'}]}, root / 'hub')
                    h.providers['fixture'].healthy = checked
                    h.providers['fixture'].exit_ip = target if checked else None
                    return h

                replaced = []
                current_hub = [make_hub(checked=True)]

                async def dispatch_api(request):
                    return await current_hub[0].api(request)

                async def dispatch_proxy(reader, writer):
                    await current_hub[0].proxy(reader, writer)

                app = web.Application()
                app.router.add_route('*', '/{path:.*}', dispatch_api)
                async with TestServer(app) as api, await asyncio.start_server(dispatch_proxy, '127.0.0.1', 0) as proxy:
                    proxy_port = proxy.sockets[0].getsockname()[1]
                    current_hub[0].config['proxy_port'] = proxy_port
                    hub_url = str(api.make_url('/')).rstrip('/')

                    v1 = _fake_release('gw-1', '1')
                    v2 = _fake_release('gw-2', '2')
                    real_http = deploy.DeploySystem(root=root, hub_api=hub_url, gateway_api='http://127.0.0.1:1')

                    class HybridSystem(FakeDeploySystem):
                        def sleep(self, seconds):
                            real_http.sleep(seconds)

                        def monotonic(self):
                            return real_http.monotonic()

                        def http(self, method, url, payload=None, timeout=10.0):
                            if url.startswith(hub_url):
                                return real_http.http(method, url, payload=payload, timeout=timeout)
                            return super().http(method, url, payload=payload, timeout=timeout)

                        def up_services(self, services, pinned_images, *, release, no_deps=False, **kwargs):
                            if 'routes' in services:
                                # Compose stops the old container (SIGTERM) and starts the new one.
                                current_hub[0].stop_event.set()
                                fresh = make_hub(checked=False)
                                fresh.config['proxy_port'] = proxy_port
                                current_hub[0] = fresh
                                replaced.append(release)
                            super().up_services(services, pinned_images, release=release, no_deps=no_deps, **kwargs)

                    hybrid = HybridSystem(root, v1)
                    hybrid.hub_api = hub_url
                    hybrid.register_release('gw-1', v1)
                    hybrid.register_release('gw-2', v2)
                    mgr = deploy.DeployManager(system=hybrid, logger=lambda _: None)

                    client = VPNHubClient(hub_url)

                    async def carries(path):
                        fresh = current_hub[0]
                        # Unchecked, the new provider does not list the route: it answers so.
                        self.assertIsNone(await asyncio.to_thread(client.route, route['id']))
                        await fresh.check(fresh.providers['fixture'])   # its exit IP again
                        self.assertEqual((await asyncio.to_thread(client.route, route['id']))['exit_ip'], target)
                        async with ClientSession(timeout=ClientTimeout(total=5)) as http:
                            async with http.get(f'http://{target}/{path}', proxy=route['proxy_url']) as resp:
                                self.assertEqual((resp.status, await resp.text()), (200, 'alive'))

                    with patch.object(hub_health, 'observe_ip', new=AsyncMock(return_value=target)):
                        route = await asyncio.to_thread(client.next, domains=[target])
                        self.assertEqual((route['id'], route['exit_ip']), ('fixture', target))

                        # --- Phase A: deploy; nothing waits for the route given before it ---
                        deploy_result = await asyncio.wait_for(asyncio.to_thread(
                            mgr.deploy, release='gw-2', pull=False, poll_interval=0.05), timeout=10)
                        self.assertEqual(replaced, ['gw-2'])
                        self.assertEqual(deploy_result['current']['images']['routes']['ref'], v2['routes']['ref'])
                        await carries('after-deploy')

                        # --- Phase B: rollback; the same proxy URL carries bytes once more ---
                        rb_result = await asyncio.wait_for(asyncio.to_thread(
                            mgr.rollback, poll_interval=0.05), timeout=10)
                        # The release before the first deploy was not recorded.
                        self.assertEqual(replaced, ['gw-2', 'unrecorded'])
                        self.assertEqual(rb_result['current']['images']['routes']['ref'], v1['routes']['ref'])
                        await carries('after-rollback')
                        self.assertEqual(bytes_served, 2)


if __name__ == '__main__':
    unittest.main()
