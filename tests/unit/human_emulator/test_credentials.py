"""Credential bootstrap fixtures only; no account, provider or canonical state."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from problem_solvers.human_emulator import credentials
from problem_solvers.solving import create_solver


class CredentialTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.environment = patch.dict(os.environ, {
            name + suffix: '' for names in credentials.ENV_NAMES.values() for name in names
            for suffix in ('', '_FILE')})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def secret(self, content, name='CAPTCHAAI_API_KEY'):
        """A mounted secret file for ``name`` (``<NAME>_FILE``)."""
        file = self.root / name.lower()
        file.write_bytes(content if isinstance(content, bytes) else content.encode('utf-8'))
        os.environ[name + '_FILE'] = str(file)
        return file

    def test_no_key_is_a_typed_failure_without_exception_text(self):
        with self.assertRaises(credentials.CredentialError) as caught:
            credentials.load('captcha_ai')
        self.assertEqual(type(caught.exception).__name__, 'SolverCredentialsUnavailable')
        self.assertFalse(caught.exception.submission_attempted)
        self.assertEqual(str(caught.exception), 'solver_credentials_unavailable')
        self.assertFalse(credentials.configured('captcha_ai'))

    def test_a_missing_key_chains_no_earlier_exception(self):
        try:
            raise LookupError('fixture caller')
        except LookupError:
            with self.assertRaises(credentials.SolverCredentialsUnavailable) as caught:
                credentials.load('captcha_ai')
        self.assertTrue(caught.exception.__suppress_context__)
        self.assertIsNone(caught.exception.__cause__)

    def test_configured_reads_no_secret_file(self):
        # Configuration only: an empty secret file counts, and nothing is opened.
        self.secret('')
        with patch('builtins.open', side_effect=AssertionError('configured() opened a file')):
            self.assertTrue(credentials.configured('captcha_ai'))

    def test_unknown_service_is_refused(self):
        with self.assertRaisesRegex(ValueError, '^Unknown solver service$'):
            credentials.load('fixture_unknown')

    def test_factory_failure_never_constructs_solver_for_either_provider(self):
        from problem_solvers import CaptchaAISolver, ImpulseSolver, SolverCredentialsUnavailable
        for target, constructor in (('upwork', CaptchaAISolver), ('fiverr', ImpulseSolver)):
            with self.subTest(target=target), patch.object(credentials, 'load',
                    side_effect=SolverCredentialsUnavailable()), patch.object(
                    constructor, '__init__', return_value=None) as factory:
                with self.assertRaises(SolverCredentialsUnavailable):
                    create_solver(target)
                factory.assert_not_called()

    def test_names_in_order_and_each_value_before_its_file(self):
        self.secret('from-file')
        os.environ['CAPTCHA_AI_KEY'] = 'second'
        self.assertEqual(credentials.load('captcha_ai'), 'from-file')
        os.environ['CAPTCHAAI_API_KEY'] = ' first '
        self.assertEqual(credentials.load('captcha_ai'), 'first')
        os.environ['CAPTCHAAI_API_KEY'] = os.environ['CAPTCHAAI_API_KEY_FILE'] = ''
        self.assertEqual(credentials.load('captcha_ai'), 'second')
        self.assertTrue(credentials.configured('captcha_ai'))

    def test_secret_file_is_read_in_place_without_bom_or_newline(self):
        self.secret('﻿fixture-key\r\n')
        self.assertTrue(credentials.configured('captcha_ai'))
        self.assertEqual(credentials.load('captcha_ai'), 'fixture-key')

    def test_unreadable_empty_and_oversized_files_are_safe(self):
        from problem_solvers import SolverCredentialsUnavailable, CredentialError
        self.assertTrue(issubclass(SolverCredentialsUnavailable, CredentialError))
        missing = self.root / 'private-missing-path'
        for name, setting in (('missing', str(missing)), ('folder', str(self.root))):
            os.environ['CAPTCHAAI_API_KEY_FILE'] = setting
            with self.subTest(kind=name), self.assertRaises(SolverCredentialsUnavailable) as caught:
                credentials.load('captcha_ai')
            self.assertEqual(str(caught.exception), 'solver_credentials_unavailable')
            self.assertTrue(caught.exception.__suppress_context__)
        for name, content in (('empty', ''), ('blank', ' \n'), ('oversized', b'k' * 65537),
                              ('not utf-8', b'\xff\xfe\xfd')):
            self.secret(content)
            with self.subTest(kind=name), self.assertRaises(SolverCredentialsUnavailable) as caught:
                credentials.load('captcha_ai')
            self.assertEqual(str(caught.exception), 'solver_credentials_unavailable')

    def test_rotation_is_read_each_time_without_plaintext_cache(self):
        file = self.secret('first')
        self.assertEqual(credentials.load('captcha_ai'), 'first')
        file.write_text('second', encoding='utf-8')
        self.assertEqual(credentials.load('captcha_ai'), 'second')

    def test_no_dpapi_or_powershell_is_left(self):
        # No running copy read the DPAPI key files; keys come from the environment.
        for name in ('path', 'save', 'powershell', 'doubled_paste', '_unprotect', 'ROOT'):
            self.assertFalse(hasattr(credentials, name), name)
        import problem_solvers as request_gateway
        self.assertNotIn('solver_key_path', request_gateway.__all__)
        self.assertIs(request_gateway.load_solver_key, credentials.load)


if __name__ == '__main__':
    unittest.main()
