# Contributing

This is the one entry point for setting up, writing code and checking it. The
architecture and the rules for agents are in [AGENTS.md](AGENTS.md). The service
contracts are in [README.md](README.md), and deployment is in [DEPLOY.md](DEPLOY.md).

## Setup

Python 3.11 and a Git checkout (the guards ask Git which files it would publish). The
test dependencies are pinned, the same ones CI installs:

```bash
python -m pip install -r ci/requirements-test.txt
python -m pip install --no-index --no-deps --find-links vendor -r ci/requirements-provider.txt
python -m pip install --no-index --no-deps --find-links vendor -r ci/requirements-solvers.txt
```

The second line installs the route provider's client from `vendor/`, checked by its sha256.
The gateway run from source needs it too. A new version of the client is a new wheel in
`vendor/` and its hash in `ci/requirements-provider.txt`, never an edit here: the code belongs to
the provider's repository.

Run everything with `python -X utf8 -B`: UTF-8 everywhere, and no `.pyc` files in the
tree.

## Checks

```bash
python -X utf8 -B request_gateway/check.py --quick   # guards, in seconds
python -X utf8 -B request_gateway/check.py --fast    # guards and the unit tests, in seconds
python -X utf8 -B request_gateway/check.py           # guards and the whole suite, about a minute
```

A change is accepted only with exit code 0. There are two kinds of guards:
- **Configuration guards** catch what once broke the live gateway: the proxy realm, the
  solver's domains, keys and passwords in files.
- **The conventions guard** ([`request_gateway/conventions.py`](request_gateway/conventions.py))
  checks the rules below that a machine can check. Its tests in
  [`tests/integration/test_check.py`](tests/integration/test_check.py) hold one break of
  each rule.

New code comes with a test that fails without it. One module's tests:

```bash
python -X utf8 -B -m unittest tests.integration.test_route_contract
```

## Conventions

These are the ones most of the code already follows. Rules marked *checked* fail
`check.py`.

1. **Text.** UTF-8 without a BOM, no trailing whitespace, a final newline, spaces
   for Python indents (*checked*). Git stores LF (`.gitattributes`); `.editorconfig`
   sets indents.
2. **Lines.** Under 100 characters where practical; 120 at most (*checked*).
   Lines longer than that, already there when the check came, are listed per file in
   `KNOWN_LONG_LINES`. A file may not add any, and the entry comes down as the file
   is cleaned.
3. **Strings.** Single quotes; `"""` for docstrings; double quotes only around a `'`.
4. **Imports.** Absolute, one module per line, nothing unused (*checked*). Three
   groups (standard library, third party, `request_gateway`), each sorted, with
   `import` and `from` mixed; a test adds the helpers of `tests` as a fourth group. Import inside a function only to break a cycle, to delay
   a heavy dependency or for a platform module.
5. **Layers** (*checked*, `ALLOWED` in `conventions.py`):
   - the gateway imports the session manager;
   - the session manager imports the installed `problem_solvers` SDK and throughput checker;
   - protection implementations live only in problem-solvers; its contract tests remain here;
   - routes come through the package `route_provider_client`; nothing imports the provider's
     server, `route_provider`;
   - common helpers come from the public `problem_solvers.shared` modules; no local runtime copy remains.

   Imports that broke this before the check came were listed in
   `KNOWN_LAYER_IMPORTS`; the refactoring removed them all, and the list stays empty.
6. **Names.** `snake_case` functions and variables, `CapWords` classes, `UPPER_CASE`
   constants, `_private` helpers. Test classes are `<Thing>Tests`; test methods say the
   behaviour in words.
7. **Language.** English in code, comments and API values. Every module opens with a
   docstring: what it does and why, in prose, with ``code`` in double backticks and
   references to issues `(#N)` and decisions `D-NNN`. A decision `D-NNN` is the record
   [`docs/adr/0NNN-*.md`](docs/adr/README.md) with the same number. A test that guards a
   decision names it in its docstring or its class's.
8. **Types.** Annotations are not required. Dataclass fields are annotated.
9. **Errors.** Each layer has one exception with a `snake_case` code (and `status` or
   `retryable` where needed). Bad input raises `ValueError('snake_case_code')`. No
   server text or secret goes into a message. Catch `Exception` only at a loop, a
   handler or a CLI boundary.
10. **Logs and telemetry.** Services print one JSON object per line, keyed by
    component, through `problem_solvers.shared.jsonlog`: `jsonlog.event('hub', 'event', ...)`, which
    also hands the event to `logging` for the shared telemetry. CLIs print text.
    Secrets are never logged. Metrics and spans use the OpenTelemetry API; a metric's
    attributes have few values (no route id, IP or URL), and no span, metric or log
    carries a secret or a proxy URL (D-156).
11. **Configuration.** An argument first, then an environment variable with the
    component's prefix, then the JSON config, then a constant (readers in
    `problem_solvers.shared.env`). A secret comes from `NAME` or from the file in `NAME_FILE`.
12. **Time.** Classes take `clock` (monotonic), `wall_clock` (epoch seconds) and
    `sleep`, with `time.*` defaults. Tests pass fakes instead of sleeping.
13. **Files.** `pathlib`. Text reads and writes pass `encoding='utf-8'` (*checked*
    outside test modules, `test_*.py`; the smoke scripts and helpers in `tests/` are
    checked too). Writes are atomic: a temporary file, then `os.replace`
    (`problem_solvers.shared.files`).
14. **Async.** Blocking calls go through `asyncio.to_thread`, waits are bounded with
    `asyncio.wait_for`, tasks start with `asyncio.create_task`.
15. **Tests.** They live in `tests/`, apart from the code, so no image carries them
    (*checked*):
    - `tests/unit/`: tests that run in one process on fakes. They open no socket
      beyond the event loop's own, start no process and no thread of their own (the
      loop's executor for `asyncio.to_thread` aside) and wait on no real clock.
      `check.py --fast` runs them.
    - `tests/integration/`: tests that open loopback servers, start processes or
      threads, or wait on real time, and a file that mixes them with unit tests.
    - `tests/container/`: the smoke scripts CI runs against the built images.

    Inside `unit/` and `integration/` the folders mirror the package, so a test's
    place says what it tests, and every folder has an `__init__.py` (*checked*:
    without one, unittest skips the folder silently). A test file may import the
    fakes another one defines, but a unit test imports nothing from `integration/`
    (*checked*).
    Helpers that belong to no test file go in `tests/support/`, saved pages in
    `tests/fixtures/`. A test finds a file of the package from the
    package's module (`module.__file__`), never from its own path; `tests.support.ROOT`
    is the checkout.

    Tests use `unittest` and clean up with `addCleanup`. Temporary state goes in the
    system temp folder: `tempfile.TemporaryDirectory()` with no `dir=`, never a folder
    inside the checkout, where a long checkout path broke Windows' path limit.
    *Checked* in part: a `tempfile` call with `dir=` anywhere in `tests/` fails. Network only on
    loopback. The file ends with
    `if __name__ == '__main__':` and `unittest.main()` on two lines.

## Changes

- Issues and pull requests are written in English. A pull request says where it comes
  from (an issue, a decision or the request it answers) and how it was checked.
- Code comments and documents say *why* in neutral words and link the issue or the
  decision; they quote no one and name no one.
- One change per pull request. A refactoring keeps behaviour; a fix found on the way
  gets its own pull request.
- A decision that is costly to change, or that the next contributor could break without
  knowing why, gets a record in [`docs/adr/`](docs/adr/README.md): from its template, with
  the next number, a row in its index, and in `## Verification` the tests that fail when
  the decision is broken. Its status is `Proposed`, `Accepted`, `Deprecated` or
  `Superseded by ADR-NNNN`. A later change that keeps the decision is a dated entry in the
  record's `## Amendments`, which only grows: earlier text and entries are never rewritten.
  A reversed or replaced decision gets a new record, and the old one becomes superseded. A
  record describes a change in words, not by an issue number.
- Private files never enter Git: `.env`, `config/` (the route provider's, in an older
  checkout), `**/state/`, `.deploy-state.json`. Only `.env.example` is tracked, and it holds no
  real values.

## License

By contributing, you agree that your contributions are licensed under the
[MIT License](LICENSE) of this repository.

## Protection package changes

Change protection logic and Pinggy in problem-solvers. Publish and verify its wheel and
image before updating this repository's SDK pin. Install the wheel outside its checkout
and run both repositories' offline suites. Never edit the route-provider client wheel or
`ci/requirements-provider.txt` as part of a solver update. See D-159 for ownership and
`tests/integration/test_solver_contract.py` for the dependency boundary.
