import logging

from rest_framework.throttling import SimpleRateThrottle

logger = logging.getLogger(__name__)


class _FailOpenThrottle(SimpleRateThrottle):
    def allow_request(self, request, view):
        try:
            return super().allow_request(request, view)
        except Exception:
            # Redis outage must not block logins — per-code attempt limits still apply
            logger.exception('Auth throttle unavailable')
            return True


# caps auth requests from one address across all auth endpoints
class AuthIPThrottle(_FailOpenThrottle):
    scope = 'auth_ip'
    rate = '30/min'

    def get_cache_key(self, request, view):
        return self.cache_format % {'scope': self.scope, 'ident': self.get_ident(request)}


# caps password guesses against one account, even from many addresses
class LoginEmailThrottle(_FailOpenThrottle):
    scope = 'login_email'
    rate = '10/min'

    def get_cache_key(self, request, view):
        email = str(request.data.get('email', '')).strip().lower()
        if not email:
            return None
        return self.cache_format % {'scope': self.scope, 'ident': email}
