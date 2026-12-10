"""What the provider does with a response a client reports on one of its sessions.

The provider vouches for a session twice: when it issues it (target page opened,
CAPTCHA solved if one came) and after it re-solves a CAPTCHA on the client's URL.
A CAPTCHA reported before the client got a single clean page after such a vouch
means the route is bad for this site right now: the session is replaced, not
solved again. A CAPTCHA after clean work is solved on the URL
where it appeared, at most ``max_resolves`` times per session. A block is never
solved. A replacement is always a new session with a new id: the IP of a session
never changes.
"""

CONTINUE, SOLVE, REPLACE = 'continue', 'solve', 'replace'


def decide(state, *, solvable, clean_since_vouch, resolves, max_resolves):
    """Return (action, reason) for a classified response.

    ``state`` is the provider's classification: None for a normal page,
    'challenge' or 'blocked'.
    """
    if state is None:
        return CONTINUE, 'clean'
    if state == 'blocked':
        return REPLACE, 'blocked'
    if state != 'challenge':
        raise ValueError('session_response_state_invalid')
    if clean_since_vouch <= 0:
        return REPLACE, 'challenged_right_after_vouch'
    if not solvable:
        return REPLACE, 'challenge_unsolvable_site'
    if resolves >= max_resolves:
        return REPLACE, 'resolve_limit'
    return SOLVE, 'challenge_after_clean_work'
