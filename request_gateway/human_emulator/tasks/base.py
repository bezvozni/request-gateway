"""The paid-task base of the API clients: one paid submission per solve.

Protocols: https://docs.captchaai.com/guides/cloudflare-challenge/ and
https://api.theimpulse.cc/openapi.json . Target traffic uses the supplied Hub
proxy at the solver. These clients only contact the HTTPS solver control APIs.
No credentials, proxy URLs or solution cookies are written to task state.

A solve takes a slot (slots.py) and writes its receipt there before the POST; an
unknown outcome left in a slot is kept (abandoned.py) and never sent again.

Each control request is a CLIENT span that names the service and its host, never the
URL: CaptchaAI's polls carry the key in the query (D-156). No ``traceparent`` goes to
a service: it is not ours.
"""
from contextlib import contextmanager
from copy import copy
import json
import hashlib
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import time
import uuid
from urllib.parse import urlsplit

from opentelemetry import trace
from opentelemetry.trace import SpanKind
import requests

from request_gateway.human_emulator.errors import SolverAttemptUnresolved, SolverError, SolverUnsettled
from request_gateway.human_emulator.tasks.slots import SolverSlots, capacity
from request_gateway.shared.http_retry import retry_after_seconds

_TRACER = trace.get_tracer(__name__)


def normalize_solution(result):
    """Validate the implemented cookie/UA result once for both consumer types."""
    if not isinstance(result, dict):
        raise SolverError('solver_solution_invalid')
    cookies, agent = result.get('cookies'), result.get('user_agent')
    try:
        expiry = float(result.get('expires_in', 120))
    except (TypeError, ValueError):
        expiry = 0
    if (not isinstance(cookies, dict) or not cookies or not isinstance(agent, str) or not agent
            or any(c in agent for c in '\r\n') or not math.isfinite(expiry) or expiry <= 10
            or any(not isinstance(k, str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", k)
                   or not isinstance(v, str) or not v or '\r' in v or '\n' in v for k, v in cookies.items())):
        raise SolverError('solver_solution_invalid')
    return {'cookies': dict(cookies), 'user_agent': agent, 'expires_in': expiry}


def _local_failure(error):
    """Only code location and numeric OS diagnostics; never exception text/locals."""
    operation, line = 'solve', None
    frame = error.__traceback__
    while frame is not None:
        if frame.tb_frame.f_globals.get('__name__') == __name__:
            operation, line = frame.tb_frame.f_code.co_name, frame.tb_lineno
        frame = frame.tb_next
    kind = type(error).__name__
    if kind not in ('PermissionError', 'OSError', 'FileNotFoundError', 'TypeError',
                    'ValueError', 'KeyError', 'AttributeError', 'RuntimeError'):
        kind = 'Exception'
    return {'operation': operation, 'line': line, 'error_type': kind,
            **{key: getattr(error, key) if type(getattr(error, key, None)) is int else None
               for key in ('errno', 'winerror')}}


def default_state_dir(service):
    """Writable directory for solver task journals, slot locks, and unknown-outcome archives."""
    base = os.environ.get('REQUEST_GATEWAY_STATE_DIR', '').strip()
    if base:
        return Path(base) / 'human_emulator' / 'solvers' / service / 'state'
    return Path(__file__).parent.parent / 'solvers' / service / 'state'


class _Solver:
    control_timeout = 45
    service = ''
    challenge_type = ''
    domains = ()
    proxy_domains = ()
    service_proxy_domains = ()
    # Challenge page of the current attempt, set by ResourceSession when known.
    challenge_html = None

    def __init__(self, key, *, session=None, state_dir=None, timeout=240,
                 clock=time.monotonic, sleep=time.sleep):
        if not isinstance(key, str) or not key.strip():
            raise SolverError('solver_key_missing')
        if not math.isfinite(timeout) or not 0 < timeout <= 240:
            raise SolverError('solver_timeout_invalid')
        self.key = key
        self._credential_scope = hashlib.sha256((self.service + '\0' + key).encode('utf-8')).hexdigest()
        # Keep the public session handle for existing callers. Owned solves
        # create call-local sessions instead of sharing this idle handle.
        self.session = session if session is not None else requests.Session()
        self.owns_session = session is None
        self.session.trust_env = False
        self.session.proxies = {}
        self._session_lock = threading.Lock()
        # Every solve takes a slot under this folder; its receipt is the slot's file.
        self._parallel_root = Path(state_dir) if state_dir is not None else default_state_dir(self.service)
        self.timeout, self.clock, self.sleep = timeout, clock, sleep

    def _write(self, **state):
        state = {'service': self.service, 'updated_at': time.time(), **state}
        if getattr(self, '_attempt_id', None):
            state['attempt_id'] = self._attempt_id
            state['credential_scope'] = self._credential_scope
        name, preserve, phase = None, False, 'write'
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.state_path.parent,
                                             prefix=self.state_path.stem + '-recovery-', suffix='.tmp',
                                             delete=False) as output:
                name = output.name
                json.dump(state, output)
                output.flush()
                os.fsync(output.fileno())
            phase = 'replace'
            # Python rb handles on Windows do not share DELETE access. A
            # brief observer read must not destroy an accepted task receipt.
            delays = (.01, .02, .04, .08, .16)
            for attempt in range(len(delays) + 1):
                try:
                    os.replace(name, self.state_path)
                    break
                except OSError as exc:
                    if getattr(exc, 'winerror', None) not in (5, 32, 33) or attempt == len(delays):
                        raise
                    if self.clock() + delays[attempt] >= getattr(self, 'deadline', math.inf):
                        raise
                    time.sleep(delays[attempt])
        except OSError as exc:
            # Keep the temporary receipt: it may be the only record of a paid task.
            # Never make a failed pending/terminal write look like a rejected submission.
            preserve = True
            error = SolverUnsettled('solver_state_' + phase + '_failed')
            task_id = state.get('task_id')
            valid = isinstance(task_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,256}', task_id)
            error.task_id = task_id if valid else None
            error.local_failure = _local_failure(exc)
            error.recovery_file = Path(name).name if name is not None else None
            raise error from None
        finally:
            if name and not preserve and os.path.exists(name):
                os.unlink(name)

    @contextmanager
    def _guard(self):
        with SolverSlots(self._parallel_root, capacity=capacity(self.service)).claim(
                self.deadline, self.clock, self.sleep) as path:
            self.state_path = path
            self._check_submission_window()
            # A network error can happen after the server accepted payment but
            # before it returned the ID. Write this marker BEFORE the POST.
            self._write(status='submitting')
            yield

    def _request(self, method, endpoint, **kwargs):
        attempt = 0
        while True:
            try:
                return self._traced_request(method, endpoint, **kwargs)
            except SolverUnsettled as error:
                if method != 'get' or not getattr(error, 'retryable_get', False):
                    raise
                if getattr(error, 'retry_after', 0) > 0 and getattr(self, '_pending_id', None):
                    self._write(status='pending', task_id=self._pending_id,
                                retry_after_utc=time.time() + error.retry_after)
                delay = max(min(5 * 2 ** min(attempt, 2), 20), getattr(error, 'retry_after', 0))
                self._wait(delay)
                attempt += 1

    def _traced_request(self, method, endpoint, **kwargs):
        """One control request as a CLIENT span: the service, the host, the error code."""
        verb = method.upper()
        attributes = {'http.request.method': verb, 'server.address': urlsplit(endpoint).hostname or '',
                      'gateway.solver': self.service}
        with _TRACER.start_as_current_span(verb, kind=SpanKind.CLIENT, attributes=attributes) as span:
            try:
                return self._request_once(method, endpoint, **kwargs)
            except SolverError as error:
                span.set_attribute('error.type', str(error))
                raise

    def _request_once(self, method, endpoint, **kwargs):
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            raise SolverUnsettled('solver_deadline_exceeded')
        if method == 'post':
            self._submission_attempted = True
        response = None
        try:
            response = getattr(self.session, method)(endpoint, timeout=min(self.control_timeout, remaining),
                                                     allow_redirects=False, **kwargs)
            status = response.status_code
            if not 200 <= status < 300:
                if method == 'post' and status in (400, 401, 402, 403, 422, 429):
                    self._write(status='terminal', outcome='submission_rejected')
                    raise SolverError('solver_submission_rejected')
                error = SolverUnsettled('solver_control_http_failure')
                error.retryable_get = method == 'get' and status in (408, 429, 500, 502, 503, 504)
                try:
                    value = getattr(response, 'headers', {}).get('Retry-After', 0)
                    delay = retry_after_seconds(value, time.time())
                    error.retry_after = delay if delay is not None and delay > 0 else 0
                except (TypeError, ValueError, OverflowError):
                    error.retry_after = 0
                raise error
            result = response.json()
            if not isinstance(result, dict):
                raise SolverUnsettled('solver_response_invalid')
            return result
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

    def _wait(self, seconds):
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            raise SolverUnsettled('solver_deadline_exceeded')
        self.sleep(min(seconds, remaining))

    def _validate(self, url, proxy_url):
        try:
            target, proxy = urlsplit(url), urlsplit(proxy_url)
            valid = (target.scheme == 'https' and target.hostname in self.domains and not target.username
                     and not target.password and target.port in (None, 443) and proxy.scheme in ('http', 'https')
                     and proxy.hostname and proxy.port and proxy.username and proxy.password)
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise SolverError('solver_target_or_proxy_invalid')

    def _solution(self, result):
        return normalize_solution(result)

    def _check_submission_window(self):
        # Only a service with an established first-result window overrides this.
        pass

    def solve(self, url, proxy_url):
        # Every call owns its deadline, selected state slot and HTTP session.
        # A caller-supplied test/custom session cannot be used concurrently.
        worker = copy(self)
        worker._attempt_id = uuid.uuid4().hex
        worker._submission_attempted = False
        if worker.owns_session:
            worker.session = None
        custom_session_locked = False
        try:
            worker._validate(url, proxy_url)
            if not self.owns_session:
                custom_session_locked = self._session_lock.acquire(blocking=False)
                if not custom_session_locked:
                    raise SolverError('solver_custom_session_busy')
            worker.deadline = worker.clock() + worker.timeout
            with worker._guard():
                if worker.owns_session:
                    worker.session = requests.Session()
                worker.session.trust_env = False
                worker.session.proxies = {}
                return worker._solve(url, proxy_url)
        except SolverError as exc:
            if isinstance(exc, SolverUnsettled) and worker._submission_attempted:
                current = SolverAttemptUnresolved(str(exc), provider_error=exc.provider_error)
                for key in ('local_failure', 'task_id', 'recovery_file'):
                    if hasattr(exc, key):
                        setattr(current, key, getattr(exc, key))
                raise current from None
            raise
        except Exception as exc:
            error_type = SolverAttemptUnresolved if worker._submission_attempted else SolverUnsettled
            error = error_type('solver_local_state_or_result_unknown')
            error.local_failure = _local_failure(exc)
            raise error from None
        finally:
            if worker.owns_session and worker.session is not None:
                worker.session.close()
            if custom_session_locked:
                self._session_lock.release()
