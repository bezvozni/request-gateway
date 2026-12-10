"""Reusable CaptchaAI control API, polling, error rules and submission window."""
import re
from urllib.parse import urlsplit

from request_gateway.human_emulator.errors import SolverError, SolverSubmissionWindowTooShort, SolverUnsettled
from request_gateway.human_emulator.tasks.base import _Solver


class CaptchaAIClient(_Solver):
    service = 'captcha_ai'
    endpoint = 'https://ocr.captchaai.com/'
    initial_wait = 20
    task_terminal_errors = frozenset(('ERROR_CAPTCHA_UNSOLVABLE', 'ERROR_BAD_DUPLICATES',
        'ERROR_PROXY_CONNECT_REFUSED', 'ERROR_PROXY_CONNECTION_FAILED', 'ERROR_BAD_PROXY'))
    terminal_errors = frozenset(('ERROR_CAPTCHA_UNSOLVABLE', 'ERROR_BAD_DUPLICATES', 'ERROR_ZERO_BALANCE',
        'ERROR_KEY_DOES_NOT_EXIST', 'ERROR_WRONG_USER_KEY', 'ERROR_NO_SLOT_AVAILABLE', 'ERROR_PAGEURL',
        'ERROR_PROXY_CONNECT_REFUSED', 'ERROR_PROXY_CONNECTION_FAILED', 'ERROR_BAD_PROXY'))


    def _check_submission_window(self):
        # Full existing POST/GET timeouts plus the documented initial wait.
        # This is not a promise that the supplier will finish within this time.
        if self.deadline - self.clock() < 2 * self.control_timeout + self.initial_wait:
            raise SolverSubmissionWindowTooShort()


    def _api_result(self, result, task_id=None):
        if result.get('status') in (1, '1'):
            return True
        error = result.get('request')
        if isinstance(error, str) and error in self.terminal_errors:
            if task_id is not None and error not in self.task_terminal_errors:
                raise SolverUnsettled('captchaai_response_unrecognized', provider_error=error)
            self._write(status='terminal', outcome='provider_rejected', provider_error=error,
                        **({'task_id': task_id} if task_id is not None else {}))
            raise SolverError('captchaai_task_rejected', provider_error=error)
        if error in ('CAPCHA_NOT_READY', 'CAPTCHA_NOT_READY'):
            return False
        raise SolverUnsettled('captchaai_response_unrecognized')


    def _submit(self, method, url, proxy_url):
        try:
            self._check_submission_window()
        except SolverSubmissionWindowTooShort:
            # Guard persistence may consume time. No control request occurred;
            # retain a truthful terminal receipt rather than an unknown payment.
            self._write(status='terminal', outcome='not_submitted_deadline')
            raise
        result = self._request('post', self.endpoint + 'in.php', data={
            'key': self.key, 'method': method, 'pageurl': url,
            'proxy': urlsplit(proxy_url).netloc, 'proxytype': 'HTTP', 'json': 1})
        if not self._api_result(result):
            raise SolverUnsettled('captchaai_submission_id_missing')
        task_id = str(result.get('request', ''))
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', task_id):
            raise SolverUnsettled('captchaai_submission_id_invalid')
        self._write(status='pending', task_id=task_id)
        self._pending_id = task_id
        self._wait(self.initial_wait)
        return task_id

    def _poll(self, task_id):
        while True:
            result = self._request('get', self.endpoint + 'res.php', params={
                'key': self.key, 'action': 'get', 'id': task_id, 'json': 1})
            if self._api_result(result, task_id):
                self._write(status='terminal', outcome='ready', task_id=task_id)
                return result
            self._wait(5)
