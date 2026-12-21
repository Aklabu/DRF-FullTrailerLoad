import secrets
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import OtpCode, User

# (max codes, window) per purpose — login is looser because it already needs the password
ISSUE_LIMITS = {
    OtpCode.Purpose.LOGIN_2FA: (10, timedelta(hours=1)),
    OtpCode.Purpose.PASSWORD_RESET: (10, timedelta(days=1)),
    OtpCode.Purpose.EMAIL_VERIFICATION: (10, timedelta(days=1)),
}


# Returns a new code, or None when the user has requested too many
@transaction.atomic
def issue_otp(user, purpose):
    # lock the user so parallel requests cannot leave several live codes
    User.objects.select_for_update().get(pk=user.pk)
    limit, window = ISSUE_LIMITS[purpose]
    codes = OtpCode.objects.filter(user=user, purpose=purpose)
    if codes.filter(created_at__gte=timezone.now() - window).count() >= limit:
        return None

    codes.filter(used=False).update(used=True)
    code = f'{secrets.randbelow(10 ** 6):06d}'
    OtpCode.objects.create(user=user, code=code, purpose=purpose)
    return code
