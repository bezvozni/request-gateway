"""Drift-aware deploy, status and rollback of the stack (D-022, D-132).

- Tracks every running compose service by immutable image digest (RepoDigests when
  pulled from GHCR, falling back to immutable local image ID sha256 when built locally)
  and records the exact pre-deploy running images as the rollback target in
  ``.deploy-state.json``.
- Detects and surfaces drift between ``.deploy-state.json`` and live running containers
  before stopping or replacing anything.
- Replaces ``routes`` (the route provider) by stopping and starting it under a live
  ``gateway``: nobody holds a route, so there is nothing to drain or restore. Its
  open proxy connections close; the gateway's sessions keep their routes, which come
  back with the same ids and exit IPs when the providers send their lists again (every
  15 s).
- Replaces a running ``gateway`` without downtime when the ``edge`` (Caddy) holds
  the gateway port: starts the new gateway beside the old one, waits until Docker
  reports it healthy, then stops the old one, which refuses new work (the edge sends
  it to the new one) and finishes what it has within ``--gateway-grace``. A new
  gateway that never gets healthy is removed and the old one keeps serving.
- Automatically recovers on failure: puts the services it replaced back on their exact
  previous immutable images, keeping ``.deploy-state.json`` accurate.
- Keeps a partial deploy (``--only``) inside its selection, with ``--force`` and in the
  automatic rollback too: no other service is started, stopped or recreated, and
  containers compose.yaml does not name stay.
"""
import json
import os
from pathlib import Path
import time

from deployment import DeployError
from deployment.images import EDGE, PROVIDERS, SERVICES, _same_image, _strip_runtime_fields
from deployment.system import DeploySystem

# Start order: routes first, so that the providers' first sends find it (they retry
# anyway); pinggy and gateway wait for it to be healthy.
START_ORDER = ('routes', *PROVIDERS, 'tor', 'pinggy', 'gateway')
# An old gateway's time to finish its work: a CAPTCHA solve alone may take 240 s.
GATEWAY_GRACE = 600
# What compose.yaml's services depend on: Compose starts, or recreates, these with them.
DEPENDENCIES = ('routes',)
STATE_FILENAME = '.deploy-state.json'


class GatewayKept(DeployError):
    """The new gateway never got healthy and was removed; the old one keeps serving."""


def _same_container(live, before):
    """Whether a service still runs the container it had: nothing to put back."""
    live, before = live or {}, before or {}
    return (live.get('container_id') == before.get('container_id')
            and live.get('state') == before.get('state'))


class DeployManager:
    """Orchestrates drift-aware, drain-safe deploy, status, and rollback."""

    def __init__(self, system=None, state_path=None, logger=None):
        self.sys = system or DeploySystem()
        # The record is a private file: it lies beside .env (D-132).
        self.state_path = Path(state_path) if state_path else (self.sys.private_dir / STATE_FILENAME)
        self.log = logger or (lambda msg: print(time.strftime('%H:%M:%S'), msg, flush=True))

    def load_state(self):
        if not self.state_path.is_file():
            return None
        try:
            return json.loads(self.state_path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as error:
            raise DeployError(f'cannot parse {self.state_path.name}: {error}') from error

    def save_state(self, state):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(self.state_path.suffix + '.tmp')
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        os.replace(tmp, self.state_path)

    def detect_mismatches(self, state, running):
        mismatches = []
        if not state or not state.get('current'):
            if any(info.get('state') == 'running' for info in running.values()):
                mismatches.append('no recorded release in .deploy-state.json while containers are running')
            return mismatches
        recorded_images = (state.get('current') or {}).get('images') or {}
        for service in SERVICES:
            rec = recorded_images.get(service)
            live = running.get(service) or {}
            if live.get('state') != 'running':
                mismatches.append(f'{service}: container is {live.get("state", "missing")} (expected running)')
                continue
            if not rec:
                mismatches.append(f'{service}: missing from recorded release state')
                continue
            if not _same_image(rec, live):
                mismatches.append(
                    f'{service}: running {live.get("ref")} does not match recorded {rec.get("ref")}'
                )
        return mismatches

    def status(self):
        state = self.load_state()
        running = self.sys.inspect_running()
        mismatches = self.detect_mismatches(state, running)
        gw_code, gw_body = self.sys.http('GET', f'{self.sys.gateway_api}/v1/health', timeout=5.0)
        routes_code, routes_body = self.sys.http('GET', f'{self.sys.hub_api}/v1/routes', timeout=5.0)
        if routes_code == 200 and isinstance(routes_body, dict) and isinstance(routes_body.get('routes'), list):
            # How many, not which: the list carries exit IPs. By provider, since each sends
            # its own: a provider missing here has sent nothing or nothing healthy.
            providers = {}
            for route in routes_body['routes']:
                service = route.get('service') if isinstance(route, dict) else None
                providers[service] = providers.get(service, 0) + 1
            routes_body = {'ready': routes_body.get('ready'), 'routes': len(routes_body['routes']),
                           'providers': dict(sorted(providers.items(), key=lambda item: str(item[0])))}
        return {
            'recorded_current': (state or {}).get('current'),
            'recorded_previous': (state or {}).get('previous'),
            'running': running,
            'mismatches': mismatches,
            'gateway_health': {'status_code': gw_code, 'body': gw_body},
            'routes': {'status_code': routes_code, 'body': routes_body},
        }

    def _wait_healthy(self, *, check_hub=True, check_gateway=True, timeout=90.0, poll_interval=1.0):
        deadline = self.sys.monotonic() + timeout
        last_hub = (0, None)
        last_gw = (0, None)
        while True:
            hub_ok = True
            if check_hub:
                # The route provider answers: its routes come as their checks pass.
                last_hub = self.sys.http('GET', f'{self.sys.hub_api}/v1/status', timeout=5.0)
                hub_ok = last_hub[0] == 200 and isinstance(last_hub[1], dict)
                last_hub = (last_hub[0], None)  # the status lists exit IPs: not for the log
            gw_ok = True
            if check_gateway:
                last_gw = self.sys.http('GET', f'{self.sys.gateway_api}/v1/health', timeout=5.0)
                gw_ok = (
                    last_gw[0] == 200
                    and isinstance(last_gw[1], dict)
                    and bool(last_gw[1].get('ok'))
                    and not bool(last_gw[1].get('draining'))
                )
            if hub_ok and gw_ok:
                return
            if self.sys.monotonic() >= deadline:
                raise DeployError(
                    f'health check timed out after {timeout:.0f}s '
                    f'(hub={last_hub[0]}:{last_hub[1]}, gateway={last_gw[0]}:{last_gw[1]})'
                )
            self.sys.sleep(poll_interval)

    def _wait_container_healthy(self, container, timeout, poll_interval):
        deadline = self.sys.monotonic() + timeout
        while True:
            status, health = self.sys.container_state(container)
            if status == 'running' and health in (None, 'healthy'):
                return
            if status not in ('created', 'running') or health == 'unhealthy':
                raise DeployError(f'new gateway {container[:12]} is {status} ({health})')
            if self.sys.monotonic() >= deadline:
                raise DeployError(f'new gateway {container[:12]} not healthy after {timeout:.0f}s ({status}, {health})')
            self.sys.sleep(poll_interval)

    def _rollout_gateway(self, target_refs, *, release, health_timeout, poll_interval, grace):
        """Blue-green behind the edge: the new gateway first, then the old one finishes."""
        old = self.sys.service_containers('gateway', running_only=True)
        for container in self.sys.service_containers('gateway'):
            if container not in old:
                # Compose would start a stopped leftover again instead of a new container.
                self.log(f'Removing the stopped gateway container {container[:12]}...')
                self.sys.remove_container(container)
        self.log(f'Starting the new gateway beside the running one ({len(old)})...')
        self.sys.up_services(['gateway'], target_refs, release=release, no_deps=True,
                             scale={'gateway': len(old) + 1}, no_recreate=True)
        new = [c for c in self.sys.service_containers('gateway') if c not in old]
        if len(new) != 1:
            raise DeployError(f'expected one new gateway container, found {len(new)}')
        try:
            self._wait_container_healthy(new[0], timeout=health_timeout, poll_interval=min(poll_interval, 0.5))
        except DeployError as err:
            self.log(f'The new gateway is not healthy ({err}); removing it, the old one keeps serving.')
            try:
                self.sys.remove_container(new[0], force=True)
            except DeployError as rm_err:
                raise DeployError(f'{err}; removing the new gateway also failed: {rm_err}') from err
            raise GatewayKept(f'{err}; the old gateway keeps serving') from err
        for container in old:
            # SIGTERM: the old gateway refuses new work, which the edge sends to the new
            # one, and exits once its requests in progress are done.
            self.log(f'Stopping the old gateway {container[:12]}: it finishes its work (up to {grace:.0f}s)...')
            self.sys.stop_container(container, timeout=grace)
            self.sys.remove_container(container)

    def _ensure_edge(self):
        """Start the edge when it is not running. A running edge is left alone (DEPLOY.md)."""
        if self.sys.service_running(EDGE):
            return
        self.log('Starting the edge on the gateway port...')
        try:
            self.sys.start_edge()
        except DeployError as err:
            # A gateway from before the edge still publishes the port itself; the edge takes
            # it over once that gateway is replaced. The health check below decides.
            self.log(f'Warning: the edge did not start ({err})')

    def _resolve_local_image(self, rec):
        """Resolve an immutable image record locally, falling back from repo_digest to image_id."""
        candidates = []
        for key in ('ref', 'image_id'):
            val = rec.get(key)
            if val and val not in candidates:
                candidates.append(val)
        last_err = None
        for ref in candidates:
            try:
                resolved = self.sys.inspect_image(ref)
                # Keep the candidate that actually resolved in local Docker store as runnable ref.
                resolved = dict(resolved)
                resolved['ref'] = ref
                return resolved
            except DeployError as err:
                last_err = err
        raise last_err or DeployError('missing immutable image reference')

    @staticmethod
    def _no_deps(services):
        """Whether Compose must leave dependencies alone: they are not among ``services``.

        A dependency's environment names the release, so Compose would recreate it even
        on the same image. Among ``services`` it starts first and the rest wait for it."""
        return not all(dependency in services for dependency in DEPENDENCIES)

    def _apply_target(
        self,
        *,
        target_release,
        target_images,
        selected,
        state,
        running,
        force,
        health_timeout,
        poll_interval,
        allow_rollback,
        gateway_grace=GATEWAY_GRACE,
    ):
        previous_snapshot = None
        if any(info.get('state') == 'running' and info.get('ref') for info in running.values()):
            prev_release = ((state or {}).get('current') or {}).get('release') or 'unrecorded'
            previous_snapshot = {
                'release': prev_release,
                'captured_at': self.sys.now_iso(),
                'images': _strip_runtime_fields({k: v for k, v in running.items() if v.get('ref')}),
            }
        elif state and state.get('current'):
            previous_snapshot = state['current']

        previous_refs = {}
        for svc, info in ((previous_snapshot or {}).get('images') or {}).items():
            if info.get('ref'):
                try:
                    previous_refs[svc] = self._resolve_local_image(info)['ref']
                except DeployError:
                    previous_refs[svc] = info.get('image_id') or info['ref']
        target_refs = {svc: target_images[svc]['ref'] for svc in SERVICES}

        changed = [
            svc for svc in SERVICES
            if svc in selected and (
                force or running.get(svc, {}).get('state') != 'running'
                or not _same_image(running.get(svc), target_images[svc]))
        ]
        whole = set(selected) == set(SERVICES)
        if not changed:
            self.log(f'All selected services already run exact immutable images for {target_release}.')
            new_state = {
                'current': {
                    'release': target_release,
                    'deployed_at': self.sys.now_iso(),
                    'images': _strip_runtime_fields(running),
                },
                'previous': (state or {}).get('previous'),
            }
            self.save_state(new_state)
            return new_state

        need_routes = 'routes' in changed
        gateway_running = running.get('gateway', {}).get('state') == 'running'
        # Behind the edge a new gateway starts beside the old one, which then
        # finishes its work. The route provider holds nothing for it: routes is
        # replaced under a live gateway either way.
        blue_green = 'gateway' in changed and gateway_running and self.sys.service_running(EDGE)
        need_gateway_stop = gateway_running and not blue_green and 'gateway' in changed
        # A partial deploy answers for what it selected and for what worked before it.
        check = {'check_hub': whole or 'routes' in selected or running.get('routes', {}).get('state') == 'running',
                 'check_gateway': whole or 'gateway' in selected or gateway_running}

        if need_routes and gateway_running:
            self.log('The gateway keeps running while routes is replaced (nobody holds a route: nothing to drain).')
        if need_gateway_stop:
            self.log(f'Stopping the gateway: it finishes its work (up to {gateway_grace:.0f}s)...')
            try:
                self.sys.stop_service('gateway', timeout=int(gateway_grace))
            except Exception as err:
                raise DeployError(str(err)) from err

        try:
            # Start containers in dependency order pinned to exact immutable refs.
            ordered = [svc for svc in START_ORDER
                       if svc in changed and not (svc == 'gateway' and blue_green)]
            if ordered:
                self.log(f'Starting updated services pinned by immutable digest: {", ".join(ordered)}')
                self.sys.up_services(ordered, target_refs, release=target_release, no_deps=self._no_deps(ordered),
                                     force_recreate=force, remove_orphans=whole)

            if blue_green:
                self._rollout_gateway(target_refs, release=target_release, health_timeout=health_timeout,
                                      poll_interval=poll_interval, grace=gateway_grace)
            if whole or 'gateway' in selected:
                self._ensure_edge()
            self._wait_healthy(**check, timeout=health_timeout, poll_interval=poll_interval)
        except Exception as err:
            if not allow_rollback or not previous_refs:
                raise DeployError(f'deploy failed after replacement: {err}') from err
            prev_label = (previous_snapshot or {}).get('release', 'previous')
            self.log(f'Deploy failed ({err}); rolling back to previous immutable images ({prev_label})...')
            try:
                # Compose may have replaced some containers before it failed, so ask Docker
                # which. A new gateway that never got healthy is gone already: the old one
                # still serves and is left alone. Two gateways are a rollout cut short.
                live = self.sys.inspect_running()
                touched = [svc for svc in changed if not _same_container(live.get(svc), running.get(svc))
                           or (svc == 'gateway' and len(self.sys.service_containers('gateway')) > 1)]
                if 'gateway' in touched and self.sys.service_running('gateway'):
                    self.sys.stop_service('gateway', timeout=int(gateway_grace))
                # A previous release may name services this compose.yaml no longer has
                # (tunnels, the one container the providers shared before they got their
                # own) and lack ones it has (the providers): only recorded services go
                # back, the rest stay pinned to what was just started.
                rollback_services = [svc for svc in START_ORDER if svc in previous_refs and svc in touched]
                rollback_refs = {**target_refs, **previous_refs}
                if rollback_services:
                    self.sys.up_services(rollback_services, rollback_refs, release=prev_label,
                                         no_deps=self._no_deps(rollback_services))
                self._wait_healthy(**check, timeout=health_timeout, poll_interval=poll_interval)
            except Exception as rb_err:
                raise DeployError(f'deploy failed ({err}); automatic rollback also failed: {rb_err}') from err
            raise DeployError(f'deploy failed ({err}); rolled back to previous immutable images '
                              f'({prev_label})') from err

        verified_running = self.sys.inspect_running()
        new_state = {
            'current': {
                'release': target_release,
                'deployed_at': self.sys.now_iso(),
                'images': _strip_runtime_fields(verified_running),
            },
            'previous': previous_snapshot,
        }
        self.save_state(new_state)
        return new_state

    def deploy(
        self,
        *,
        release=None,
        services=None,
        pull=True,
        build=False,
        force=False,
        fail_on_mismatch=False,
        health_timeout=90.0,
        poll_interval=1.0,
        gateway_grace=GATEWAY_GRACE,
    ):
        selected = tuple(services) if services else SERVICES
        unknown = [s for s in selected if s not in SERVICES]
        if unknown:
            raise DeployError(f'unknown service(s): {", ".join(unknown)}')
        target_release = release or self.sys.default_release
        state = self.load_state()
        running = self.sys.inspect_running()
        mismatches = self.detect_mismatches(state, running)
        if mismatches:
            for item in mismatches:
                self.log(f'DRIFT DETECTED before deploy: {item}')
            if fail_on_mismatch:
                raise DeployError('refusing deploy due to mismatch between recorded state and running containers: '
                                  + '; '.join(mismatches))

        # Pull/build and resolve immutable target digests BEFORE stopping anything.
        if build:
            self.log(f'Building local images for release {target_release} ({", ".join(selected)})...')
            if selected != SERVICES:
                self.sys.build_release(target_release, selected)
            else:
                self.sys.build_release(target_release)
        elif pull:
            self.log(f'Pulling images for release {target_release} ({", ".join(selected)})...')
            if selected != SERVICES:
                self.sys.pull_release(target_release, selected)
            else:
                self.sys.pull_release(target_release)
        resolved = (
            self.sys.resolve_release_images(target_release, selected)
            if selected != SERVICES
            else self.sys.resolve_release_images(target_release)
        )
        # Keep non-selected services pinned to their currently running immutable refs.
        target_images = {}
        for svc in SERVICES:
            if svc in resolved:
                target_images[svc] = resolved[svc]
            elif running.get(svc, {}).get('ref'):
                target_images[svc] = dict(running[svc])
            else:
                raise DeployError(f'cannot skip {svc}: container is not running and has no recorded image')

        return self._apply_target(
            target_release=target_release,
            target_images=target_images,
            selected=selected,
            state=state,
            running=running,
            force=force,
            health_timeout=health_timeout,
            poll_interval=poll_interval,
            allow_rollback=True,
            gateway_grace=gateway_grace,
        )

    def rollback(
        self,
        *,
        fail_on_mismatch=False,
        health_timeout=90.0,
        poll_interval=1.0,
        gateway_grace=GATEWAY_GRACE,
    ):
        state = self.load_state()
        if not state or not state.get('previous') or not (state['previous'].get('images')):
            raise DeployError('no previous release recorded in .deploy-state.json; cannot rollback')
        running = self.sys.inspect_running()
        mismatches = self.detect_mismatches(state, running)
        if mismatches:
            for item in mismatches:
                self.log(f'DRIFT DETECTED before rollback: {item}')
            if fail_on_mismatch:
                raise DeployError('refusing rollback due to mismatch between recorded state and running containers: '
                                  + '; '.join(mismatches))

        previous = state['previous']
        target_release = previous.get('release') or 'previous'
        target_images = {}
        for service in SERVICES:
            rec = previous['images'].get(service)
            if not rec or not rec.get('ref'):
                raise DeployError(f'previous release record is missing immutable image ref for {service}')
            target_images[service] = self._resolve_local_image(rec)

        return self._apply_target(
            target_release=target_release,
            target_images=target_images,
            selected=SERVICES,
            state=state,
            running=running,
            force=False,
            health_timeout=health_timeout,
            poll_interval=poll_interval,
            allow_rollback=False,
            gateway_grace=gateway_grace,
        )
