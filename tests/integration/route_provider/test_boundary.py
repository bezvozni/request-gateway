"""The route provider stands alone (D-131, D-155).

Its code imports nothing from the layers above it: no checkers, sessions, solver or
gateway. Page checks are not the route provider's. So it runs in its container
without those modules, and a direct client needs nothing else to get and use a route.
It may use ``shared``, the layer below every other.
"""
import ast
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest

from request_gateway import route_provider

from tests.support import ROOT

# The route provider's own folder, found from its module.
CODE = Path(route_provider.__file__).resolve().parent
PACKAGE = 'request_gateway.route_provider'
# The layer below every other: the route provider may import it.
SHARED = 'request_gateway.shared'


def imports(path):
    """Absolute names of the modules a source file imports, relative imports resolved."""
    package = [*PACKAGE.split('.'), *path.relative_to(CODE).parent.parts]
    for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'), str(path))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package[:len(package) - node.level + 1] if node.level else []
            yield '.'.join([*base, *([node.module] if node.module else [])])


def outside(name):
    return name.split('.')[0] == 'request_gateway' and not any(
        name == allowed or name.startswith(allowed + '.') for allowed in (PACKAGE, SHARED))


class BoundaryTests(unittest.TestCase):
    """The route provider runs and serves routes without the layers above it (D-131, D-155)."""

    def test_the_route_provider_imports_no_layer_above_it(self):
        found = [f'{path.relative_to(CODE).as_posix()}: {name}'
                 for path in sorted(CODE.rglob('*.py'))
                 if 'state' not in path.parts
                 for name in imports(path) if outside(name)]
        self.assertEqual(found, [])

    def test_the_guard_sees_relative_and_absolute_imports(self):
        self.assertTrue(outside('request_gateway.checkers.pages'))
        self.assertTrue(outside('request_gateway'))
        self.assertFalse(outside('request_gateway.route_provider.vpn_hub.server'))
        self.assertFalse(outside('request_gateway.shared.domains'))
        self.assertTrue(outside('request_gateway.shared_other'))
        self.assertFalse(outside('aiohttp'))

    def test_routes_are_given_used_and_pushed_with_the_upper_layers_absent(self):
        # The route provider's own tests of next, the proxy and the push API, run where
        # importing any other request_gateway package than ``shared`` fails.
        script = textwrap.dedent('''
            import importlib.abc
            import sys
            import unittest

            class Absent(importlib.abc.MetaPathFinder):
                def find_spec(self, name, path=None, target=None):
                    parts = name.split('.')
                    allowed = ('route_provider', 'shared')
                    if parts[0] == 'request_gateway' and len(parts) > 1 and parts[1] not in allowed:
                        raise ModuleNotFoundError(f'{name} is absent here', name=name)
                    return None

            sys.meta_path.insert(0, Absent())
            names = ['tests.integration.route_provider.test_sources',
                     'tests.integration.route_provider.vpn_hub.test_provider_push']
            suite = unittest.defaultTestLoader.loadTestsFromNames(names)
            result = unittest.TextTestRunner(stream=sys.stderr, verbosity=0).run(suite)
            print(result.testsRun, len(result.failures), len(result.errors))
        ''')
        environment = {**os.environ, 'PYTHONPATH': str(ROOT)}
        done = subprocess.run([sys.executable, '-X', 'utf8', '-B', '-c', script], cwd=ROOT,
                              env=environment, capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        run, failures, errors = map(int, done.stdout.split()[-3:])
        self.assertGreater(run, 10)
        self.assertEqual((failures, errors), (0, 0), done.stderr[-2000:])


if __name__ == '__main__':
    unittest.main()
