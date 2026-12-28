from rest_framework.throttling import ScopedRateThrottle


class ActionRateThrottle(ScopedRateThrottle):
    """
    ScopedRateThrottle that counts each action of a view apart: every action with the view's throttle_scope gets the
    whole rate of the scope, instead of sharing it. A client is its user with a token, or else its IP.
    """

    def get_cache_key(self, request, view):
        key = super().get_cache_key(request, view)
        if key is None:
            return None
        return f'{key}_{getattr(view, "action", None)}'
