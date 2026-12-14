"""The shared helpers: each one as its callers rely on it."""
import asyncio
import base64
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from opentelemetry.trace import SpanKind
from opentelemetry.trace import StatusCode

from request_gateway.shared import aio, domains, env, files, http_json, http_proxy, http_retry, jsonlog

from tests.support.telemetry import spans


def head(*lines):
    return ('\r\n'.join(lines) + '\r\n\r\n').encode('latin-1')


def basic(user, password):
    return 'Proxy-Authorization: Basic ' + base64.b64encode(f'{user}:{password}'.encode()).decode()


class ProxyRequestTests(unittest.TestCase):
    def test_a_connect_request_names_its_host_port_and_credentials(self):
        request = http_proxy.ProxyRequest(head('CONNECT www.upwork.com:443 HTTP/1.1', 'Host: x', basic('r1', 'pw')))
        self.assertEqual((request.method, request.target, request.version),
                         ('CONNECT', 'www.upwork.com:443', 'HTTP/1.1'))
        self.assertEqual(request.credentials(), ('r1', 'pw'))
        self.assertEqual(request.destination()[:2], ('www.upwork.com', 443))

    def test_an_absolute_form_request_defaults_to_port_80(self):
        request = http_proxy.ProxyRequest(head('GET http://example.com/a?b=1 HTTP/1.1'))
        host, port, parts = request.destination()
        self.assertEqual((host, port, parts.path, parts.query), ('example.com', 80, '/a', 'b=1'))

    def test_no_credentials_are_none_and_bad_ones_raise(self):
        self.assertIsNone(http_proxy.ProxyRequest(head('CONNECT a:443 HTTP/1.1')).credentials())
        self.assertIsNone(http_proxy.ProxyRequest(
            head('CONNECT a:443 HTTP/1.1', 'Proxy-Authorization: Bearer x')).credentials())
        with self.assertRaises(ValueError):
            http_proxy.ProxyRequest(head('CONNECT a:443 HTTP/1.1', 'Proxy-Authorization: Basic !!')).credentials()
        with self.assertRaises(ValueError):
            http_proxy.ProxyRequest(head('garbage'))

    def test_requests_a_proxy_does_not_carry_have_no_destination(self):
        for line in ('GET https://example.com/ HTTP/1.1', 'GET http://u:p@example.com/ HTTP/1.1',
                     'TRACE http://example.com/ HTTP/1.1', 'GET /relative HTTP/1.1'):
            with self.subTest(line=line):
                self.assertIsNone(http_proxy.ProxyRequest(head(line)).destination())

    def test_the_head_sent_on_drops_the_proxy_headers(self):
        request = http_proxy.ProxyRequest(head('GET http://example.com/a HTTP/1.1', 'Host: example.com',
                                               basic('r1', ''), 'Proxy-Connection: keep-alive',
                                               'Connection: keep-alive', 'Accept: */*'))
        self.assertEqual(request.forwarded('/a'),
                         b'GET /a HTTP/1.1\r\nHost: example.com\r\nAccept: */*\r\nConnection: close\r\n\r\n')
        self.assertEqual(request.forwarded('http://example.com/a', 'Proxy-Authorization: Basic cjE6\r\n'),
                         b'GET http://example.com/a HTTP/1.1\r\nHost: example.com\r\nAccept: */*\r\n'
                         b'Proxy-Authorization: Basic cjE6\r\nConnection: close\r\n\r\n')

    def test_a_407_names_the_realm_and_other_refusals_do_not(self):
        self.assertEqual(http_proxy.refusal(407),
                         b'HTTP/1.1 407 Proxy Error\r\nProxy-Authenticate: Basic realm="VPN Hub"\r\n'
                         b'Content-Length: 0\r\nConnection: close\r\n\r\n')
        self.assertEqual(http_proxy.refusal(403),
                         b'HTTP/1.1 403 Proxy Error\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')

    def test_a_refusal_to_a_client_that_left_is_no_error(self):
        class Gone:
            def __init__(self):
                self.sent = b''

            def write(self, data):
                self.sent += data

            async def drain(self):
                raise ConnectionResetError()

        writer = Gone()
        asyncio.run(http_proxy.refuse(writer, 502))
        self.assertTrue(writer.sent.startswith(b'HTTP/1.1 502 '))


class HTTPJSONTests(unittest.TestCase):
    def test_a_call_sends_json_and_reads_json(self):
        sent = {}

        class Opener:
            def open(self, request, timeout):
                sent.update(url=request.full_url, method=request.get_method(), body=request.data,
                            type=request.get_header('Content-type'), timeout=timeout)
                return io.BytesIO(b'{"ok": true}')

        self.assertEqual(http_json.call(Opener(), 'POST', 'http://api/v1/x', {'a': 1}, timeout=5), {'ok': True})
        self.assertEqual(sent, {'url': 'http://api/v1/x', 'method': 'POST', 'body': b'{"a": 1}',
                                'type': 'application/json', 'timeout': 5})

    def test_the_opener_ignores_proxy_variables(self):
        with patch.dict(os.environ, {'HTTP_PROXY': 'http://127.0.0.1:9', 'http_proxy': 'http://127.0.0.1:9'}):
            opener = http_json.opener()
        # The environment's proxy would install a ProxyHandler with it; an empty one has nothing to open.
        self.assertEqual([h for h in opener.handlers if type(h).__name__ == 'ProxyHandler'], [])

    def test_an_error_answer_names_its_code_or_none(self):
        class Answer(io.BytesIO):
            closed_by_us = False

            def close(self):
                Answer.closed_by_us = True
                super().close()

        for body, code in ((b'{"error": "no_healthy_provider"}', 'no_healthy_provider'), (b'not json', None),
                           (b'[1]', None), (b'', None)):
            with self.subTest(body=body):
                Answer.closed_by_us = False
                self.assertEqual(http_json.error_code(Answer(body)), code)
                self.assertTrue(Answer.closed_by_us)

    def test_an_api_error_asks_to_retry_only_a_503(self):
        busy = http_json.error_response('no_healthy_provider', 503)
        self.assertEqual((busy.status, busy.headers.get('Retry-After')), (503, '5'))
        self.assertEqual(json.loads(busy.body), {'error': 'no_healthy_provider'})
        wrong = http_json.error_response('invalid_request', 400)
        self.assertEqual((wrong.status, wrong.headers.get('Retry-After')), (400, None))


class HTTPJSONSpanTests(unittest.TestCase):
    """A call between our services is a CLIENT span that hands its trace on (D-156)."""

    def setUp(self):
        self.spans = spans()
        self.spans.clear()

    @staticmethod
    def opener(status=200, error=None):
        sent = {}

        class Answer(io.BytesIO):
            def __init__(self):
                super().__init__(b'{"ok": true}')
                self.status = status

        class Opener:
            def open(self, request, timeout):
                sent.update(request.header_items())
                if error is not None:
                    raise error
                return Answer()
        return Opener(), sent

    def test_a_call_is_named_by_its_template_and_carries_the_trace(self):
        opener, sent = self.opener(status=201)
        self.assertEqual(http_json.call(opener, 'DELETE', 'http://pinggy:18886/v1/grants/grant-secret', timeout=5,
                                        template='/v1/grants/{id}'), {'ok': True})
        span, = self.spans.get_finished_spans()
        self.assertEqual((span.name, span.kind), ('DELETE /v1/grants/{id}', SpanKind.CLIENT))
        self.assertEqual(dict(span.attributes), {
            'http.request.method': 'DELETE', 'server.address': 'pinggy', 'server.port': 18886,
            'url.template': '/v1/grants/{id}', 'http.response.status_code': 201})
        # The called service continues this trace.
        self.assertIn(format(span.context.trace_id, '032x'), sent['Traceparent'])

    def test_an_error_answer_marks_the_span_with_its_status(self):
        url = 'http://routes:18889/v1/routes/next'
        opener, _ = self.opener(error=urllib.error.HTTPError(url, 503, 'busy', {}, io.BytesIO(b'{}')))
        with self.assertRaises(urllib.error.HTTPError):
            http_json.call(opener, 'POST', url, {}, timeout=5, template='/v1/routes/next')
        span, = self.spans.get_finished_spans()
        self.assertEqual((span.attributes['http.response.status_code'], span.attributes['error.type']), (503, '503'))
        self.assertEqual(span.status.status_code, StatusCode.ERROR)

    def test_a_call_without_a_template_is_named_by_its_method_only(self):
        opener, _ = self.opener()
        http_json.call(opener, 'GET', 'http://routes:18889/v1/routes/route-secret', timeout=5)
        span, = self.spans.get_finished_spans()
        self.assertEqual(span.name, 'GET')
        self.assertNotIn('route-secret', repr(dict(span.attributes)))


class RetryAfterTests(unittest.TestCase):
    def test_a_delay_or_a_date_is_seconds(self):
        now = 1796600000.0
        self.assertEqual(http_retry.retry_after_seconds('120', now), 120)
        date = 'Sun, 06 Dec 2026 23:35:20 GMT'
        moment = http_retry.retry_after_seconds(date, 0)
        self.assertEqual(http_retry.retry_after_seconds(date, moment - 30), 30)
        self.assertLess(http_retry.retry_after_seconds(date, moment + 10), 0)

    def test_an_unreadable_or_infinite_value_is_none(self):
        for value in ('soon', '', None, 'inf', 'nan', object()):
            with self.subTest(value=value):
                self.assertIsNone(http_retry.retry_after_seconds(value, 0))

    def test_only_a_string_is_read_as_a_date(self):
        # The paid-task runtime's copy read bytes only as a number and a bytes date as 0.
        self.assertEqual(http_retry.retry_after_seconds(b'120', 0), 120)
        self.assertIsNone(http_retry.retry_after_seconds(b'Sun, 06 Dec 2026 23:35:20 GMT', 0))


class EnvTests(unittest.TestCase):
    def test_flags_integers_and_lists(self):
        values = {'A': ' On ', 'B': 'no', 'N': '99', 'L': ' a, ,b '}
        self.assertTrue(env.env_bool(values, 'A', False))
        self.assertFalse(env.env_bool(values, 'B', True))
        self.assertTrue(env.env_bool(values, 'MISSING', True))
        self.assertEqual(env.env_int(values, 'N', 1, 0, 32), 32)
        self.assertEqual(env.env_int(values, 'MISSING', 7, 0, 32), 7)
        self.assertEqual(env.env_list(values, 'L', 'x'), ['a', 'b'])
        self.assertEqual(env.env_list(values, 'MISSING', 'x,y'), ['x', 'y'])

    def test_a_port_is_1_to_65535(self):
        self.assertEqual([env.tcp_port(v) for v in ('1', 65535, '18888')], [1, 65535, 18888])
        self.assertEqual([env.tcp_port(v) for v in ('0', '65536', '-1', 'http', '', ' 1')], [None] * 6)


class JSONLogTests(unittest.TestCase):
    def test_one_line_per_event(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            jsonlog.event('hub', 'listening', api_port=18889)
            jsonlog.emit({'provider': 'tor', 'event': 'é'}, ensure_ascii=False)
            jsonlog.emit({'detail': 'é'})
            jsonlog.event('hub', 'renamed', name='a', component='b')    # field names are free
        self.assertEqual(out.getvalue().splitlines(), [
            '{"hub": "listening", "api_port": 18889}', '{"provider": "tor", "event": "é"}',
            '{"detail": "\\u00e9"}', '{"hub": "renamed", "name": "a", "component": "b"}'])

    def test_an_event_goes_to_logging_too(self):
        """The shared telemetry gets the events through ``logging`` (D-156)."""
        with contextlib.redirect_stdout(io.StringIO()), self.assertLogs('request_gateway.hub', 'INFO') as logs:
            jsonlog.event('hub', 'provider_routes', provider='psiphon', added=2, sizes={'a': 1}, detail=None)
        record, = logs.records
        self.assertEqual(record.getMessage(), 'hub provider_routes')
        self.assertEqual({key: value for key, value in vars(record).items() if key.startswith('gateway.')},
                         {'gateway.hub.provider': 'psiphon', 'gateway.hub.added': 2, 'gateway.hub.sizes': '{"a": 1}'})


class FileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_a_write_replaces_the_whole_file_and_makes_its_folder(self):
        path = self.root / 'a' / 'b.json'
        files.write_atomic(path, 'first')
        files.write_atomic(path, b'second', mode=0o644)
        self.assertEqual(path.read_bytes(), b'second')
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ['b.json'])
        if os.name != 'nt':
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)

    def test_a_failed_write_keeps_the_old_file_and_no_temporary(self):
        path = self.root / 'b.json'
        files.write_atomic(path, 'old')
        with patch('request_gateway.shared.files.os.replace', side_effect=OSError('disk')):
            with self.assertRaises(OSError):
                files.write_atomic(path, 'new')
        self.assertEqual(path.read_text(encoding='utf-8'), 'old')
        self.assertEqual([p.name for p in self.root.iterdir()], ['b.json'])

    def test_a_lock_held_elsewhere_is_none_until_released(self):
        path = self.root / 'slot.lock'
        first = files.try_lock(path)
        self.assertIsNotNone(first)
        self.assertIsNone(files.try_lock(path))
        first.close()
        again = files.try_lock(path)
        self.assertIsNotNone(again)
        again.close()


class DomainTests(unittest.TestCase):
    def test_a_domain_is_compared_in_one_form(self):
        self.assertEqual(domains.normalize(' WWW.Example.COM. '), 'www.example.com')
        self.assertEqual(domains.normalize('bücher.de'), 'xn--bcher-kva.de')
        with self.assertRaises(UnicodeError):
            domains.normalize('a..b')

    def test_a_list_of_names(self):
        self.assertEqual(domains.names(None), ())
        self.assertEqual(domains.names(['Upwork.com.', 'www.upwork.com']), ('upwork.com', 'www.upwork.com'))
        for bad in (['a/b'], ['a:443'], ['*.a'], [' '], ['a'] * 65):
            with self.subTest(bad=bad):
                self.assertIsNone(domains.names(bad))

    def test_a_host_is_under_its_domain_and_its_subdomains_only(self):
        self.assertTrue(domains.under('upwork.com', 'upwork.com'))
        self.assertTrue(domains.under('www.upwork.com', 'upwork.com'))
        self.assertFalse(domains.under('evilupwork.com', 'upwork.com'))
        self.assertTrue(domains.under_any('trends.google.com', ('fiverr.com', 'google.com')))
        self.assertFalse(domains.under_any('google.com', ()))


class AsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_cancelled_caller_waits_for_the_work_to_end(self):
        release, done = asyncio.Event(), asyncio.Event()

        async def paid():
            await release.wait()
            done.set()
            return 'solved'

        caller = asyncio.create_task(aio.complete(paid()))
        await asyncio.sleep(0)
        caller.cancel()
        await asyncio.sleep(0)
        self.assertFalse(caller.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await caller
        self.assertTrue(done.is_set())

    async def test_the_result_comes_back_when_nothing_is_cancelled(self):
        async def work():
            return 7

        self.assertEqual(await aio.complete(work()), 7)

    async def test_sigterm_calls_back_where_the_loop_can(self):
        if os.name == 'nt':
            aio.on_sigterm(lambda: None)  # nothing to register on Windows
            return
        import signal
        called = asyncio.Event()
        aio.on_sigterm(called.set)
        self.addCleanup(asyncio.get_running_loop().remove_signal_handler, signal.SIGTERM)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(called.wait(), 2)


if __name__ == '__main__':
    unittest.main()
