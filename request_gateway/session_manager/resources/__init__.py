"""Resource policies shared by HTTP and browser session adapters.

Lookup only selects known resource hosts. It never loads solver credentials or
provider transports, and it does not infer a challenge type for unknown sites.
"""
from importlib import import_module
from urllib.parse import urlsplit


_RESOURCES = ('upwork', 'fiverr')
# Sites with a CAPTCHA solver, in the order human_emulator registers them.
_SOLVED = ('upwork', 'freelancehunt', 'fiverr')


def solver_sites():
    """Site entries the solvers are bound to: name, domains, challenge_type, proxy_domains, solvers."""
    return tuple(import_module('.'+name, __name__) for name in _SOLVED)


def get_resource_policy(target):
    if not isinstance(target, str):
        return None
    value = target.strip().lower()
    if value in _RESOURCES:
        name = value
    else:
        try:
            absolute = '://' in value
            parsed = urlsplit(value if absolute else '//' + value)
            if (absolute and parsed.scheme != 'https' or parsed.username or parsed.password
                    or parsed.port not in (None, 443)
                    or not absolute and (parsed.path or parsed.query or parsed.fragment)):
                return None
            name = next((name for name in _RESOURCES
                         if parsed.hostname in import_module('.'+name, __name__).domains), None)
        except (ValueError, TypeError):
            return None
    return import_module('.'+name, __name__) if name is not None else None


def classify_challenge(target, status, headers, text):
    """Recognize a response without selecting or submitting a solver task.

    Known sites use their retained policy. Other targets retain the common
    structural signals previously checked by the shared parser transport.
    Returning None leaves positive resource acceptance to the operation adapter.
    """
    policy = get_resource_policy(target)
    if policy is not None:
        return policy.classify(status, headers, text)
    from request_gateway.session_manager.resources._common import classify_generic
    return classify_generic(status, headers, text)
