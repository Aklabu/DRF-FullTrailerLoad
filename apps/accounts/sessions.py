import logging
import uuid

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from rest_framework.exceptions import AuthenticationFailed

logger = logging.getLogger(__name__)

# JWT claim holding the login session the token belongs to
SESSION_CLAIM = 'sid'
SESSION_REPLACED_CODE = 'session_replaced'
SESSION_REPLACED_MESSAGE = 'You were signed out because your account was signed in on another browser.'


# Channel group every live socket of a user joins, so a new login can close them
def session_group(user_id):
    return f'user_session_{user_id}'


# Starts a new login session — tokens from any earlier login stop working
def start_session(user):
    user.active_session_id = uuid.uuid4()
    user.save(update_fields=['active_session_id'])
    _close_live_sockets(user)
    return str(user.active_session_id)


# Logout ends the session on the server too, so its unexpired access token stops working
def end_session(user):
    user.active_session_id = uuid.uuid4()
    user.save(update_fields=['active_session_id'])
    _close_live_sockets(user)


# Tokens issued before single-session login have no sid; they stay valid until the account's next login
def is_current_session(user, token):
    current = str(user.active_session_id) if user.active_session_id else None
    return token.get(SESSION_CLAIM) == current


def session_replaced_error():
    return AuthenticationFailed({'detail': SESSION_REPLACED_MESSAGE, 'code': SESSION_REPLACED_CODE})


def _close_live_sockets(user):
    channel_layer = get_channel_layer()
    if not channel_layer:
        return
    try:
        async_to_sync(channel_layer.group_send)(
            session_group(user.id),
            {'type': 'session.replaced', 'session_id': str(user.active_session_id)},
        )
    except Exception:
        # Redis outage must not block logins — old sockets are still refused on reconnect
        logger.exception('Could not close live sockets for user %s', user.pk)
