from django.utils import timezone
from rest_framework.response import Response
from rest_framework.views import exception_handler


def _first_message(value):
    # Pull the first human-readable string out of a DRF error value (str, list or nested dict)
    if isinstance(value, (list, tuple)):
        return _first_message(value[0]) if value else None
    if isinstance(value, dict):
        for v in value.values():
            msg = _first_message(v)
            if msg:
                return msg
        return None
    return str(value) if value else None


def custom_exception_handler(exc, context):
    response = exception_handler(exc, context)

    if response is not None:
        error_data = response.data

        if isinstance(error_data, dict):
            errors = {k: v for k, v in error_data.items() if k != 'detail'}
            # Prefer an explicit detail; otherwise surface the first field error
            # so clients never get a bare "An error occurred" for validation failures.
            message = error_data.get('detail') or _first_message(errors) or 'An error occurred'
            if not errors:
                errors = None
        else:
            message = _first_message(error_data) or 'An error occurred'
            errors = error_data if error_data else None

        response.data = {
            'success': False,
            'statusCode': response.status_code,
            'message': _first_message(message) or 'An error occurred',
            'timestamp': timezone.now().isoformat(),
            'data': None,
            'errors': errors,
        }

    return response
