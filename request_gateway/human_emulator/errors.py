"""Solver errors, and the closed list of provider error codes that may be reported."""


# CAPTCHA services' own error codes that may be reported: a closed list, never free text.
PROVIDER_ERRORS = frozenset((
    'ERROR_CAPTCHA_UNSOLVABLE', 'ERROR_BAD_DUPLICATES', 'ERROR_ZERO_BALANCE',
    'ERROR_KEY_DOES_NOT_EXIST', 'ERROR_WRONG_USER_KEY', 'ERROR_NO_SLOT_AVAILABLE',
    'ERROR_PAGEURL', 'ERROR_PROXY_CONNECT_REFUSED', 'ERROR_PROXY_CONNECTION_FAILED', 'ERROR_BAD_PROXY',
    # CapSolver errorCode values (docs.capsolver.com api-error, 2026-11-28).
    'ERROR_KEY_DENIED_ACCESS', 'ERROR_INVALID_TASK_DATA', 'ERROR_TASK_NOT_SUPPORTED', 'ERROR_RATE_LIMIT',
    'ERROR_SERVICE_UNAVALIABLE', 'ERROR_IP_BANNED', 'ERROR_KEY_TEMP_BLOCKED', 'ERROR_SETTLEMENT_FAILED',
    'ERROR_PROXY_BANNED', 'ERROR_TASK_TIMEOUT', 'ERROR_TASKID_INVALID',
    # Seen live 27.12.2026: getTaskResult, HTTP 400 and errorId=1, for a task it no longer knows.
    'ERROR_TASK_NOT_FOUND',
    # Seen live 27.12.2026: CapSolver took the task and could not solve it.
    'ERROR_CAPTCHA_SOLVE_FAILED',
    # Capzy errorCode values (capzy.ai/docs, 2026-12-01).
    'ERROR_IP_NOT_ALLOWED', 'ERROR_IP_BLOCKED', 'ERROR_INVALID_PARAMS', 'ERROR_BAD_SITEKEY',
    'ERROR_WRONG_TASK_TYPE', 'ERROR_PROXY_REQUIRED', 'ERROR_NO_PROXY', 'ERROR_MAX_TASKS_REACHED',
    'ERROR_RATE_LIMITED', 'ERROR_SYSTEM_MAINTENANCE', 'ERROR_NO_BALANCE', 'ERROR_TIMEOUT',
    'ERROR_NULL_RESULT', 'ERROR_INTERNAL',
    # The Impulse error_code of a failed task.
    'ip_blacklisted',
))


def reported_provider_error(error):
    """The service's own code behind ``error``, from the closed list; ``other`` for a code
    not on it, None without one."""
    code = getattr(error, 'provider_error', None)
    if code is None:
        return None
    return code if isinstance(code, str) and code in PROVIDER_ERRORS else 'other'


class SolverError(RuntimeError):
    """A known terminal rejection/failure, containing no server-provided text."""

    def __init__(self, message, *, provider_error=None):
        super().__init__(message)
        self.provider_error = provider_error


class SolverUnsettled(SolverError):
    """Current attempt outcome is unknown; never replay its submitted POST."""


class SolverAttemptUnresolved(SolverUnsettled):
    """This attempt ended without a result; later independent requests may run."""

    code = 'solver_attempt_unresolved'
    outcome = 'unknown'
    submission_attempted = True
    independent_requests_allowed = True
    automatic_original_retry = False


class SolverSubmissionWindowTooShort(SolverError):
    """No POST: the remaining deadline cannot fund the first result request."""

    code = 'solver_submission_window_too_short'
    submission_attempted = False

    def __init__(self):
        super().__init__(self.code)
