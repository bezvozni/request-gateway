"""Request gateway on fakes: no network, live Hub or paid tasks."""
import asyncio
import base64
from types import SimpleNamespace
import unittest
from urllib.parse import urlsplit

from dataclasses import replace

from aiohttp.test_utils import TestClient, TestServer

from request_gateway.client import SessionClient, SessionError, outcome
from request_gateway.gateway import FIRST_CHECK_WORKERS, IDLE_SECONDS, FetchFailed, Gateway, retry_after
from request_gateway.pool import SOLUTION_SECONDS, SOLVED_IDLE_SECONDS
from request_gateway import server
from request_gateway.server import PORT, build_app, listen_port
from request_gateway.session_manager.sites import SITES, Pacing

from tests.integration.session_manager.test_sessions import (CF_BLOCK, FH_CHALLENGE, FH_PAGE, FH_URL, GOOGLE_SORRY,
                                                             World, service_for)
from tests.support import FIXTURES

HTML = {'content-type': 'text/html; charset=utf-8'}
UPWORK_URL = 'https://www.upwork.com/jobs/~01demo'
PRIVATE_JOB = ('<html><head><title>Upwork</title></head><body><div class="unavailable-reason">'
               '<div class="reason-text"><h4>This job is a private listing.</h4></div></div></body></html>')


def advancing(world):
    """The gateway's nap on the fake clock: waiting moves the world's time on."""
    async def nap(seconds):
        world.now += seconds
    return nap


class Pages:
    """Scripted answers of the fake HTTP GET, in order; records which context fetched."""

    def __init__(self, *answers):
        self.answers, self.calls, self.headers = list(answers), [], []

    def __call__(self, context, url, timeout, headers):
        self.calls.append((id(context), url))
        self.headers.append(headers)
        status, body, headers = self.answers.pop(0) if self.answers else (200, FH_PAGE, HTML)
        return status, url, dict(headers), body.encode() if isinstance(body, str) else body


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.world = World()
        # Pacing has its own tests below; these look at sessions, CAPTCHA and headers.
        unpaced = {name: replace(site, pacing=Pacing()) for name, site in SITES.items()}
        self.service = service_for(self.world, sites=unpaced)
        self.pages = Pages()
        self.gateway = Gateway(self.service, get=self.pages, wall_clock=lambda: self.world.now, wait_seconds=1,
                               nap=advancing(self.world))

    def issued(self):
        return [h for h in self.world.made if not h.borrowed]

    async def test_url_in_text_out_and_the_session_is_reused(self):
        page = await self.gateway.fetch(FH_URL)
        self.assertEqual((page['status'], page['url'], page['solved'], page['replaced']), (200, FH_URL, False, False))
        self.assertIn('freelancehunt', page['text'])
        self.assertEqual(page['route'], 'route-1')
        await self.gateway.fetch(FH_URL)
        self.assertEqual(len(self.issued()), 1)
        self.assertFalse(self.gateway.pool.busy)

    async def test_freelancehunt_api_never_waits_for_a_solve_of_the_home_page(self):
        api = 'https://api.freelancehunt.com/v2/projects?page%5Bsize%5D=50'
        self.pages.answers = [(200, '{"data": []}', {'content-type': 'application/json'})]
        page = await self.gateway.fetch(api)
        self.assertEqual((page['status'], page['text'], page['solved']), (200, '{"data": []}', False))
        site = next(iter(self.service.sessions.values())).site
        self.assertEqual((site.name, site.solvable), ('freelancehunt-api', False))
        self.assertEqual(urlsplit(site.check_url).hostname, 'api.freelancehunt.com')
        # The pages keep the site that solves their challenge.
        for url in (FH_URL, 'https://freelancehunt.com/', 'https://content.freelancehunt.com/file.pdf'):
            with self.subTest(url=url):
                self.assertEqual(self.gateway.site_for(url).name, 'freelancehunt')
        self.assertTrue(self.service.sites['freelancehunt'].solvable)

    async def test_a_challenge_on_the_api_replaces_the_session_and_is_never_solved(self):
        api = 'https://api.freelancehunt.com/v2/projects'
        await self.gateway.fetch(api)
        challenge = {**HTML, 'cf-mitigated': 'challenge'}
        self.pages.answers = [(403, FH_CHALLENGE, challenge), (200, '{"data": []}', HTML)]
        page = await self.gateway.fetch(api)
        self.assertEqual((page['status'], page['solved'], page['replaced']), (200, False, True))

    async def test_captcha_after_clean_work_is_solved_and_the_page_fetched_again(self):
        await self.gateway.fetch(FH_URL)
        self.pages.answers = [(403, FH_CHALLENGE, HTML), (200, FH_PAGE, HTML)]
        self.world.outcomes = ['solved']
        page = await self.gateway.fetch(FH_URL)
        self.assertEqual((page['status'], page['solved'], page['replaced']), (200, True, False))
        self.assertEqual(len(self.issued()), 1)
        # Both requests went through the same session context, where the solution landed.
        self.assertEqual(self.pages.calls[-1][0], self.pages.calls[-2][0])

    async def test_captcha_right_after_issue_is_retried_on_a_replacement(self):
        self.pages.answers = [(403, FH_CHALLENGE, HTML), (200, FH_PAGE, HTML)]
        page = await self.gateway.fetch(FH_URL)
        self.assertEqual((page['status'], page['replaced'], page['route']), (200, True, 'route-2'))
        self.assertEqual(len(self.service.sessions), 1)
        self.assertFalse(self.gateway.pool.busy)

    async def test_key_pins_one_session_and_other_keys_get_their_own(self):
        first = await self.gateway.fetch(FH_URL, key='trends-a')
        again = await self.gateway.fetch(FH_URL, key='trends-a')
        other = await self.gateway.fetch(FH_URL, key='trends-b')
        self.assertEqual(first['route'], again['route'])
        self.assertNotEqual(first['route'], other['route'])
        self.assertEqual(len(self.issued()), 2)

    async def test_a_key_nobody_asks_with_is_let_go_and_its_session_closed(self):
        # A key's requests are its holder's beats.
        await self.gateway.fetch(FH_URL, key='trends-a')
        await self.gateway.fetch(FH_URL, key='trends-b')
        self.world.now += IDLE_SECONDS - 10
        await self.gateway.fetch(FH_URL, key='trends-b')
        self.world.now += 11
        self.assertEqual(await self.gateway.release_idle(), 1)
        self.assertEqual(set(self.gateway.pool.sticky), {'trends-b'})
        self.assertTrue(self.issued()[0].closed)
        self.assertEqual(len(self.service.sessions), 1)
        self.assertFalse(self.gateway.pool.busy)
        await self.gateway.fetch(FH_URL, key='trends-a')   # it comes back: a session of its own again
        self.assertEqual((len(self.issued()), len(self.service.sessions)), (3, 2))

    async def test_a_key_in_use_stays_and_a_busy_session_is_not_closed(self):
        await self.gateway.fetch(FH_URL, key='k')
        self.world.now += IDLE_SECONDS + 1
        self.gateway.pool.key_inflight['k'] = 1                 # a request with it is on its way
        self.assertEqual(await self.gateway.release_idle(), 0)
        self.assertIn('k', self.gateway.pool.sticky)
        del self.gateway.pool.key_inflight['k']
        self.gateway.pool.busy.add(self.gateway.pool.sticky['k'])    # its session serves another request now
        self.assertEqual(await self.gateway.release_idle(), 0)
        self.assertEqual((self.gateway.pool.sticky, len(self.service.sessions)), ({}, 1))

    async def test_trends_linked_requests_share_one_session_by_key(self):
        explore = 'https://trends.google.com/trends/api/explore?req=%7B%7D&hl=en&tz=0'
        widget = 'https://trends.google.com/trends/api/widgetdata/multiline?token=t'
        json_type = {'content-type': 'application/json; charset=utf-8'}
        body = ")]}'\n{}"
        self.pages.answers = [(200, "<html>trends</html>", HTML), (200, body, json_type), (200, body, json_type)]
        await self.gateway.fetch('https://trends.google.com/trends/?geo=US', key='trends-1')
        first = await self.gateway.fetch(explore, key='trends-1')
        second = await self.gateway.fetch(widget, key='trends-1')
        self.assertEqual(first['route'], second['route'])
        self.assertEqual(self.pages.calls[-1][0], self.pages.calls[-2][0])
        self.assertEqual(first['text'], body)

    async def test_google_captcha_replaces_the_trends_session_and_never_solves(self):
        url = 'https://trends.google.com/trends/api/explore?req=%7B%7D'
        await self.gateway.fetch(url, key='trends-1')
        sorry = '<html><form id="captcha-form" action="index"></form></html>'
        self.pages.answers = [(429, sorry, HTML), (200, ")]}'\n{}", {'content-type': 'application/json'})]
        page = await self.gateway.fetch(url, key='trends-1')
        self.assertEqual((page['status'], page['replaced'], page['solved']), (200, True, False))
        # A clean page came first, so only "no solver for this site" replaced it.
        self.assertFalse([handle for handle in self.world.made if handle.borrowed])
        self.assertEqual(len(self.service.sessions), 1)

    async def test_googles_sorry_page_is_never_handed_over_as_a_page(self):
        # It came as a 403 straight on suggestqueries, with no /sorry/ redirect.
        url = 'https://suggestqueries.google.com/complete/search?client=firefox&hl=en&q=x'
        json_type = {'content-type': 'application/json'}
        self.pages.answers = [(403, GOOGLE_SORRY, HTML), (200, '["x",[]]', json_type)]
        page = await self.gateway.fetch(url)
        self.assertEqual((page['status'], page['text'], page['replaced'], page['solved']),
                         (200, '["x",[]]', True, False))
        self.assertNotEqual(page['route'], 'route-1')
        # On every attempt: the URL fails with the block as its reason, never as a page.
        self.pages.answers = [(403, GOOGLE_SORRY, HTML)] * self.gateway.attempts
        with self.assertRaises(FetchFailed) as error:
            await self.gateway.fetch(url)
        self.assertEqual((error.exception.code, error.exception.reason), ('attempts_exhausted', 'blocked'))

    async def test_a_bare_429_of_any_site_is_a_rate_limit_not_a_captcha(self):
        url = 'https://trends.google.com/trends/api/explore?req=%7B%7D'
        self.pages.answers = [(429, 'Too Many Requests', HTML), (200, ")]}'\n{}", {'content-type': 'application/json'})]
        page = await self.gateway.fetch(url, key='trends-1')
        self.assertEqual((page['status'], page['route'], page['solved']), (200, 'route-2', False))
        # The first session rests and stays; a CAPTCHA would have closed it.
        self.assertEqual(len(self.service.sessions), 2)
        self.assertEqual([r['exit'] for r in self.gateway.pacing()['trends']['resting']], ['10.0.0.1'])

    def routes(self, site='freelancehunt'):
        report = self.service.throughput.report()['sites'][site]
        return report['total'], {row['route']: row for row in report['routes']}

    async def test_throughput_counts_answers_time_and_warm_ups_per_route(self):
        def timed(context, url, timeout, headers):
            self.world.now += 0.5
            return self.pages(context, url, timeout, headers)
        self.gateway.get = timed
        self.world.outcomes = ['solved']             # the first warm-up meets a CAPTCHA
        self.pages.answers = [(200, 'a' * 1000, HTML), (404, 'gone', HTML), (429, 'slow', HTML),
                              (200, 'b' * 1000, HTML)]
        for _ in range(3):
            await self.gateway.fetch(FH_URL)
        total, routes = self.routes()
        first, second = routes['route-1'], routes['route-2']
        self.assertEqual((first['requests'], first['ok'], first['client_errors'], first['rate_limited'],
                          first['warmups'], first['warmup_solves'], first['exit_ip'], first['avg_ms']),
                         (3, 1, 1, 1, 1, 1, '10.0.0.1', 500))
        self.assertEqual((second['requests'], second['ok'], second['warmups'], second['warmup_solves'],
                          second['bytes_per_second']), (1, 1, 1, 0, 2000))
        self.assertEqual((total['requests'], total['warmups'], total['warmup_solves'], total['bytes']),
                         (4, 2, 1, 2008))

    async def test_throughput_counts_challenges_solves_failures_and_failed_opens(self):
        self.world.outcomes = ['resource_target_rejected']      # the first route's warm-up fails
        self.pages.answers = [(403, FH_CHALLENGE, HTML), (200, FH_PAGE, HTML),
                              (403, FH_CHALLENGE, HTML), (200, FH_PAGE, HTML)]
        await self.gateway.fetch(FH_URL)        # challenged right after the warm-up: replaced
        self.world.outcomes = ['solved']
        await self.gateway.fetch(FH_URL)        # after clean work: solved on the client's URL

        def broken(context, url, timeout, headers):
            raise ConnectionError('proxy said no')
        self.gateway.get = broken
        with self.assertRaises(FetchFailed):
            await self.gateway.fetch(FH_URL)
        total, routes = self.routes()
        self.assertEqual(routes['route-1']['warmup_failures'], 1)
        replaced, kept = routes['route-2'], routes['route-3']
        self.assertEqual((replaced['challenges'], replaced['challenged_after_warmup'], replaced['warmups']),
                         (1, 1, 1))
        self.assertEqual((kept['requests'], kept['ok'], kept['challenges'], kept['solves'], kept['failed']),
                         (3, 2, 1, 1, 1))
        self.assertEqual((total['challenges'], total['solves'], total['solve_failures'], total['blocks']),
                         (2, 1, 0, 0))

    async def test_a_full_pool_answers_at_once(self):
        # Nothing is waited for but ordinary spacing.
        self.gateway.pool.max_sessions_per_site = 1
        site = self.gateway.site_for(FH_URL)
        host, deadline = 'freelancehunt.com', self.world.now + 120
        taken = await self.gateway.pool.take(site, None, host, deadline)
        started = asyncio.get_running_loop().time()
        with self.assertRaises(FetchFailed) as error:
            await self.gateway.pool.take(site, None, host, deadline)
        self.assertEqual((error.exception.code, error.exception.status), ('pool_busy', 503))
        self.assertLess(asyncio.get_running_loop().time() - started, 0.5)
        await self.gateway.pool.give_back(taken)
        self.assertEqual(await self.gateway.pool.take(site, None, host, deadline), taken)

    async def test_a_busy_key_answers_at_once(self):
        site = self.gateway.site_for(FH_URL)
        host, deadline = 'freelancehunt.com', self.world.now + 120
        taken = await self.gateway.pool.take(site, 'k', host, deadline)
        with self.assertRaises(FetchFailed) as error:
            await self.gateway.pool.take(site, 'k', host, deadline)
        self.assertEqual((error.exception.code, error.exception.status), ('key_busy', 503))
        await self.gateway.pool.give_back(taken)
        self.assertEqual(await self.gateway.pool.take(site, 'k', host, deadline), taken)

    async def test_a_pool_session_nobody_uses_is_closed_and_a_used_one_stays(self):
        # The pool keeps a session only while requests use it.
        await self.gateway.fetch(FH_URL)
        self.world.now += IDLE_SECONDS - 1
        self.assertEqual(await self.gateway.release_idle(), 0)
        await self.gateway.fetch(FH_URL)
        self.world.now += IDLE_SECONDS - 1
        self.assertEqual(await self.gateway.release_idle(), 0)
        self.world.now += 2
        self.assertEqual(await self.gateway.release_idle(), 1)
        self.assertEqual((self.service.sessions, self.issued()[0].closed, len(self.issued())), ({}, True, 1))

    async def test_an_idle_session_with_a_solution_stays_while_the_solution_is_good(self):
        self.world.outcomes = ['solved']
        await self.gateway.fetch(FH_URL)
        self.world.now += SOLVED_IDLE_SECONDS - 1
        self.assertEqual(await self.gateway.release_idle(), 0)
        await self.gateway.fetch(FH_URL)            # the next page pays for no other solve
        self.assertEqual(len(self.issued()), 1)
        self.world.now += SOLVED_IDLE_SECONDS
        self.assertEqual(await self.gateway.release_idle(), 1)

    async def test_an_old_solution_keeps_no_idle_session(self):
        self.world.outcomes = ['solved']
        await self.gateway.fetch(FH_URL)
        for _ in range(3):
            self.world.now += SOLUTION_SECONDS / 3
            await self.gateway.fetch(FH_URL)
        self.world.now += IDLE_SECONDS - 1
        self.assertEqual(await self.gateway.release_idle(), 0)
        self.world.now += 1
        self.assertEqual(await self.gateway.release_idle(), 1)

    async def test_a_solve_in_an_open_session_counts_from_that_solve(self):
        await self.gateway.fetch(FH_URL)
        self.pages.answers = [(403, FH_CHALLENGE, HTML), (200, FH_PAGE, HTML)]
        self.world.outcomes = ['solved']
        self.assertTrue((await self.gateway.fetch(FH_URL))['solved'])
        self.world.now += SOLVED_IDLE_SECONDS - 1
        self.assertEqual(await self.gateway.release_idle(), 0)

    async def test_a_key_let_go_leaves_its_solved_session_to_the_pool(self):
        self.world.outcomes = ['solved']
        keyed = await self.gateway.fetch(FH_URL, key='k')
        self.world.now += IDLE_SECONDS
        self.assertEqual((await self.gateway.release_idle(), self.gateway.pool.sticky), (0, {}))
        self.assertEqual((await self.gateway.fetch(FH_URL))['route'], keyed['route'])

    async def test_keyless_requests_take_neither_a_keys_session_nor_a_clients(self):
        client = await self.service.create('freelancehunt', renewed=True)
        keyed = await self.gateway.fetch(FH_URL, key='k')
        page = await self.gateway.fetch(FH_URL)
        self.assertNotIn(page['route'], (client['route'], keyed['route']))
        self.assertEqual(len(self.issued()), 3)
        # Idle, the client's session is its holder's business, not the pool's.
        self.world.now += IDLE_SECONDS + 1
        await self.gateway.release_idle()
        self.assertEqual(list(self.service.sessions), [client['session_id']])

    async def test_a_session_whose_route_has_no_end_serves_for_ever(self):
        first = await self.gateway.fetch(FH_URL, key='k')
        self.world.now += 7 * 86400
        second = await self.gateway.fetch(FH_URL, key='k')
        self.assertEqual((first['route'], second['route'], len(self.issued())), ('route-1', 'route-1', 1))
        self.assertEqual(await self.service.reap(), 0)

    async def test_a_key_near_the_end_of_its_route_gets_a_new_session_at_once(self):
        # A route with an end of its own (a Tor route's): too little left for a request,
        # the key moves.
        self.world.route_seconds = 900
        await self.gateway.fetch(FH_URL, key='k')
        self.world.now += 800
        await self.gateway.fetch(FH_URL, key='k')
        # The old session closed first, so the new one may be on the same route.
        self.assertEqual([(h.closed, h.route['ends_at']) for h in self.issued()],
                         [(True, 1900.0), (False, 2700.0)])
        self.assertEqual(len(self.service.sessions), 1)

    async def test_no_replacement_ends_with_a_retryable_error(self):
        await self.gateway.fetch(FH_URL)
        self.world.before_route = 'no_healthy_provider'
        self.pages.answers = [(403, CF_BLOCK, HTML)]
        with self.assertRaises(FetchFailed) as error:
            await self.gateway.fetch(FH_URL)
        self.assertEqual((error.exception.code, error.exception.status, error.exception.retryable),
                         ('no_healthy_provider', 503, True))
        # Nothing to fetch with right now: the client waits, the URL is not at fault.
        self.assertEqual((error.exception.outcome, error.exception.reason), ('unavailable', 'blocked'))
        self.assertFalse(self.service.sessions)
        self.assertFalse(self.gateway.pool.busy)

    async def test_any_answer_of_the_site_is_a_page(self):
        self.pages.answers = [(404, '<html>gone</html>', HTML)]
        page = await self.gateway.fetch(FH_URL)
        self.assertEqual((page['outcome'], page['status'], page['replaced']), ('page', 404, False))

    async def test_a_challenge_on_every_attempt_fails_the_url_with_its_reason(self):
        self.pages.answers = [(403, FH_CHALLENGE, HTML)] * self.gateway.attempts
        with self.assertRaises(FetchFailed) as error:
            await self.gateway.fetch(FH_URL)
        failed = error.exception
        self.assertEqual((failed.code, failed.status, failed.outcome, failed.reason, failed.retryable),
                         ('attempts_exhausted', 502, 'failed', 'challenge', True))
        self.assertFalse(self.gateway.pool.busy)

    async def test_binary_comes_back_as_base64_and_is_not_parsed(self):
        self.pages.answers = [(200, b'\x89PNG\r\n', {'content-type': 'image/png'})]
        page = await self.gateway.fetch('https://content.freelancehunt.com/a.png')
        self.assertEqual(base64.b64decode(page['content_base64']), b'\x89PNG\r\n')
        self.assertNotIn('text', page)

    async def test_unknown_site_and_failed_request(self):
        with self.assertRaises(FetchFailed) as error:
            await self.gateway.fetch('https://example.org/')
        self.assertEqual((error.exception.code, error.exception.status, error.exception.outcome),
                         ('unknown_site', 400, 'failed'))

        def broken(context, url, timeout, headers):
            raise ConnectionError('proxy said no')
        self.gateway.get = broken
        with self.assertRaises(FetchFailed) as error:
            await self.gateway.fetch(FH_URL)
        self.assertEqual(error.exception.code, 'request_failed:ConnectionError')
        self.assertFalse(self.gateway.pool.busy)

    async def test_client_headers_reach_the_site_and_a_partial_answer_comes_back(self):
        media = 'https://fiverr-res.cloudinary.com/video/upload/demo.mp4'
        self.pages.answers = [(206, b'chunk', {'content-type': 'video/mp4', 'content-range': 'bytes 0-4/100'})]
        page = await self.gateway.fetch(media, headers={'Range': 'bytes=0-4', 'Accept': '*/*'})
        self.assertEqual((page['status'], page['headers']['content-range']), (206, 'bytes 0-4/100'))
        self.assertEqual(base64.b64decode(page['content_base64']), b'chunk')
        # A range of a compressed body cannot be decoded: the plain body is asked for, as Chrome does.
        self.assertEqual(self.pages.headers, [{'Range': 'bytes=0-4', 'Accept': '*/*',
                                               'Accept-Encoding': 'identity;q=1, *;q=0'}])
        self.assertEqual(self.issued()[0].site.name, 'fiverr')
        self.assertIn('fiverr-res.cloudinary.com', self.issued()[0].domains)
        await self.gateway.fetch(FH_URL)
        self.assertEqual(self.pages.headers[-1], {})    # headers belong to one request only
        await self.gateway.fetch(FH_URL, headers={'range': 'bytes=5-', 'Accept': 'application/json'})
        self.assertEqual(self.pages.headers[-1]['Accept-Encoding'], 'identity;q=1, *;q=0')
        await self.gateway.fetch(FH_URL, headers={'Accept': 'application/json'})
        self.assertEqual(self.pages.headers[-1], {'Accept': 'application/json'})

    async def test_headers_of_the_session_itself_are_refused_before_any_session(self):
        for name in ('Cookie', 'User-Agent', 'sec-ch-ua-platform', 'Proxy-Authorization',
                     'Accept-Encoding', 'Host', 'Connection', 'Transfer-Encoding', 'Content-Length'):
            with self.subTest(name=name), self.assertRaises(FetchFailed) as error:
                await self.gateway.fetch(FH_URL, headers={'Accept': '*/*', name: 'x'})
            self.assertEqual((error.exception.code, error.exception.status, error.exception.retryable),
                             ('header_not_allowed:' + name.lower(), 400, False))
        for headers in (['Range'], {'Range': 1}, {'Range': 'a\r\nCookie: b'}, {'Bad Name': 'x'},
                        {'X-A': 'x' * 4097}, {f'X-{n}': 'x' for n in range(33)}, {'Accept': 'a', 'accept': 'b'},
                        {'': 'x'}):
            with self.subTest(headers=str(headers)[:40]), self.assertRaises(FetchFailed) as error:
                await self.gateway.fetch(FH_URL, headers=headers)
            self.assertEqual((error.exception.code, error.exception.status), ('invalid_headers', 400))
        self.assertFalse(self.world.made)
        self.assertFalse(self.pages.calls)

    def test_curl_request_carries_the_client_headers(self):
        sent = []

        class Context:
            def get(self, url, **options):
                sent.append(options)
                return SimpleNamespace(content=b'', status_code=206, url=url, headers={'content-range': 'bytes 0-0/1'})

        self.assertEqual(self.gateway._curl_get(Context(), FH_URL, 9, {'Range': 'bytes=0-0'})[0], 206)
        self.gateway._curl_get(Context(), FH_URL, 9, {})
        self.assertEqual([options['headers'] for options in sent], [{'Range': 'bytes=0-0'}, None])
        self.assertTrue(all(options['allow_redirects'] and options['timeout'] == 9 for options in sent))


class GatewayPacingTests(unittest.IsolatedAsyncioTestCase):
    """Spacing and rests per site and IP, on the fake clock."""

    def setUp(self):
        self.world = World()
        self.service = service_for(self.world)
        self.pages, self.sent = Pages(), []
        self.gateway = Gateway(self.service, get=self.get, wall_clock=lambda: self.world.now,
                               wait_seconds=120, nap=advancing(self.world))

    def get(self, context, url, timeout, headers):
        self.sent.append((self.world.now, context['user_agent'] and id(context), url))
        return self.pages(context, url, timeout, headers)

    def issued(self):
        return [h for h in self.world.made if not h.borrowed]

    def resting(self, site='upwork'):
        return [(r['exit'], r['host'], r['seconds'], r['refusals']) for r in self.gateway.pacing()[site]['resting']]

    async def test_the_warm_up_counts_in_the_spacing_of_its_ip(self):
        # Opening a session sent the site's check page from this IP.
        await self.gateway.fetch(UPWORK_URL)
        self.assertEqual(self.sent[0][0], 1000.0 + 15)

    async def test_one_client_keeps_one_session_and_waits_out_the_ip_spacing(self):
        for _ in range(3):
            await self.gateway.fetch(UPWORK_URL)
        self.assertEqual(len(self.issued()), 1)
        times = [sent[0] for sent in self.sent]
        self.assertEqual([later - earlier for earlier, later in zip(times, times[1:])], [15, 15])

    async def test_waiting_requests_grow_the_pool_and_keep_the_site_spacing(self):
        import asyncio
        # When pacing lets a request go: the GET itself runs in a thread, where
        # the shared fake clock may already have moved on for the other requests.
        pace, slots = self.gateway._pace, []

        async def paced(*args):
            await pace(*args)
            slots.append(self.world.now)
        self.gateway._pace = paced
        pages = await asyncio.gather(*(self.gateway.fetch(UPWORK_URL) for _ in range(3)))
        self.assertEqual(len({page['route'] for page in pages}), 3)
        self.assertEqual(len(self.issued()), 3)
        times = sorted(slots)
        self.assertTrue(all(later - earlier >= 1 for earlier, later in zip(times, times[1:])), times)

    async def test_a_request_opening_its_own_session_does_not_take_a_spaced_one_from_the_next(self):
        # Opening may take minutes with a paid solve: meanwhile the next request waits out the
        # spacing of the session that is there and pays for no other.
        first = await self.gateway.fetch(UPWORK_URL)
        create, opening, solved = self.service.create, asyncio.Event(), asyncio.Event()
        asked = []

        async def slow(*args, **kwargs):
            asked.append(args)
            opening.set()
            await solved.wait()
            return await create(*args, **kwargs)
        self.service.create = slow
        self.gateway.pool.busy.update(self.service.sessions)     # serves another request now
        other = asyncio.create_task(self.gateway.fetch(UPWORK_URL))
        await asyncio.wait_for(opening.wait(), 5)
        self.gateway.pool.busy.clear()
        page = await asyncio.wait_for(self.gateway.fetch(UPWORK_URL), 5)
        self.assertEqual((page['route'], len(asked)), (first['route'], 1))
        solved.set()
        page = await asyncio.wait_for(other, 5)
        self.assertNotEqual(page['route'], first['route'])
        self.assertEqual(self.gateway.pool.waiting['upwork'], 0)

    async def test_a_429_rests_the_ip_and_the_request_goes_on_from_another(self):
        self.pages.answers = [(429, 'Too many requests', {**HTML, 'Retry-After': '300'})]
        page = await self.gateway.fetch(UPWORK_URL)
        # The client gets the page, not the 429.
        self.assertEqual((page['outcome'], page['status'], page['route'], page['replaced']),
                         ('page', 200, 'route-2', True))
        # The new IP waits only the spacing after its own warm-up, not the rest.
        self.assertEqual(self.sent[1][0], self.sent[0][0] + 15)
        self.assertEqual(self.resting(), [('10.0.0.1', 'www.upwork.com', 285, 1)])
        self.assertIn(('upwork', 'route-1'), self.service.burned)     # new sessions avoid the route
        page = await self.gateway.fetch(UPWORK_URL)
        self.assertEqual((page['status'], page['route'], page['replaced']), (200, 'route-2', False))

    async def test_a_resting_ip_serves_no_other_key(self):
        # A rest longer than ordinary spacing: the key moves.
        self.pages.answers = [(429, 'slow down', {**HTML, 'Retry-After': '600'})]
        first = await self.gateway.fetch(UPWORK_URL, key='worker-a')
        second = await self.gateway.fetch(UPWORK_URL, key='worker-b')
        self.assertEqual((first['route'], second['route']), ('route-2', 'route-3'))
        resting = next(h for h in self.issued() if h.route['id'] == 'route-1')
        self.assertEqual([sent for sent in self.sent if sent[1] == id(resting.context)], self.sent[:1])

    async def test_429_everywhere_tells_every_client_the_same_time_to_come_back(self):
        self.pages.answers = [(429, 'slow down', {**HTML, 'Retry-After': '600'})] * self.gateway.attempts
        with self.assertRaises(FetchFailed) as error:
            await self.gateway.fetch(UPWORK_URL, key='worker-a')
        limited = error.exception
        # Three IPs tried 15 s apart (each after its warm-up); the first rests 600 s from its 429.
        self.assertEqual((limited.code, limited.status, limited.outcome, limited.reason, limited.retry_after),
                         ('rate_limited', 503, 'unavailable', 'rate_limited', 570))
        self.assertFalse(self.gateway.pool.busy)
        self.world.before_route = 'no_healthy_provider'     # and the Hub has no other route now
        with self.assertRaises(FetchFailed) as error:
            await self.gateway.fetch(UPWORK_URL, key='worker-b')
        self.assertEqual((error.exception.code, error.exception.outcome, error.exception.retry_after),
                         ('no_healthy_provider', 'unavailable', 570))

    async def test_refusals_double_up_to_the_cap_and_an_answer_below_400_resets(self):
        site = self.gateway.site_for(UPWORK_URL)
        session = SimpleNamespace(id='s', route_id='route-9', handle=SimpleNamespace(
            route={'id': 'route-9', 'exit_ip': '10.0.0.9'}))
        key = ('upwork', '10.0.0.9', 'www.upwork.com')
        rests = []
        for _ in range(6):
            self.gateway._after(site, session, 'www.upwork.com', 429, HTML)
            rests.append(self.gateway.pacer.rest[key] - self.world.now)
            self.world.now += 2000
        self.assertEqual(rests, [120, 240, 480, 960, 1800, 1800])
        self.gateway._after(site, session, 'www.upwork.com', 200, HTML)
        self.gateway._after(site, session, 'www.upwork.com', 429, HTML)
        self.assertEqual(self.gateway.pacer.rest[key] - self.world.now, 120)
        # Any other status is the site's answer, not a refusal: no rest.
        self.world.now += 2000
        for status in (401, 403, 404, 500):
            self.gateway._after(site, session, 'www.upwork.com', status, HTML)
        self.assertNotIn(key, self.gateway.pacer.rest)
        # A refusal on one host does not rest the IP for the site's other hosts.
        self.gateway._after(site, session, 'www.upwork.com', 429, HTML)
        self.assertNotIn(('upwork', '10.0.0.9', 'api.upwork.com'), self.gateway.pacer.rest)

    async def test_freelancehunt_rests_an_ip_for_thirty_minutes_after_one_429(self):
        site = self.gateway.site_for(FH_URL)
        session = SimpleNamespace(id='s', route_id='route-9', handle=SimpleNamespace(
            route={'id': 'route-9', 'exit_ip': '10.0.0.9'}))
        self.gateway._after(site, session, 'freelancehunt.com', 429, HTML)
        self.assertEqual(self.gateway.pacer.rest[('freelancehunt', '10.0.0.9', 'freelancehunt.com')]
                         - self.world.now, 1800)
        self.gateway.pacer.rest.clear(), self.gateway.pacer.refusals.clear()
        for status in (401, 403, 404, 500):
            self.gateway._after(site, session, 'freelancehunt.com', status, HTML)
        self.assertEqual(self.gateway.pacer.rest, {})

    async def test_a_bare_403_goes_to_the_client_and_rests_nothing(self):
        # Upwork's private job is one such answer; the gateway does not read it.
        self.pages.answers = [(403, PRIVATE_JOB, HTML)]
        page = await self.gateway.fetch(UPWORK_URL)
        self.assertEqual((page['status'], page['text'], page['replaced']), (403, PRIVATE_JOB, False))
        self.assertEqual(self.resting(), [])
        self.assertFalse(self.service.burned)

    async def test_upworks_ip_block_replaces_the_session_and_burns_the_route(self):
        # Upwork refuses the exit IP itself; another route may be let in.
        blocked = (FIXTURES / 'upwork-blocked-synthetic.html').read_text(encoding='utf-8')
        self.pages.answers = [(403, blocked, HTML), (200, '<html>job</html>', HTML)]
        page = await self.gateway.fetch(UPWORK_URL)
        self.assertEqual((page['status'], page['replaced']), (200, True))
        self.assertTrue(self.service.burned)

    async def test_a_pool_full_of_resting_sessions_makes_room(self):
        self.gateway.pool.max_sessions_per_site = 2
        self.pages.answers = [(429, 'slow down', HTML), (429, 'slow down', HTML), (200, FH_PAGE, HTML)]
        for _ in range(3):
            await self.gateway.fetch(UPWORK_URL)
        self.assertEqual([page[1] for page in [(None, h.route['id']) for h in self.issued()]],
                         ['route-1', 'route-2', 'route-3'])
        self.assertLessEqual(len([s for s in self.service.sessions.values() if s.site.name == 'upwork']), 2)

    async def test_a_key_moves_to_another_session_when_its_ip_rests_past_the_request(self):
        self.pages.answers = [(429, 'slow down', {**HTML, 'Retry-After': '600'})]
        first = await self.gateway.fetch(UPWORK_URL, key='flow')
        second = await self.gateway.fetch(UPWORK_URL, key='flow')
        self.assertEqual((first['route'], first['replaced'], second['route'], second['replaced']),
                         ('route-2', True, 'route-2', False))

    async def test_a_key_does_not_wait_out_a_refusal_rest(self):
        # Only ordinary spacing is waited for: the key goes on from another IP at once.
        self.gateway.wait_seconds = 300
        self.pages.answers = [(429, 'slow down', HTML)]
        page = await self.gateway.fetch(UPWORK_URL, key='flow')
        self.assertEqual((page['status'], page['route'], page['replaced']), (200, 'route-2', True))
        self.assertEqual(self.sent[1][0] - self.sent[0][0], 15)

    async def test_a_rest_past_the_wait_says_when_to_come_back(self):
        site = self.gateway.site_for(UPWORK_URL)
        session = self.service.sessions[(await self.service.create('upwork'))['session_id']]
        self.gateway._after(site, session, 'www.upwork.com', 429, {**HTML, 'Retry-After': '600'})
        with self.assertRaises(FetchFailed) as error:
            await self.gateway._pace(site, session.id, 'www.upwork.com', self.world.now + 120)
        self.assertEqual((error.exception.code, error.exception.outcome, error.exception.retry_after),
                         ('route_resting', 'unavailable', 600))

    def test_retry_after_reads_delays_and_dates(self):
        now = 1796600000.0     # 2026-12-06T23:33:20Z
        self.assertEqual(retry_after({'Retry-After': '120'}, now, 3600), 120)
        self.assertEqual(retry_after({'retry-after': 'Sun, 06 Dec 2026 23:35:20 GMT'}, now, 3600), 120)
        self.assertEqual(retry_after({'Retry-After': '99999'}, now, 3600), 3600)
        for value in ('-5', 'soon', 'nan', 'inf', 'Sun, 06 Dec 2026 23:00:00 GMT'):
            self.assertEqual(retry_after({'Retry-After': value}, now, 3600), 0, value)
        self.assertEqual(retry_after({}, now, 3600), 0)


class GatewayServerTests(unittest.IsolatedAsyncioTestCase):
    """Clients reach pages and sessions only through the gateway's local HTTP API (D-126)."""

    async def asyncSetUp(self):
        self.world = World()
        service = service_for(self.world)
        self.pages = Pages()
        self.gateway = Gateway(service, get=self.pages, wall_clock=lambda: self.world.now,
                               nap=advancing(self.world))
        self.client = TestClient(TestServer(build_app(service, self.gateway)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_fetch_endpoint(self):
        response = await self.client.get('/v1/fetch', params={'url': FH_URL})
        page = await response.json()
        self.assertEqual((response.status, page['status'], page['outcome']), (200, 200, 'page'))
        self.assertNotIn('secret', repr(page))
        response = await self.client.get('/v1/fetch', params={'url': 'https://example.org/'})
        self.assertEqual((response.status, await response.json()),
                         (400, {'error': 'unknown_site', 'retryable': False, 'outcome': 'failed'}))
        self.assertEqual((await self.client.get('/v1/fetch')).status, 400)

    async def test_an_error_says_its_outcome_and_reason(self):
        await self.client.get('/v1/fetch', params={'url': FH_URL})
        self.world.before_route = 'no_healthy_provider'
        self.pages.answers = [(403, CF_BLOCK, HTML)]
        response = await self.client.get('/v1/fetch', params={'url': FH_URL})
        self.assertEqual((response.status, await response.json()),
                         (503, {'error': 'no_healthy_provider', 'retryable': True,
                                'outcome': 'unavailable', 'reason': 'blocked'}))

    async def test_throughput_endpoint(self):
        await self.client.get('/v1/fetch', params={'url': FH_URL})
        response = await self.client.get('/v1/throughput')
        report = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual((report['since'], report['sites']['freelancehunt']['total']['requests'],
                          report['sites']['freelancehunt']['routes'][0]['route']), (1000.0, 1, 'route-1'))
        self.assertEqual(report['first_checks'], {'pending': 0, 'workers': FIRST_CHECK_WORKERS, 'sites': {}})

    async def test_a_draining_gateway_checks_no_new_route(self):
        self.assertEqual((await self.client.post('/v1/shutdown')).status, 202)
        self.assertTrue(self.gateway.draining)

    async def test_the_reaper_looks_for_new_routes(self):
        from unittest.mock import patch
        looked, stop = [], asyncio.Event()
        self.gateway.check_new_routes = lambda: looked.append(1)
        with patch.object(server, 'REAP_SECONDS', 0.01):
            reaper = asyncio.create_task(server._reaper(self.gateway.service, stop, self.gateway))
            for _ in range(500):
                if looked:
                    break
                await asyncio.sleep(0.01)
            stop.set()
            await reaper
        self.assertTrue(looked)

    async def test_pacing_endpoint(self):
        response = await self.client.get('/v1/pacing')
        sites = (await response.json())['sites']
        self.assertEqual(response.status, 200)
        self.assertEqual((sites['upwork']['per_ip_seconds'], sites['upwork']['site_seconds'],
                          sites['upwork']['penalty_max_seconds']), (15, 1, 1800))
        self.assertEqual(sites['freelancehunt']['resting'], [])

    async def test_fetch_with_headers_endpoint(self):
        response = await self.client.post('/v1/fetch', json={'url': FH_URL, 'headers': {'Accept': 'application/json'}})
        self.assertEqual((response.status, (await response.json())['status']), (200, 200))
        response = await self.client.post('/v1/fetch', json={'url': FH_URL, 'headers': {'Cookie': 'a=b'}})
        self.assertEqual((response.status, await response.json()),
                         (400, {'error': 'header_not_allowed:cookie', 'retryable': False, 'outcome': 'failed'}))
        for payload in ({'headers': {}}, {'url': 7}, {'url': FH_URL, 'key': 5}):
            response = await self.client.post('/v1/fetch', json=payload)
            self.assertEqual((response.status, (await response.json())['error']), (400, 'invalid_request'))
        response = await self.client.post('/v1/fetch', data=b'not json')
        self.assertEqual((response.status, (await response.json())['error']), (400, 'invalid_json'))


    async def test_health_reports_version_and_shutdown_drains_before_stopping(self):
        import asyncio
        import os
        import threading
        from unittest.mock import patch
        release = threading.Event()
        pages = Pages()

        def slow(context, url, timeout, headers):
            release.wait(5)
            return pages(context, url, timeout, headers)

        service = service_for(self.world)
        client = TestClient(TestServer(build_app(service, Gateway(
            service, get=slow, wall_clock=lambda: self.world.now, nap=advancing(self.world)))))
        await client.start_server()
        try:
            stop = client.server.app['stop']
            with patch.dict(os.environ, {'REQUEST_GATEWAY_VERSION': 'abc1234'}):
                health = await (await client.get('/v1/health')).json()
            self.assertEqual((health['version'], health['draining']), ('abc1234', False))
            running = asyncio.create_task(client.get('/v1/fetch', params={'url': FH_URL}))
            while not self.world.made:
                await asyncio.sleep(0.01)
            self.assertNotIn('X-Gateway-Draining', (await client.get('/v1/health')).headers)
            response = await client.post('/v1/shutdown')
            self.assertEqual(response.status, 202)
            self.assertNotIn('X-Gateway-Draining', response.headers)
            refused = await client.get('/v1/fetch', params={'url': FH_URL})
            self.assertEqual((refused.status, await refused.json()),
                             (503, {'error': 'shutting_down', 'retryable': True, 'outcome': 'unavailable'}))
            # The edge sends what a draining gateway refused to another one.
            self.assertEqual(refused.headers['X-Gateway-Draining'], '1')
            answer = await client.get('/v1/health')
            health = await answer.json()
            self.assertEqual((health['version'], health['draining'], health['ok']), ('dev', True, False))
            self.assertEqual(answer.headers['X-Gateway-Draining'], '1')
            await asyncio.sleep(0.05)
            self.assertFalse(stop.is_set())       # the request in progress is still served
            release.set()
            finished = await running
            self.assertEqual(finished.status, 200)
            # Work begun before the drain is answered as usual: never sent again.
            self.assertNotIn('X-Gateway-Draining', finished.headers)
            await asyncio.wait_for(stop.wait(), 2)
        finally:
            release.set()
            await client.close()

class ClientFetchTests(unittest.TestCase):
    """The one-file SDK asks the gateway's HTTP API for pages (D-126)."""

    def test_binary_content_is_decoded(self):
        client = SessionClient()
        client.call = lambda method, path, payload=None: {
            'status': 200, 'url': 'u', 'content_base64': base64.b64encode(b'bytes').decode(), 'path': path}
        page = client.fetch('https://content.freelancehunt.com/a b.png', key='k')
        self.assertEqual(page['content'], b'bytes')
        self.assertIn('url=https%3A%2F%2Fcontent.freelancehunt.com%2Fa+b.png', page['path'])
        self.assertIn('key=k', page['path'])

    def test_headers_go_in_a_post(self):
        client, sent = SessionClient(), []
        client.call = lambda method, path, payload=None: sent.append((method, path, payload)) or {
            'status': 206, 'url': 'u', 'content_base64': base64.b64encode(b'part').decode()}
        page = client.fetch('https://fiverr-res.cloudinary.com/v.mp4', key='k', headers={'Range': 'bytes=0-3'})
        self.assertEqual((page['status'], page['content']), (206, b'part'))
        self.assertEqual(sent, [('POST', '/v1/fetch', {'url': 'https://fiverr-res.cloudinary.com/v.mp4',
                                                       'headers': {'Range': 'bytes=0-3'}, 'key': 'k'})])


    def test_an_error_answer_becomes_a_session_error_with_its_labels(self):
        import io
        import json
        import urllib.error
        client = SessionClient(api_url='http://gateway.invalid')

        def answer(status, body):
            def open_(request, timeout):
                raise urllib.error.HTTPError(request.full_url, status, 'error', {}, io.BytesIO(body))
            client.opener = SimpleNamespace(open=open_)

        answer(503, json.dumps({'error': 'no_healthy_provider', 'retryable': True, 'outcome': 'unavailable',
                                'reason': 'blocked', 'retry_after': 42}).encode())
        with self.assertRaises(SessionError) as error:
            client.fetch(FH_URL)
        failed = error.exception
        self.assertEqual((failed.status, failed.code, failed.retryable, failed.outcome, failed.reason,
                          failed.retry_after, outcome(failed)),
                         (503, 'no_healthy_provider', True, 'unavailable', 'blocked', 42, 'unavailable'))
        # An older gateway without the labels: the status still decides.
        answer(502, json.dumps({'error': 'attempts_exhausted', 'retryable': True}).encode())
        with self.assertRaises(SessionError) as error:
            client.fetch(FH_URL)
        self.assertEqual((error.exception.outcome, error.exception.reason), ('failed', None))
        answer(503, b'<html>proxy</html>')
        with self.assertRaises(SessionError) as error:
            client.fetch(FH_URL)
        self.assertEqual((error.exception.code, outcome(error.exception)), ('http_error', 'unavailable'))

    def test_a_gateway_that_does_not_answer_is_unavailable(self):
        import urllib.error
        self.assertEqual(outcome(urllib.error.URLError(ConnectionRefusedError())), 'unavailable')
        self.assertEqual(outcome(TimeoutError()), 'unavailable')
        self.assertEqual(outcome(ValueError('bad url')), 'failed')


class ListenPortTests(unittest.TestCase):
    def test_port_comes_from_argument_then_environment_then_default(self):
        from unittest.mock import patch
        import os
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('REQUEST_GATEWAY_PORT', None)
            self.assertEqual(listen_port(), PORT)
            self.assertEqual(PORT, 18890)
        with patch.dict(os.environ, {'REQUEST_GATEWAY_PORT': ' 28890 '}):
            self.assertEqual(listen_port(), 28890)
            self.assertEqual(listen_port(18891), 18891)
        with patch.dict(os.environ, {'REQUEST_GATEWAY_PORT': ''}):
            self.assertEqual(listen_port(), PORT)

    def test_invalid_port_names_the_variable(self):
        from unittest.mock import patch
        import os
        for value in ('abc', '0', '65536', '-1', '18890.5'):
            with self.subTest(value=value), patch.dict(os.environ, {'REQUEST_GATEWAY_PORT': value}):
                with self.assertRaisesRegex(ValueError, 'REQUEST_GATEWAY_PORT'):
                    listen_port()


class ServeWiringTests(unittest.TestCase):
    def test_the_gateway_gives_the_session_manager_the_pinggy_client(self):
        # Neither the session manager nor the human emulator imports pinggy; the gateway does.
        from unittest.mock import Mock, patch
        from problem_solvers.pinggy.client import PinggyClient
        made = Mock(side_effect=RuntimeError('fixture stop'))
        with patch.object(server, 'SessionService', made), self.assertRaisesRegex(RuntimeError, '^fixture stop$'):
            asyncio.run(server.serve(port=1))
        self.assertIsInstance(made.call_args.kwargs['grants'], PinggyClient)


class FirstCheckTests(unittest.IsolatedAsyncioTestCase):
    """A new route's first check on each site it serves (D-142), on the fake clock."""

    def setUp(self):
        self.world = World()
        self.service = service_for(self.world)
        self.sent = []
        self.gateway = Gateway(self.service, get=self.get, wall_clock=lambda: self.world.now,
                               wait_seconds=120, nap=advancing(self.world))
        self.opened = []
        open_on = self.service.open_on

        async def recorded(site_name, route):
            self.opened.append((self.world.now, site_name, route['id']))
            return await open_on(site_name, route)
        self.service.open_on = recorded
        self.world.routes['route-9'] = '10.0.0.9'
        self.new = self.world.route_view('route-9')
        # Clients are asking every site for pages, unless a test says otherwise.
        self.gateway.asking = dict.fromkeys(SITES, 1)

    def get(self, context, url, timeout, headers):
        self.sent.append((self.world.now, url))
        return 200, url, dict(HTML), FH_PAGE.encode()

    def due(self, *pairs):
        self.service.first_checks_due = lambda: list(pairs)

    async def checked(self):
        return await asyncio.gather(*self.gateway.first_checks.values())

    async def test_a_new_route_opens_on_each_site_and_a_request_takes_its_session(self):
        self.due(*((site, self.new) for site in self.service.sites.values()))
        self.assertEqual(self.gateway.check_new_routes(), len(SITES))
        self.assertEqual(self.gateway.check_new_routes(), 0)       # already on their way
        sessions = [self.service.sessions[session_id] for session_id in await self.checked()]
        self.assertEqual({(s.site.name, s.route_id, s.heartbeat_seconds) for s in sessions},
                         {(name, 'route-9', None) for name in SITES})
        self.assertEqual(self.gateway.first_check_report(),
                         {'pending': 0, 'workers': FIRST_CHECK_WORKERS,
                          'sites': {name: {'opened': 1, 'failed': 0, 'skipped': 0} for name in SITES}})
        made = len(self.world.made)
        page = await self.gateway.fetch(FH_URL)
        self.assertEqual((page['route'], len(self.world.made)), ('route-9', made))

    async def test_checks_keep_the_sites_spacing_and_count_in_the_ips(self):
        upwork = self.service.sites['upwork']
        self.world.routes['route-10'] = '10.0.0.10'
        self.due((upwork, self.new), (upwork, self.world.route_view('route-10')))
        self.gateway.check_new_routes()
        await self.checked()
        first, second = (at for at, _, _ in self.opened)
        self.assertEqual(second - first, upwork.pacing.site_seconds)
        # The check page was a request from the route's IP: the next one waits its spacing.
        await self.gateway.fetch(UPWORK_URL)
        self.assertEqual(self.sent[0][0], first + upwork.pacing.per_ip_seconds)

    async def test_a_failed_check_keeps_the_route_out_of_the_site(self):
        upwork = self.service.sites['upwork']
        self.world.outcomes = ['resource_target_rejected']
        self.assertEqual(await self.gateway.first_check(upwork, self.new), 'resource_target_rejected')
        self.assertEqual(self.gateway.first_check_report()['sites']['upwork'],
                         {'opened': 0, 'failed': 1, 'skipped': 0})
        await self.gateway.fetch(UPWORK_URL)
        self.assertIn('route-9', self.world.asked[-1])
        self.assertEqual(await self.gateway.first_check(upwork, self.new), 'route_taken')
        self.assertEqual(self.gateway.first_check_report()['sites']['upwork']['skipped'], 1)

    async def test_a_site_nobody_asks_for_pages_is_not_opened(self):
        # A stopped collector's site paid for solves whose sessions the pool closed unused.
        self.gateway.asking = {}
        everywhere = [(site, self.new) for site in self.service.sites.values()]
        self.due(*everywhere)
        self.gateway.check_new_routes()
        self.assertEqual(set(await self.checked()), {'site_not_in_use'})
        self.assertEqual((self.opened, self.world.made), ([], []))
        self.assertEqual(self.gateway.first_check_report()['sites']['freelancehunt'],
                         {'opened': 0, 'failed': 0, 'skipped': 1})
        # A site is in use while a page is asked for and IDLE_SECONDS after, whatever came of it.
        upwork = self.service.sites['upwork']
        seen, get = [], self.gateway.get

        def asked(*args):
            seen.append((self.gateway.in_use(upwork), dict(self.gateway.asking)))
            return get(*args)
        self.gateway.get = asked
        await self.gateway.fetch(UPWORK_URL)
        self.assertEqual((seen, self.gateway.asking), ([(True, {'upwork': 1})], {}))
        self.gateway.check_new_routes()
        await self.checked()
        self.assertEqual([(site, route) for _, site, route in self.opened], [('upwork', 'route-9')])
        self.world.now += IDLE_SECONDS
        self.assertFalse(self.gateway.in_use(upwork))

    async def test_no_first_check_while_the_pool_is_full_of_solved_sessions(self):
        freelancehunt = self.service.sites['freelancehunt']
        self.gateway.pool.max_sessions_per_site = 1
        self.world.outcomes = ['solved']
        await self.gateway.fetch(FH_URL)
        self.due((freelancehunt, self.new))
        self.gateway.check_new_routes()
        self.assertEqual(await self.checked(), ['pool_stocked'])
        self.assertEqual(self.opened, [])
        self.world.now += SOLUTION_SECONDS          # the solution is old: the check is made again
        self.gateway.check_new_routes()
        await self.checked()
        self.assertEqual([site for _, site, _ in self.opened], ['freelancehunt'])

    async def test_a_draining_gateway_starts_none_and_drops_those_waiting(self):
        self.due(*((site, self.new) for site in self.service.sites.values()))
        self.gateway.draining = True
        self.assertEqual(self.gateway.check_new_routes(), 0)
        self.gateway.draining = False
        self.gateway.check_new_routes()
        self.gateway.draining = True               # the drain began while they waited their turn
        self.assertEqual(set(await self.checked()), {'draining'})
        self.assertEqual(self.opened, [])


if __name__ == '__main__':
    unittest.main()
