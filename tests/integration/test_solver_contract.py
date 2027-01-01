"""D-159: the gateway consumes one pinned external solver implementation and owns no Pinggy."""
import hashlib
import importlib.metadata
from pathlib import Path
import re
import unittest

import yaml

import deploy
import problem_solvers
from request_gateway.session_manager import handle, service
from tests.support import ROOT


class SolverPackageContractTests(unittest.TestCase):
    def test_gateway_uses_actual_sdk_classes_and_verdicts(self):
        self.assertIs(handle.ResourceSession, problem_solvers.ResourceSession)
        self.assertIs(service.SolverRotation, problem_solvers.SolverRotation)
        self.assertIs(service.classify, problem_solvers.classify)
        self.assertIs(service.route_fault, problem_solvers.route_fault)
        self.assertFalse(Path(problem_solvers.__file__).resolve().is_relative_to(ROOT.resolve()))
        for name in ('human_emulator', 'pinggy', 'shared', 'session_manager/resources'):
            self.assertEqual(list((ROOT / 'request_gateway' / name).rglob('*.py')), [])

    def test_sdk_wheel_has_the_pinned_installed_version_and_hash(self):
        pin = (ROOT / 'ci/requirements-solvers.txt').read_text(encoding='utf-8')
        name, version, digest = re.search(
            r'^(\S+)==(\S+) --hash=sha256:([0-9a-f]{64})$', pin, re.M).groups()
        wheel = ROOT / 'vendor' / (name.replace('-', '_') + '-' + version + '-py3-none-any.whl')
        self.assertEqual(hashlib.sha256(wheel.read_bytes()).hexdigest(), digest)
        self.assertEqual(importlib.metadata.version(name), version)

    def test_runtime_stack_and_deployer_own_gateway_only(self):
        stack = yaml.safe_load((ROOT / 'compose.yaml').read_text(encoding='utf-8'))
        self.assertEqual(set(stack['services']), {'gateway', 'edge'})
        self.assertEqual(deploy.SERVICES, ('gateway',))
        self.assertEqual(deploy.START_ORDER, ('gateway',))
        self.assertIn('solver-pinggy:18886', stack['services']['gateway']['environment']['PINGGY_URL'])
        self.assertTrue(stack['networks']['routes-net']['external'])
