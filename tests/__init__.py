"""The test suite of the request gateway.

The tests live apart from the code, so no image carries them: ``.dockerignore`` lets
nothing from ``tests/`` into a build context. Inside each folder the layout mirrors the
``request_gateway`` package, so a test's place says what it tests.

- ``unit/``: fast tests that run in one process on fakes. They open no socket beyond the
  event loop's own, start no process and no thread of their own (the event loop's
  executor for ``asyncio.to_thread`` aside) and wait on no real clock.
  ``check.py --fast`` runs them with the guards.
- ``integration/``: tests that open loopback servers, start processes or threads, or
  wait on real time, and files that mix such tests with unit ones.
- ``container/``: smoke scripts that CI runs against the built images; unittest does
  not collect them.
- ``support/``: helpers shared by several test files; ``fixtures/``: saved pages.

A unit test imports nothing from ``integration/``, so the fast run never loads it.
"""
