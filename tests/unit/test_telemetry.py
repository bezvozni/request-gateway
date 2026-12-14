"""What the gateway tells the shared telemetry: its fetches, sessions and spans (D-156)."""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from aiohttp.test_utils import make_mocked_request
from opentelemetry import trace
from opentelemetry.trace import SpanKind
from opentelemetry.trace import StatusCode
import yaml

from request_gateway import server
from request_gateway.errors import FetchFailed
from request_gateway.gateway import Gateway
from request_gateway.telemetry import GatewayTelemetry, error_type

from tests.support import ROOT
from tests.support.telemetry import key, meter, points, spans

# A route as the session holds it: its proxy URL and exit IP must reach no span.
ROUTE = {'id': 'opera-1', 'service': 'opera', 'exit_ip': '203.0.113.5',
         'proxy_url': 'http://user:route-secret@10.0.0.1:18888'}


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class GatewayTelemetryTests(unittest.TestCase):
    """Fetches by site and outcome, and the gauges from the snapshot (D-156)."""

    def setUp(self):
        self.meter, self.reader = meter()
        self.clock = Clock()
        self.telemetry = GatewayTelemetry(self.meter, clock=self.clock)

    def test_a_fetch_is_counted_by_site_and_outcome(self):
        with self.telemetry.request('fiverr'):
            self.clock.now += 2.5
        for failure in (FetchFailed('request_failed:ConnectionError'), FetchFailed('pool_busy', status=503),
                        ValueError('bad')):
            with self.subTest(failure=failure), self.assertRaises(type(failure)):
                with self.telemetry.request('upwork'):
                    raise failure
        self.assertEqual(points(self.reader, 'gateway.requests'), {
            key({'gateway.site': 'fiverr', 'gateway.outcome': 'done'}): 1,
            key({'gateway.site': 'upwork', 'gateway.outcome': 'failed', 'error.type': 'request_failed'}): 1,
            key({'gateway.site': 'upwork', 'gateway.outcome': 'unavailable', 'error.type': 'pool_busy'}): 1,
            key({'gateway.site': 'upwork', 'gateway.outcome': 'failed', 'error.type': 'ValueError'}): 1})
        durations = points(self.reader, 'gateway.request.duration')
        self.assertEqual(durations[key({'gateway.site': 'fiverr', 'gateway.outcome': 'done'})], 1)
        self.assertEqual(points(self.reader, 'gateway.requests.active'),
                         {key({'gateway.site': 'fiverr'}): 0, key({'gateway.site': 'upwork'}): 0})

    def test_a_fetch_in_progress_is_active(self):
        with self.telemetry.request('trends'):
            self.assertEqual(points(self.reader, 'gateway.requests.active'), {key({'gateway.site': 'trends'}): 1})

    def test_the_server_span_gets_the_site_and_outcome(self):
        exporter = spans()
        exporter.clear()
        with trace.get_tracer('test').start_as_current_span('GET /v1/fetch'):
            with self.assertRaises(FetchFailed), self.telemetry.request('trends'):
                raise FetchFailed('rate_limited', status=503)
        span, = exporter.get_finished_spans()
        self.assertEqual({name: span.attributes[name] for name in ('gateway.site', 'gateway.outcome', 'error.type')},
                         {'gateway.site': 'trends', 'gateway.outcome': 'unavailable', 'error.type': 'rate_limited'})

    def test_the_gauges_count_sessions_by_site_and_state_and_the_drain(self):
        fiverr, trends = SimpleNamespace(name='fiverr'), SimpleNamespace(name='trends')
        service = SimpleNamespace(sites={'fiverr': fiverr, 'trends': trends}, sessions={
            'a': SimpleNamespace(site=fiverr, heartbeat_seconds=None),
            'b': SimpleNamespace(site=fiverr, heartbeat_seconds=None),
            'c': SimpleNamespace(site=trends, heartbeat_seconds=15)})
        gateway = SimpleNamespace(service=service, pool=SimpleNamespace(busy={'a'}), draining=True)
        self.telemetry.refresh(gateway)
        counts = {(site, state): 0 for site in ('fiverr', 'trends') for state in ('busy', 'idle', 'held')}
        counts.update({('fiverr', 'busy'): 1, ('fiverr', 'idle'): 1, ('trends', 'held'): 1})
        self.assertEqual(points(self.reader, 'gateway.sessions'), {
            key({'gateway.site': site, 'gateway.session.state': state}): count
            for (site, state), count in counts.items()})
        self.assertEqual(points(self.reader, 'gateway.draining'), {(): 1})

    def test_an_error_type_drops_the_detail(self):
        self.assertEqual(error_type('request_failed:ConnectionError'), 'request_failed')
        self.assertEqual(error_type('header_not_allowed:cookie'), 'header_not_allowed')
        self.assertEqual(error_type('pool_busy'), 'pool_busy')


class GatewaySpanTests(unittest.IsolatedAsyncioTestCase):
    """A fetch's spans: taking a session, each page request (D-156)."""

    def setUp(self):
        self.spans = spans()
        self.spans.clear()
        session = SimpleNamespace(site=SimpleNamespace(name='fiverr'),
                                  handle=SimpleNamespace(context=object(), route=ROUTE))
        self.service = SimpleNamespace(sessions={'s1': session}, sites={})
        self.meter, self.reader = meter()

    def gateway(self, get=None):
        return Gateway(self.service, get=get, telemetry=GatewayTelemetry(self.meter))

    def finished(self, name):
        found = [span for span in self.spans.get_finished_spans() if span.name == name]
        self.assertEqual(len(found), 1, name)
        return found[0]

    def assert_private(self, span):
        text = repr(dict(span.attributes)) + repr([dict(event.attributes) for event in span.events])
        for secret in ('route-secret', '203.0.113.5', 'token=', 'page-secret', 'key-secret'):
            self.assertNotIn(secret, text)

    async def test_a_page_request_is_a_client_span_with_its_host_and_path_only(self):
        gateway = self.gateway(lambda context, url, timeout, headers: (403, url, {}, b''))
        await gateway._get('s1', 'https://www.fiverr.com/gig/one?token=page-secret', {})
        span = self.finished('page fetch')
        self.assertEqual(span.kind, SpanKind.CLIENT)
        self.assertEqual(dict(span.attributes), {
            'http.request.method': 'GET', 'server.address': 'www.fiverr.com', 'url.scheme': 'https',
            'url.path': '/gig/one', 'gateway.site': 'fiverr', 'gateway.route.provider': 'opera',
            'http.response.status_code': 403, 'error.type': '403'})
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assert_private(span)

    async def test_a_page_request_without_an_answer_names_only_the_error_class(self):
        def get(context, url, timeout, headers):
            raise ConnectionError('proxy http://user:route-secret@10.0.0.1:18888 refused')
        with self.assertRaisesRegex(FetchFailed, '^request_failed:ConnectionError$'):
            await self.gateway(get)._get('s1', 'https://www.fiverr.com/gig/one', {})
        span = self.finished('page fetch')
        self.assertEqual(span.attributes['error.type'], 'ConnectionError')
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assert_private(span)

    async def test_taking_a_session_is_a_span_without_the_key(self):
        gateway = self.gateway()
        gateway.pool = SimpleNamespace(take=AsyncMock(return_value='s1'))
        site = SimpleNamespace(name='fiverr')
        self.assertEqual(await gateway._take(site, 'key-secret', 'www.fiverr.com', 0), 's1')
        span = self.finished('session acquire')
        self.assertEqual(dict(span.attributes), {'gateway.site': 'fiverr', 'gateway.keyed': True,
                                                 'gateway.route.provider': 'opera'})
        self.assert_private(span)

    async def test_a_fetch_of_no_site_is_counted_as_unknown(self):
        with self.assertRaisesRegex(FetchFailed, '^unknown_site$'):
            await self.gateway().fetch('https://example.com/')
        self.assertEqual(points(self.reader, 'gateway.requests'), {key(
            {'gateway.site': 'unknown', 'gateway.outcome': 'failed', 'error.type': 'unknown_site'}): 1})


class ServerSpanTests(unittest.IsolatedAsyncioTestCase):
    """The API's SERVER span keeps no session id, URL or key (D-156)."""

    async def test_the_url_keeps_its_route_template_and_parameter_names(self):
        exporter = spans()
        exporter.clear()
        app = server.build_app(SimpleNamespace(sessions={}))
        for method, path, query, template in (
                ('DELETE', '/v1/sessions/0123456789abcdef', '', '/v1/sessions/{session_id}'),
                ('POST', '/v1/sessions/0123456789abcdef/check', '', '/v1/sessions/{session_id}/check'),
                ('GET', '/v1/sessions', 'url=https%3A%2F%2Fwww.fiverr.com%2F%3Ftoken%3Dx&key=key-secret',
                 '/v1/sessions')):
            with self.subTest(path=path):
                match = await app.router.resolve(make_mocked_request(method, path))
                request = make_mocked_request(method, path + ('?' + query if query else ''))
                request.match_info.route.resource = match.route.resource
                with trace.get_tracer('test').start_as_current_span('server') as span:
                    # What the aiohttp instrumentation puts there before the handler runs.
                    span.set_attributes({'url.path': path, 'url.query': query})
                    await server._private_url(request, AsyncMock(return_value='answer'))
        found = {span.attributes['url.path']: span.attributes['url.query'] for span in exporter.get_finished_spans()}
        self.assertEqual(found, {'/v1/sessions/{session_id}': '', '/v1/sessions/{session_id}/check': '',
                                 '/v1/sessions': 'url=REDACTED&key=REDACTED'})


class ComposeTelemetryTests(unittest.TestCase):
    """The stack starts the gateway under ``opentelemetry-instrument`` (D-156)."""

    def test_the_gateway_runs_instrumented_as_request_gateway(self):
        gateway = yaml.safe_load((ROOT / 'compose.yaml').read_text(encoding='utf-8'))['services']['gateway']
        self.assertEqual(gateway['command'], ['opentelemetry-instrument', '--', 'python', '-X', 'utf8', '-B',
                                              '-m', 'request_gateway.server'])
        environment = gateway['environment']
        self.assertEqual(environment['OTEL_SERVICE_NAME'], 'request-gateway')
        self.assertIn('service.namespace=coding-agents', environment['OTEL_RESOURCE_ATTRIBUTES'])
        # The solvers' control URLs may carry a key: no automatic spans of requests.
        self.assertIn('requests', environment['OTEL_PYTHON_DISABLED_INSTRUMENTATIONS'].split(','))
        self.assertIn('host.docker.internal:host-gateway', gateway['extra_hosts'])

    def test_the_gateway_image_installs_the_telemetry(self):
        dockerfile = (ROOT / 'Dockerfile.gateway').read_text(encoding='utf-8')
        self.assertIn('-r /tmp/requirements-telemetry.txt', dockerfile)


if __name__ == '__main__':
    unittest.main()
