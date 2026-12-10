# ADR-0042: A session is ready only when its site accepts it

- **Status:** Accepted
- **Date:** 2026-11-24
- **Decided by:** the maintainer
- **Cited as:** `D-042`

## Context

Collectors want a session they can use at once: a route, a CAPTCHA solved if the site asks for
one, and a site that answers. A route on its own proves nothing about a site, and neither does an
HTTP 200: the page may be a challenge, a block or a login wall.

## Decision

`ResourceSession` (today `request_gateway/session_manager/resource_session.py`) opens a site on
one route with a site adapter, and reports the session ready only when all of these hold:

- the route's lease is still live, with the same exit IP and proxy, checked before and after
  every step;
- the exit IP observed through the session's own context matches the route's;
- the cookies and User-Agent of a solve are applied to that same context;
- the adapter accepts the site's answer: `validate(context, resource)` returns `accepted`, names
  the resource and gives a finite expiry in the future.

A challenge, a rejection, an expiry or another exit IP means not ready, with a stated reason, and
the context is never handed out. What counts as accepted is the adapter's call.

A ready session may be saved privately and restored after its worker restarts, but only while
its original lease is still live; otherwise it is opened anew, with no new payment made on its
own.

## Alternatives

None recorded.

## Consequences

- **Pros:** a client gets a session that worked a moment ago on the route it will use.
- **Costs:** every new session costs a visit to the site, and a CAPTCHA solve when one is shown.

## Amendments

- **2026-12-07** (ADR-0154): routes are not leased. The session manager hands the route in, and
  the session checks that it is still listed with the same exit IP and proxy.
- **2026-12-08:** the gateway reads only a protection's signals and the status, never what a
  site's page says. Acceptance beyond them belongs to the client, or to a site adapter its owner
  writes.
- **2026-12-09:** sessions are not saved or restored. They live in memory; after a restart,
  clients get `unknown_session` and ask for a new session, which gets the site's warm-up again
  (ADR-0142). A restore would save one paid solve per held session per deploy, which does not pay
  for a persistence layer.

## Verification

- `tests/unit/session_manager/test_resource_session.py` — `ResourceSessionTests`
- `tests/unit/session_manager/test_resource_http.py` — `HTTPResourceTests` (the HTTP adapter's
  acceptance)
