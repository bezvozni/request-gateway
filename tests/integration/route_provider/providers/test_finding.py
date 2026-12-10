"""A provider's adapter finds its routes: when it looks, what it keeps."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from request_gateway.route_provider.providers import finding


class Looker(finding.Finder):
    """A finder whose looks return what the test hands it."""

    def __init__(self, state_dir, seen, **options):
        super().__init__('test', state_dir, **options)
        self.seen = seen
        self.looks = 0
        self.grown = []

    def look(self):
        self.looks += 1
        if isinstance(self.seen, Exception):
            raise self.seen
        return list(self.seen)

    def grew(self, new):
        self.grown.append(list(new))


class FinderTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.state = Path(self.root.name)
        self.now = [1000.0]

    def finder(self, seen, **options):
        options.setdefault('interval', 3600)
        return Looker(self.state, seen, clock=lambda: self.now[0], **options)

    def look(self, finder):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            new = finder.look_once()
        return new, [json.loads(line) for line in out.getvalue().splitlines()]

    def test_first_look_waits_its_delay_then_looks_every_interval(self):
        finder = self.finder(['a'], first=120)
        self.assertFalse(finder.due(1119.0))
        self.assertTrue(finder.due(1120.0))
        new, events = self.look(finder)
        self.assertEqual(new, ['a'])
        self.assertEqual(finder.grown, [['a']])
        self.assertEqual(events[-1], {'provider': 'test', 'event': 'looked', 'new': 1, 'known': 1})
        self.assertFalse(finder.due(1000.0 + 3599))
        self.assertTrue(finder.due(1000.0 + 3600))

    def test_what_was_found_and_the_next_look_survive_a_restart(self):
        finder = self.finder(['a', 'b', 'a'])
        self.look(finder)
        again = self.finder(['c'])
        self.assertEqual(again.known(), ['a', 'b'])
        self.assertEqual(again.next_at, 1000.0 + 3600)
        self.assertFalse(again.due(1500.0))

    def test_nothing_is_dropped_and_repeats_are_not_added(self):
        finder = self.finder(['a'])
        self.look(finder)
        finder.seen = ['a', 'b']
        self.assertEqual(self.look(finder)[0], ['b'])
        finder.seen = []
        self.assertEqual(self.look(finder)[0], [])
        self.assertEqual(finder.known(), ['a', 'b'])
        self.assertEqual(finder.grown, [['a'], ['b']])

    def test_a_failed_look_is_logged_and_tried_again_soon(self):
        finder = self.finder(ConnectionError('list unreachable'))
        new, events = self.look(finder)
        self.assertEqual(new, [])
        self.assertEqual(events[-1]['event'], 'look_failed')
        self.assertIn('ConnectionError', events[-1]['error'])
        self.assertEqual(finder.next_at, 1000.0 + finding.RETRY_SECONDS)

    def test_without_an_interval_it_looks_only_while_it_knows_nothing(self):
        finder = self.finder([], interval=0)
        self.assertTrue(finder.due(1000.0))
        self.look(finder)
        self.assertFalse(finder.due(1000.0 + finding.RETRY_SECONDS - 1))
        self.assertTrue(finder.due(1000.0 + finding.RETRY_SECONDS))
        finder.seen = ['a']
        self.look(finder)
        self.assertFalse(finder.due(1e12))

    def test_a_broken_state_file_starts_fresh_and_invalid_items_are_ignored(self):
        (self.state / 'finder.json').write_text('{"found": ["a", 7, ""], "next_at": true}', encoding='utf-8')
        finder = self.finder([])
        self.assertEqual(finder.known(), ['a'])
        self.assertEqual(finder.next_at, 1000.0)
        (self.state / 'finder.json').write_text('not json', encoding='utf-8')
        self.assertEqual(self.finder([]).known(), [])

    def test_the_thread_starts_looks_and_stops(self):
        finder = self.finder(['a'])
        with contextlib.redirect_stdout(io.StringIO()):
            finder.start()
            for _ in range(200):
                if finder.looks:
                    break
                finder.stopping.wait(0.01)
            finder.stop()
        self.assertEqual(finder.looks, 1)
        self.assertFalse(finder.thread.is_alive())


if __name__ == '__main__':
    unittest.main()
