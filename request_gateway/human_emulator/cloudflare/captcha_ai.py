"""How CaptchaAI solves Cloudflare: cloudflare_challenge, cf_clearance and its UA back."""
from request_gateway.human_emulator.solvers.captcha_ai import CaptchaAIClient


class CloudflareCaptchaAI(CaptchaAIClient):
    challenge_type = 'cloudflare'
    proxy_domains = ('challenges.cloudflare.com',)

    def _solve(self, url, proxy_url):
        task_id = self._submit('cloudflare_challenge', url, proxy_url)
        result = self._poll(task_id)
        return self._solution({'cookies': {'cf_clearance': result.get('result') or result.get('request')},
                               'user_agent': result.get('user_agent'), 'expires_in': result.get('expires_in', 120)})
