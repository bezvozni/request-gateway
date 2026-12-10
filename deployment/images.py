"""The services of a release and their images, pinned by immutable digest.

A running service is recorded by its image's RepoDigest when the image came from GHCR,
and by the immutable local image ID (sha256) when it was built here. Only those identity
fields go into ``.deploy-state.json``. A Compose override pins each service to its exact
image, so a deploy or rollback starts what was recorded, not what a tag points at now.
"""
import json

# One container per VPN provider. They and tor send their routes to routes.
PROVIDERS = ('opera', 'psiphon', 'hide-me', 'proton', 'warp')
# The solver's entry has its own container: it keeps its tunnel through deploys
# of routes and gateway.
SERVICES = (*PROVIDERS, 'routes', 'pinggy', 'gateway', 'tor')
# Each image is named after its service, under the registry prefix ``IMAGE_REGISTRY``
# (``ghcr.io/<owner>/request-gateway`` by default): ``.../routes``, ``.../gateway``.
SERVICE_REPOS = {service: service for service in SERVICES}
# Caddy in front of the gateway: the one host port, forwarding to every running
# gateway container. Pinned by digest in compose.yaml, not tracked as a release image.
EDGE = 'edge'


def _first_matching_digest(repo_digests, configured_image):
    if not repo_digests:
        return None
    repo_prefix = None
    if configured_image:
        base = configured_image.split('@', 1)[0]
        # Strip tag (after last ':' only if ':' is after last '/').
        last_slash = base.rfind('/')
        last_colon = base.rfind(':')
        repo_prefix = base[:last_colon] if last_colon > last_slash else base
    if repo_prefix:
        for entry in repo_digests:
            if isinstance(entry, str) and entry.startswith(repo_prefix + '@sha256:'):
                return entry
    for entry in repo_digests:
        if isinstance(entry, str) and '@sha256:' in entry:
            return entry
    return None


def _image_record(
    *,
    configured_image,
    image_id,
    repo_digest,
    state='running',
    health=None,
    container_id=None,
):
    ref = repo_digest or image_id
    return {
        'ref': ref,
        'image_id': image_id,
        'repo_digest': repo_digest,
        'configured_image': configured_image,
        'state': state,
        'health': health,
        'container_id': container_id,
    }


def _strip_runtime_fields(images):
    """Persist only immutable image identity fields in .deploy-state.json."""
    clean = {}
    for service in SERVICES:
        info = images.get(service)
        if not info:
            continue
        clean[service] = {
            'ref': info['ref'],
            'image_id': info['image_id'],
            'repo_digest': info.get('repo_digest'),
            'configured_image': info.get('configured_image'),
        }
    return clean


def _same_image(a, b):
    if not a or not b:
        return False
    if a.get('repo_digest') and b.get('repo_digest'):
        return a['repo_digest'] == b['repo_digest']
    if a.get('image_id') and b.get('image_id'):
        return a['image_id'] == b['image_id']
    return bool(a.get('ref')) and a.get('ref') == b.get('ref')


def _format_override_yaml(pinned_images):
    """Emit minimal valid YAML compose override without external PyYAML dependency."""
    lines = ['services:']
    for service in SERVICES:
        ref = pinned_images.get(service)
        if ref:
            lines.append(f'  {service}:')
            lines.append(f'    image: {json.dumps(ref)}')
    return '\n'.join(lines) + '\n'
