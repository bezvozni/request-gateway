"""Route lives per service, from the route table."""
import unittest

from request_gateway.route_provider.vpn_hub.lifetimes import MIN_SAMPLES, SAMPLES, Lifetimes


def view(route_id, service, address):
    return {'id': route_id, 'service': service, 'exit_ip': address}


class LifetimesTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.lifetimes = Lifetimes(clock=lambda: self.now)

    def live(self, service, seconds, number=0):
        """One route of the service listed for ``seconds``, then gone."""
        self.lifetimes.observe([view(f'{service}-{number}', service, '198.51.100.1')])
        self.now += seconds
        self.lifetimes.observe([])

    def test_a_route_lives_until_it_leaves_the_table_or_shows_another_exit_ip(self):
        self.lifetimes.observe([view('a', 'psiphon', '198.51.100.1'), view('b', 'psiphon', '198.51.100.2')])
        self.now += 60
        self.lifetimes.observe([view('b', 'psiphon', '198.51.100.9')])   # a gone, b moved
        self.now += 30
        self.lifetimes.observe([])                                        # b on its new IP: 30 s
        self.assertEqual(list(self.lifetimes.lives['psiphon']), [60, 60, 30])
        self.assertEqual(self.lifetimes.median('psiphon'), 60)

    def test_a_route_still_listed_has_no_life_yet(self):
        self.lifetimes.observe([view('a', 'opera', '198.51.100.1')])
        self.now += 3600
        self.lifetimes.observe([view('a', 'opera', '198.51.100.1')])
        self.assertEqual(self.lifetimes.lives, {})
        self.assertIsNone(self.lifetimes.median('opera'))

    def test_a_median_needs_enough_lives_and_rests_on_the_last_ones(self):
        for number in range(MIN_SAMPLES - 1):
            self.live('opera', 600, number)
        self.assertIsNone(self.lifetimes.median('opera'))      # one early loss says little
        self.live('opera', 600, MIN_SAMPLES)
        self.assertEqual(self.lifetimes.median('opera'), 600)
        for number in range(SAMPLES):
            self.live('opera', 60, 100 + number)
        self.assertEqual((self.lifetimes.median('opera'), len(self.lifetimes.lives['opera'])), (60, SAMPLES))

    def test_the_report_has_no_route_ids_or_addresses(self):
        for number in range(MIN_SAMPLES):
            self.live('psiphon', 90.4, number)
        self.live('opera', 7200)
        report = self.lifetimes.report()
        self.assertEqual(report, {'opera': {'median_seconds': None, 'samples': 1},
                                  'psiphon': {'median_seconds': 90, 'samples': MIN_SAMPLES}})
        self.assertNotIn('198.51.100', repr(report))
        self.assertNotIn('psiphon-0', repr(report))


if __name__ == '__main__':
    unittest.main()
