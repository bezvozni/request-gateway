"""Type/service relations and domain selection without credentials or network."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import request_gateway as api
from request_gateway.human_emulator import catalog, workflow
from request_gateway.human_emulator.errors import SolverError
from request_gateway import CaptchaAISolver, ImpulseSolver
from request_gateway.session_manager.solving import CATALOG


class CatalogTests(unittest.TestCase):
    def test_public_catalog_only_lists_implemented_types_and_services(self):
        with patch.object(workflow.credentials, 'load') as load:
            self.assertEqual(api.captcha_types(), ('cloudflare', 'perimeterx'))
            self.assertEqual(api.captcha_services('cloudflare'), ('captcha_ai', 'capsolver'))
            self.assertEqual(api.captcha_services('perimeterx'), ('the_impulse', 'capzy'))
            load.assert_not_called()

    def test_explicit_service_selects_its_own_key(self):
        for target, service, implementation in (
                ('upwork', 'captcha_ai', CaptchaAISolver),
                ('fiverr', 'the_impulse', ImpulseSolver)):
            with self.subTest(target=target), patch.object(
                    workflow.credentials, 'load', return_value='fixture') as load:
                result = api.create_solver(target, service=service, session=Mock())
                self.assertIs(type(result), implementation)
                load.assert_called_once_with(service)

    def test_same_type_can_select_two_services_without_domain_changes(self):
        class OtherCloudflare(CaptchaAISolver):
            service = 'fixture_other'

        with patch.object(CATALOG, 'solvers', (*CATALOG.solvers, OtherCloudflare)), patch.object(
                workflow.credentials, 'load', return_value='fixture') as load:
            self.assertEqual(api.captcha_services('cloudflare'), ('captcha_ai', 'capsolver', 'fixture_other'))
            first = api.create_solver('upwork', session=Mock())
            other = api.create_solver('upwork', service='fixture_other', session=Mock())
            self.assertIs(type(first), CaptchaAISolver)
            self.assertIs(type(other), OtherCloudflare)
            self.assertEqual(first.challenge_type, other.challenge_type)
            self.assertEqual(first.domains, other.domains)
            self.assertEqual(first.proxy_domains, other.proxy_domains)
            self.assertEqual([call.args[0] for call in load.call_args_list],
                             ['captcha_ai', 'fixture_other'])

    def test_one_service_can_implement_several_types(self):
        class OtherPerimeterX(ImpulseSolver):
            service = 'captcha_ai'

        with patch.object(CATALOG, 'solvers', (*CATALOG.solvers, OtherPerimeterX)), patch.object(
                workflow.credentials, 'load', return_value='fixture') as load:
            self.assertEqual(api.captcha_services('perimeterx'), ('the_impulse', 'capzy', 'captcha_ai'))
            result = api.create_solver('fiverr', service='captcha_ai', session=Mock())
            self.assertIs(type(result), OtherPerimeterX)
            self.assertEqual(result.challenge_type, 'perimeterx')
            load.assert_called_once_with('captcha_ai')

    def test_failed_selected_service_is_not_replaced_on_the_same_attempt(self):
        class OtherCloudflare(CaptchaAISolver):
            service = 'fixture_other'

        with patch.object(CATALOG, 'solvers', (*CATALOG.solvers, OtherCloudflare)), patch.object(
                workflow.credentials, 'load', return_value='fixture') as load, patch.object(
                CaptchaAISolver, 'solve', side_effect=SolverError('fixture_failure')), patch.object(
                OtherCloudflare, 'solve') as other_submit:
            result = api.create_solver('upwork', session=Mock())
            with self.assertRaisesRegex(SolverError, '^fixture_failure$'):
                result.solve('https://upwork.com/', 'fixture-route')
            other_submit.assert_not_called()
            load.assert_called_once_with('captcha_ai')

    def test_service_order_puts_the_configured_default_first(self):
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            defaults = Path(folder) / 'service-defaults.json'
            defaults.write_text(json.dumps({'freelancehunt': 'captcha_ai', 'fiverr': 'capzy',
                                            'upwork': 'no_such_service'}), encoding='utf-8')
            with patch.object(catalog, 'SERVICE_DEFAULTS', defaults):
                self.assertEqual(CATALOG.service_order('freelancehunt'), ('captcha_ai', 'capsolver'))
                self.assertEqual(CATALOG.service_order('fiverr'), ('capzy', 'the_impulse'))
                self.assertEqual(CATALOG.service_order('upwork'), ('captcha_ai', 'capsolver'))
                self.assertEqual(CATALOG.service_order('unknown'), ())
            defaults.write_text(json.dumps({'freelancehunt': 'capsolver'}), encoding='utf-8')
            with patch.object(catalog, 'SERVICE_DEFAULTS', defaults):
                self.assertEqual(CATALOG.service_order('freelancehunt'), ('capsolver', 'captcha_ai'))

    def test_known_domain_cannot_override_its_type_even_with_allowlist(self):
        with patch.object(workflow.credentials, 'load') as load:
            for target, wrong_type, allowed in (
                    ('https://www.fiverr.com/search', 'cloudflare', ['fiverr.com']),
                    ('upwork.com', 'perimeterx', ['upwork.com'])):
                with self.subTest(target=target), self.assertRaisesRegex(
                        SolverError, '^challenge_type_conflict$'):
                    api.create_solver(target, challenge_type=wrong_type, allowed_domains=allowed)
            load.assert_not_called()

    def test_incompatible_or_unknown_service_rejected_before_key_access(self):
        with patch.object(workflow.credentials, 'load') as load:
            for target, service in (('upwork', 'the_impulse'), ('fiverr', 'captcha_ai'),
                                    ('upwork', 'missing'), ('upwork', ['captcha_ai'])):
                with self.subTest(target=target, service=service), self.assertRaisesRegex(
                        SolverError, '^challenge_service_unsupported$'):
                    api.create_solver(target, service=service)
            load.assert_not_called()

    def test_unknown_type_has_no_advertised_solver(self):
        for kind in ('recaptcha_v2', '', None, ['cloudflare']):
            with self.subTest(kind=kind), self.assertRaisesRegex(
                    SolverError, '^challenge_type_unsupported$'):
                api.captcha_services(kind)


class GivenSitesTests(unittest.TestCase):
    """The human emulator knows no site; it binds only the sites it is given."""

    def test_a_catalog_and_its_workflow_serve_only_the_given_sites(self):
        site = SimpleNamespace(name='fixture_site', domains=('www.fixture.example', 'fixture.example'),
                               challenge_type='cloudflare', proxy_domains=('challenges.cloudflare.com',),
                               solvers=('captcha_ai', 'capsolver'))
        own = catalog.Catalog([site])
        self.assertEqual([(solver.resource, solver.service) for solver in own.solvers],
                         [('fixture_site', 'captcha_ai'), ('fixture_site', 'capsolver')])
        self.assertEqual(own.bound('fixture_site', 'captcha_ai').__name__, 'FixtureSiteCloudflareCaptchaAI')
        self.assertEqual(own.resource_for('www.fixture.example'), 'fixture_site')
        self.assertIsNone(own.resource_for('www.upwork.com'))
        flow = workflow.Workflow(own, lambda target: site if target in (site.name, *site.domains) else None)
        no_defaults = Path(tempfile.gettempdir()) / 'no-service-defaults.json'
        with patch.object(catalog, 'SERVICE_DEFAULTS', no_defaults), patch.object(
                workflow.credentials, 'load', return_value='fixture') as load:
            solver = flow.create_solver('fixture_site', session=Mock())
            with self.assertRaisesRegex(SolverError, '^challenge_type_required$'):
                flow.create_solver('www.upwork.com')
        load.assert_called_once_with('captcha_ai')
        self.assertEqual((solver.resource, solver.domains), ('fixture_site', site.domains))
        self.assertEqual(flow.cookie_scope('https://www.other.example/page'), ('.other.example', '/'))


if __name__ == '__main__':
    unittest.main()
