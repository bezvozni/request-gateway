"""A Git failure or a space in a filename must not silently disable the secret guard, and
the conventions guard and the secret guard must catch one break of each rule they
check, the place of tests included. Only test modules (``test_*.py``) are exempt
from the encoding and proxy-URL rules; the smoke scripts and helpers in ``tests/`` keep
them."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from request_gateway import check
from request_gateway import conventions
from request_gateway.check import secret_problems
from request_gateway.check import source_files

from tests.support import ROOT


class SourceInventoryTests(unittest.TestCase):
    def test_inventory_preserves_spaces_and_respects_gitignore(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            init = subprocess.run(['git', 'init', '-q', '--template=', str(root)], capture_output=True, text=True)
            self.assertEqual(init.returncode, 0, init.stderr)
            (root / '.gitignore').write_text('private/\n')
            (root / 'private').mkdir()
            (root / 'private' / 'fixture.md').touch()
            (root / 'with spaces.md').touch()
            self.assertEqual(set(source_files(root)), {root / '.gitignore', root / 'with spaces.md'})
            empty = root / 'empty'
            empty.mkdir()
            with self.assertRaisesRegex(ValueError, 'empty source inventory'):
                list(source_files(empty))
            with self.assertRaises(subprocess.CalledProcessError):
                list(source_files(root / 'bad-cwd'))


class ConventionsGuardTests(unittest.TestCase):
    """The conventions guard catches one break of each rule; among them the layer rule, a layer
    importing one above it (D-128, D-155)."""

    UPWARD = b'from request_gateway.session_manager import service\nprint(service)\n'
    # A fixture proxy URL with a password: a test module may hold one, nothing else may.
    PROXY = b'URL = "http://user:fixture-password@127.0.0.1:9"\n'
    FILES = {
        'unused.py': b'import os\nx = 1 \n',
        'tabs.py': b'if True:\n\tx = 1\n',
        'imports.py': b'from . import x\nimport os, sys\nprint(os, sys, x)',
        'io.py': (b'from pathlib import Path\nopen("f").read()\nopen("f", "rb").read()\n'
                  b'Path("f").read_text()\nPath("f").write_text("x")\n'
                  b'Path("f").write_text("x", encoding="utf-8")\n'),
        'tests/__init__.py': b'',
        'tests/unit/__init__.py': b'',
        'tests/unit/test_io.py': b'open("f").read()\n' + PROXY,
        'tests/support/__init__.py': b'',
        'tests/support/io.py': b'open("f").read()\n' + PROXY,
        'tests/container/smoke.py': b'from pathlib import Path\nPath("f").write_text("x")\n',
        'tests/unit/test_mixed.py': (b'from tests.integration.pkg import helper\nfrom tests import integration\n'
                                     b'import tests.integration\nfrom tests.support import ROOT\n'
                                     b'print(helper, integration, tests, ROOT)\n'),
        'tests/integration/__init__.py': b'',
        'tests/integration/test_up.py': b'from tests.integration.pkg import helper\nprint(helper)\n',
        'tests/unit/test_temp.py': (b'import tempfile\nfrom tempfile import mkdtemp\ntempfile.TemporaryDirectory()\n'
                                    b'tempfile.TemporaryDirectory(prefix="x-", dir="state")\nmkdtemp(dir="state")\n'),
        'tests/helpers.py': b'import tempfile\ntempfile.mkdtemp(dir="state")\n',
        'tests/lost/test_lost.py': b'',
        'request_gateway/shared/test_beside.py': b'',
        'temp.py': b'import tempfile\ntempfile.NamedTemporaryFile(dir="state")\n',
        'exported.py': b'from json import dumps\n__all__ = ["dumps"]\n',
        'pkg/__init__.py': b'from json import dumps\n',
        'long.py': b'x = "' + b'a' * 130 + b'"\n',
        'bom.md': b'\xef\xbb\xbf# Title\n',
        'cut.json': b'{}',
        'docker/python-base.index.json': b'{}',
        'request_gateway/route_provider/up.py': UPWARD,
        'tests/unit/route_provider/__init__.py': b'',
        'tests/unit/route_provider/test_up.py': UPWARD,
        'request_gateway/session_manager/down.py': b'from request_gateway.route_provider import sources\n'
                                                   b'print(sources)\n',
    }

    def check(self, **known):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, content in self.FILES.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_bytes(content)
            files = [root / name for name in self.FILES]
            return (conventions.problems(root, files, **{'known_layer_imports': set(), 'known_long': {}, **known})
                    + list(secret_problems(root, files)))

    def test_one_break_of_each_rule_is_caught(self):
        self.assertEqual(sorted(self.check()), sorted([
            'unused.py:1: unused import os',
            'unused.py:2: trailing whitespace',
            'tabs.py:2: indented with a tab',
            'imports.py: no newline at the end',
            'imports.py:1: relative import; import from request_gateway',
            'imports.py:2: one module per import line',
            'io.py:2: open without encoding=',
            'io.py:4: read_text without encoding=',
            'io.py:5: write_text without encoding=',
            'tests/unit/test_temp.py:4: temporary files in a chosen folder; tests use the system temp folder',
            'tests/unit/test_temp.py:5: temporary files in a chosen folder; tests use the system temp folder',
            'tests/helpers.py:2: temporary files in a chosen folder; tests use the system temp folder',
            'tests/support/io.py:1: open without encoding=',
            'tests/support/io.py: looks like a key or a proxy URL with a password',
            'tests/container/smoke.py:2: write_text without encoding=',
            'tests/unit/test_mixed.py:1: a unit test imports nothing from tests.integration',
            'tests/unit/test_mixed.py:2: a unit test imports nothing from tests.integration',
            'tests/unit/test_mixed.py:3: a unit test imports nothing from tests.integration',
            'tests/lost/test_lost.py: no tests/lost/__init__.py, so unittest would skip it',
            'request_gateway/shared/test_beside.py: tests live in tests/, which no image copies',
            'long.py:1: 1 lines over 120 characters (known before the check: 0)',
            'bom.md: starts with a BOM',
            'cut.json: no newline at the end',
            'request_gateway/route_provider/up.py:1: route_provider may not import session_manager '
            '(request_gateway.session_manager); see ALLOWED',
        ]))

    def test_known_breaks_pass_and_vanished_ones_must_leave_the_lists(self):
        found = self.check(
            known_layer_imports={('request_gateway.route_provider.up', 'request_gateway.session_manager'),
                                 ('request_gateway.checkers.gone', 'request_gateway.gateway')},
            known_long={'long.py': 1, 'gone.py': 2})
        self.assertNotIn('long.py:1: 1 lines over 120 characters (known before the check: 0)', found)
        self.assertFalse([line for line in found if 'may not import' in line])
        self.assertIn('conventions.py: KNOWN_LAYER_IMPORTS lists request_gateway.checkers.gone -> '
                      'request_gateway.gateway, which is gone; remove the entry', found)
        self.assertIn('conventions.py: KNOWN_LONG_LINES allows 2 long lines in gone.py, which has 0; '
                      'lower the entry', found)

    def test_the_repository_keeps_its_conventions(self):
        self.assertEqual(conventions.problems(ROOT, list(source_files(ROOT))), [])


class StackGuardTests(unittest.TestCase):
    def test_a_stack_config_that_runs_provider_processes_fails(self):
        # The route provider runs no process: each provider keeps its clients in its own
        # container and sends its routes.
        with tempfile.TemporaryDirectory() as tmp:
            stack = Path(tmp) / 'routes-stack.json'
            stack.write_text(json.dumps({'providers': [{'command': ['client']}]}), encoding='utf-8')
            with mock.patch.object(check, 'STACK', stack):
                problems = check.guards()
        self.assertIn('docker/routes-stack.json: the route provider runs no provider process and keeps no '
                      'inventory; providers send their routes from their own containers', problems)


if __name__ == '__main__':
    unittest.main()
