"""The package has one public consumer API and no former root entry points."""
import hashlib
import importlib
import importlib.metadata
import importlib.util
from pathlib import Path
import re
import subprocess
import sys
import unittest

import request_gateway as bypass

from tests.support import ROOT


class PublicAPITests(unittest.TestCase):
    """One package of sibling layers, and the old roots stay gone (D-128)."""

    def test_exports_use_the_actual_components_without_duplicate_classes_or_state(self):
        self.assertEqual(bypass.__all__, ('VPNHubClient',))
        self.assertIs(bypass.VPNHubClient, importlib.import_module('route_provider_client').VPNHubClient)
        with self.assertRaises(AttributeError):
            getattr(bypass, 'create_solver')
        with self.assertRaises(AttributeError):
            getattr(bypass, 'unknown_public_attribute')

    def test_old_roots_and_compatibility_module_are_absent(self):
        for name in ('vpn_hub', 'anti_captcha', 'human_emulator', 'session_provider'):
            with self.subTest(name=name):
                self.assertFalse((ROOT/name).exists())
                self.assertIsNone(importlib.util.find_spec(name))
        self.assertIsNone(importlib.util.find_spec('request_gateway._compat'))
        self.assertIsNone(importlib.util.find_spec('request_gateway.anti_captcha'))

    def test_session_manager_emulator_and_checkers_are_siblings(self):
        # The gateway uses the session manager, which uses the other two.
        package = Path(bypass.__file__).resolve().parent
        for name in ('session_manager', 'checkers'):
            with self.subTest(name=name):
                self.assertTrue((package / name / '__init__.py').is_file())
        for moved in ('human_emulator', 'pinggy', 'shared', 'session_manager/resources'):
            self.assertEqual(list((package / moved).rglob('*.py')), [])
        # A checkout updated by git pull may keep ignored state there; no code may stay.
        self.assertEqual([], list((package / 'session_provider').rglob('*.py')))

    def test_the_route_provider_is_an_installed_client_and_no_server_code_is_here(self):
        """The provider's server lives in its own repository; here is its client (D-157)."""
        package = Path(bypass.__file__).resolve().parent
        self.assertEqual([], list((package / 'route_provider').rglob('*.py')))
        self.assertFalse((ROOT / 'route_provider_client').exists())
        self.assertIs(bypass.VPNHubClient, importlib.import_module('route_provider_client').VPNHubClient)

    def test_the_vendored_client_is_the_one_pinned_and_installed(self):
        """One wheel, by hash, the same in the images, CI and here (D-157)."""
        name, version, digest = re.search(r'^(\S+)==(\S+) --hash=sha256:([0-9a-f]{64})$', (
            ROOT / 'ci' / 'requirements-provider.txt').read_text(encoding='utf-8'), re.M).groups()
        wheels = list((ROOT / 'vendor').glob('route_provider_client-*.whl'))
        self.assertEqual([wheel.name for wheel in wheels], [f'{name.replace("-", "_")}-{version}-py3-none-any.whl'])
        self.assertEqual(hashlib.sha256(wheels[0].read_bytes()).hexdigest(), digest)
        self.assertEqual(importlib.metadata.version(name), version)

    def test_proxy_only_import_is_lightweight_and_current_cli_paths_work(self):
        source = ('from problem_solvers import VPNHubClient; '
                  'import sys; assert "requests" not in sys.modules; '
                  'assert "curl_cffi" not in sys.modules')
        result = subprocess.run([sys.executable, '-X', 'utf8', '-B', '-c', source],
            cwd=ROOT, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = subprocess.run([sys.executable, '-X', 'utf8', '-B', '-m', 'route_provider_client', '--help'],
            cwd=ROOT, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('usage:', result.stdout)
