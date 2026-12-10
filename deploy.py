"""Safe Docker Compose deployment, status, and rollback for Request Gateway.

    python -X utf8 -B deploy.py status [--json] [--strict]
    python -X utf8 -B deploy.py deploy [--release <tag>] [--no-pull] [--build] [--fail-on-mismatch]
    python -X utf8 -B deploy.py rollback [--fail-on-mismatch]

Both take --health-timeout and --gateway-grace (seconds an old gateway has to finish
its work, default 600).

This is the command line only. The work is done by the ``deployment`` package beside
it: ``deployment/manager.py`` states the guarantees (decisions
D-022, D-132). Deploys run this file by its absolute path from the production checkout,
and its folder is the stack's root, so it stays here. The names other code imports from
``deploy`` stay importable from it (``__all__``).
"""
import argparse
import json
import sys

from deployment import DeployError
from deployment.images import (
    EDGE, PROVIDERS, SERVICE_REPOS, SERVICES, _format_override_yaml, _image_record, _strip_runtime_fields,
)
from deployment.manager import GATEWAY_GRACE, START_ORDER, STATE_FILENAME, DeployManager, GatewayKept
from deployment.system import DEFAULT_PROJECT, DEFAULT_REGISTRY, OVERRIDE_FILENAME, REPO, DeploySystem

__all__ = [
    'DEFAULT_PROJECT', 'DEFAULT_REGISTRY', 'EDGE', 'GATEWAY_GRACE', 'OVERRIDE_FILENAME', 'PROVIDERS', 'REPO',
    'SERVICES', 'SERVICE_REPOS', 'START_ORDER', 'STATE_FILENAME', 'DeployError', 'DeployManager', 'DeploySystem',
    'GatewayKept', '_format_override_yaml', '_image_record', '_strip_runtime_fields', 'main',
]


def _print_status(report):
    cur = report.get('recorded_current')
    prev = report.get('recorded_previous')
    print(f"Recorded current:  {cur['release'] if cur else 'none'}")
    print(f"Recorded previous: {prev['release'] if prev else 'none'}")
    print('Running containers (immutable refs):')
    for svc in SERVICES:
        info = report['running'].get(svc) or {}
        ref = info.get('ref') or '-'
        state = info.get('state') or 'missing'
        health = info.get('health')
        suffix = f' ({health})' if health else ''
        print(f'  {svc:8s} {state}{suffix:12s} {ref}')
    gw = report['gateway_health']
    routes = report['routes']
    print(f"Gateway /v1/health: HTTP {gw['status_code']} {gw['body']}")
    print(f"Routes  /v1/routes: HTTP {routes['status_code']} {routes['body']}")
    if report['mismatches']:
        print('MISMATCHES DETECTED:')
        for item in report['mismatches']:
            print('  -', item)
    else:
        print('Drift check: OK (running containers match recorded release)')


def main(argv=None):
    parser = argparse.ArgumentParser(description='Safe Docker Compose deploy/status/rollback for Request Gateway')
    sub = parser.add_subparsers(dest='command', required=True)

    p_status = sub.add_parser('status', help='Show recorded release, live immutable image digests, and drift')
    p_status.add_argument('--json', action='store_true', help='Print machine-readable JSON status')
    p_status.add_argument('--strict', action='store_true',
                          help='Exit non-zero if any drift or unhealthy service is detected')

    p_deploy = sub.add_parser('deploy', help='Drain-safe deploy from GHCR (or local images/build) with auto-rollback')
    p_deploy.add_argument('--release', default=None, help='Target tag (default: RELEASE from .env or latest)')
    p_deploy.add_argument('--only', '--services', dest='only', nargs='+', choices=SERVICES, default=None,
                          help='Update only specific service(s), e.g. --only gateway '
                               '(leaves providers/routes/tor running)')
    p_deploy.add_argument('--no-pull', action='store_true',
                          help='Skip docker compose pull (use already present local images)')
    p_deploy.add_argument('--build', action='store_true', help='Build images locally instead of pulling from GHCR')
    p_deploy.add_argument('--force', action='store_true', help='Recreate all services even if immutable digests match')
    p_deploy.add_argument('--fail-on-mismatch', action='store_true',
                          help='Abort before stopping anything if drift is detected')
    p_deploy.add_argument('--health-timeout', type=float, default=90.0,
                          help='Seconds to wait for post-start health checks')
    p_deploy.add_argument('--gateway-grace', type=float, default=GATEWAY_GRACE,
                          help='Seconds an old gateway has to finish its work before it is killed')

    p_rb = sub.add_parser('rollback', help='Drain-safe rollback to exact previous recorded immutable digests')
    p_rb.add_argument('--fail-on-mismatch', action='store_true',
                      help='Abort before stopping anything if drift is detected')
    p_rb.add_argument('--health-timeout', type=float, default=90.0, help='Seconds to wait for post-start health checks')
    p_rb.add_argument('--gateway-grace', type=float, default=GATEWAY_GRACE,
                      help='Seconds an old gateway has to finish its work before it is killed')

    args = parser.parse_args(argv)
    manager = DeployManager()

    try:
        if args.command == 'status':
            report = manager.status()
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                _print_status(report)
            if args.strict:
                gw_ok = (report['gateway_health']['status_code'] == 200
                         and bool((report['gateway_health']['body'] or {}).get('ok')))
                hub_ok = report['routes']['status_code'] == 200
                if report['mismatches'] or not gw_ok or not hub_ok:
                    return 2
            return 0

        if args.command == 'deploy':
            result = manager.deploy(
                release=args.release,
                services=args.only,
                pull=not args.no_pull and not args.build,
                build=args.build,
                force=args.force,
                fail_on_mismatch=args.fail_on_mismatch,
                health_timeout=args.health_timeout,
                gateway_grace=args.gateway_grace,
            )
            print(f"Deploy OK: current={result['current']['release']} "
                  f"previous={(result.get('previous') or {}).get('release')}")
            return 0

        if args.command == 'rollback':
            result = manager.rollback(
                fail_on_mismatch=args.fail_on_mismatch,
                health_timeout=args.health_timeout,
                gateway_grace=args.gateway_grace,
            )
            print(f"Rollback OK: current={result['current']['release']} "
                  f"previous={(result.get('previous') or {}).get('release')}")
            return 0
    except DeployError as error:
        print(f'DEPLOY FAILED: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
