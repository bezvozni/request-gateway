"""The session manager's one exception and the code of any failure it reports.

``SessionUnavailable`` says no session could be issued now. ``error_code`` names any
failure in snake_case for answers and reports: a solver's own code, an error's ``code``,
``http_<status>`` for an HTTP error, else the error's class name. No server text or
secret goes into a code.
"""


class SessionUnavailable(RuntimeError):
    """No session could be issued now; ``retryable`` says whether to try later."""

    def __init__(self, code, retryable=True):
        self.code, self.retryable = code, retryable
        super().__init__(code)


def error_code(error):
    from request_gateway.human_emulator.errors import SolverError
    if isinstance(error, SolverError):
        return str(error)
    code = getattr(error, 'code', None)
    if isinstance(code, str) and code.replace('_', '').isalnum():
        return code
    if isinstance(code, int):
        return f'http_{code}'
    return type(error).__name__
