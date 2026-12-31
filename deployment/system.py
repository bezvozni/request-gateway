"""The deploy's side effects: Docker, Compose and the services' loopback HTTP APIs.

``DeploySystem`` is the one place that runs ``docker`` and ``docker compose`` or calls
the gateway and the route provider; tests replace it with a fake. Compose runs in the
stack's root, the folder that holds ``deploy.py`` (D-132).

The stack's private files are ``.env``, ``config/`` and the deploy's record. They lie
in the private folder: the root itself by default, or a folder outside the checkout
(``deploy.py --private-dir``). For an outside folder, Compose gets that ``.env``
(``--env-file``) and ``CONFIG_DIR``, which ``compose.yaml`` mounts as ``/config``.
Only the non-secret settings of ``.env`` are read here.
"""
import datetime
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.error
import urllib.request

from deployment import DeployError
from deployment.images import (
    EDGE, SERVICE_REPOS, SERVICES, _first_matching_digest, _format_override_yaml, _image_record,
)

# The repository root: deploy.py's folder.
REPO = Path(__file__).resolve().parents[1]
DEFAULT_PROJECT = 'request-gateway'
DEFAULT_REGISTRY = 'ghcr.io/bezvozni/request-gateway'
OVERRIDE_FILENAME = '.deploy-override.yaml'
ENV_FILENAME = '.env'


def _utc_now():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def _parse_dotenv_public(path):
    """Read ONLY non-secret routing/deploy settings from .env if present."""
    allowed = {
        'IMAGE_REGISTRY', 'RELEASE', 'BIND_IP',
        'HUB_API_PORT', 'GATEWAY_PORT',
    }
    values = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding='utf-8', errors='replace').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, val = line.split('=', 1)
        key = key.strip()
        if key not in allowed:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if val:
            values[key] = val
    return values


class DeploySystem:
    """Real Docker + loopback HTTP side effects (replaced by fakes in unit tests)."""

    def __init__(
        self,
        root=REPO,
        project=DEFAULT_PROJECT,
        compose_file=None,
        hub_api=None,
        gateway_api=None,
        private_dir=None,
    ):
        self.root = Path(root)
        self.project = project
        self.compose_file = Path(compose_file) if compose_file else self.root / 'compose.yaml'
        self.private_dir = Path(private_dir).resolve() if private_dir else self.root
        self.env_file = self.private_dir / ENV_FILENAME
        dotenv = _parse_dotenv_public(self.env_file)
        bind_ip = os.environ.get('BIND_IP') or dotenv.get('BIND_IP') or '127.0.0.1'
        if bind_ip == '0.0.0.0':
            bind_ip = '127.0.0.1'
        hub_port = os.environ.get('HUB_API_PORT') or dotenv.get('HUB_API_PORT') or '18889'
        gw_port = os.environ.get('GATEWAY_PORT') or dotenv.get('GATEWAY_PORT') or '18890'
        self.registry = os.environ.get('IMAGE_REGISTRY') or dotenv.get('IMAGE_REGISTRY') or DEFAULT_REGISTRY
        self.default_release = os.environ.get('RELEASE') or dotenv.get('RELEASE') or 'latest'
        self.hub_api = (hub_api or f'http://{bind_ip}:{hub_port}').rstrip('/')
        self.gateway_api = (gateway_api or f'http://{bind_ip}:{gw_port}').rstrip('/')
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def sleep(self, seconds):
        time.sleep(seconds)

    def monotonic(self):
        return time.monotonic()

    def now_iso(self):
        return _utc_now()

    def _run(self, command, *, env=None, check=True):
        merged_env = dict(os.environ)
        if env:
            merged_env.update(env)
        result = subprocess.run(
            command,
            cwd=self.root,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            env=merged_env,
        )
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout or '').strip()[-500:]
            raise DeployError(f'command failed ({result.returncode}): {" ".join(command[:4])}: {detail}')
        return result

    @property
    def outside(self):
        """Whether the private files lie outside the root."""
        return self.private_dir.resolve() != self.root.resolve()

    def compose(self, *args, override_file=None, env=None, check=True):
        cmd = ['docker', 'compose', '-p', self.project]
        if self.outside:
            cmd.extend(['--env-file', str(self.env_file)])
            env = {'CONFIG_DIR': (self.private_dir / 'config').as_posix(), **(env or {})}
        cmd.extend(['-f', str(self.compose_file)])
        if override_file is not None:
            cmd.extend(['-f', str(override_file)])
        cmd.extend(args)
        return self._run(cmd, env=env, check=check).stdout

    def docker(self, *args, check=True):
        return self._run(['docker', *args], check=check).stdout

    def http(self, method, url, payload=None, timeout=10.0):
        data = None if payload is None else json.dumps(payload).encode('utf-8')
        headers = {'Content-Type': 'application/json'} if data is not None else {}
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as err:
            raw = err.read()
            try:
                return err.code, json.loads(raw) if raw else None
            except ValueError:
                return err.code, None
        except (urllib.error.URLError, OSError, ValueError):
            return 0, None

    def inspect_image(self, image_ref):
        out = self.docker('image', 'inspect', image_ref)
        rows = json.loads(out)
        if not rows:
            raise DeployError(f'image not found locally: {image_ref}')
        row = rows[0]
        image_id = row['Id']
        repo_digest = _first_matching_digest(row.get('RepoDigests'), image_ref)
        return _image_record(
            configured_image=image_ref,
            image_id=image_id,
            repo_digest=repo_digest,
            state='available',
        )

    def inspect_running(self):
        result = {}
        for service in SERVICES:
            cid = self.compose('ps', '-a', '-q', service, check=False).strip()
            if not cid:
                result[service] = {
                    'ref': None, 'image_id': None, 'repo_digest': None,
                    'configured_image': None, 'state': 'missing',
                    'health': None, 'container_id': None,
                }
                continue
            cid = cid.splitlines()[0].strip()
            info = json.loads(self.docker('inspect', cid))[0]
            image_id = info.get('Image')
            configured = (info.get('Config') or {}).get('Image') or ''
            state_obj = info.get('State') or {}
            status = state_obj.get('Status') or 'unknown'
            health = (state_obj.get('Health') or {}).get('Status')
            repo_digest = None
            if image_id:
                img_out = self.docker('image', 'inspect', image_id, check=False)
                if img_out.strip():
                    img_rows = json.loads(img_out)
                    if img_rows:
                        repo_digest = _first_matching_digest(img_rows[0].get('RepoDigests'), configured)
            result[service] = _image_record(
                configured_image=configured,
                image_id=image_id or '',
                repo_digest=repo_digest,
                state=status,
                health=health,
                container_id=cid[:12],
            )
        return result

    def pull_release(self, release, services=None):
        # Release images only: the edge is pinned by digest and fetched once, when missing.
        args = ['pull', *(services or SERVICES)]
        self.compose(*args, env={'RELEASE': release, 'IMAGE_REGISTRY': self.registry})

    def build_release(self, release, services=None):
        args = ['build', *(services or ())]
        self.compose(*args, env={'RELEASE': release, 'IMAGE_REGISTRY': self.registry})

    def resolve_release_images(self, release, services=None):
        resolved = {}
        for service in (services or SERVICES):
            ref = f'{self.registry}/{SERVICE_REPOS[service]}:{release}'
            resolved[service] = self.inspect_image(ref)
        return resolved

    def stop_service(self, service, timeout=60):
        self.compose('stop', '-t', str(timeout), service)

    def start_service(self, service):
        self.compose('start', service)

    def service_running(self, service):
        return bool(self.compose('ps', '-q', '--status', 'running', service, check=False).strip())

    def service_containers(self, service, *, running_only=False):
        args = ['ps', '-q', '--status', 'running'] if running_only else ['ps', '-a', '-q']
        out = self.compose(*args, service, check=False)
        return [line.strip() for line in out.splitlines() if line.strip()]

    def container_state(self, container):
        """Docker's status and health of one container, e.g. ('running', 'starting')."""
        out = self.docker('inspect', '-f', '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}',
                          container, check=False).strip()
        status, _, health = out.partition(' ')
        return status or 'missing', health.strip() or None

    def stop_container(self, container, timeout):
        self.docker('stop', '-t', str(int(timeout)), container)

    def remove_container(self, container, *, force=False):
        self.docker('rm', *(['-f'] if force else []), container)

    def start_edge(self):
        self.compose('up', '-d', '--no-deps', '--pull', 'missing', EDGE)

    def up_services(
        self,
        services,
        pinned_images,
        *,
        release,
        no_deps=False,
        scale=None,
        no_recreate=False,
        force_recreate=False,
        remove_orphans=False,
    ):
        """Start ``services`` on their pinned images. ``no_deps`` keeps Compose from starting
        or recreating what they depend on. ``remove_orphans`` is for the whole stack only:
        it removes every container of the project that compose.yaml does not name."""
        override = self.private_dir / OVERRIDE_FILENAME
        tmp = self.private_dir / (OVERRIDE_FILENAME + '.tmp')
        tmp.write_text(_format_override_yaml(pinned_images), encoding='utf-8')
        os.replace(tmp, override)
        try:
            args = ['up', '-d', '--no-build', '--pull', 'never']
            if remove_orphans:
                args.append('--remove-orphans')
            if no_deps:
                args.append('--no-deps')
            if no_recreate:
                args.append('--no-recreate')
            if force_recreate:
                args.append('--force-recreate')
            for service, count in (scale or {}).items():
                args.extend(['--scale', f'{service}={count}'])
            args.extend(services)
            self.compose(*args, override_file=override, env={'RELEASE': release, 'IMAGE_REGISTRY': self.registry})
        finally:
            try:
                override.unlink()
            except OSError:
                pass
