# ADR-0038: The Hub kept a site's users on different exit IPs

- **Status:** Superseded by ADR-0154
- **Date:** 2026-11-24
- **Decided by:** the maintainer
- **Cited as:** `D-038`

## Context

Several sessions of one site on one exit IP look to the site like one heavy user, and the site
slows or blocks that IP. At the time, collectors took routes from the VPN Hub themselves, as
leases, so only the Hub saw every user of an IP.

## Decision

The Hub reserved a lease's allowed domains on its actual exit IP before giving the lease. A
parent domain covered its subdomains, and the same IP through two providers gave no extra
capacity. A busy pair of domain and IP answered `429 domain_ip_busy`. The reservation ended with
the lease and the proxy connections it had started.

## Superseded

ADR-0154 removed leases from the route provider. The rule itself stays, in the session manager:
a new session of a site never gets a route or an exit IP that another live session of that site
has or is opening. The session manager opens every session of a site, so it keeps them apart
without the route provider knowing about sites. Clients of the route provider who come to it
directly are no longer kept off the IPs the gateway's sessions use.

## Alternatives

None recorded beyond the successor.

## Consequences

- **Pros:** sites saw one user per IP.
- **Costs:** a lease database, reservations and their release in the Hub; ADR-0154 lists what its
  removal took away.

## Verification

The Hub's reservation code is gone. The rule as it stands is checked under ADR-0154:

- `tests/integration/session_manager/test_sessions.py` — `RouteTests`
