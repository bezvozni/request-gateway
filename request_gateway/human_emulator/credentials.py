"""Solver API keys from the environment. Never print secret values.

A service's key is ``<NAME>`` or a secret file named by ``<NAME>_FILE``, for each of
its names in ``ENV_NAMES``; compose passes both from the local ``.env``. The file is
read inside the gateway container, so it must be visible there (a compose secret or a
mount). No other key store is read.
"""
import os
from pathlib import Path

ENV_NAMES = {'captcha_ai': ('CAPTCHAAI_API_KEY', 'CAPTCHA_AI_KEY'),
             'the_impulse': ('THE_IMPULSE_API_KEY',),
             'capsolver': ('CAPSOLVER_API_KEY',),
             'capzy': ('CAPZY_API_KEY',)}


class CredentialError(RuntimeError):
    """A safe, actionable credential configuration error."""


class SolverCredentialsUnavailable(CredentialError):
    """Credential bootstrap failed locally, before acquire or a solver POST.

    This says nothing about older task receipts. Consumers may defer this new
    call, but must not clear guards or reclassify earlier generic failures.
    """

    code = 'solver_credentials_unavailable'
    submission_attempted = False

    def __init__(self):
        super().__init__(self.code)


def _from_file(name):
    """``<NAME>_FILE``: a mounted secret file (Docker secrets), read in place, never copied."""
    secret = os.environ.get(name + '_FILE', '').strip()
    if not secret:
        return ''
    try:
        with open(secret, 'rb') as stream:
            content = stream.read(65537)
        if len(content) > 65536:
            raise ValueError('secret file too large')
        return content.decode('utf-8-sig').strip()
    except (OSError, ValueError):
        raise SolverCredentialsUnavailable() from None


def configured(service):
    """Configuration only: no file read, no account query."""
    return any(os.environ.get(name, '').strip() or Path(os.environ.get(name + '_FILE', '') or '.').is_file()
               for name in ENV_NAMES[service])


def load(service):
    """The service's key, read anew on every call; nothing is cached."""
    if service not in ENV_NAMES:
        raise ValueError('Unknown solver service')
    for name in ENV_NAMES[service]:
        value = os.environ.get(name, '').strip() or _from_file(name)
        if value:
            return value
    # No exception of the caller is chained to it.
    raise SolverCredentialsUnavailable() from None
