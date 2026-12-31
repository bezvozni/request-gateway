# ADR-0132: Production runs from a checkout of its own, and a deploy is a separate step

- **Status:** Accepted
- **Date:** 2026-12-01
- **Decided by:** the maintainer
- **Cited as:** `D-132`

## Context

The services ran straight from the working folder where changes were being made, by several
agents at once. A running service could pick up code that was half written. A staging copy beside
production was not wanted: the process had to stay simple and fast.

## Decision

- Production runs from a checkout of its own. Nobody edits files there; changes are made on
  short branches elsewhere, and only a green check is merged into `main`.
- Its private files (keys, configuration, state) live outside Git and belong to production; a
  switch of release does not touch them.
- One command deploys, reports status and rolls back. A deploy whose health check fails rolls
  back by itself.

As first built, production was a Git worktree detached at a release tag and started by scheduled
tasks. A deploy let the gateway finish its requests, restarted the Hub only when its code had
changed, checked out the tag, started the tasks and checked their health.

## Alternatives

- A staging stack with real runs: rejected as too heavy for the process.
- Moving all state behind one environment variable: the same result for more work.
- Two gateway processes on one port during a deploy: rejected, since the gateway's pause lasted
  seconds and clients repeat the request.

## Consequences

- **Pros:** running code is always a commit of `main`; a deploy can be undone with one command.
- **Costs:** a new release must read the state of the previous one, since a deploy does not
  convert state.

## Amendments

- **2026-12-01:** CI builds an image of each service for each commit of `main` (`sha-<commit>`),
  and the services run in Docker Compose from those images.
- **2026-12-02:** `deploy.py` records the exact image digests of each deploy in
  `.deploy-state.json`, so the running release and the one to roll back to are known. It shows
  drift between that record and the running containers, rolls back on a failed health check, and
  `rollback` returns to the previous images. Before it replaces the Hub's container, a deploy
  drains the routes given directly to clients, and it restores the previous gateway when that
  drain fails.
- **2026-12-07** (ADR-0154): the route provider holds nothing, so a deploy drains nothing.
- **2026-12-08** (ADR-0022): the gateway is replaced beside the old one, behind the `edge` proxy
  that holds its port, so the two run side by side during a deploy.
- **2026-12-09:** deploys run `deploy.py` by its absolute path from the production checkout. The
  folder that holds `deploy.py` is the stack's root: Compose takes `.env` and `config/` from
  there, whatever the working directory.
- **2026-12-10:** the private files may live outside the production checkout, so that the
  checkout is code alone. `deploy.py --private-dir <folder>` takes `.env`, `config/` and
  `.deploy-state.json` from that folder: Compose gets its `.env` and `CONFIG_DIR`, which it
  mounts as `/config`. Without the option they stay in the stack's root. Nothing starts
  without `.env`: every command refuses a private folder without it, and `deploy` and
  `rollback` refuse a checkout without it unless told to run on the defaults. A deploy run
  from the wrong folder, or with the option forgotten, changes nothing instead of starting
  the services without keys.
- **2026-12-31** (#48): a partial deploy stays inside its selection, with `--force` and in the
  automatic rollback too. Compose starts nothing beside the selected services, removes no
  container it does not know, and the rollback puts back only what was in fact replaced.

## Verification

- `tests/integration/deployment/test_deploy.py` — `DeployCliTests` (the stack root is the folder
  of `deploy.py`; the command runs by its absolute path from another folder; without an env
  file nothing starts), `PrivateFolderTests` (the private folder's env file, `CONFIG_DIR`,
  record and override), `DeployManagerTests` (digests, drift, automatic rollback) and
  `PartialDeployTests` (only the selected services move)
- `tests/container/deploy_smoke.py` — the same on the real `compose.yaml` with stub images; CI
  runs it in the `docker` job
- Not covered by a test: a real Compose run with the private folder's env file and the
  `CONFIG_DIR` mount. It was checked by hand on 2026-12-10 with `docker compose config` and
  with a production deploy.
