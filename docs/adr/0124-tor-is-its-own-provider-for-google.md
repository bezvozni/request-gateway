# ADR-0124: Tor is a provider of its own, for Google and not for the freelance sites

- **Status:** Accepted
- **Date:** 2026-12-01
- **Decided by:** the maintainer
- **Cited as:** `D-124`

## Context

ADR-0121 rested on weak evidence: the first probe kept only status codes and sizes, the second
used one exit, and Fiverr and Google Trends were not tried. The probes were redone, and each
answer was read as a page, a challenge or a block with the same code the gateway uses. The results
are in `request_gateway/route_provider/tor/README.md`; in short:

- Google Trends worked on 30 of 30 exits, and under a collector's request pattern 309 of 320
  requests passed, with no CAPTCHA from Google.
- Fiverr showed no CAPTCHA on 44 of 126 exits; on the rest, neither The Impulse nor Capzy solved
  it.
- Upwork blocked 29 of 30 exits and Freelancehunt 30 of 30.

## Decision

1. Tor is a module of the route provider beside the VPN Hub, not built into the Hub. The paid
   probes that went through temporary Hub routes were removed right after. The modules talk to
   each other only through their interfaces.
2. Tor serves Google Trends. It does not serve Freelancehunt or Upwork (ADR-0121). For Fiverr it
   could at most be a reserve of exits without a CAPTCHA and without a solver; that is not built.
3. Tor runs as a client only, in its own container: it never relays or exits traffic for others
   (`ClientOnly 1`, `ExitRelay 0`, `ExitPolicy reject *:*` in
   `request_gateway/route_provider/tor/container.torrc`).
4. When a circuit changes its exit, the route ends: a new session follows, not the old one on
   another IP.

Whether a site's solver may work on a Tor route is the site's rule, not the route provider's or
the solver entry's.

## Alternatives

Tor inside the Hub, as a service of its routes: rejected, each module keeps its own job.

## Consequences

- **Pros:** Google Trends gets many more exit addresses than the VPN providers give.
- **Costs:** a Tor route lives only as long as its circuit; a session on it is replaced more often.

## Amendments

- **2026-12-07** (ADR-0153): the route provider chooses the source: Tor first for Google
  destinations, then VPN when Tor has no route. The Hub has no Tor code.
- **2026-12-08** (ADR-0155): Tor is an ordinary provider. Its container keeps a stock of
  circuits, checks their exits and sends them as routes. They enter the route provider's shared
  route table like any provider's, each with its end (`ends_at`). The Hub still has no Tor code.

## Verification

- `tests/integration/route_provider/test_sources.py` — `ChoiceTests`, `RouteProviderTests`
- `tests/integration/route_provider/tor/test_circuits.py` — `TorCircuitsTests` (a circuit that
  changed its exit is dropped)

Not covered by a test: the client-only settings in
`request_gateway/route_provider/tor/container.torrc`, and that the Hub has no Tor code.
