"""Concrete type/resource/service leaves preserve routing and shared service state."""
import ast
import importlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from request_gateway import CaptchaAISolver, ImpulseSolver, create_solver, human_emulator, session_domains
from request_gateway.human_emulator import catalog, workflow
from request_gateway.human_emulator.errors import SolverError
from request_gateway.session_manager.resources import solver_sites
from request_gateway.session_manager.solving import CATALOG

from tests.unit.human_emulator.test_solvers import Clock, Response, Session

# The solver's own folder, found from its module; unresolved, as the code finds it.
PACKAGE = Path(human_emulator.__file__).parent


class LayoutTests(unittest.TestCase):
    def setUp(self):
        # Registration-order defaults: the live service-defaults.json is an operator choice.
        defaults = patch.object(catalog, 'SERVICE_DEFAULTS', Path(tempfile.gettempdir()) / 'no-service-defaults.json')
        defaults.start()
        self.addCleanup(defaults.stop)

    def test_each_adapter_is_its_protection_solution_bound_to_a_site_entry(self):
        # human_emulator/<protection>/<service>.py; the site entry in session_manager/resources/<site>/.
        root = PACKAGE
        sites = {site.name: site for site in solver_sites()}
        for solver in CATALOG.solvers:
            with self.subTest(solver=solver.__name__):
                solution = solver.__mro__[1]
                module = importlib.import_module(solution.__module__)
                expected = root / solver.challenge_type / f'{solver.service}.py'
                self.assertEqual(Path(module.__file__).resolve(), expected.resolve())
                site = sites[solver.resource]
                self.assertIn(solver.service, site.solvers)
                self.assertEqual((solver.challenge_type, solver.domains, solver.proxy_domains),
                                 (site.challenge_type, tuple(site.domains), tuple(site.proxy_domains)))
        # A checkout updated by git pull may keep ignored files there; no code may stay.
        self.assertEqual([], list((root / 'problems').rglob('*.py')))
        self.assertEqual(sorted(path.name for path in (root / 'solvers').glob('*.py')),
                         ['__init__.py', 'capsolver.py', 'captcha_ai.py', 'capzy.py', 'the_impulse.py'])
        # The paid-task runtime is in tasks/ and the errors in errors.py; solvers/ holds only API clients.
        self.assertEqual(sorted(path.name for path in (root / 'tasks').glob('*.py')),
                         ['__init__.py', 'abandoned.py', 'base.py', 'slots.py'])
        tree = ast.parse((root / 'solvers' / '__init__.py').read_text(encoding='utf-8'))
        self.assertTrue(all(isinstance(node, ast.Expr) for node in tree.body))
        engine = importlib.import_module('request_gateway.human_emulator.solvers')
        self.assertFalse(hasattr(engine, 'CaptchaAISolver'))
        self.assertFalse(hasattr(engine, 'ImpulseSolver'))

    def test_shared_provider_clients_are_separate_from_type_resource_bindings(self):
        from request_gateway.human_emulator.solvers.captcha_ai import CaptchaAIClient
        from request_gateway.human_emulator.solvers.the_impulse import ImpulseClient
        from request_gateway.human_emulator.cloudflare.captcha_ai import CloudflareCaptchaAI
        self.assertTrue(issubclass(CloudflareCaptchaAI, CaptchaAIClient))
        self.assertTrue(issubclass(ImpulseSolver, ImpulseClient))
        self.assertIn('_submit', CaptchaAIClient.__dict__)
        self.assertIn('_poll', CaptchaAIClient.__dict__)
        self.assertNotIn('_submit', CaptchaAISolver.__dict__)
        self.assertNotIn('_poll', CloudflareCaptchaAI.__dict__)
        self.assertIn('_solve_site', ImpulseClient.__dict__)
        self.assertNotIn('_solve_site', ImpulseSolver.__dict__)

    def test_informational_relationships_match_the_actual_registry(self):
        relationships = json.loads((PACKAGE / 'relationships.json').read_bytes())
        actual = {(solver.challenge_type, solver.resource, solver.service) for solver in CATALOG.solvers}
        documented = {(row['captcha_type'], row['resource'], row['service'])
                      for row in relationships['implemented']}
        self.assertEqual(actual, documented)
        self.assertTrue(relationships['informational_only'])

    def test_public_service_classes_point_to_the_concrete_leaves(self):
        self.assertIs(CaptchaAISolver, CATALOG.solvers[0])
        # The Impulse is the first PerimeterX leaf, so it stays the Fiverr default.
        self.assertIs(ImpulseSolver, next(s for s in CATALOG.solvers if s.challenge_type == 'perimeterx'))

    def test_resource_binding_selects_its_own_leaf_and_keeps_one_service_state(self):
        with patch.object(workflow.credentials, 'load', return_value='fixture'):
            upwork = create_solver('upwork', session=Mock())
            fh = create_solver('https://freelancehunt.com/', challenge_type='cloudflare',
                               allowed_domains=('freelancehunt.com',), session=Mock())
        self.assertEqual((upwork.resource, fh.resource), ('upwork', 'freelancehunt'))
        self.assertIsNot(type(upwork), type(fh))
        self.assertEqual(upwork._parallel_root, fh._parallel_root)
        self.assertEqual(fh._parallel_root, PACKAGE / 'solvers/captcha_ai/state')
        self.assertEqual(fh.domains, ('freelancehunt.com',))
        self.assertEqual(session_domains(fh.domains, solve_challenges=True),
                         ('freelancehunt.com', 'api.ipify.org', 'challenges.cloudflare.com'))

    def test_fh_leaf_preserves_cloudflare_wire_protocol_and_real_target(self):
        clock = Clock()
        http = Session(posts=[Response({'status': 1, 'request': 'fixture-id'})],
                       gets=[Response({'status': 1, 'result': 'fixture-cookie',
                                       'user_agent': 'Fixture', 'expires_in': 120})])
        with tempfile.TemporaryDirectory() as folder, patch.object(
                workflow.credentials, 'load', return_value='fixture-key'):
            solver = create_solver('https://freelancehunt.com/', challenge_type='cloudflare',
                                   allowed_domains=('freelancehunt.com',), session=http,
                                   state_dir=folder, clock=clock, sleep=clock.sleep)
            target = 'https://freelancehunt.com/project/fixture/1.html'
            result = solver.solve(target, 'http://fixture:password@external.example:1234')
        self.assertEqual(result['cookies'], {'cf_clearance': 'fixture-cookie'})
        self.assertEqual([call[0] for call in http.calls], ['post', 'get'])
        self.assertEqual(http.calls[0][2]['data']['pageurl'], target)
        self.assertEqual(http.calls[0][2]['data']['method'], 'cloudflare_challenge')
        self.assertEqual(http.calls[1][2]['params']['id'], 'fixture-id')

    def test_explicit_generic_resource_does_not_borrow_an_upwork_binding(self):
        with patch.object(workflow.credentials, 'load', return_value='fixture'):
            solver = create_solver('custom.example', challenge_type='cloudflare',
                                   allowed_domains=('custom.example',), session=Mock())
        self.assertEqual(type(solver).__module__, 'request_gateway.human_emulator.cloudflare.captcha_ai')
        self.assertEqual(solver.domains, ('custom.example',))
        self.assertFalse(hasattr(solver, 'resource'))
        with patch.object(workflow.credentials, 'load') as load, self.assertRaises(SolverError):
            create_solver('custom.example')
        load.assert_not_called()

    def test_conflicting_resource_types_are_not_silently_registered(self):
        class WrongType(CaptchaAISolver):
            challenge_type = 'perimeterx'

        with patch.object(CATALOG, 'solvers', (*CATALOG.solvers, WrongType)), self.assertRaisesRegex(
                SolverError, '^challenge_resource_conflict$'):
            CATALOG.resource_for('upwork.com')
