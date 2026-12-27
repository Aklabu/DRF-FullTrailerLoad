from rest_framework import status
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.views import APIView

from utils.response import CustomResponse

from .models import ComplianceDocument
from .serializers import (
    ChangePasswordSerializer,
    CompanyMeSerializer,
    CompanyMeUpdateSerializer,
    ComplianceDocumentSerializer,
    ForgotPasswordSerializer,
    LoginOtpSerializer,
    RegisterSerializer,
    ResendVerificationSerializer,
    ResetPasswordSerializer,
    VerificationStatusSerializer,
    VerifyOtpSerializer,
)
from .sessions import end_session
from .throttles import AuthIPThrottle, LoginEmailThrottle


class RegisterView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [AuthIPThrottle]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        company, user = serializer.create(serializer.validated_data)
        return CustomResponse.success(
            message='Registration initiated. Please check your email for a 6-digit verification code.',
            data={'email': user.email},
            status_code=status.HTTP_201_CREATED,
        )


# Step 1 of login — verify credentials, send 2FA OTP
class LoginView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [AuthIPThrottle, LoginEmailThrottle]

    def post(self, request):
        serializer = LoginOtpSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.send_otp()
        email = serializer.validated_data['_user'].email
        return CustomResponse.success(
            message='Credentials verified. A login code has been sent to your email.',
            data={'email': email},
        )


# Universal OTP verification — handles email_verification, login_2fa, password_reset
class VerifyOtpView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [AuthIPThrottle]

    def post(self, request):
        serializer = VerifyOtpSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = serializer.save()
        purpose = serializer.validated_data['purpose']

        if purpose == 'login_2fa':
            return CustomResponse.success(
                message='Login successful.',
                data=result,
            )
        if purpose == 'email_verification':
            return CustomResponse.success(
                message='Email verified. Your account is now active.',
                data=result,
                status_code=status.HTTP_200_OK,
            )
        if purpose == 'password_reset':
            return CustomResponse.success(
                message='OTP verified. Use the reset_token to set your new password.',
                data=result,
            )


# Always returns 200 to avoid leaking whether an email is registered
class ResendVerificationView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [AuthIPThrottle]

    def post(self, request):
        serializer = ResendVerificationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.send_otp()
        return CustomResponse.success(
            message='If your account is awaiting verification, a new code has been sent.',
        )


# Returns and updates the authenticated user's company profile
class MeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company = request.user.company
        if not company:
            return CustomResponse.error(
                message='No company found.',
                status_code=status.HTTP_404_NOT_FOUND,
            )
        return CustomResponse.success(
            message='Profile retrieved.',
            data=CompanyMeSerializer(company).data,
        )

    def patch(self, request):
        company = request.user.company
        if not company:
            return CustomResponse.error(
                message='No company found.',
                status_code=status.HTTP_404_NOT_FOUND,
            )
        serializer = CompanyMeUpdateSerializer(company, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return CustomResponse.success(
            message='Profile updated.',
            data=CompanyMeSerializer(company).data,
        )


# Cheap check the frontend polls — a 401 session_replaced means another browser has logged in
class SessionView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return CustomResponse.success(message='Session active.', data={'active': True})


class VerificationStatusView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company = request.user.company
        if not company:
            return CustomResponse.error(
                message='No company found.',
                status_code=status.HTTP_404_NOT_FOUND,
            )
        return CustomResponse.success(
            message='Verification status retrieved.',
            data=VerificationStatusSerializer(company).data,
        )


# GET — list all documents, POST — upload a new document
class DocumentListView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def get(self, request):
        company = request.user.company
        if not company:
            return CustomResponse.error(
                message='No company found.',
                status_code=status.HTTP_404_NOT_FOUND,
            )
        documents = company.compliance_documents.all()
        return CustomResponse.success(
            message='Documents retrieved.',
            data=ComplianceDocumentSerializer(
                documents, many=True, context={'request': request}
            ).data,
        )

    def post(self, request):
        company = request.user.company
        if not company:
            return CustomResponse.error(
                message='No company found.',
                status_code=status.HTTP_404_NOT_FOUND,
            )
        serializer = ComplianceDocumentSerializer(
            data=request.data, context={'request': request}
        )
        serializer.is_valid(raise_exception=True)
        doc = serializer.save(company=company)
        return CustomResponse.success(
            message='Document uploaded successfully.',
            data=ComplianceDocumentSerializer(doc, context={'request': request}).data,
            status_code=status.HTTP_201_CREATED,
        )


# DELETE — remove a specific document by id
class DocumentDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, doc_id):
        company = request.user.company
        if not company:
            return CustomResponse.error(
                message='No company found.',
                status_code=status.HTTP_404_NOT_FOUND,
            )
        try:
            doc = company.compliance_documents.get(id=doc_id)
        except ComplianceDocument.DoesNotExist:
            return CustomResponse.error(
                message='Document not found.',
                status_code=status.HTTP_404_NOT_FOUND,
            )
        # Delete the file from storage then the record
        doc.file.delete(save=False)
        doc.delete()
        return CustomResponse.success(
            message='Document deleted.',
            status_code=status.HTTP_204_NO_CONTENT,
        )


# Fire-and-forget — marks onboarding modal as dismissed
class OnboardingSeenView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company = request.user.company
        if company:
            company.has_seen_onboarding = True
            company.save(update_fields=['has_seen_onboarding'])
        return CustomResponse.success(
            message='Onboarding marked as seen.',
            status_code=status.HTTP_204_NO_CONTENT,
        )


# Signed-in user asks to move to a higher plan. Emails the FTL team; the plan itself only
# changes after FTL reviews the request, sends the contract and updates it in the admin.
class UpgradeRequestView(APIView):
    permission_classes = [IsAuthenticated]
    PAID_ORDER = ['bulletin_board', 'bulletin_plus', 'full_marketplace']

    def post(self, request):
        import logging
        from django.urls import reverse
        from apps.services.notifications import send_upgrade_request_email
        from .models import Company

        company = getattr(request.user, 'company', None)
        if not company:
            return CustomResponse.error('No company is linked to this account.', status_code=400)

        tier = request.data.get('tier')
        labels = dict(Company.Tier.choices)
        if tier not in ('bulletin_plus', 'full_marketplace'):
            return CustomResponse.error('Choose Bulletin Plus or Full Marketplace.', status_code=400,
                                        errors={'tier': ['Choose Bulletin Plus or Full Marketplace.']})
        if self.PAID_ORDER.index(tier) <= self.PAID_ORDER.index(company.access_tier):
            return CustomResponse.error('Your account already has this plan or a higher one.', status_code=400,
                                        errors={'tier': ['Your account already has this plan or a higher one.']})

        admin_url = request.build_absolute_uri(reverse('admin:accounts_company_change', args=[company.pk]))
        try:
            send_upgrade_request_email(request.user, company, labels[tier], admin_url)
        except Exception:
            logging.getLogger(__name__).exception('Upgrade request email failed for company %s', company.pk)
            return CustomResponse.error(
                "We couldn't send your request right now. Please try again in a few minutes.",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return CustomResponse.success(message='Upgrade request received.', data={'tier': tier})


# Always returns 200 to avoid leaking whether an email is registered
class ForgotPasswordView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [AuthIPThrottle]

    def post(self, request):
        serializer = ForgotPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.send_otp()
        return CustomResponse.success(
            message='If an account with that email exists, a reset code has been sent.',
        )


# Accepts reset_token (from otp/verify/) + new_password + confirm_password
class ResetPasswordView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [AuthIPThrottle]

    def post(self, request):
        serializer = ResetPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return CustomResponse.success(message='Password reset successful.')


class ChangePasswordView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(user=request.user)
        return CustomResponse.success(message='Password changed successfully.')


# blacklists the submitted refresh token so it can no longer be used to obtain new access tokens
class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        refresh_token = request.data.get('refresh')
        if not refresh_token:
            return CustomResponse.error(
                'Refresh token is required.',
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        try:
            from rest_framework_simplejwt.tokens import RefreshToken
            token = RefreshToken(refresh_token)
            token.blacklist()
        except Exception:
            return CustomResponse.error(
                'Invalid or expired token.',
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        end_session(request.user)
        return CustomResponse.success(
            message='Logged out successfully.',
            status_code=status.HTTP_204_NO_CONTENT,
        )
