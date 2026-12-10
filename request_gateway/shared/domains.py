"""Domains: one normalised form, and whether a host is under a domain.

A domain a client names (a route's, a grant's, a session's) is compared in one form:
stripped, without a final dot, lower case, IDNA-encoded. A host is under a domain when it
is the domain or one of its subdomains: ``www.upwork.com`` is under ``upwork.com``.
"""

# A domain list a client sends has at most this many names.
MAX_NAMES = 64


def normalize(value):
    """``value`` as a domain in its compared form. A name IDNA cannot encode raises
    ``UnicodeError``."""
    return str(value).strip().rstrip('.').lower().encode('idna').decode()


def names(values):
    """The domains a client sent, normalised; None when there are over ``MAX_NAMES`` or
    one is empty or holds ``/``, ``:`` or ``*``. No domains are an empty tuple."""
    domains = tuple(normalize(value) for value in values or ())
    if len(domains) > MAX_NAMES or any(not v or '/' in v or ':' in v or '*' in v for v in domains):
        return None
    return domains


def under(host, domain):
    """Whether ``host`` is ``domain`` or one of its subdomains."""
    return host == domain or host.endswith('.' + domain)


def under_any(host, domains):
    """Whether ``host`` is under one of ``domains``."""
    return any(under(host, domain) for domain in domains)
