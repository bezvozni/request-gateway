"""The package has one public consumer API and no former root entry points."""
import importlib
import importlib.util
from pathlib import Path
import subprocess
import sys
import unittest

import request_gateway as bypass

from tests.support import ROOT


class PublicAPITests(unittest.TestCase):
    """One package of sibling layers, and the old roots stay gone (D-128)."""

    def test_exports_use_the_actual_components_without_duplicate_classes_or_state(self):
        for name, (module_name, attribute) in bypass._EXPORTS.items():
            with self.subTest(name=name):
                component = importlib.import_module(module_name, 'request_gateway')
                self.assertIs(getattr(bypass, name), getattr(component, attribute))
        with self.assertRaises(AttributeError):
            getattr(bypass, 'unknown_public_attribute')

    def test_old_roots_and_compatibility_module_are_absent(self):
        for name in ('vpn_hub', 'anti_captcha', 'human_emulator', 'session_provider'):
            with self.subTest(name=name):
                self.assertFalse((ROOT/name).exists())
                self.assertIsNone(importlib.util.find_spec(name))
        self.assertIsNone(importlib.util.find_spec('request_gateway._compat'))
        self.assertIsNone(importlib.util.find_spec('request_gateway.anti_captcha'))

    def test_session_manager_route_provider_emulator_and_checkers_are_siblings(self):
        # The gateway uses the session manager, which uses the other three.
        package = Path(bypass.__file__).resolve().parent
        for name in ('session_manager', 'route_provider', 'human_emulator', 'checkers'):
            with self.subTest(name=name):
                self.assertTrue((package / name / '__init__.py').is_file())
        # A checkout updated by git pull may keep ignored state there; no code may stay.
        self.assertEqual([], list((package / 'session_provider').rglob('*.py')))
        route_provider = (package / 'route_provider').rglob('*.py')
        upward = [path.relative_to(package).as_posix() for path in route_provider
                  if 'request_gateway.session_manager' in path.read_text(encoding='utf-8')]
        self.assertEqual([], upward)

    def test_proxy_only_import_is_lightweight_and_current_cli_paths_work(self):
        source = ('from request_gateway import VPNHubClient; '
                  'import sys; assert "requests" not in sys.modules; '
                  'assert "curl_cffi" not in sys.modules')
        result = subprocess.run([sys.executable, '-X', 'utf8', '-B', '-c', source],
            cwd=ROOT, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in ('request_gateway.route_provider', 'request_gateway.route_provider.vpn_hub.client'):
            with self.subTest(name=name):
                result = subprocess.run([sys.executable, '-X', 'utf8', '-B', '-m', name, '--help'],
                    cwd=ROOT, capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('usage:', result.stdout)
