"""Lazy imports for the implementation and its tests. Consumer interfaces use HTTP."""
from importlib import import_module

_EXPORTS = {
    'VPNHubClient': ('.route_provider.vpn_hub.client', 'VPNHubClient'),
    'ManagedSession': ('.human_emulator.session', 'ManagedSession'),
    'ResourceSession': ('.session_manager.resource_session', 'ResourceSession'),
    'ResourceSessionError': ('.session_manager.resource_session', 'ResourceSessionError'),
    'HTTPResourceAdapter': ('.session_manager.resource_http', 'HTTPResourceAdapter'),
    'get_resource_policy': ('.session_manager.resources', 'get_resource_policy'),
    'classify_challenge': ('.session_manager.resources', 'classify_challenge'),
    'create_solver': ('.session_manager.solving', 'create_solver'),
    'captcha_types': ('.session_manager.solving', 'captcha_types'),
    'captcha_services': ('.session_manager.solving', 'captcha_services'),
    'session_domains': ('.session_manager.solving', 'session_domains'),
    'solver_credentials_present': ('.human_emulator.workflow', 'solver_credentials_present'),
    'CaptchaAISolver': ('.session_manager.solving', 'CaptchaAISolver'),
    'ImpulseSolver': ('.session_manager.solving', 'ImpulseSolver'),
    'SolverError': ('.human_emulator.errors', 'SolverError'),
    'SolverUnsettled': ('.human_emulator.errors', 'SolverUnsettled'),
    'SolverAttemptUnresolved': ('.human_emulator.errors', 'SolverAttemptUnresolved'),
    'SolverSubmissionWindowTooShort': ('.human_emulator.errors', 'SolverSubmissionWindowTooShort'),
    'CredentialError': ('.human_emulator.credentials', 'CredentialError'),
    'SolverCredentialsUnavailable': ('.human_emulator.credentials', 'SolverCredentialsUnavailable'),
    'load_solver_key': ('.human_emulator.credentials', 'load'),
}
__all__ = tuple(_EXPORTS)


def __getattr__(name):
    if name not in _EXPORTS:
        raise AttributeError(name)
    module, attribute = _EXPORTS[name]
    value = getattr(import_module(module, __name__), attribute)
    globals()[name] = value
    return value
