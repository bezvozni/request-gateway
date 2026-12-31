# ADR-0153: The route provider is one service, and it chooses the source

- **Status:** Superseded by ADR-0157
- **Date:** 2026-12-07
- **Decided by:** the maintainer
- **Cited as:** `D-153`

## Context

ADR-0124 asked for an interface of the route provider, but the route provider was still only a
folder. The session manager chose the source itself: Tor for a site that preferred it, else the
Hub. It called Tor directly from the gateway's process, Tor's routes followed none of the rules of
the Hub's, and Tor's port was open on the host. A direct client could not get a Tor route at all.

## Decision

- **One service.** The `routes` container is the route provider
  (`python -m request_gateway.route_provider`): one API (`18889`) and one proxy (`18888`) for
  every source.
- **The folders stay.** Tor's code is in `route_provider/tor/`, the choice of source in
  `route_provider/sources.py`. The Hub has no Tor code.
- **The route provider chooses the source** by the domains a client says it will open: Google
  domains go to Tor first, then to VPN when Tor has no route; every other destination gets VPN. A
  client may name the source itself (`"source": "tor"` or `"vpn"`).
- **A Tor route is leased like any other:** its own circuit and exit, checked before it is given;
  a password on the shared proxy, the allowed domains, renewal and revocation, as for VPN; and an
  end of its own, unless its circuit changes first.
- **The session manager** asks only the route provider and passes the site's domains.
- **Tor's port** is not published on the host: only the route provider and Tor's adapter use it.

Which source fits which destination is the route provider's knowledge: its probes found it
(ADR-0124). A direct client gets Tor the same way as VPN, and everything handed out is seen in one
place.

## Alternatives

- An interface inside the gateway's process, with Tor still called from the gateway: direct
  clients would not see Tor, and the route provider would split in two again.
- Moving the API and the proxy out of the Hub's code into `route_provider/` at once: postponed, a
  large move with no change in behaviour.

## Consequences

- **Pros:** one place hands out every route, by the same rules.
- **Costs:** Tor routes are not restored after a restart of the route provider: the gateway's
  sessions on them close and open again. While the route provider is down, Tor is unreachable
  too.

## Amendments

- **2026-12-07** (ADR-0154): Tor routes are not leased either: no password, renewal or
  revocation.
- **2026-12-08** (ADR-0155): Tor's container keeps its circuits and sends them like any
  provider, every 15 s. After a restart of the route provider they come back within 15 s with
  the same ids, since a Tor route's id is its exit IP. So the cost above, that Tor routes do not
  survive a restart, no longer holds. While the route provider is down, Tor is still unreachable
  through it.
- **2026-12-31** (ADR-0157): the decision stands. It binds the route provider only, so its record
  goes on in that service's repository, with the tests that guard it.

## Verification

In the route provider's repository, under the same number. Nothing here can break it.
