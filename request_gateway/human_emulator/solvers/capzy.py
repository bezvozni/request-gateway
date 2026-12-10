"""Capzy control API: the CapSolver createTask/getTaskResult protocol at api.capzy.ai.

Protocol: https://github.com/capzy-ai/Perimeterx-Solver (README, docs/parameters.md)
and https://capzy.ai/docs (read 2026-12-01). Same envelope as CapSolver: clientKey
in the JSON body, errorId 0/1 with errorCode, taskId, status processing/ready/
failed, solution. Error codes below are Capzy's documented ones; the docs say
failed solves are refunded, which this client does not rely on.
"""
from request_gateway.human_emulator.solvers.capsolver import CapSolverClient


class CapzyClient(CapSolverClient):
    service = 'capzy'
    code_prefix = 'capzy'
    endpoint = 'https://api.capzy.ai/'
    # Capzy first looks up the proxy's location through it: refused on every
    # solve of 01.12.2026. Added to the grant's domains for this service.
    service_proxy_domains = ('geoip.capzy.ai',)
    # createTask answered with an error and no taskId: no task exists.
    submission_terminal_errors = frozenset((
        'ERROR_KEY_DOES_NOT_EXIST', 'ERROR_IP_NOT_ALLOWED', 'ERROR_IP_BLOCKED',
        'ERROR_INVALID_PARAMS', 'ERROR_BAD_SITEKEY', 'ERROR_TASK_NOT_SUPPORTED',
        'ERROR_WRONG_TASK_TYPE', 'ERROR_PROXY_REQUIRED', 'ERROR_NO_PROXY',
        'ERROR_PROXY_CONNECT_REFUSED', 'ERROR_MAX_TASKS_REACHED', 'ERROR_RATE_LIMITED',
        'ERROR_NO_SLOT_AVAILABLE', 'ERROR_SYSTEM_MAINTENANCE', 'ERROR_ZERO_BALANCE',
        'ERROR_NO_BALANCE'))
    # Documented terminal results of an accepted task ("auto-refunded").
    task_terminal_errors = frozenset((
        'ERROR_TIMEOUT', 'ERROR_CAPTCHA_UNSOLVABLE', 'ERROR_NULL_RESULT', 'ERROR_INTERNAL',
        'ERROR_PROXY_CONNECT_REFUSED'))
