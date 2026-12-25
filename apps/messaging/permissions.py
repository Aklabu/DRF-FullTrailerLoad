from rest_framework.permissions import BasePermission

from apps.accounts.models import Company

PRIVATE_MESSAGING_TIERS = (Company.Tier.BULLETIN_PLUS, Company.Tier.FULL_MARKETPLACE)


def can_use_private_messaging(user):
    company = getattr(user, 'company', None)
    return bool(company and company.has_access(*PRIVATE_MESSAGING_TIERS))


# Private (1:1) messaging is a paid feature: Bulletin Plus or Marketplace, verified by an admin.
# The community chat is free and does not use this.
class HasPrivateMessaging(BasePermission):
    message = 'Private messaging is available on the Bulletin Plus and Marketplace plans once your account is verified.'

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and can_use_private_messaging(request.user))
