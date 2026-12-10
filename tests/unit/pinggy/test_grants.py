"""The solver's grants on their own: what a request may ask, and how a grant ends."""
import json
from pathlib import Path
import tempfile
import unittest

from request_gateway.pinggy.errors import EntryError
from request_gateway.pinggy.grants import GRANT_SECONDS, MAX_REFUSED, Grants, requested

ROUTE = dict(id='route-1', exit_ip='8.8.8.1', ends_at=None,
             proxy_url='http://route-1@127.0.0.1:18888')
ENDPOINT = ('test.pinggy.io', 1234)


class Writer:
    """A connection's writer that notes its close."""
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class GrantsTests(unittest.TestCase):
    """A grant is a short pass for one solve on one route, not a lease (D-154, D-155)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.log = Path(self.temp.name) / 'refused-destinations.jsonl'
        self.now = 1000.0
        self.grants = Grants(self.log, wall_clock=lambda: self.now)

    def issue(self, route=ROUTE, seconds=600):
        return self.grants.issue(dict(route), ('example.org',), seconds, ENDPOINT)

    def code(self, call, *args):
        with self.assertRaises(EntryError) as caught:
            call(*args)
        return caught.exception.code, caught.exception.status

    def test_a_request_names_a_route_its_domains_and_30_to_1800_seconds(self):
        self.assertEqual(requested({'route': 'route-1', 'domains': ['Example.org.']}),
                         ('route-1', ('example.org',), GRANT_SECONDS))
        for payload, refusal in ((['route-1'], 'invalid_request'),
                                 ({'route': 1, 'domains': ['example.org']}, 'invalid_request'),
                                 ({'route': 'route-1', 'domains': ['a/b']}, 'invalid_domains')):
            with self.subTest(payload=payload):
                self.assertEqual(self.code(requested, payload), (refusal, 400))
        for seconds in (29, 1801, 60.0, True, '60'):
            with self.subTest(seconds=seconds):
                payload = {'route': 'route-1', 'domains': ['example.org'], 'seconds': seconds}
                self.assertEqual(self.code(requested, payload),
                                 ('grant_seconds_must_be_30_to_1800', 400))

    def test_a_grant_ends_with_its_route_and_needs_the_routes_proxy_and_exit(self):
        self.assertEqual(self.issue(seconds=300).ends, self.now + 300)
        grant = self.issue(dict(ROUTE, ends_at=self.now + 100))
        self.assertEqual(grant.ends, self.now + 100)
        view = grant.view()
        self.assertEqual(list(view), ['grant_id', 'route', 'exit_ip', 'domains', 'ends_at',
                                      'external_proxy_url'])
        self.assertEqual(view['external_proxy_url'],
                         f'http://{grant.id}:{grant.password}@test.pinggy.io:1234')
        self.assertEqual(grant.proxy, ('127.0.0.1', 18888))
        broken = ({'proxy_url': 'socks5://127.0.0.1:1080'}, {'proxy_url': None}, {'exit_ip': ''})
        for change in broken:
            with self.subTest(change=change):
                self.assertEqual(self.code(self.issue, dict(ROUTE, **change)),
                                 ('routes_unavailable', 503))
        self.assertEqual(len(self.grants), 2)

    def test_revoking_closes_connections_and_logs_only_refused_hosts_and_ports(self):
        quiet, refused = self.issue(), self.issue()
        writer = Writer()
        refused.writers.add(writer)
        for number in range(MAX_REFUSED + 5):
            refused.note_refused(f'host{number}.org', 443)
        refused.note_refused('host0.org', 443)
        self.assertEqual(len(refused.refused), MAX_REFUSED)
        self.assertEqual(refused.refused['host0.org:443'], 2)
        self.assertTrue(self.grants.revoke(quiet.id))
        self.assertFalse(self.log.exists())
        self.assertTrue(self.grants.revoke(refused.id))
        self.assertFalse(self.grants.revoke(refused.id))
        self.assertTrue(writer.closed)
        logged = json.loads(self.log.read_text(encoding='utf-8'))
        self.assertEqual((logged['at'], logged['route'], logged['domains'], len(logged['refused'])),
                         (self.now, 'route-1', ['example.org'], MAX_REFUSED))
        self.assertNotIn(refused.password, self.log.read_text(encoding='utf-8'))

    def test_grants_end_at_their_time_with_their_route_or_tunnel(self):
        short, kept = self.issue(seconds=30), self.issue()
        self.now += 29
        self.grants.prune()
        self.assertIn(short.id, self.grants)
        self.now += 1
        self.grants.prune()
        self.assertEqual(list(self.grants), [kept.id])
        # Its route listed on its exit IP, its tunnel at its address: the grant holds.
        self.grants.route_moved('route-1', '8.8.8.1')
        self.grants.listed({'route-1': '8.8.8.1'})
        self.grants.tunnel_moved(ENDPOINT)
        # Another route gone or moved ends only that route's grants.
        self.issue(dict(ROUTE, id='route-2'))
        self.grants.route_moved('route-2', None)
        self.assertEqual(list(self.grants), [kept.id])
        self.issue(dict(ROUTE, id='route-2'))
        self.grants.route_moved('route-2', '9.9.9.9')
        self.assertEqual(list(self.grants), [kept.id])
        self.grants.route_moved('route-1', '9.9.9.9')
        self.assertFalse(self.grants)
        ends = {'route gone': lambda: self.grants.route_moved('route-1', None),
                'not listed': lambda: self.grants.listed({}),
                'listed on another exit': lambda: self.grants.listed({'route-1': '9.9.9.9'}),
                'new tunnel address': lambda: self.grants.tunnel_moved(('new.pinggy.io', 1234)),
                'shutdown': self.grants.revoke_all}
        for name, end in ends.items():
            with self.subTest(end=name):
                grant = self.issue()
                end()
                self.assertNotIn(grant.id, self.grants)


if __name__ == '__main__':
    unittest.main()
