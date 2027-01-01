"""D-158: original stored fixtures cannot silently become compressed or large captures."""
from pathlib import Path
import tempfile
import unittest

from request_gateway.check import fixture_problems
from tests.support import ROOT


class FixturePublicationTests(unittest.TestCase):
    def test_shipped_fixtures_have_provenance_and_are_small_plain_html(self):
        self.assertEqual(list(fixture_problems(ROOT)), [])
        self.assertEqual(len(list((ROOT / 'tests/fixtures').glob('*.html'))), 3)

    def test_a_capture_compressed_dump_or_large_page_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / 'tests/fixtures'
            folder.mkdir(parents=True)
            (folder / 'capture.html').write_bytes(b'<html>unreviewed capture</html>')
            (folder / 'dump.gz').write_bytes(b'compressed')
            marker = b'<!-- Synthetic fixture authored for this project; -->'
            (folder / 'large.html').write_bytes(marker + b' ' * 8192)
            nested = folder / 'nested'
            nested.mkdir()
            (nested / 'capture.html.gz').write_bytes(b'compressed')
            (nested / 'binary.html').write_bytes(marker + b'\xff\xfe\x00')
            errors = list(fixture_problems(root))
            self.assertEqual(len(errors), 5)
            self.assertTrue(any('nested/capture.html.gz' in error for error in errors))
            self.assertTrue(any('not UTF-8' in error for error in errors))
            self.assertTrue(any('uncompressed' in error for error in errors))
            self.assertTrue(any('8 KiB' in error for error in errors))
            self.assertTrue(any('provenance' in error for error in errors))
