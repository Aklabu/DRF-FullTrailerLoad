from rest_framework_simplejwt.authentication import JWTAuthentication

from .sessions import is_current_session, session_replaced_error


# JWT auth that only accepts tokens from the account's latest login — one browser at a time
class SingleSessionJWTAuthentication(JWTAuthentication):
    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        if not is_current_session(user, validated_token):
            raise session_replaced_error()
        return user
