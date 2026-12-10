"""Settings from environment variables, and port numbers.

A setting comes from an argument first, then a component-prefixed environment variable,
then the JSON config, then a constant (CONTRIBUTING.md). The ``env_*`` readers take the
mapping to read, ``os.environ`` or a test's dict: the provider containers build their
plan from it.
"""


def env_bool(env, name, default):
    """``1``, ``true``, ``yes`` or ``on`` (any case) is true; unset or empty is ``default``."""
    raw = env.get(name, '').strip().lower()
    return default if not raw else raw in ('1', 'true', 'yes', 'on')


def env_int(env, name, default, low, high):
    """An integer between ``low`` and ``high``, clamped; unset or empty is ``default``."""
    raw = env.get(name, '').strip()
    return max(low, min(high, int(raw) if raw else default))


def env_list(env, name, default):
    """Comma-separated items, blanks dropped; unset is the ``default`` string's items."""
    return [item.strip() for item in env.get(name, default).split(',') if item.strip()]


def tcp_port(value):
    """``value`` as a TCP port number 1-65535, or None when it is not one."""
    text = str(value)
    return int(text) if text.isdigit() and 0 < int(text) < 65536 else None
