"""The seconds an HTTP ``Retry-After`` asks for.

A site's answer (the gateway's pacing) and a CAPTCHA service's answer (the paid-task
runtime) say it the same way: a delay in seconds or an HTTP date. Each caller decides
what is too long or too short for it.
"""
from email.utils import parsedate_to_datetime
import math


def retry_after_seconds(value, now):
    """The seconds ``value`` asks for, a delay or an HTTP date read at ``now`` (epoch
    seconds); negative for a date already past. None when it is unreadable or infinite.
    Only a string is read as a date: a header value is one, and anything else is not a date."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        if not isinstance(value, str):
            return None
        try:
            seconds = parsedate_to_datetime(value).timestamp() - now
        except (TypeError, ValueError, OverflowError, IndexError):
            return None
    return seconds if math.isfinite(seconds) else None
