"""Reusable CapSolver control API: createTask/getTaskResult, error rules, window.

Protocol: https://docs.capsolver.com/en/guide/api-createtask/ ,
https://docs.capsolver.com/en/guide/api-gettaskresult/ and
https://docs.capsolver.com/en/guide/api-error/ (read 2026-11-28).
Both control calls are HTTP POST with JSON. Internally the submission keeps the
base 'post' role (marks a possibly paid attempt) and result polling uses the
base 'get' role, so the shared retry and unknown-outcome rules apply
unchanged. Server-provided text is never stored or raised.
"""
import re

import requests

from request_gateway.human_emulator.errors import SolverError, SolverSubmissionWindowTooShort, SolverUnsettled
from request_gateway.human_emulator.tasks.base import _Solver


class CapSolverClient(_Solver):
    service = 'capsolver'
    # Prefix of our own error codes; a service speaking the same protocol sets its own.
    code_prefix = 'capsolver'
    endpoint = 'https://api.capsolver.com/'
    control_timeout = 30
    poll_interval = 2
    # createTask without a taskId: no task exists, nothing is charged.
    submission_terminal_errors = frozenset((
        'ERROR_ZERO_BALANCE', 'ERROR_KEY_DENIED_ACCESS', 'ERROR_INVALID_TASK_DATA',
        'ERROR_TASK_NOT_SUPPORTED', 'ERROR_RATE_LIMIT', 'ERROR_SERVICE_UNAVALIABLE',
        'ERROR_IP_BANNED', 'ERROR_KEY_TEMP_BLOCKED', 'ERROR_SETTLEMENT_FAILED',
        'ERROR_PROXY_BANNED', 'ERROR_CAPTCHA_UNSOLVABLE',
        # Seen live 29.11.2026: errorId=1 and no taskId, the proxy was not reachable.
        'ERROR_PROXY_CONNECT_REFUSED'))
    # Documented terminal results of an accepted task ("No deduction" for unsolvable).
    task_terminal_errors = frozenset((
        'ERROR_CAPTCHA_UNSOLVABLE', 'ERROR_TASK_TIMEOUT', 'ERROR_PROXY_BANNED',
        # Seen live 27.12.2026 (7 of 7 checked): errorId=1, status=failed, 15-56 s into the task.
        'ERROR_CAPTCHA_SOLVE_FAILED'))

    def _check_submission_window(self):
        # One full submission call plus one result call; not a supplier promise.
        if self.deadline - self.clock() < 2 * self.control_timeout + self.poll_interval:
            raise SolverSubmissionWindowTooShort()

    def _request_once(self, method, endpoint, **kwargs):
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            raise SolverUnsettled('solver_deadline_exceeded')
        if method == 'post':
            self._submission_attempted = True
        response = None
        try:
            response = self.session.post(endpoint, timeout=min(self.control_timeout, remaining),
                                         allow_redirects=False, **kwargs)
            status = response.status_code
            try:
                result = response.json()
            except ValueError:
                result = None
            # CapSolver reports API errors in an errorId body, also with 4xx.
            if isinstance(result, dict) and result.get('errorId') in (0, 1) and 200 <= status < 500:
                return result
            if not 200 <= status < 300:
                error = SolverUnsettled('solver_control_http_failure')
                error.retryable_get = method == 'get' and status in (408, 429, 500, 502, 503, 504)
                error.retry_after = 0
                raise error
            raise SolverUnsettled('solver_response_invalid')
        except SolverError:
            raise
        except (requests.ConnectionError, requests.Timeout, ConnectionError, TimeoutError):
            error = SolverUnsettled('solver_control_result_unknown')
            error.retryable_get = method == 'get'
            raise error from None
        except Exception:
            raise SolverUnsettled('solver_control_result_unknown') from None
        finally:
            if response is not None:
                response.close()

    @staticmethod
    def _error_code(result):
        code = result.get('errorCode')
        return code if isinstance(code, str) and re.fullmatch(r'ERROR_[A-Z_]{1,64}', code) else None

    def _create(self, task):
        try:
            self._check_submission_window()
        except SolverSubmissionWindowTooShort:
            # Guard persistence may consume time; no control request occurred.
            self._write(status='terminal', outcome='not_submitted_deadline')
            raise
        result = self._request('post', self.endpoint + 'createTask',
                               json={'clientKey': self.key, 'task': task})
        task_id = result.get('taskId')
        if result.get('errorId') == 1:
            code = self._error_code(result)
            if code in self.submission_terminal_errors and not task_id:
                self._write(status='terminal', outcome='provider_rejected', provider_error=code)
                raise SolverError(self.code_prefix + '_task_rejected', provider_error=code)
            # The outcome stays unknown; the receipt keeps the service's code.
            self._write(status='submitting', provider_error=code)
            raise SolverUnsettled(self.code_prefix + '_response_unrecognized', provider_error=code)
        if not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', task_id):
            raise SolverUnsettled(self.code_prefix + '_submission_id_invalid')
        self._write(status='pending', task_id=task_id)
        self._pending_id = task_id
        return task_id, result

    def _result(self, task_id, result):
        """Poll one accepted task; createTask may already carry a ready solution."""
        while True:
            status = result.get('status')
            if result.get('errorId') == 1 or status == 'failed':
                code = self._error_code(result)
                if code in self.task_terminal_errors or (status == 'failed' and code is None):
                    self._write(status='terminal', outcome='provider_rejected', provider_error=code,
                                task_id=task_id)
                    raise SolverError(self.code_prefix + '_task_rejected', provider_error=code)
                self._write(status='pending', provider_error=code, task_id=task_id)
                raise SolverUnsettled(self.code_prefix + '_response_unrecognized', provider_error=code)
            if status == 'ready' and isinstance(result.get('solution'), dict):
                self._write(status='terminal', outcome='ready', task_id=task_id)
                return result['solution']
            if status not in (None, 'idle', 'processing'):
                raise SolverUnsettled(self.code_prefix + '_task_status_unknown')
            self._wait(self.poll_interval)
            result = self._request('get', self.endpoint + 'getTaskResult',
                                   json={'clientKey': self.key, 'taskId': task_id})
            if result.get('taskId', task_id) != task_id:
                raise SolverUnsettled(self.code_prefix + '_task_identity_mismatch')
