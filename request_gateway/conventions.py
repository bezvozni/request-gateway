"""The conventions of CONTRIBUTING.md that a machine can check.

``check.py --quick`` runs ``problems(root, files)`` over every file Git would publish.
It uses only the standard library: no linter is installed for this project, and
installing one is the owner's choice.

- Text files: UTF-8 without a BOM, no trailing whitespace, a final newline; Python
  indents with spaces.
- Python: no unused import, no relative import, one module per ``import``, an
  encoding for every text read or write outside test modules (``test_*.py``), and lines
  of at most ``LINE_LIMIT`` characters. The smoke scripts and helpers in ``tests/`` are
  not test modules: they keep the encoding rule.
- Tests live in ``tests/``: a ``test_*.py`` file anywhere else fails, since the
  gateway's image copies ``request_gateway/`` whole and ``check.py`` runs only
  ``tests/``. Every folder above a test has an ``__init__.py``, or unittest would skip
  it without a word.
- Test code, every file under ``tests/``: temporary files and folders go in the system
  temp folder, never in a folder the test picks with ``dir=`` (inside the checkout,
  a long checkout path pushed them past Windows' 260-character limit).
- A unit test imports nothing from ``tests/integration``: ``--fast`` runs
  ``tests/unit`` alone, and an import would pull integration code into it.
- Layers: a package imports only the layers below it (``ALLOWED``). The gateway sits
  above the session manager, which uses the route provider, the human emulator and
  the checkers (D-155: the route provider knows no sites).

Lines and imports that broke a rule before the check existed are listed in
``KNOWN_LONG_LINES`` and ``KNOWN_LAYER_IMPORTS``. A change that cleans a file removes its
entries; a new break of either rule fails at once.
"""
import ast
from pathlib import Path

LINE_LIMIT = 120
TEXT_SUFFIXES = {'.py', '.md', '.json', '.yml', '.yaml', '.txt', '.ps1', '.torrc', '.example',
                 '.dockerignore', '.gitignore', '.editorconfig', '.gitattributes', '.toml', '.cfg', '.ini'}
TEXT_NAMES = {'Caddyfile'}
BOM = b'\xef\xbb\xbf'
# Kept byte for byte: its sha256 is the digest the Dockerfiles pin.
VERBATIM = {'docker/python-base.index.json'}

# Which layers each layer may import (D-155). Tests and tooling may import anything.
ALLOWED = {
    'gateway': {'gateway', 'session_manager', 'route_provider', 'human_emulator', 'checkers', 'pinggy', 'shared'},
    'session_manager': {'session_manager', 'route_provider', 'human_emulator', 'checkers', 'shared'},
    'human_emulator': {'human_emulator', 'shared'},
    'checkers': {'checkers', 'shared'},
    'route_provider': {'route_provider', 'shared'},
    'pinggy': {'pinggy', 'route_provider', 'shared'},
    'shared': {'shared'},
}
PACKAGES = ('session_manager', 'route_provider', 'human_emulator', 'checkers', 'pinggy', 'shared')

# Imports against ALLOWED found when the check was written (2026-12-09), as
# (importing module, imported module). Every one of them has since been moved into its
# layer, so the list is empty; a new import against ALLOWED fails at once.
KNOWN_LAYER_IMPORTS = set()

# Lines over LINE_LIMIT found when the check was written, per file. A file may not
# grow its count; a file not listed may have none.
KNOWN_LONG_LINES = {
    'request_gateway/session_manager/resource_http.py': 1,
    'tests/integration/deployment/test_deploy.py': 2,
    'tests/integration/human_emulator/test_resilience.py': 3,
    'tests/integration/route_provider/test_network_tls_io.py': 11,
    'tests/integration/route_provider/test_sources.py': 1,
    'tests/integration/route_provider/vpn_hub/test_bootstrap_io.py': 1,
    'tests/integration/route_provider/vpn_hub/test_hub.py': 6,
    'tests/integration/session_manager/test_resource_policies.py': 1,
    'tests/integration/session_manager/test_sessions.py': 2,
    'tests/unit/human_emulator/test_workflow.py': 1,
    'tests/unit/pinggy/test_health_view.py': 1,
    'tests/unit/route_provider/providers/hide_me/test_adapter.py': 1,
    'tests/unit/route_provider/vpn_hub/test_exclude.py': 1,
    'tests/unit/session_manager/test_resource_http.py': 1,
}


def text_problems(name, raw):
    """BOM, encoding, trailing whitespace, final newline and tab indents of one file."""
    if raw.startswith(b'\xef\xbb\xbf'):
        return [f'{name}: starts with a BOM']
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        return [f'{name}: not UTF-8']
    found = []
    if raw and not raw.endswith(b'\n'):
        found.append(f'{name}: no newline at the end')
    for number, line in enumerate(text.splitlines(), 1):
        if line != line.rstrip(' \t'):
            found.append(f'{name}:{number}: trailing whitespace')
        if name.endswith('.py') and '\t' in line[:len(line) - len(line.lstrip(' \t'))]:
            found.append(f'{name}:{number}: indented with a tab')
    return found


def module_name(name):
    """``request_gateway/route_provider/sources.py`` → ``request_gateway.route_provider.sources``."""
    parts = list(Path(name).with_suffix('').parts)
    if parts[-1] == '__init__':
        parts.pop()
    return '.'.join(parts)


def layer(module):
    """The layer a ``request_gateway`` module belongs to; None outside the package."""
    parts = module.split('.')
    if parts[0] != 'request_gateway':
        return None
    if len(parts) > 1 and parts[1] in PACKAGES:
        return parts[1]
    return 'gateway'


def is_test_module(name):
    """A test module, ``test_*``. Only test modules may write fixture proxy URLs and read
    or write text without an encoding; smoke scripts and helpers in ``tests/`` may not."""
    return Path(name).name.startswith('test_')


def is_test_code(name):
    """Test code, for the temporary-folder rule: every file under ``tests/``,
    and a test module wherever it sits."""
    return Path(name).parts[0] == 'tests' or is_test_module(name)


def misplaced_tests(names):
    """Tests outside ``tests/``, and tests in a folder unittest would skip.

    Since Python 3.11 unittest finds tests only in packages: a folder with no
    ``__init__.py`` drops its tests from the run without an error."""
    for name in sorted(names):
        parts = name.split('/')
        if not (parts[-1].startswith('test_') and parts[-1].endswith('.py')):
            continue
        if parts[0] != 'tests':
            yield f'{name}: tests live in tests/, which no image copies'
            continue
        for end in range(1, len(parts)):
            package = '/'.join(parts[:end]) + '/__init__.py'
            if package not in names:
                yield f'{name}: no {package}, so unittest would skip it'
                break


def imported_modules(tree):
    """(line, module) of every absolute import, functions included: a deferred import
    is still a dependency."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.lineno, node.module


def integration_imports(tree):
    """Lines that import ``tests.integration`` or anything in it, ``from tests import
    integration`` included."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules = [node.module] + [f'{node.module}.{alias.name}' for alias in node.names]
        else:
            continue
        if any(module == 'tests.integration' or module.startswith('tests.integration.') for module in modules):
            yield node.lineno


def unused_imports(tree):
    """Names bound by an import and never read anywhere in the module.

    A name counts as read when it is loaded, is the root of an attribute, or is listed
    in ``__all__``. An ``__init__.py`` re-exports what it imports, so it is skipped."""
    bound = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom) and node.module == '__future__':
                continue
            for alias in node.names:
                if alias.name == '*':
                    continue
                name = alias.asname or alias.name.split('.')[0]
                bound.setdefault(name, node.lineno)
    used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == '__all__' for t in node.targets)
                and isinstance(node.value, (ast.List, ast.Tuple))):
            used |= {item.value for item in node.value.elts if isinstance(item, ast.Constant)}
    return sorted((line, name) for name, line in bound.items() if name not in used)


def text_io_without_encoding(tree):
    """``open``, ``read_text`` and ``write_text`` calls in text mode with no encoding."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or any(k.arg == 'encoding' for k in node.keywords):
            continue
        function = node.func
        if isinstance(function, ast.Attribute) and function.attr == 'read_text' and not node.args:
            yield node.lineno, 'read_text'
        elif isinstance(function, ast.Attribute) and function.attr == 'write_text' and len(node.args) < 2:
            yield node.lineno, 'write_text'
        elif isinstance(function, ast.Name) and function.id == 'open' and len(node.args) < 4:
            mode = node.args[1] if len(node.args) > 1 else next(
                (k.value for k in node.keywords if k.arg == 'mode'), ast.Constant('r'))
            if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and 'b' not in mode.value:
                yield node.lineno, 'open'


TEMPORARY = {'TemporaryDirectory', 'NamedTemporaryFile', 'mkdtemp', 'mkstemp'}


def temporary_in_chosen_folder(tree):
    """Lines of ``tempfile`` calls that pass ``dir=``."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not any(k.arg == 'dir' for k in node.keywords):
            continue
        function = node.func
        name = function.attr if isinstance(function, ast.Attribute) else getattr(function, 'id', None)
        if name in TEMPORARY:
            yield node.lineno


def long_lines(text):
    return [number for number, line in enumerate(text.splitlines(), 1) if len(line) > LINE_LIMIT]


def python_problems(name, text, seen, *, known_layer_imports, known_long):
    """Problems of one Python file. ``seen`` collects the known breaks it still has."""
    try:
        tree = ast.parse(text, filename=name)
    except SyntaxError as error:
        return [f'{name}:{error.lineno}: does not parse: {error.msg}']
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level:
            found.append(f'{name}:{node.lineno}: relative import; import from request_gateway')
        elif isinstance(node, ast.Import) and len(node.names) > 1:
            found.append(f'{name}:{node.lineno}: one module per import line')
    if Path(name).name != '__init__.py':
        found += [f'{name}:{line}: unused import {imported}' for line, imported in unused_imports(tree)]
    if is_test_code(name):
        found += [f'{name}:{line}: temporary files in a chosen folder; tests use the system temp folder'
                  for line in temporary_in_chosen_folder(tree)]
    if name.startswith('tests/unit/'):
        found += [f'{name}:{line}: a unit test imports nothing from tests.integration'
                  for line in integration_imports(tree)]
    if not is_test_module(name):
        found += [f'{name}:{line}: {call} without encoding=' for line, call in text_io_without_encoding(tree)]
        module = module_name(name)
        own = layer(module)
        for line, imported in imported_modules(tree) if own is not None else ():
            theirs = layer(imported)
            if theirs is None or theirs in ALLOWED[own]:
                continue
            if (module, imported) in known_layer_imports:
                seen.add((module, imported))
            else:
                found.append(f'{name}:{line}: {own} may not import {theirs} ({imported}); see ALLOWED')
    lines = long_lines(text)
    if lines:
        seen.add((name, len(lines)))
    if len(lines) > known_long.get(name, 0):
        found.append(f'{name}:{lines[0]}: {len(lines)} lines over {LINE_LIMIT} characters '
                     f'(known before the check: {known_long.get(name, 0)})')
    return found


def problems(root, files, *, known_layer_imports=KNOWN_LAYER_IMPORTS, known_long=KNOWN_LONG_LINES):
    """Every convention problem in ``files`` (absolute paths under ``root``), and every
    known break that is gone: its entry must go too, so the known lists only shrink."""
    found, seen = [], set()
    found += misplaced_tests({path.relative_to(root).as_posix() for path in files})
    for path in sorted(files):
        name = path.relative_to(root).as_posix()
        if name in VERBATIM or not path.is_file():
            continue
        if (path.suffix not in TEXT_SUFFIXES and path.name not in TEXT_NAMES
                and not path.name.startswith('Dockerfile')):
            continue
        raw = path.read_bytes()
        found += text_problems(name, raw)
        if path.suffix == '.py' and not raw.startswith(BOM):
            found += python_problems(name, raw.decode('utf-8', errors='replace'), seen,
                                     known_layer_imports=known_layer_imports, known_long=known_long)
    for module, imported in sorted(set(known_layer_imports) - seen):
        found.append(f'conventions.py: KNOWN_LAYER_IMPORTS lists {module} -> {imported}, which is gone; '
                     'remove the entry')
    counts = dict(pair for pair in seen if isinstance(pair[1], int))
    for name, known in sorted(known_long.items()):
        if counts.get(name, 0) < known:
            found.append(f'conventions.py: KNOWN_LONG_LINES allows {known} long lines in {name}, which has '
                         f'{counts.get(name, 0)}; lower the entry')
    return found
