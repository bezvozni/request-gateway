"""One check before any change to request_gateway is accepted, for any agent or harness.

    python -X utf8 -B request_gateway/check.py          # guards + full test suite
    python -X utf8 -B request_gateway/check.py --fast   # guards + unit tests
    python -X utf8 -B request_gateway/check.py --quick  # guards only (seconds)

Guards catch the mistakes that broke or would break the live route provider
before: a broken stack config (docker/routes-stack.json) or one that asks it to
run a provider's process, a renamed proxy realm, a rotating provider pinned to
its first exit, a solver grant without the resource's own domains, and secrets
written into tracked files. The conventions guard checks what CONTRIBUTING.md
asks of every file (``conventions.py``). The tests live in ``tests/``:
``--fast`` runs ``tests/unit``, the default all of ``tests/``. Exit code 0 means
accepted.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

PACKAGE = Path(__file__).resolve().parent
ROOT = PACKAGE.parent
PROVIDERS = PACKAGE / 'route_provider' / 'providers'
TESTS = ROOT / 'tests'
# The route provider's config in the stack: the image runs it as stack-config.json.
STACK = ROOT / 'docker' / 'routes-stack.json'
KEY = re.compile(r'CAP-[0-9A-Fa-f]{32}')
SECRET_SUFFIXES = ('.py', '.json', '.md', '.ps1', '.yml', '.yaml')
# A literal proxy URL with a password; f-string templates ({grant.password}) are code, not secrets.
PROXY_URL = re.compile(r'https?://[^\s:@/"\'{}]+:[^\s@/"\'{}]{12,}@')


def source_files(package):
    """Git supplies the publication boundary, including nonignored work in progress."""
    result = subprocess.run(
        ['git', '-C', str(package), 'ls-files', '-z', '-co', '--exclude-standard', '--', '.'],
        capture_output=True, check=True,
    )
    names = [os.fsdecode(name) for name in result.stdout.split(b'\0') if name]
    if not names:
        raise ValueError('git returned an empty source inventory')
    return (package / name for name in names)


def secret_problems(root, files):
    """Files under ``root`` that look like they hold a key or a proxy URL with a password.

    Keys are refused everywhere. Test modules (``test_*``) use fixture proxy URLs on
    purpose; the smoke scripts and helpers in ``tests/`` do not, so they are checked."""
    from request_gateway import conventions
    for path in files:
        if (path.suffix in SECRET_SUFFIXES or path.name.startswith('Dockerfile')) and path.is_file():
            text = path.read_text(encoding='utf-8', errors='replace')
            name = path.relative_to(root).as_posix()
            if KEY.search(text) or (not conventions.is_test_module(name) and PROXY_URL.search(text)):
                yield f'{name}: looks like a key or a proxy URL with a password'


def guards():
    problems = []
    try:
        config = json.loads(STACK.read_text(encoding='utf-8'))
        if not isinstance(config, dict) or not isinstance(config.get('providers', []), list):
            raise ValueError('not an object with a providers list')
        # The route provider runs no process: providers keep their clients and
        # find their routes in their own containers, and send the routes.
        if ({'maintenance', 'provider_files'} & set(config)
                or any(isinstance(item, dict) and 'command' in item for item in config.get('providers', []))):
            problems.append('docker/routes-stack.json: the route provider runs no provider process and keeps no '
                            'inventory; providers send their routes from their own containers')
    except (OSError, ValueError) as error:
        problems.append(f'docker/routes-stack.json does not parse: {error}')
        config = {}
    try:
        services = config.get('services', {})
        for marker in PROVIDERS.glob('*/provider.json'):
            behavior = json.loads(marker.read_text(encoding='utf-8')).get('exit_ip_behavior')
            service = marker.parent.name
            if behavior not in ('rotates_on_reconnect', 'fixed_per_route', 'unverified'):
                problems.append(f'{marker.relative_to(ROOT)}: exit_ip_behavior must be rotates_on_reconnect, '
                                'fixed_per_route or unverified (D-122)')
            elif behavior == 'rotates_on_reconnect' and services.get(service, {}).get('pin_discovery_exit', True):
                problems.append(f'docker/routes-stack.json: {service} rotates its exit IP but '
                                'pin_discovery_exit is not false; the route provider would reject its '
                                'working routes (D-122)')
    except (OSError, ValueError) as error:
        problems.append(f'provider exit_ip_behavior markers unreadable: {error}')
    proxy = (PACKAGE / 'shared' / 'http_proxy.py').read_text(encoding='utf-8')
    if 'realm="VPN Hub"' not in proxy:
        problems.append('shared/http_proxy.py: proxy realm "VPN Hub" changed; '
                        'the tunnel health probe depends on it')
    sys.path.insert(0, str(ROOT))
    try:
        from request_gateway import create_solver, session_domains
        for target in ('upwork',):
            solver = create_solver(target)
            granted = session_domains(('www.' + target + '.com',), solver=solver)
            missing = [domain for domain in solver.domains if domain not in granted]
            if missing:
                problems.append(f'solver grant for {target} misses its own domains {missing}')
    except Exception as error:  # a broken import is itself a failed check
        if type(error).__name__ != 'SolverCredentialsUnavailable':
            problems.append(f'request_gateway import/solver selection failed: {type(error).__name__}: {error}')
    try:
        tracked = source_files(ROOT)
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        problems.append(f'cannot enumerate files for secret check: {error}')
        return problems
    tracked = list(tracked)
    from request_gateway import conventions
    problems += conventions.problems(ROOT, tracked)
    problems += secret_problems(ROOT, tracked)
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    kind = parser.add_mutually_exclusive_group()
    kind.add_argument('--quick', action='store_true', help='guards only, no tests')
    kind.add_argument('--fast', action='store_true', help='guards and the unit tests (tests/unit)')
    arguments = parser.parse_args(argv)
    problems = guards()
    for problem in problems:
        print('GUARD FAILED:', problem)
    if problems:
        return 1
    print('guards OK')
    if arguments.quick:
        return 0
    start = TESTS / 'unit' if arguments.fast else TESTS
    result = subprocess.run([sys.executable, '-X', 'utf8', '-B', '-m', 'unittest', 'discover',
                             '-s', start.relative_to(ROOT).as_posix(), '-t', '.', '-p', 'test_*.py'], cwd=ROOT)
    return result.returncode


if __name__ == '__main__':
    raise SystemExit(main())
