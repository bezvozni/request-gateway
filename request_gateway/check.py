"""One check before any change to request_gateway is accepted, for any agent or harness.

    python -X utf8 -B request_gateway/check.py          # guards + full test suite
    python -X utf8 -B request_gateway/check.py --fast   # guards + unit tests
    python -X utf8 -B request_gateway/check.py --quick  # guards only (seconds)

Guards catch the mistakes that broke or would break the live gateway before: a
renamed proxy realm, a solver grant without the resource's own domains, and secrets
written into tracked files. The conventions guard checks what CONTRIBUTING.md
asks of every file (``conventions.py``). The tests live in ``tests/``:
``--fast`` runs ``tests/unit``, the default all of ``tests/``. Exit code 0 means
accepted.
"""
import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

PACKAGE = Path(__file__).resolve().parent
ROOT = PACKAGE.parent
TESTS = ROOT / 'tests'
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



def fixture_problems(root):
    """D-158: published response fixtures are small, original plain-text examples."""
    folder = root / 'tests' / 'fixtures'
    for path in sorted(folder.rglob('*') if folder.is_dir() else ()):
        if not path.is_file() or path.name == 'README.md':
            continue
        name = path.relative_to(root).as_posix()
        if path.suffix != '.html':
            yield f'{name}: fixture must be uncompressed HTML'
            continue
        raw = path.read_bytes()
        try:
            raw.decode('utf-8')
        except UnicodeDecodeError:
            yield f'{name}: fixture is not UTF-8'
        if len(raw) > 8192:
            yield f'{name}: stored fixture exceeds 8 KiB'
        if not raw.startswith(b'<!-- Synthetic fixture authored for this project;'):
            yield f'{name}: missing synthetic-fixture provenance marker'


def guards():
    problems = []
    for name in ('human_emulator', 'pinggy', 'shared', 'session_manager/resources'):
        if any((PACKAGE / name).rglob('*.py')):
            problems.append(name + ': extracted implementation returned; use problem_solvers')
    from problem_solvers.shared import http_proxy
    proxy = Path(http_proxy.__file__).read_text(encoding='utf-8')
    if 'realm="VPN Hub"' not in proxy:
        problems.append('shared/http_proxy.py: proxy realm "VPN Hub" changed; '
                        'the tunnel health probe depends on it')
    sys.path.insert(0, str(ROOT))
    try:
        from problem_solvers import create_solver, session_domains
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
    problems += fixture_problems(ROOT)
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
