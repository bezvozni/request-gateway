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

## Verification

- `tests/unit/route_provider/vpn_hub/test_telemetry.py` — `HubTelemetryTests` (the metrics),
  `ComposeTelemetryTests` (the route provider runs under `opentelemetry-instrument` as `vpn-hub`)
- `tests/unit/shared/test_shared.py` — `JSONLogTests` (events reach `logging`)
