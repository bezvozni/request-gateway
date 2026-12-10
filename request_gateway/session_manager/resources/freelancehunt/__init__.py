"""Freelancehunt: what the solvers need. It has no resource policy yet.

It is not in ``_RESOURCES``: ``get_resource_policy`` does not know it, and the
session manager names its Cloudflare type in ``sites.py``. Only the solver
entry lives here.
"""

name = 'freelancehunt'
domains = ('freelancehunt.com',)
challenge_type = 'cloudflare'
proxy_domains = ('challenges.cloudflare.com',)
# Services that solve its challenge (human_emulator/cloudflare/<service>.py); the first is
# the default unless human_emulator/service-defaults.json names another.
solvers = ('captcha_ai', 'capsolver')
