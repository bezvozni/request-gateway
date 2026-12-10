"""Reusable The Impulse PX control API and correlated task polling."""
import re

from request_gateway.human_emulator.errors import SolverError, SolverUnsettled
from request_gateway.human_emulator.tasks.base import _Solver


class ImpulseClient(_Solver):
    service = 'the_impulse'
    endpoint = 'https://api.theimpulse.cc/api/v1/px/tasks'
    # A failed task's ``error_code`` values that may be kept and reported; any other
    # code or text stays out of errors, receipts and reports.
    task_terminal_errors = frozenset(('ip_blacklisted',))
    terminal_errors = task_terminal_errors

    def _solve_site(self, site, proxy_url):
        headers = {'X-API-Key': self.key}
        result = self._request('post', self.endpoint, json={'proxy': proxy_url, 'site': site}, headers=headers)
        task_id = result.get('task_id')
        if not isinstance(task_id, str) or not re.fullmatch(r'px_[A-Za-z0-9_-]{1,256}', task_id):
            raise SolverUnsettled('impulse_submission_id_invalid')
        self._write(status='pending', task_id=task_id)
        self._pending_id = task_id
        while True:
            status = result.get('status')
            if status == 'ready':
                self._write(status='terminal', outcome='ready', task_id=task_id)
                return self._solution(result)
            if status in ('failed', 'cancelled', 'expired'):
                code = result.get('error_code')
                code = code if status == 'failed' and code in self.task_terminal_errors else None
                self._write(status='terminal', outcome=status, task_id=task_id,
                            **({'provider_error': code} if code else {}))
                # The exit IP is blacklisted for the site: a fault of the route, not of the service.
                error = (SolverError('impulse_ip_blacklisted', provider_error=code) if code == 'ip_blacklisted'
                         else SolverError('impulse_task_terminal_failure'))
                error.task_id = task_id
                raise error
            if status not in ('pending', 'processing'):
                raise SolverUnsettled('impulse_task_status_unknown')
            remaining = self.deadline - self.clock()
            if remaining <= 0:
                raise SolverUnsettled('solver_deadline_exceeded')
            result = self._request('get', self.endpoint + '/' + task_id,
                                   params={'wait': min(35, max(0, int(remaining) - 2))}, headers=headers)
            if result.get('task_id', task_id) != task_id:
                raise SolverUnsettled('impulse_task_identity_mismatch')
            if result.get('status') in ('pending', 'processing'):
                self._wait(2)
