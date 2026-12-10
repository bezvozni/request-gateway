"""Paths the tests share.

``ROOT`` is the checkout, for the files at its top (``compose.yaml``, ``.dockerignore``,
the workflows, ``ci/``). A test that looks for a file of the package reads the package's
path from its module (``module.__file__``) instead, so it never depends on where the test
file sits. ``FIXTURES`` holds the saved pages the classifiers are tested on.

This module imports nothing from ``request_gateway``: the routes image, where a smoke
test runs one of these tests, has no ``request_gateway/__init__.py``.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / 'tests' / 'fixtures'
