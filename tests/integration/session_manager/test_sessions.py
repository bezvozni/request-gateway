"""Session service on fakes: no network, live Hub or paid tasks."""
import asyncio
import threading
import time
from types import SimpleNamespace
import unittest

from aiohttp.test_utils import TestClient, TestServer

from request_gateway.session_manager.resource_session import ResourceSessionError
from request_gateway.human_emulator.errors import SolverError, SolverUnsettled
from request_gateway.session_manager import policy
from request_gateway.client import Session, SessionClient
from request_gateway.session_manager.handle import ResourceHandle
from request_gateway.server import DRAINING_HEADER, build_app
from request_gateway.session_manager.service import (ROUTES_SECONDS, SESSION_HEARTBEAT_SECONDS,
                                                     SessionService, SessionUnavailable)
from request_gateway.session_manager.sites import SITES, Site, SiteAdapter, classify, within
from request_gateway.session_manager.telemetry import SessionTelemetry

from tests.support import FIXTURES
from tests.support.telemetry import key, meter, points, spans
from tests.unit.session_manager.test_resource_session import FakeAdapter, FakeHub, refusal

FH = SITES['freelancehunt']
FH_URL = 'https://freelancehunt.com/project/demo/1.html'
FH_CHALLENGE = ('<!DOCTYPE html><html><head><title>Just a moment...</title></head><body><script>'
                "window._cf_chl_opt={};a.src='/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1'"
                '</script></body></html>')
FH_PAGE = ('<!DOCTYPE html><html><head><title>Freelancehunt</title></head><body>freelancehunt<script>'
           "var u='/cdn-cgi/challenge-platform/scripts/jsd/main.js'</script></body></html>")
CF_BLOCK = ('<!DOCTYPE html><html><head><title>Attention Required! | Cloudflare</title></head><body>'
            '<div id="cf-error-details"><h1>Sorry, you have been blocked</h1></div></body></html>')
GOOGLE_SORRY = (FIXTURES / 'google-unusual-traffic-synthetic.html').read_text(encoding='utf-8')


class World:
    """The route provider, clock and scripted outcomes shared by the fake handles."""

    def __init__(self):
        self.now = 1000.0
        # Listed routes and their exit IPs, lowest ping first.
        self.routes = {f'route-{n}': f'10.0.0.{n}' for n in range(1, 9)}
        # Popped per open(): 'ok', 'solved', a ResourceSessionError code, or
        # 'solver:<code>[:<vendor error>]' / 'unsettled:<code>' for a solver failure.
        self.outcomes = []
        self.before_route = None  # the provider's refusal code: no route is given
        self.made = []
        self.asked = []           # the exclusions of each ``next``
        self.ready = True
        self.unreadable = False
        # A VPN route has no fixed end; a number gives one (a Tor route's).
        self.route_seconds = None

    def route_view(self, name):
        return {'id': name, 'service': 'fixture', 'exit_ip': self.routes[name], 'latency_ms': 10,
                'ends_at': None if self.route_seconds is None else self.now + self.route_seconds,
                'proxy_url': f'http://{name}@127.0.0.1:18888'}

    def next(self, *, exclude=(), domains=(), source=None):
        self.asked.append(tuple(exclude))
        if self.before_route:
            raise refusal(self.before_route)
        for name, address in self.routes.items():
            if name not in exclude and address not in exclude:
                return self.route_view(name)
        raise refusal('no_healthy_provider')

    def listing(self):
        if self.unreadable:
            raise ConnectionError('fixture')
        return {'ready': self.ready, 'routes': [self.route_view(name) for name in self.routes]}


class FakeHandle:
    def __init__(self, world, site, url, *, hub, domains, ttl_seconds, route, grants=None, context=None,
                 service='auto'):
        self.world, self.site, self.url, self.domains = world, site, url, domains
        self.service, self.opened, self.grants = service, 0, grants
        # A resolve borrows the session's own route and context.
        self.borrowed = context is not None
        self.route, self.context, self.closed, self.solved = route, context, False, False
        self.solve_report = None   # as ResourceHandle's: the solve, if one was made
        world.made.append(self)

    async def open(self):
        world = self.world
        self.opened += 1
        if self.route is None:
            raise ResourceSessionError('resource_route_invalid')
        if not self.borrowed:
            self.context = {'cookies': [{'name': 'site', 'value': 'v1', 'domain': '.example', 'path': '/'}],
                            'user_agent': 'Provider UA'}
        outcome = world.outcomes.pop(0) if world.outcomes else 'ok'
        if outcome == 'solved':
            self.solved = True
            self.solve_report = {'service': 'fixture_solver', 'kind': 'cloudflare', 'seconds': 2.0,
                                 'outcome': 'done', 'error': None}
            self.context['cookies'] = [{'name': 'cf_clearance', 'value': 'fresh', 'domain': '.example', 'path': '/'}]
            self.context['user_agent'] = 'Solver UA'
        elif outcome == 'rejected' and self.site.solvable:
            self.solved = True
            self.solve_report = {'service': 'fixture_solver', 'kind': 'cloudflare', 'seconds': 2.0,
                                 'outcome': 'done', 'error': None}
            raise ResourceSessionError('resource_solution_rejected',
                                       rejection={'reason': 'challenge', 'status': 403})
        elif outcome == 'rejected':
            raise ResourceSessionError('resource_target_rejected',
                                       rejection={'reason': 'challenge', 'status': 403})
        elif outcome != 'ok':
            kind, _, rest = outcome.partition(':')
            if kind in ('solver', 'unsettled'):
                code, _, vendor = rest.partition(':')
                self.solve_report = {'service': 'fixture_solver', 'kind': 'cloudflare', 'seconds': 2.0,
                                     'outcome': 'failed', 'error': code}
                raise (SolverError if kind == 'solver' else SolverUnsettled)(code, provider_error=vendor or None)
            raise ResourceSessionError(outcome)

    def snapshot(self):
        return {'cookies': [dict(cookie) for cookie in self.context['cookies']],
                'user_agent': self.context['user_agent']}

    async def close(self):
        self.closed = True


class WorldHub:
    """The world as the service's route provider client."""

    def __init__(self, world):
        self.world = world

    def next(self, **options):
        return self.world.next(**options)

    def routes(self):
        return self.world.listing()


def service_for(world, hub=None, **options):
    return SessionService(hub=hub or WorldHub(world), wall_clock=lambda: world.now,
                          make_handle=lambda *a, **k: FakeHandle(world, *a, **k), **options)


class PolicyTests(unittest.TestCase):
    def test_rules(self):
        decide = policy.decide
        self.assertEqual(decide(None, solvable=True, clean_since_vouch=0, resolves=0, max_resolves=1),
                         ('continue', 'clean'))
        self.assertEqual(decide('blocked', solvable=True, clean_since_vouch=5, resolves=0, max_resolves=1),
                         ('replace', 'blocked'))
        self.assertEqual(decide('challenge', solvable=True, clean_since_vouch=0, resolves=0, max_resolves=1),
                         ('replace', 'challenged_right_after_vouch'))
        self.assertEqual(decide('challenge', solvable=False, clean_since_vouch=3, resolves=0, max_resolves=1),
                         ('replace', 'challenge_unsolvable_site'))
        self.assertEqual(decide('challenge', solvable=True, clean_since_vouch=3, resolves=1, max_resolves=1),
                         ('replace', 'resolve_limit'))
        self.assertEqual(decide('challenge', solvable=True, clean_since_vouch=3, resolves=0, max_resolves=1),
                         ('solve', 'challenge_after_clean_work'))
        with self.assertRaises(ValueError):
            decide('unknown', solvable=True, clean_since_vouch=1, resolves=0, max_resolves=1)


class SiteTests(unittest.TestCase):
    def response(self, status, text, headers=None):
        return SimpleNamespace(status_code=status, text=text, headers=headers or {})

    def test_provider_classifies_challenge_block_and_page(self):
        self.assertEqual(classify(FH_URL, 403, {}, FH_CHALLENGE), 'challenge')
        self.assertIsNone(classify(FH_URL, 200, {}, FH_PAGE))
        self.assertEqual(classify(FH_URL, 403, {}, CF_BLOCK), 'blocked')
        # A bare 403 is the site's answer to this URL, not a block.
        self.assertIsNone(classify(FH_URL, 403, {}, 'Forbidden'))

    def test_a_bare_429_is_no_challenge_on_any_site(self):
        trends = 'https://trends.google.com/trends/api/explore'
        self.assertIsNone(classify(trends, 429, {}, 'Too Many Requests'))
        self.assertIsNone(classify(FH_URL, 429, {}, 'Too Many Requests'))
        # Google's CAPTCHA page stays a challenge, whatever its status.
        self.assertEqual(classify('https://www.google.com/sorry/index?continue=x', 429, {}, ''), 'challenge')
        self.assertEqual(classify(trends, 429, {}, '<html><form id="captcha-form"></form></html>'), 'challenge')
        self.assertEqual(classify('https://consent.google.com/ml?continue=x', 200, {}, ''), 'blocked')

    def test_googles_sorry_page_is_a_block_on_any_google_host(self):
        # Google's "Sorry..." unusual-traffic page, saved as it came on suggestqueries.
        for url in ('https://suggestqueries.google.com/complete/search?client=firefox&q=x',
                    'https://trends.google.com/trends/api/explore?req=%7B%7D'):
            for status in (403, 429):
                with self.subTest(url=url, status=status):
                    self.assertEqual(classify(url, status, {}, GOOGLE_SORRY), 'blocked')
        # Its signals only count on an error; a bare Google 403 stays the site's answer.
        self.assertIsNone(classify('https://trends.google.com/trends/', 200, {}, GOOGLE_SORRY))
        self.assertIsNone(classify('https://trends.google.com/trends/api/explore', 403, {}, 'Forbidden'))
        # Off Google the page is nobody's gate the provider knows.
        self.assertIsNone(classify(FH_URL, 403, {}, GOOGLE_SORRY))

    def test_deep_url_is_accepted_when_no_challenge_remains(self):
        adapter = SiteAdapter(FH, FH_URL, domains=FH.domains, acceptance_seconds=900)
        self.assertEqual(adapter._accept(self.response(403, FH_CHALLENGE)), {'accepted': False, 'reason': 'challenge'})
        self.assertIs(adapter._accept(self.response(200, FH_PAGE)), True)
        self.assertIs(adapter._accept(self.response(404, '<html>gone</html>')), True)
        self.assertEqual(adapter._accept(self.response(403, CF_BLOCK)), {'accepted': False, 'reason': 'blocked'})
        self.assertIs(adapter._accept(self.response(403, 'Forbidden')), True)

    def test_check_page_must_load_but_its_content_is_not_read(self):
        # The gateway knows of a site its throughput and protection, not what it says.
        for site in SITES.values():
            with self.subTest(site=site.name):
                adapter = SiteAdapter(site, site.check_url, domains=site.domains, acceptance_seconds=900)
                self.assertIs(adapter._accept(self.response(200, '<html>anything at all</html>')), True)
                self.assertEqual(adapter._accept(self.response(404, '<html>gone</html>')),
                                 {'accepted': False, 'reason': 'check_page_status'})
        adapter = SiteAdapter(FH, FH.check_url, domains=FH.domains, acceptance_seconds=900)
        self.assertEqual(adapter._accept(self.response(403, FH_CHALLENGE)), {'accepted': False, 'reason': 'challenge'})

    def validated(self, site, url, answers):
        """(the adapter's verdict, the URLs asked) when the site answers ``answers`` in turn."""
        adapter = SiteAdapter(site, url, domains=site.domains, acceptance_seconds=900)
        context = SimpleNamespace(asked=[], _resource_http_expires_at=float('inf'))

        def get(asked, **options):
            self.assertIs(options['allow_redirects'], False)
            context.asked.append(asked)
            response = self.response(*answers[len(context.asked) - 1])
            response.close = lambda: None
            return response
        context.get = get
        return adapter.validate(context, site.name), context.asked

    def test_a_check_page_redirected_within_its_site_is_read_where_it_leads(self):
        home, english = FH.check_url, 'https://freelancehunt.com/en'
        moved = (307, '', {'Location': '/en'})
        verdict, asked = self.validated(FH, home, [moved, (200, FH_PAGE)])
        self.assertEqual((verdict['accepted'], verdict['status'], asked), (True, 200, [home, english]))
        # The page it leads to is read like any check page: its challenge, block and status count.
        for answer, reason in (((403, FH_CHALLENGE), 'challenge'), ((403, CF_BLOCK), 'blocked'),
                               ((404, '<html>gone</html>'), 'check_page_status')):
            with self.subTest(reason=reason):
                verdict, _ = self.validated(FH, home, [moved, answer])
                self.assertEqual((verdict['accepted'], verdict['reason']), (False, reason))
        # Google's gate is known by the address it redirects to.
        trends = SITES['trends']
        verdict, _ = self.validated(trends, trends.check_url, [
            (302, '', {'Location': 'https://www.google.com/sorry/index?continue=x'}), (429, '')])
        self.assertEqual(verdict['reason'], 'challenge')

    def test_a_check_page_redirected_off_its_site_or_in_circles_is_not_accepted(self):
        home = FH.check_url
        for location in ('https://example.org/', 'http://freelancehunt.com/en', None):
            with self.subTest(location=location):
                headers = {'Location': location} if location else {}
                verdict, asked = self.validated(FH, home, [(307, '', headers)])
                self.assertEqual((verdict['reason'], verdict['status'], asked),
                                 ('check_page_status', 307, [home]))
        verdict, asked = self.validated(FH, home, [(307, '', {'Location': '/'})] * 6)
        self.assertEqual((verdict['reason'], len(asked)), ('check_page_status', 6))

    def test_a_clients_url_is_read_at_its_own_address(self):
        verdict, asked = self.validated(FH, FH_URL, [(307, '', {'Location': '/en'})])
        self.assertEqual((verdict['accepted'], asked), (True, [FH_URL]))

    def test_freelancehunt_solver_is_named_explicitly(self):
        from unittest.mock import patch
        adapter = SiteAdapter(FH, FH_URL, domains=FH.domains, acceptance_seconds=900)
        with patch('request_gateway.human_emulator.workflow.credentials.load', return_value='fixture'):
            options = adapter.managed_options(SimpleNamespace())
        self.assertEqual(options['solver'].challenge_type, 'cloudflare')
        self.assertIn('http', options)

    def test_adapter_builds_the_service_the_provider_chose(self):
        from unittest.mock import patch
        upwork = SITES['upwork']
        with patch('request_gateway.human_emulator.workflow.credentials.load', return_value='fixture'):
            chosen = SiteAdapter(FH, FH_URL, domains=FH.domains, acceptance_seconds=900, service='captcha_ai')
            self.assertEqual(chosen.managed_options(SimpleNamespace())['solver'].service, 'captcha_ai')
            chosen = SiteAdapter(upwork, upwork.check_url, domains=upwork.domains, acceptance_seconds=900,
                                 service='capsolver')
            self.assertEqual(chosen.managed_options(SimpleNamespace())['solver'].service, 'capsolver')
            plain = SiteAdapter(upwork, upwork.check_url, domains=upwork.domains, acceptance_seconds=900)
            self.assertNotIn('solver', plain.managed_options(SimpleNamespace()))

    def test_grant_domains_follow_the_chosen_service(self):
        from urllib.parse import urlsplit
        from request_gateway.session_manager.solving import session_domains
        host = urlsplit(SITES['fiverr'].check_url).hostname
        capzy = session_domains((host,), solve_challenges=True, service='capzy')
        impulse = session_domains((host,), solve_challenges=True, service='the_impulse')
        self.assertIn('geoip.capzy.ai', capzy)
        self.assertNotIn('geoip.capzy.ai', impulse)

    def test_within(self):
        self.assertTrue(within('https://www.fiverr.com/x', ('fiverr.com',)))
        for url in ('http://www.fiverr.com/', 'https://evilfiverr.com/', 'https://user:p@fiverr.com/',
                    'https://fiverr.com:8443/', 'not a url', None):
            with self.subTest(url=url):
                self.assertFalse(within(url, ('fiverr.com',)))


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    """The session service issues checked sessions, then solves or replaces them (D-126)."""

    def setUp(self):
        self.world = World()
        self.service = service_for(self.world)

    async def issue(self):
        return await self.service.create('freelancehunt')

    async def report(self, session, body, status=200, url=FH_URL):
        return await self.service.check(session['session_id'], url=url, status=status, headers={}, body=body)

    async def test_issue_gives_the_client_its_route_cookies_and_ua_but_listing_hides_them(self):
        session = await self.issue()
        self.assertEqual(session['proxy_url'], 'http://route-1@127.0.0.1:18888')
        self.assertEqual((session['route'], session['exit_ip']), ('route-1', '10.0.0.1'))
        self.assertEqual(session['user_agent'], 'Provider UA')
        self.assertEqual(session['cookies'][0]['name'], 'site')
        self.assertEqual(self.world.made[0].url, FH.check_url)
        listed = self.service.list()
        self.assertEqual(listed[0]['session_id'], session['session_id'])
        self.assertNotIn('proxy_url', listed[0])
        self.assertNotIn('cookies', listed[0])

    async def test_a_client_on_the_host_gets_the_routes_host_address(self):
        # In Compose the gateway reaches a route at routes:18888; its client, on the
        # host, needs the address the route provider published there.
        view = self.world.route_view
        self.world.route_view = lambda name: {**view(name), 'proxy_url': f'http://{name}@routes:18888',
                                              'host_proxy_url': f'http://{name}@127.0.0.1:28888'}
        session = await self.issue()
        self.assertEqual(session['proxy_url'], 'http://route-1@127.0.0.1:28888')
        self.assertEqual(self.world.made[0].route['proxy_url'], 'http://route-1@routes:18888')

    async def test_clean_pages_continue(self):
        session = await self.issue()
        self.assertEqual((await self.report(session, FH_PAGE))['action'], 'continue')
        self.assertEqual(self.service.sessions[session['session_id']].clean_since_vouch, 1)

    async def test_challenge_right_after_issue_replaces_the_session_on_another_route(self):
        session = await self.issue()
        result = await self.report(session, FH_CHALLENGE, 403)
        self.assertEqual((result['action'], result['reason']), ('replaced', 'challenged_right_after_vouch'))
        self.assertNotEqual(result['session']['session_id'], session['session_id'])
        self.assertEqual(result['session']['route'], 'route-2')
        self.assertTrue(self.world.made[0].closed)
        self.assertEqual(self.world.asked[1], ('route-1',))
        with self.assertRaises(KeyError):
            await self.report(session, FH_PAGE)

    async def test_challenge_after_clean_work_is_solved_on_that_url_with_the_same_route(self):
        session = await self.issue()
        await self.report(session, FH_PAGE)
        self.world.outcomes = ['solved']
        result = await self.report(session, FH_CHALLENGE, 403)
        self.assertEqual((result['action'], result['reason']), ('continue', 'solved'))
        self.assertEqual(result['cookies'][0]['value'], 'fresh')
        self.assertEqual(result['user_agent'], 'Solver UA')
        solver = self.world.made[1]
        self.assertEqual(solver.url, FH_URL)
        self.assertTrue(solver.borrowed)
        self.assertIs(solver.route, self.world.made[0].route)
        self.assertIs(solver.context, self.world.made[0].context)
        self.assertTrue(solver.closed)
        self.assertFalse(self.world.made[0].closed)
        # Right after the provider vouched again, another CAPTCHA replaces the session.
        again = await self.report(session, FH_CHALLENGE, 403)
        self.assertEqual((again['action'], again['reason']), ('replaced', 'challenged_right_after_vouch'))

    async def test_one_resolve_per_session_then_replace(self):
        session = await self.issue()
        await self.report(session, FH_PAGE)
        self.world.outcomes = ['solved']
        await self.report(session, FH_CHALLENGE, 403)
        await self.report(session, FH_PAGE)
        result = await self.report(session, FH_CHALLENGE, 403)
        self.assertEqual((result['action'], result['reason']), ('replaced', 'resolve_limit'))

    async def test_failed_resolve_replaces(self):
        session = await self.issue()
        await self.report(session, FH_PAGE)
        self.world.outcomes = ['resource_target_rejected']
        result = await self.report(session, FH_CHALLENGE, 403)
        self.assertEqual((result['action'], result['reason']), ('replaced', 'resolve_failed'))

    async def test_block_replaces(self):
        session = await self.issue()
        await self.report(session, FH_PAGE)
        result = await self.report(session, CF_BLOCK, 403)
        self.assertEqual((result['action'], result['reason']), ('replaced', 'blocked'))

    async def test_bare_403_is_the_sites_answer(self):
        session = await self.issue()
        result = await self.report(session, 'Forbidden', 403)
        self.assertEqual(result['action'], 'continue')
        self.assertFalse(self.service.burned)

    async def test_bad_reports_are_refused(self):
        session = await self.issue()
        with self.assertRaises(ValueError):
            await self.report(session, FH_PAGE, url='https://example.org/')
        with self.assertRaises(ValueError):
            await self.report(session, FH_PAGE, status=999)
        with self.assertRaises(KeyError):
            await self.service.check('missing', url=FH_URL, status=200, body='')

    async def test_the_solvers_grants_reach_the_handles_of_issues_and_resolves(self):
        # The gateway gives the pinggy client; the session manager only passes it on.
        grants = object()
        self.service = service_for(self.world, grants=grants)
        session = await self.issue()
        await self.report(session, FH_PAGE)
        await self.report(session, FH_CHALLENGE, 403)
        self.assertEqual([handle.borrowed for handle in self.world.made], [False, True])
        self.assertTrue(all(handle.grants is grants for handle in self.world.made))

    async def test_issue_retries_on_other_routes_and_burns_only_route_faults(self):
        self.world.outcomes = ['resource_target_rejected', 'managed_session_too_short', 'ok']
        session = await self.issue()
        self.assertEqual(session['route'], 'route-2')
        self.assertEqual(self.world.asked, [(), ('route-1',), ('route-1',)])

    async def test_a_route_that_fails_its_check_is_set_aside_not_burned(self):
        """A check the gateway cannot finish sets the route aside briefly, not burned (D-160)."""
        for code in ('resource_adapter_observe_ip_failed', 'resource_adapter_validate_failed'):
            with self.subTest(code=code):
                world = World()
                service = service_for(world)
                world.outcomes = [code, 'ok']
                session = await service.create('freelancehunt')
                self.assertEqual(session['route'], 'route-2')
                self.assertEqual(service.routes.excluded(FH), ('route-1',))
                world.now += service.routes.check_retry_seconds + 1
                self.assertEqual(service.routes.excluded(FH), ())

    async def test_a_resolve_that_fails_its_check_sets_the_route_aside_not_burned(self):
        """A re-solve whose check cannot finish sets the route aside briefly, not burned (D-160)."""
        for code in ('resource_adapter_observe_ip_failed', 'resource_adapter_validate_failed'):
            with self.subTest(code=code):
                world = World()
                service = service_for(world)
                session = await service.create('freelancehunt')
                await service.check(session['session_id'], url=FH_URL, status=200, headers={},
                                    body=FH_PAGE)
                world.outcomes = [code]
                result = await service.check(session['session_id'], url=FH_URL, status=403,
                                             headers={}, body=FH_CHALLENGE)
                self.assertEqual((result['action'], result['reason']), ('replaced', 'resolve_failed'))
                self.assertEqual(service.routes.excluded(FH), ('route-1',))
                world.now += service.routes.check_retry_seconds + 1
                self.assertEqual(service.routes.excluded(FH), ())

    async def test_a_set_aside_does_not_shorten_a_burn(self):
        """A short set-aside never shortens a burn already set (D-160)."""
        self.service.routes.burn(FH, 'route-1')
        self.service.routes.set_aside(FH, 'route-1')
        self.world.now += self.service.routes.check_retry_seconds + 1
        self.assertEqual(self.service.routes.excluded(FH), ('route-1',))
        self.world.now += self.service.routes.burn_seconds + 1
        self.assertEqual(self.service.routes.excluded(FH), ())

    async def test_a_check_that_fails_without_a_solver_still_sets_the_route_aside(self):
        """A failed check sets the route aside even when no solver can be paid (D-160)."""
        for code in ('resource_adapter_observe_ip_failed', 'resource_adapter_validate_failed'):
            with self.subTest(code=code):
                world = World()
                service = service_for(world, solver_order=lambda site: ('only',) if site.solvable else ())
                service.rotation.pauses[(FH.name, 'only')] = world.now + 1000
                world.outcomes = [code, 'ok']
                session = await service.create('freelancehunt')
                self.assertEqual(session['route'], 'route-2')
                self.assertEqual(service.routes.excluded(FH), ('route-1',))

    async def test_without_a_solver_a_challenge_does_not_burn_the_route(self):
        """Without a solver a challenged route fails, but that is not the route's fault (D-160)."""
        world = World()
        service = service_for(world, solver_order=lambda site: ('only',) if site.solvable else ())
        service.rotation.pauses[(FH.name, 'only')] = world.now + 1000
        world.outcomes = ['resource_target_rejected', 'ok']
        await service.create('freelancehunt')
        self.assertFalse(service.routes.excluded(FH))

    async def test_a_resolve_out_of_time_replaces_without_burning_the_route(self):
        session = await self.issue()
        await self.report(session, FH_PAGE)
        self.world.outcomes = ['solver:managed_session_too_short']
        result = await self.report(session, FH_CHALLENGE, 403)
        self.assertEqual((result['action'], result['reason']), ('replaced', 'resolve_failed'))
        self.assertFalse(self.service.burned)

    async def test_a_service_saying_the_exit_ip_is_banned_burns_the_route(self):
        # A blacklisted or banned exit IP is the route's fault, whichever service says so.
        for outcome in ('solver:impulse_ip_blacklisted:ip_blacklisted',
                        'solver:capsolver_task_rejected:ERROR_PROXY_BANNED'):
            with self.subTest(outcome=outcome):
                self.world.outcomes = [outcome, 'ok']
                session = await self.issue()
                self.assertEqual(session['route'], 'route-2')
                self.assertEqual(self.world.asked[-1], ('route-1',))
                await self.service.close(session['session_id'])
                self.service.burned.clear()
                self.world.asked.clear()
        # On a re-solve too.
        session = await self.issue()
        await self.report(session, FH_PAGE)
        self.world.outcomes = ['solver:impulse_ip_blacklisted:ip_blacklisted', 'ok']
        result = await self.report(session, FH_CHALLENGE, 403)
        self.assertEqual((result['action'], result['reason']), ('replaced', 'resolve_failed'))
        self.assertTrue(self.service.burned)

    async def test_issue_gives_up_after_attempts_and_without_a_route(self):
        self.world.outcomes = ['resource_target_rejected'] * 3
        with self.assertRaises(SessionUnavailable):
            await self.issue()
        self.world.before_route = 'no_healthy_provider'
        self.world.made.clear()
        with self.assertRaises(SessionUnavailable) as error:
            await self.issue()
        self.assertEqual(error.exception.code, 'no_healthy_provider')
        # The provider gave no route: nothing was opened.
        self.assertEqual(len(self.world.made), 0)

    async def test_burned_route_returns_after_burn_time(self):
        session = await self.issue()
        await self.report(session, FH_CHALLENGE, 403)
        self.assertEqual(self.service.routes.excluded(FH), ('route-1',))
        self.world.now += self.service.routes.burn_seconds + 1
        self.assertEqual(self.service.routes.excluded(FH), ())

    async def test_replace_without_a_new_session_closes(self):
        session = await self.issue()
        self.world.before_route = 'no_healthy_provider'
        result = await self.report(session, FH_CHALLENGE, 403)
        self.assertEqual((result['action'], result['error']), ('closed', 'no_healthy_provider'))
        self.assertFalse(self.service.sessions)

    async def test_arguments_and_reaping(self):
        with self.assertRaises(ValueError):
            await self.service.create('freelancehunt', domains=['https://x/'])
        with self.assertRaises(ValueError):
            await self.service.create('unknown')
        session = await self.service.create('freelancehunt', domains=['content.freelancehunt.com', 'youtube.com'])
        self.assertIn('youtube.com', self.service.sessions[session['session_id']].domains)
        # A VPN route has no fixed end, and neither has its session.
        self.assertIsNone(session['expires_at'])
        self.world.now += 7 * 86400
        self.assertEqual(await self.service.reap(), 0)
        # A route with an end of its own (a Tor route's) ends its session there.
        self.world.route_seconds = 900
        await self.service.create('freelancehunt')
        self.world.now += 901
        self.assertEqual(await self.service.reap(), 1)
        self.assertTrue(self.world.made[-1].closed)


class ServiceTelemetryTests(unittest.IsolatedAsyncioTestCase):
    """The service counts sessions, challenges and solves, and an opening is a span (D-156)."""

    def setUp(self):
        self.world = World()
        self.meter, self.reader = meter()
        self.service = service_for(self.world, telemetry=SessionTelemetry(self.meter, prices={'fixture_solver': 0.5}))
        self.spans = spans()
        self.spans.clear()

    async def report(self, session, body, status=200):
        return await self.service.check(session['session_id'], url=FH_URL, status=status, headers={}, body=body)

    def changes(self):
        return {(dict(pairs)['gateway.session.state'], dict(pairs).get('gateway.session.reason')): count
                for pairs, count in points(self.reader, 'gateway.session.changes').items()}

    async def test_a_sessions_life_is_counted_with_its_reasons(self):
        self.world.outcomes = ['resource_target_rejected']
        session = await self.service.create('freelancehunt', renewed=True)
        await self.report(session, FH_PAGE)
        replaced = (await self.report(session, CF_BLOCK, 403))['session']
        await self.service.close(replaced['session_id'])
        self.assertEqual(self.changes(), {('failed', 'resource_target_rejected'): 1, ('created', 'client'): 2,
                                          ('replaced', 'blocked'): 1, ('ended', 'replaced'): 1,
                                          ('ended', 'closed'): 1})
        self.assertEqual(points(self.reader, 'gateway.challenges'), {key(
            {'gateway.site': 'freelancehunt', 'gateway.challenge.verdict': 'blocked',
             'gateway.challenge.action': 'replace'}): 1})

    async def test_a_solve_on_a_clients_url_is_counted_with_its_cost(self):
        session = await self.service.create('freelancehunt')
        await self.report(session, FH_PAGE)
        self.world.outcomes = ['solved']
        self.assertEqual((await self.report(session, FH_CHALLENGE, 403))['reason'], 'solved')
        solve = {'gateway.site': 'freelancehunt', 'gateway.solver': 'fixture_solver',
                 'gateway.captcha.kind': 'cloudflare', 'gateway.outcome': 'done'}
        self.assertEqual(points(self.reader, 'gateway.captcha.solves'), {key(solve): 1})
        self.assertEqual(points(self.reader, 'gateway.captcha.cost'),
                         {key({'gateway.site': 'freelancehunt', 'gateway.solver': 'fixture_solver'}): 0.5})
        self.assertEqual(points(self.reader, 'gateway.challenges'), {key(
            {'gateway.site': 'freelancehunt', 'gateway.challenge.verdict': 'challenge',
             'gateway.challenge.action': 'solve'}): 1})

    async def test_reaping_says_why_a_session_ended(self):
        self.world.route_seconds = 900
        await self.service.create('freelancehunt')
        self.world.route_seconds = None
        await self.service.create('freelancehunt', renewed=True)
        self.world.now += 901
        self.assertEqual(await self.service.reap(), 2)
        self.assertEqual({reason: count for (state, reason), count in self.changes().items() if state == 'ended'},
                         {'route_ended': 1, 'holder_silent': 1})

    async def test_an_opening_is_a_span_with_its_site_provider_and_outcome(self):
        self.world.outcomes = ['resource_target_rejected']
        await self.service.create('freelancehunt')
        opened = [dict(span.attributes) for span in self.spans.get_finished_spans() if span.name == 'session open']
        self.assertEqual([(span['gateway.site'], span['gateway.route.provider'], span['gateway.outcome'],
                           span.get('error.type')) for span in opened],
                         [('freelancehunt', 'fixture', 'failed', 'resource_target_rejected'),
                          ('freelancehunt', 'fixture', 'done', None)])
        # The route's proxy URL and exit IP stay out of the span.
        self.assertNotIn('127.0.0.1:18888', repr(opened))
        self.assertNotIn('10.0.0.', repr(opened))


class HolderHeartbeatTests(unittest.IsolatedAsyncioTestCase):
    """Only the holder can say its session is alive: 15 s of silence ends it."""

    def setUp(self):
        self.world = World()
        self.service = service_for(self.world)

    async def issue(self):
        return await self.service.create('freelancehunt', renewed=True)

    async def test_renewed_sessions_live_and_a_silent_one_ends(self):
        kept, silent = await self.issue(), await self.issue()
        self.assertEqual(kept['heartbeat_seconds'], SESSION_HEARTBEAT_SECONDS)
        self.assertEqual(self.service.list()[0]['heartbeat_seconds'], SESSION_HEARTBEAT_SECONDS)
        self.world.now += 10
        self.assertEqual(self.service.heartbeat([kept['session_id'], 'gone']),
                         {'alive': [kept['session_id']], 'ended': ['gone']})
        self.world.now += 6    # 16 s after the issue, 6 s after the beat
        self.assertEqual(await self.service.reap(), 1)
        self.assertEqual(set(self.service.sessions), {kept['session_id']})
        self.assertTrue(self.world.made[1].closed)
        self.assertEqual(self.service.heartbeat([silent['session_id']])['ended'], [silent['session_id']])

    async def test_a_check_is_a_beat(self):
        session = await self.issue()
        self.world.now += 10
        await self.service.check(session['session_id'], url=FH_URL, status=200, headers={}, body=FH_PAGE)
        self.world.now += 14
        self.assertEqual(await self.service.reap(), 0)
        self.world.now += 2
        self.assertEqual(await self.service.reap(), 1)

    async def test_a_session_at_work_is_not_closed_for_a_missed_beat(self):
        session = await self.issue()
        held = self.service.sessions[session['session_id']]
        async with held.lock:   # a check or a solve in progress: the holder waits for us
            self.world.now += 120
            self.assertEqual(await self.service.reap(), 0)

    async def test_a_replacement_is_renewed_too(self):
        session = await self.issue()
        result = await self.service.check(session['session_id'], url=FH_URL, status=403, headers={},
                                          body=FH_CHALLENGE)
        self.assertEqual(result['action'], 'replaced')
        self.assertEqual(result['session']['heartbeat_seconds'], SESSION_HEARTBEAT_SECONDS)

    async def test_the_pools_own_sessions_have_no_window(self):
        # The gateway's /v1/fetch pool holds them itself: its process is their holder.
        session = await self.service.create('freelancehunt')
        self.assertNotIn('heartbeat_seconds', session)
        self.world.now += 800
        self.assertEqual(await self.service.reap(), 0)


class SolverFallbackTests(unittest.IsolatedAsyncioTestCase):
    """A site's CAPTCHA service is set aside after service-side failures."""

    def setUp(self):
        self.world = World()
        self.service = service_for(self.world,
                                   solver_order=lambda site: ('first', 'second') if site.solvable else ())

    def used(self):
        return [handle.service for handle in self.world.made]

    async def test_service_failures_move_only_that_site_to_the_next_service(self):
        self.world.outcomes = ['solver:capsolver_task_rejected:ERROR_INVALID_TASK_DATA',
                               'unsettled:capsolver_response_unrecognized', 'solved']
        session = await self.service.create('freelancehunt')
        self.assertEqual(self.used(), ['first', 'first', 'second'])
        self.assertEqual(session['solver'], 'second')
        # Each paid attempt had its own handle and route; none was opened twice.
        self.assertEqual([handle.opened for handle in self.world.made], [1, 1, 1])
        self.assertEqual((await self.service.create('upwork'))['solver'], 'first')
        report = self.service.solvers()
        self.assertEqual(report['freelancehunt']['current'], 'second')
        self.assertEqual(report['freelancehunt']['set_aside'], {'first': 1800})
        self.assertEqual(report['freelancehunt']['last_switch'],
                         {'set_aside': 'first', 'reason': 'capsolver_response_unrecognized', 'at': 1000.0})
        self.assertEqual(report['upwork']['current'], 'first')
        self.assertNotIn('trends', report)
        self.assertNotIn('ERROR_INVALID_TASK_DATA', repr(report))
        self.world.now += 1801
        self.assertEqual(self.service.solvers()['freelancehunt']['current'], 'first')
        self.assertEqual((await self.service.create('freelancehunt'))['solver'], 'first')

    async def test_route_and_session_failures_do_not_switch(self):
        self.world.outcomes = ['solver:capsolver_task_rejected:ERROR_PROXY_BANNED',
                               'solver:impulse_task_terminal_failure:ip_blacklisted',
                               'solver:managed_session_too_short']
        with self.assertRaises(SessionUnavailable):
            await self.service.create('freelancehunt')
        self.world.outcomes = ['solver:solver_submission_window_too_short', 'resource_target_rejected', 'ok']
        await self.service.create('freelancehunt')
        self.assertEqual(self.used(), ['first'] * 6)
        self.assertEqual(self.service.solvers()['freelancehunt']['set_aside'], {})

    async def test_a_solve_in_between_resets_the_count(self):
        self.world.outcomes = ['solver:capsolver_task_rejected', 'solved', 'solver:capsolver_task_rejected', 'ok']
        await self.service.create('freelancehunt')
        await self.service.create('freelancehunt')
        self.assertEqual(self.used(), ['first'] * 4)
        self.assertEqual(self.service.solvers()['freelancehunt']['failures_in_a_row'], {'first': 1})

    async def test_all_services_set_aside_still_issue_with_the_first_to_return(self):
        self.service.rotation.failures_to_switch = 1
        self.world.outcomes = ['solver:captchaai_task_rejected']
        await self.service.create('freelancehunt')
        self.world.now += 10
        self.world.outcomes = ['solver:capsolver_task_rejected', 'ok']
        session = await self.service.create('freelancehunt')
        self.assertEqual(self.used(), ['first', 'second', 'second', 'first'])
        self.assertEqual(session['solver'], 'first')

    async def test_a_service_without_balance_is_set_aside_at_once(self):
        self.world.outcomes = ['solver:captchaai_task_rejected:ERROR_ZERO_BALANCE', 'solved']
        await self.service.create('freelancehunt')
        self.assertEqual(self.used(), ['first', 'second'])
        self.world.now += 1801
        # The balance may have been topped up: the service is tried again.
        self.assertEqual((await self.service.create('freelancehunt'))['solver'], 'first')

    async def test_a_service_without_balance_never_replaces_one_that_may_solve(self):
        self.world.outcomes = ['solver:captchaai_task_rejected:ERROR_ZERO_BALANCE', 'solved']
        await self.service.create('freelancehunt')
        # The other service fails again and again: its set-aside ends after the first one's.
        for _ in range(3):
            self.world.now += 10
            self.world.outcomes = ['solver:capsolver_task_rejected'] * 2 + ['ok']
            self.assertEqual((await self.service.create('freelancehunt'))['solver'], 'second')
        self.assertEqual(self.used().count('first'), 1)

    async def reject(self, count, site='freelancehunt'):
        """Open ``site`` until ``count`` openings met a challenge the site did not let through."""
        self.world.outcomes = ['rejected'] * count
        while self.world.outcomes:
            try:
                await self.service.create(site)
            except SessionUnavailable:
                pass
            self.service.routes.burned.clear()

    def paid(self):
        return sum(1 for handle in self.world.made if handle.solve_report)

    async def test_solutions_the_site_rejects_stop_the_payments_for_that_site_only(self):
        self.service = service_for(self.world, solver_order=lambda site: ('only',) if site.solvable else ())
        await self.reject(12)
        self.assertEqual(self.paid(), 5)
        report = self.service.solvers()
        self.assertEqual((report['freelancehunt']['current'], report['freelancehunt']['paused']),
                         (None, {'only': 1800}))
        self.assertEqual((report['upwork']['current'], report['upwork']['paused']), ('only', {}))
        # A page without a challenge still opens, and a challenge on it later is not paid for.
        session = await self.service.create('freelancehunt')
        self.assertIsNone(session['solver'])
        check = lambda status, body: self.service.check(session['session_id'], url=FH_URL, status=status,
                                                        headers={}, body=body)
        self.assertEqual((await check(200, FH_PAGE))['action'], 'continue')
        self.assertEqual((await check(403, FH_CHALLENGE))['reason'], 'challenge_unsolvable_site')
        self.assertEqual(self.paid(), 5)

    async def test_a_rejected_solution_says_why_in_its_span(self):
        spans().clear()
        await self.reject(1)
        opened = next(span for span in spans().get_finished_spans() if span.name == 'session open')
        self.assertEqual((opened.attributes['error.type'], opened.attributes['gateway.rejection.reason'],
                          opened.attributes['gateway.rejection.status']),
                         ('resource_solution_rejected', 'challenge', 403))

    async def test_after_the_pause_one_rejection_pauses_again_and_an_accepted_solution_ends_it(self):
        self.service = service_for(self.world, solver_order=lambda site: ('only',) if site.solvable else ())
        await self.reject(5)
        self.world.now += 1801
        await self.reject(4)
        self.assertEqual(self.paid(), 6)
        self.world.now += 1801
        self.world.outcomes = ['solved']
        await self.service.create('freelancehunt')
        await self.reject(4)
        self.assertEqual(self.service.solvers()['freelancehunt']['paused'], {})
        self.assertEqual(self.paid(), 11)

    async def test_a_paused_service_gives_way_to_the_sites_other_one(self):
        await self.reject(5)
        self.world.outcomes = ['solved']
        self.assertEqual((await self.service.create('freelancehunt'))['solver'], 'second')

    async def test_a_challenge_met_while_paused_does_not_keep_the_route_out(self):
        self.service = service_for(self.world, solver_order=lambda site: ('only',) if site.solvable else ())
        await self.reject(5)
        self.world.outcomes = ['rejected'] * 3
        with self.assertRaises(SessionUnavailable):
            await self.service.create('freelancehunt')
        self.assertEqual(self.service.burned, {})

    async def test_a_resolve_keeps_the_session_service_and_counts_its_failure(self):
        self.service.rotation.failures_to_switch = 1
        session = await self.service.create('freelancehunt')
        report = lambda body, status: self.service.check(session['session_id'], url=FH_URL, status=status,
                                                         headers={}, body=body)
        self.assertEqual((await report(FH_PAGE, 200))['action'], 'continue')
        self.world.outcomes = ['solver:capsolver_task_rejected']
        result = await report(FH_CHALLENGE, 403)
        self.assertEqual((result['action'], result['reason']), ('replaced', 'resolve_failed'))
        resolve = self.world.made[1]
        self.assertTrue(resolve.borrowed)
        self.assertEqual(resolve.service, 'first')
        self.assertEqual(result['session']['solver'], 'second')

    async def test_unsolvable_sites_have_no_service(self):
        session = await self.service.create('trends')
        self.assertIsNone(session['solver'])
        self.assertEqual(self.used(), ['auto'])

    async def test_default_order_comes_from_the_catalog_and_keys(self):
        from unittest.mock import patch
        from request_gateway.session_manager.service import _solver_order
        with patch('request_gateway.session_manager.solving.service_order',
                   return_value=('captcha_ai', 'capsolver')) as order, patch(
                'request_gateway.human_emulator.credentials.configured',
                side_effect=lambda service: service == 'capsolver'):
            self.assertEqual(_solver_order(FH), ('capsolver',))
        order.assert_called_once_with('freelancehunt')
        with patch('request_gateway.session_manager.solving.service_order',
                   return_value=('captcha_ai', 'capsolver')), patch(
                'request_gateway.human_emulator.credentials.configured', return_value=False):
            self.assertEqual(_solver_order(FH), ('captcha_ai', 'capsolver'))
        self.assertEqual(_solver_order(SITES['trends']), ())


class ServerTests(unittest.IsolatedAsyncioTestCase):
    """Clients reach the session service only through its local HTTP API (D-126)."""

    async def asyncSetUp(self):
        self.world = World()
        self.service = service_for(self.world)
        self.client = TestClient(TestServer(build_app(self.service)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_solver_status(self):
        response = await self.client.get('/v1/solvers')
        self.assertEqual(response.status, 200)
        sites = (await response.json())['sites']
        self.assertEqual(set(sites), {'freelancehunt', 'upwork', 'fiverr'})
        self.assertTrue(sites['fiverr']['order'])
        self.assertLessEqual(set(sites['fiverr']['order']), {'capzy', 'the_impulse'})
        self.assertIn(sites['fiverr']['current'], sites['fiverr']['order'])

    async def test_endpoints(self):
        response = await self.client.post('/v1/sessions', json={'site': 'freelancehunt', 'heartbeat_seconds': 30})
        self.assertEqual(response.status, 201)
        session = await response.json()
        response = await self.client.post(f"/v1/sessions/{session['session_id']}/check",
                                          json={'url': FH_URL, 'status': 200, 'headers': {}, 'body': FH_PAGE})
        self.assertEqual((await response.json())['action'], 'continue')
        listing = await (await self.client.get('/v1/sessions')).json()
        self.assertNotIn('proxy_url', repr(listing))
        self.assertEqual((await self.client.post('/v1/sessions/nope/check', json={'url': FH_URL, 'status': 200})).status, 404)
        self.assertEqual((await self.client.post('/v1/sessions', json={'site': 'nope', 'heartbeat_seconds': 30})).status, 400)
        self.assertEqual((await self.client.post('/v1/sessions', data=b'not json')).status, 400)
        self.world.before_route = 'no_healthy_provider'
        response = await self.client.post('/v1/sessions', json={'site': 'freelancehunt', 'heartbeat_seconds': 30})
        self.assertEqual((response.status, (await response.json())['error']), (503, 'no_healthy_provider'))
        closed = await self.client.delete(f"/v1/sessions/{session['session_id']}")
        self.assertEqual((await closed.json()), {'closed': True})

    async def test_heartbeat(self):
        # The window is the gateway's, whatever a client sends.
        response = await self.client.post('/v1/sessions', json={'site': 'freelancehunt', 'heartbeat_seconds': 300})
        session = await response.json()
        self.assertEqual((response.status, session['heartbeat_seconds']), (201, SESSION_HEARTBEAT_SECONDS))
        response = await self.client.post('/v1/sessions/heartbeat',
                                          json={'session_ids': [session['session_id'], 'gone']})
        self.assertEqual(await response.json(), {'alive': [session['session_id']], 'ended': ['gone']})
        response = await self.client.post('/v1/sessions', json={'site': 'freelancehunt'})
        self.assertEqual((await response.json())['heartbeat_seconds'], SESSION_HEARTBEAT_SECONDS)
        # No TTL either: a client's ttl_seconds is ignored and the session has no fixed end.
        response = await self.client.post('/v1/sessions', json={'site': 'freelancehunt', 'ttl_seconds': 60})
        self.assertEqual((response.status, (await response.json())['expires_at']), (201, None))
        for ids in (None, 'abc', [1], [''], ['x' * 65], ['x'] * 1001):
            with self.subTest(ids=repr(ids)[:20]):
                response = await self.client.post('/v1/sessions/heartbeat', json={'session_ids': ids})
                self.assertEqual((response.status, (await response.json())['error']), (400, 'invalid_session_ids'))
        await self.client.post('/v1/shutdown')
        # A draining gateway does no work: the edge retries the beat on the new one, which answers ended.
        response = await self.client.post('/v1/sessions/heartbeat', json={'session_ids': [session['session_id']]})
        self.assertEqual((response.status, response.headers.get(DRAINING_HEADER)), (503, '1'))


class ClientTests(unittest.TestCase):
    """The one-file SDK speaks the session service's HTTP API (D-126)."""

    def data(self, session_id, ua='UA-1'):
        return {'session_id': session_id, 'site': 'fiverr', 'proxy_url': 'http://route-1@127.0.0.1:18888',
                'exit_ip': '10.0.0.1', 'cookies': [{'name': 'a', 'value': '1', 'domain': '.fiverr.com', 'path': '/'}],
                'user_agent': ua, 'heartbeat_seconds': 15}

    def client(self, replies, calls):
        """A real SessionClient whose HTTP calls are scripted; no keepalive thread."""
        client = SessionClient()
        client._keep_stop.set()

        def call(method, path, payload=None, *, timeout=None):
            calls.append((method, path, payload))
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        client.call = call
        return client

    def test_solved_cookies_reach_the_http_client_and_replacement_switches_session(self):
        calls = []
        replies = [{'action': 'continue', 'reason': 'solved', 'user_agent': 'Solver UA',
                    'cookies': [{'name': '_px3', 'value': 'x', 'domain': '.fiverr.com', 'path': '/'}]},
                   {'action': 'replaced', 'reason': 'blocked', 'session': self.data('s2', 'UA-2')}]
        session = Session(self.client(replies, calls), self.data('s1'))
        jar = []
        http = SimpleNamespace(headers={}, cookies=SimpleNamespace(set=lambda name, value, **k: jar.append(name)))
        session._http = http
        self.assertEqual(session.check('https://www.fiverr.com/x', status=403, headers={}, body=b'<html>'), 'continue')
        self.assertEqual(http.headers['User-Agent'], 'Solver UA')
        self.assertIn('_px3', jar)
        self.assertEqual(calls[0][1], '/v1/sessions/s1/check')
        self.assertEqual(session.check('https://www.fiverr.com/y', status=403, body='x'), 'replaced')
        self.assertEqual((session.id, session.user_agent), ('s2', 'UA-2'))
        self.assertIsNone(session._http)

    def test_the_client_renews_what_it_holds_and_learns_what_ended(self):
        calls = []
        replies = [self.data('s1'),
                   {'alive': ['s1'], 'ended': []},
                   ConnectionError('gateway restarting'),
                   {'alive': [], 'ended': ['s1']}]
        client = self.client(replies, calls)
        session = client.create('fiverr')
        self.assertNotIn('heartbeat_seconds', calls[0][2])   # the window is the gateway's
        self.assertEqual(client.renew(), [])
        self.assertEqual(calls[1][1:], ('/v1/sessions/heartbeat', {'session_ids': ['s1']}))
        self.assertEqual(client.renew(), [])   # a missed beat is no end
        self.assertFalse(session.ended)
        self.assertEqual(client.renew(), ['s1'])
        self.assertTrue(session.ended)
        self.assertEqual(client.renew(), [])   # nothing left to renew: no call
        self.assertEqual(len(calls), 4)

    def test_replacement_and_close(self):
        calls = []
        replies = [self.data('s1'),
                   {'action': 'replaced', 'reason': 'blocked', 'session': self.data('s2')},
                   {'closed': True}]
        client = self.client(replies, calls)
        session = client.create('fiverr')
        self.assertEqual(session.check('https://www.fiverr.com/y', status=403, body='x'), 'replaced')
        self.assertEqual(client._kept, {'s2'})
        session.close()
        self.assertEqual((client._kept, calls[-1][:2]), (set(), ('DELETE', '/v1/sessions/s2')))

    def test_the_keepalive_thread_beats_until_nothing_is_kept(self):
        beats = threading.Event()
        client = SessionClient()
        self.assertEqual(client.renew_seconds, 10)   # within the gateway's 15 s window
        client.renew_seconds = 0.01
        client.call = lambda method, path, payload=None, *, timeout=None: beats.set() or {
            'alive': payload['session_ids'], 'ended': []}
        client.keep('s1')
        self.assertTrue(beats.wait(5))
        keeper = client._keeper
        client.forget('s1')
        keeper.join(5)
        self.assertFalse(keeper.is_alive())
        self.assertIsNone(client._keeper)


class RouteTests(unittest.IsolatedAsyncioTestCase):
    """The route provider gives routes to anyone; the service keeps a site's sessions on
    different IPs and closes a session whose route is gone or moved (D-154)."""

    def setUp(self):
        self.world = World()
        self.service = service_for(self.world)

    async def test_sessions_of_one_site_are_on_different_routes_and_ips(self):
        # Two routes share one exit IP: the second session skips both.
        self.world.routes = {'route-1': '10.0.0.1', 'route-1b': '10.0.0.1', 'route-2': '10.0.0.2'}
        first = await self.service.create('freelancehunt')
        second = await self.service.create('freelancehunt')
        self.assertEqual((first['route'], second['route']), ('route-1', 'route-2'))
        self.assertEqual(self.world.asked[1], ('10.0.0.1', 'route-1'))
        # Another site may use the same IP.
        other = await self.service.create('upwork')
        self.assertEqual(other['route'], 'route-1')
        # No IP left for this site: unavailable at once, nothing opened.
        made = len(self.world.made)
        with self.assertRaises(SessionUnavailable) as caught:
            await self.service.create('freelancehunt')
        self.assertEqual(caught.exception.code, 'no_healthy_provider')
        self.assertEqual(len(self.world.made), made)
        # A closed session frees its IP for the site again.
        await self.service.close(first['session_id'])
        self.assertEqual((await self.service.create('freelancehunt'))['route'], 'route-1')

    async def test_sessions_being_opened_hold_their_ip_too(self):
        opening = asyncio.Event()
        finish = asyncio.Event()
        outer = self

        class SlowHandle(FakeHandle):
            async def open(self):
                if len(outer.world.made) == 1:
                    opening.set()
                    await finish.wait()
                await super().open()

        self.service.make_handle = lambda *a, **k: SlowHandle(self.world, *a, **k)
        first = asyncio.create_task(self.service.create('freelancehunt'))
        await asyncio.wait_for(opening.wait(), 2)
        second = await self.service.create('freelancehunt')
        finish.set()
        self.assertEqual(((await first)['route'], second['route']), ('route-1', 'route-2'))

    async def test_reap_closes_sessions_whose_route_is_gone_or_moved(self):
        sessions = [await self.service.create('freelancehunt') for _ in range(3)]
        self.world.routes.pop('route-2')
        self.world.routes['route-3'] = '10.0.0.99'
        self.assertEqual(await self.service.reap(), 2)
        self.assertEqual(set(self.service.sessions), {sessions[0]['session_id']})
        self.assertTrue(self.world.made[1].closed and self.world.made[2].closed)

    async def test_the_routes_are_read_every_few_seconds(self):
        await self.service.create('freelancehunt')
        self.assertEqual(await self.service.reap(), 0)
        self.world.routes.pop('route-1')
        self.assertEqual(await self.service.reap(), 0)
        self.world.now += ROUTES_SECONDS
        self.assertEqual(await self.service.reap(), 1)

    async def test_an_unreadable_or_unready_list_closes_nothing(self):
        session = await self.service.create('freelancehunt')
        self.world.routes.pop('route-1')
        self.world.unreadable = True
        self.assertEqual(await self.service.reap(), 0)
        # The provider just restarted: a route missing from a list that is not ready yet.
        self.world.unreadable, self.world.ready = False, False
        self.world.now += ROUTES_SECONDS
        self.assertEqual(await self.service.reap(), 0)
        # A changed IP is a fact even then.
        self.world.routes['route-1'] = '10.0.0.77'
        self.world.now += ROUTES_SECONDS
        self.assertEqual(await self.service.reap(), 1)
        self.assertNotIn(session['session_id'], self.service.sessions)

    async def test_a_refusal_carries_the_providers_own_code(self):
        self.world.before_route = 'invalid_domains'
        with self.assertRaises(SessionUnavailable) as caught:
            await self.service.create('trends')
        self.assertEqual(caught.exception.code, 'invalid_domains')


class ResourceHandleTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_resource_session_takes_the_given_route_and_releases_nothing(self):
        hub = FakeHub(time.time)
        site = Site('example', ('example.org',), FakeAdapter.target_url, solvable=False)
        service = SessionService(hub=hub, sites={'example': site}, make_handle=lambda s, u, **k: ResourceHandle(
            s, u, adapter=FakeAdapter(time.time), **k))
        service.burned[('example', 'old-route')] = time.time() + 600
        session = await service.create('example')
        # The service asks once; the session's ResourceSession uses that route.
        self.assertEqual(len(hub.asked), 1)
        self.assertEqual(hub.asked[0]['exclude'], ('old-route',))
        self.assertNotIn('external', hub.asked[0])
        self.assertEqual(session['route'], 'fixture-1')
        self.assertEqual(session['proxy_url'], 'http://fixture-1@127.0.0.1:1')
        self.assertEqual(session['user_agent'], 'fixture-UA')
        self.assertEqual(session['cookies'][0]['name'], 'auth')
        self.assertEqual(set(session['cookies'][0]), {'name', 'value', 'domain', 'path', 'secure', 'expires'})
        await service.close(session['session_id'])
        self.assertIn('fixture-1', hub.routes)

    async def test_the_services_grants_reach_the_real_resource_session(self):
        # The gateway gives the solver's grants; a handle that dropped them would fail every solve.
        grants, handles = object(), []

        def make_handle(site, url, **options):
            handles.append(ResourceHandle(site, url, adapter=FakeAdapter(time.time), **options))
            return handles[-1]
        site = Site('example', ('example.org',), FakeAdapter.target_url, solvable=False)
        service = SessionService(hub=FakeHub(time.time), grants=grants, sites={'example': site},
                                 make_handle=make_handle)
        session = await service.create('example')
        self.assertIs(handles[0].session.grants, grants)
        await service.close(session['session_id'])


class OpenOnTests(unittest.IsolatedAsyncioTestCase):
    """A new route's first check opens the site on exactly that route (D-142), never
    on a route or IP the site's sessions hold (D-154)."""

    def setUp(self):
        self.world = World()
        self.service = service_for(self.world)

    def total(self, site, counter):
        return self.service.throughput.report()['sites'][site]['total'][counter]

    async def test_the_site_opens_on_the_route_given_and_the_session_is_the_pools(self):
        view = await self.service.open_on('upwork', self.world.route_view('route-5'))
        self.assertEqual((view['route'], view['exit_ip']), ('route-5', '10.0.0.5'))
        self.assertNotIn('heartbeat_seconds', view)
        self.assertEqual(self.world.asked, [])      # the provider was asked for no route
        self.assertEqual(self.total('upwork', 'warmups'), 1)

    async def test_a_route_the_site_holds_or_refused_is_taken(self):
        held = await self.service.create('upwork')
        same_ip = {**self.world.route_view('route-6'), 'exit_ip': held['exit_ip']}
        for route in (self.world.route_view(held['route']), same_ip):
            with self.assertRaises(SessionUnavailable) as caught:
                await self.service.open_on('upwork', route)
            self.assertEqual(caught.exception.code, 'route_taken')
        # One IP per site (D-154): another site opens on it.
        view = await self.service.open_on('fiverr', self.world.route_view(held['route']))
        self.assertEqual(view['route'], held['route'])
        self.world.outcomes = ['resource_target_rejected']
        with self.assertRaises(ResourceSessionError):
            await self.service.open_on('upwork', self.world.route_view('route-2'))
        with self.assertRaises(SessionUnavailable) as caught:
            await self.service.open_on('upwork', self.world.route_view('route-2'))
        self.assertEqual(caught.exception.code, 'route_taken')
        self.assertEqual(self.total('upwork', 'warmup_failures'), 1)

    async def test_a_solver_failure_does_not_keep_the_route_out(self):
        self.world.outcomes = ['solver:capsolver_task_rejected']
        with self.assertRaises(SolverError):
            await self.service.open_on('upwork', self.world.route_view('route-2'))
        view = await self.service.open_on('upwork', self.world.route_view('route-2'))
        self.assertEqual(view['route'], 'route-2')


if __name__ == '__main__':
    unittest.main()
