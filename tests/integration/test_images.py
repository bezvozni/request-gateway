"""Every image copies the modules its code imports.

The images other than the gateway's copy their files one by one. A module left out, such
as a ``shared`` helper the code now imports, stops the container at its start, after CI
built it green. This reads each Dockerfile's COPY lines (ARGs expanded, globs matched,
``.dockerignore`` applied as Docker reads it) and checks that every ``request_gateway``
module a copied file imports is copied too. The gateway's image copies the whole package.
No test enters a build context: the tests live in ``tests/``, which ``.dockerignore``
keeps out as a whole.
"""
import ast
from functools import lru_cache
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from tests.support import ROOT

DOCKERIGNORE = [line.strip() for line in (ROOT / '.dockerignore').read_text(encoding='utf-8').splitlines()
                if line.strip() and not line.startswith('#')]


def dockerfiles(root=ROOT):
    """The checkout's Dockerfiles other than the gateway's, from git's list when there is one.

    A checkout can hold other worktrees (``.worktrees/...``) with their own, older
    Dockerfiles; git does not list them. Without git, every folder whose name starts with a
    dot is skipped, and so is ``state``.
    """
    try:
        listed = subprocess.run(['git', 'ls-files', '-z'], cwd=root, capture_output=True, check=True,
                                timeout=60).stdout.decode('utf-8').split('\0')
        paths = [root / name for name in listed if name]
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        paths = []
    if not paths:
        paths = [path for path in root.rglob('Dockerfile*')
                 if not any(part.startswith('.') or part == 'state' for part in path.relative_to(root).parts[:-1])]
    return sorted(path for path in paths
                  if path.name.startswith('Dockerfile') and path.is_file())


IMAGES = dockerfiles()


@lru_cache(maxsize=None)
def docker_pattern(pattern):
    """A ``.dockerignore`` pattern as Docker compiles it (moby/patternmatcher): ``*`` and ``?``
    stay inside one folder name, ``**`` crosses any number of folders, even none."""
    if '[' in pattern or '\\' in pattern:
        raise ValueError(f'character classes and escapes are not read here: {pattern}')
    regex, index = '', 0
    while index < len(pattern):
        if pattern.startswith('**', index):
            index += 3 if pattern.startswith('/', index + 2) else 2
            regex += '.*' if index == len(pattern) else '(.*/)?'
        else:
            regex += {'*': '[^/]*', '?': '[^/]'}.get(pattern[index], re.escape(pattern[index]))
            index += 1
    return re.compile(regex)


def in_context(path, patterns=None):
    """Whether ``.dockerignore`` lets ``path`` into the build context. As in Docker, the last
    pattern that matches the path or one of its folders wins, and a ``!`` pattern lets it in."""
    parts = path.split('/')
    names = ['/'.join(parts[:end]) for end in range(len(parts), 0, -1)]
    allowed = True
    for pattern in DOCKERIGNORE if patterns is None else patterns:
        if any(docker_pattern(pattern.lstrip('!').strip('/')).fullmatch(name) for name in names):
            allowed = pattern.startswith('!')
    return allowed


def copied(dockerfile):
    """The repository files a Dockerfile copies into its image."""
    text = dockerfile.read_text(encoding='utf-8').replace('\\\n', ' ').replace('\\\r\n', ' ')
    arguments = dict(re.findall(r'^ARG (\w+)=(\S+)', text, re.M))
    files = set()
    for line in re.findall(r'^COPY (.+)$', text, re.M):
        for name, value in arguments.items():
            line = line.replace('${' + name + '}', value).replace('$' + name, value)
        sources = [word for word in line.split() if not word.startswith('--')][:-1]
        for source in sources:
            for path in ROOT.glob(source):
                candidates = path.rglob('*') if path.is_dir() else (path,)
                for candidate in candidates:
                    name = candidate.relative_to(ROOT).as_posix()
                    if candidate.is_file() and in_context(name):
                        files.add(name)
    return files


def imported(name):
    """The repository files of the ``request_gateway`` modules a file imports."""
    modules = set()
    for node in ast.walk(ast.parse((ROOT / name).read_text(encoding='utf-8'))):
        if isinstance(node, ast.Import):
            modules |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.add(node.module)
            modules |= {f'{node.module}.{alias.name}' for alias in node.names}
    files = set()
    for module in modules:
        if module.split('.')[0] == 'request_gateway':
            path = ROOT.joinpath(*module.split('.')).with_suffix('.py')
            if path.is_file():
                files.add(path.relative_to(ROOT).as_posix())
    return files


class ImageTests(unittest.TestCase):
    def test_every_module_an_image_runs_is_copied_into_it(self):
        self.assertGreaterEqual(len(IMAGES), 1)
        for dockerfile in IMAGES:
            files = copied(dockerfile)
            with self.subTest(image=dockerfile.relative_to(ROOT).as_posix()):
                self.assertTrue(any(name.endswith('.py') for name in files))
                for name in sorted(files):
                    if name.endswith('.py'):
                        self.assertEqual(imported(name) - files, set(), f'{name} imports what the image lacks')

    def test_every_image_installs_the_vendored_route_client(self):
        self.assertTrue(in_context('vendor/route_provider_client-1.0.0-py3-none-any.whl'))
        for dockerfile in [*IMAGES, ROOT / 'Dockerfile.gateway']:
            text = dockerfile.read_text(encoding='utf-8')
            with self.subTest(image=dockerfile.relative_to(ROOT).as_posix()):
                self.assertIn('COPY vendor/ /tmp/vendor/\n', text)
                self.assertIn('--no-index --no-deps --find-links /tmp/vendor -r /tmp/requirements-provider.txt', text)

    def test_gateway_image_installs_the_pinned_external_solver_wheel(self):
        files = copied(ROOT / 'Dockerfile.gateway')
        self.assertIn('ci/requirements-solvers.txt', files)
        wheels = list((ROOT / 'vendor').glob('problem_solvers-*.whl'))
        self.assertEqual(len(wheels), 1)
        self.assertIn(wheels[0].relative_to(ROOT).as_posix(), files)
        text = (ROOT / 'Dockerfile.gateway').read_text(encoding='utf-8')
        self.assertIn('-r /tmp/requirements-solvers.txt', text)

    def test_a_missing_module_is_found(self):
        # The check itself: a file that imports a module the image does not copy.
        files = {'request_gateway/server.py'}
        self.assertIn('request_gateway/session_manager/service.py',
                      imported('request_gateway/server.py') - files)
        self.assertTrue(in_context('request_gateway/session_manager/service.py'))
        # No test enters a context: .dockerignore keeps tests/ out as a whole.
        tests = [path.relative_to(ROOT).as_posix() for path in (ROOT / 'tests').rglob('*') if path.is_file()]
        self.assertGreater(len(tests), 40)
        self.assertEqual([name for name in tests if in_context(name)], [])

    def test_dockerignore_is_read_as_docker_reads_it(self):
        # Docker's * stays inside one folder; ** crosses folders; a folder's pattern covers its files.
        self.assertTrue(docker_pattern('request_gateway/*.py').fullmatch('request_gateway/server.py'))
        self.assertFalse(docker_pattern('request_gateway/*.py').fullmatch('request_gateway/shared/domains.py'))
        self.assertTrue(docker_pattern('**/test_*.py').fullmatch('test_images.py'))
        self.assertTrue(docker_pattern('**/test_*.py').fullmatch('request_gateway/shared/test_shared.py'))
        self.assertTrue(docker_pattern('a/**').fullmatch('a/b/c.py'))
        self.assertTrue(in_context('a/b/c.py', ['**', '!a']))
        self.assertFalse(in_context('a/b/c.py', ['**', '!a/*.py']))
        # Without its own allow line the shared helpers would stay out of every image.
        without = [pattern for pattern in DOCKERIGNORE if pattern != '!vendor/*.whl']
        self.assertEqual(len(without), len(DOCKERIGNORE) - 1)
        self.assertFalse(in_context('vendor/problem_solvers-0.1.0-py3-none-any.whl', without))

    def test_only_this_checkouts_dockerfiles_are_read(self):
        names = ('Dockerfile', 'Dockerfile.gateway', 'sub/Dockerfile', 'state/Dockerfile',
                 '.worktrees/old/Dockerfile', '.worktrees/old/sub/Dockerfile')
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in names:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text('FROM scratch\n', encoding='utf-8')
            found = [path.relative_to(root).as_posix() for path in dockerfiles(root)]
            # no git: dot folders skipped
            self.assertEqual(found, ['Dockerfile', 'Dockerfile.gateway', 'sub/Dockerfile'])
            if shutil.which('git') is None:
                self.skipTest('git is not installed')
            for command in (['git', 'init', '-q'], ['git', 'add', 'Dockerfile', 'Dockerfile.gateway']):
                subprocess.run(command, cwd=root, capture_output=True, check=True, timeout=60)
            found = [path.relative_to(root).as_posix() for path in dockerfiles(root)]
            # git: only what it tracks
            self.assertEqual(found, ['Dockerfile', 'Dockerfile.gateway'])


if __name__ == '__main__':
    unittest.main()
