# ADR-0156: The services send OpenTelemetry to the shared collector

- **Status:** Accepted
- **Date:** 2026-12-10
- **Decided by:** the maintainer
- **Cited as:** `D-156`

## Context

The gateway's state could be read only through its APIs (`/v1/status`, `/v1/routes`, the
`capacity` report) and the JSON lines in `docker logs`; nothing kept it over time. A
stability run needed a script that polled the route list for hours to show how many routes
worked by provider and how long Tor's routes lived. The machine already runs a shared
telemetry stack: an OpenTelemetry collector that stores traces, metrics and logs, and Grafana
over them.

## Decision

- **The services send OpenTelemetry** (OTLP over HTTP) to the shared collector. The route
  provider is the service `vpn-hub`; the request gateway is `request-gateway`. Compose starts a
  service under `opentelemetry-instrument`, which sets up the SDK from the `OTEL_*` settings in
  `compose.yaml`. The code sets up no SDK, exporter or transport of its own.
- **Libraries are traced by their instrumentations.** The route provider's spans are its API's
  requests (aiohttp server). The health probe, the providers' sends every 15 s and the route
  stream are not traced; the Hub's checks are metrics.
- **A service's own signals are metrics** through the OpenTelemetry API. The route provider's,
  in `request_gateway/route_provider/vpn_hub/telemetry.py`, are its routes and unique exits by
  provider and state, route life, connections, traffic, checks, route changes and the routes it
  hands out. Gauges read a snapshot the Hub's loop takes every second, never the network.
- **Few values per attribute.** A metric's attributes are providers, states, outcomes and error
  codes. No route id, IP or URL goes into a metric; no secret or proxy URL goes into a metric, a
  span or a log.
- **Events are logs.** `jsonlog.event` also hands each event to `logging`; under
  `opentelemetry-instrument` it reaches the collector as a log. Stdout keeps the same JSON line.
- **Telemetry is optional.** With the collector down, or `OTEL_SDK_DISABLED=true`, a service runs
  the same.

## Alternatives

- A monitor of our own that polls the APIs, as the stability run's script did: one more program
  to keep, which sees only what the APIs show.
- The SDK set up in code at each entry point: `opentelemetry-instrument` does that from settings
  and instruments the libraries as well.
- Prometheus scraping a `/metrics` endpoint: the shared stack receives OTLP; a scrape needs its
  configuration changed for every service and gives no traces or logs.
- The collector reading the containers' stdout: the stack does not collect Docker logs, and such
  lines carry no trace context.

## Consequences

- **Pros:** the route counts the stability run measured by hand are in Grafana over time, under
  the names of the shared telemetry conventions, which its dashboards use.
- **Costs:** about twenty more packages in each image that sends
  (`ci/requirements-telemetry.txt`), and an exporter thread in each process. The names follow
  the shared conventions: a change there may need one here. Docker's own state, such as a
  container's health and restarts, is not the services' to send. With the collector down, a
  stopping service waits about 5 s for its last exports (`OTEL_EXPORTER_OTLP_TIMEOUT` of 2 s).

## Amendments

- **2026-12-14:** the request gateway sends too. A fetch is one trace: the API request, the
  spans `session acquire`, `session open`, `challenge solve` and `page fetch`, and the calls to
  the route provider and pinggy, which carry the trace on so the route provider's spans join it.
  The URL of an API request keeps its route's template and the names of its parameters: a
  session id opens the session, and a fetch's query holds the client's URL and key. A page
  fetch names the site's host and path; a solver's request names its host, by hand, because the
  `requests` instrumentation would record the key in CaptchaAI's poll URL. Nothing of a trace
  goes to a site or a solver service. The gateway's metrics (`request_gateway/telemetry.py`,
  `request_gateway/session_manager/telemetry.py`) count fetches, sessions by state and why they
  ended, challenges, and solves with their time and, from `REQUEST_GATEWAY_SOLVE_PRICES`, cost.

## Verification

- `tests/unit/route_provider/vpn_hub/test_telemetry.py` — `HubTelemetryTests` (the metrics),
  `ComposeTelemetryTests` (the route provider runs under `opentelemetry-instrument` as `vpn-hub`)
- `tests/unit/shared/test_shared.py` — `JSONLogTests` (events reach `logging`), `HTTPJSONSpanTests`
  (a call between the services is a span that carries the trace on)
- `tests/unit/test_telemetry.py` — `GatewayTelemetryTests` (the gateway's metrics),
  `GatewaySpanTests` (a page fetch names host and path only), `ServerSpanTests` (an API request's
  URL keeps its template and parameter names), `ComposeTelemetryTests` (the gateway runs under
  `opentelemetry-instrument` as `request-gateway`)
- `tests/unit/session_manager/test_telemetry.py` — `SessionTelemetryTests`, `SolvePricesTests`
- `tests/integration/session_manager/test_sessions.py` — `ServiceTelemetryTests` (sessions,
  challenges and solves counted, an opening without the route's address)
- `tests/unit/session_manager/test_resolve_challenge.py` — `SolveTelemetryTests`
- `tests/unit/human_emulator/test_solvers.py` —
  `SolverTests.test_each_control_request_is_a_client_span_with_no_url_key_or_proxy`
