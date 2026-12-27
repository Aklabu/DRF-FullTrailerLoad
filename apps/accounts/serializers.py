import secrets

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from rest_framework import serializers
from rest_framework.exceptions import Throttled
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer, TokenRefreshSerializer
from rest_framework_simplejwt.tokens import RefreshToken

from .models import Company, ComplianceDocument, DotMcInfo, OtpCode
from .notifications import send_welcome_email, send_otp_email, send_email_verification_otp, send_login_2fa_otp
from .otp import issue_otp
from .sessions import SESSION_CLAIM, is_current_session, session_replaced_error, start_session

User = get_user_model()

ALLOWED_DOC_MIME_TYPES = ('application/pdf', 'image/png', 'image/jpeg')
MAX_DOC_SIZE_BYTES = 25 * 1024 * 1024  # 25 MB


# Embeds company claims so the frontend can boot without a separate /me call
class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):

    @classmethod
    def get_token(cls, user):
        token = super().get_token(user)
        company = getattr(user, 'company', None)
        if company:
            token['role'] = company.role
            token['tier'] = company.tier
            token['verification_status'] = company.verification_status
            token['company_name'] = company.name
            token['has_seen_onboarding'] = company.has_seen_onboarding
        token['user_id'] = str(user.id)
        token['email'] = user.email
        # a new login signs every other browser out
        token[SESSION_CLAIM] = start_session(user)
        return token

    def validate(self, attrs):
        data = super().validate(attrs)
        company = getattr(self.user, 'company', None)

        # Pending paid accounts can log in; they get Free access until an admin verifies them
        if company:
            data['role'] = company.role
            data['tier'] = company.tier
            data['verification_status'] = company.verification_status
            data['company_name'] = company.name
            data['has_seen_onboarding'] = company.has_seen_onboarding
        data['user_id'] = str(self.user.id)
        data['email'] = self.user.email
        return data


# Refuses refresh tokens from a browser that another login has replaced
class SingleSessionTokenRefreshSerializer(TokenRefreshSerializer):
    def validate(self, attrs):
        refresh = RefreshToken(attrs['refresh'])
        user = User.objects.filter(pk=refresh.get('user_id')).first()
        if user and not is_current_session(user, refresh):
            raise session_replaced_error()
        return super().validate(attrs)


class RegisterSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=Company.Role.choices)
    tier = serializers.ChoiceField(choices=Company.Tier.choices)
    company_name = serializers.CharField(max_length=255)
    email = serializers.EmailField()
    phone = serializers.CharField(max_length=30)
    address_line1 = serializers.CharField(max_length=255)
    address_line2 = serializers.CharField(max_length=255, required=False, allow_blank=True)
    city = serializers.CharField(max_length=100)
    state = serializers.CharField(max_length=100)
    zip_code = serializers.CharField(max_length=20)
    website = serializers.CharField(max_length=255, required=False, allow_blank=True)
    dot_number = serializers.CharField(max_length=20, required=False, allow_blank=True)
    mc_number = serializers.CharField(max_length=20, required=False, allow_blank=True)
    business_license_number = serializers.CharField(max_length=50, required=False, allow_blank=True)
    state_of_incorporation = serializers.CharField(max_length=100, required=False, allow_blank=True)
    password = serializers.CharField(write_only=True, min_length=8)

    # Optional document files — multipart/form-data
    # Send multiple files as repeated document_files fields, all saved with doc_type 'other'
    document_files = serializers.ListField(
        child=serializers.FileField(),
        required=False,
        allow_empty=True,
        max_length=10,
        write_only=True,
    )

    def validate_email(self, value):
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError('An account with this email already exists.')
        return value.lower()

    def validate_password(self, value):
        validate_password(value)
        return value

    def validate(self, attrs):
        files = attrs.get('document_files', [])
        # Validate each file
        for f in files:
            if f.size > MAX_DOC_SIZE_BYTES:
                raise serializers.ValidationError(
                    {'document_files': f'File "{f.name}" exceeds the 25 MB limit.'}
                )
            if getattr(f, 'content_type', '') not in ALLOWED_DOC_MIME_TYPES:
                raise serializers.ValidationError(
                    {'document_files': f'File "{f.name}" must be a PDF, PNG, or JPG.'}
                )
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        tier = validated_data['tier']
        now = timezone.now()
        document_files = validated_data.pop('document_files', [])

        company = Company.objects.create(
            name=validated_data['company_name'],
            email=validated_data['email'],
            phone=validated_data['phone'],
            address_line1=validated_data['address_line1'],
            address_line2=validated_data.get('address_line2', ''),
            city=validated_data['city'],
            state=validated_data['state'],
            zip_code=validated_data['zip_code'],
            website=validated_data.get('website', ''),
            role=validated_data['role'],
            tier=tier,
            # Paid plans (Tier 1B / Tier 2) start pending until an admin verifies them
            # after payment; Free starts basic and becomes verified on email confirmation.
            verification_status=(
                Company.VerificationStatus.PENDING
                if tier != Company.Tier.BULLETIN_BOARD
                else Company.VerificationStatus.BASIC
            ),
            submitted_at=now if tier != Company.Tier.BULLETIN_BOARD else None,
        )

        DotMcInfo.objects.create(
            company=company,
            dot_number=validated_data.get('dot_number', ''),
            mc_number=validated_data.get('mc_number', ''),
            business_license_number=validated_data.get('business_license_number', ''),
            state_of_incorporation=validated_data.get('state_of_incorporation', ''),
        )

        # is_active=False — account is inactive until email OTP is verified
        user = User.objects.create_user(
            email=validated_data['email'],
            password=validated_data['password'],
            company=company,
            is_active=False,
        )

        # Save any compliance documents submitted at registration time
        for doc_file in document_files:
            ComplianceDocument.objects.create(
                company=company,
                doc_type=ComplianceDocument.DocType.OTHER,
                file=doc_file,
                file_name=doc_file.name,
                file_size=doc_file.size,
            )

        send_email_verification_otp(user, issue_otp(user, OtpCode.Purpose.EMAIL_VERIFICATION))
        return company, user


# Re-sends the registration code — silent for unknown or already active accounts
class ResendVerificationSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def send_otp(self):
        user = User.objects.filter(email__iexact=self.validated_data['email']).first()
        if not user:
            return
        if user.is_active:
            return
        # anyone who has logged in was verified before, so staff must have deactivated them
        if user.otp_codes.filter(purpose=OtpCode.Purpose.LOGIN_2FA).exists():
            return
        code = issue_otp(user, OtpCode.Purpose.EMAIL_VERIFICATION)
        if code:
            send_email_verification_otp(user, code)


# Validates file type and size before saving compliance docs
class ComplianceDocumentSerializer(serializers.ModelSerializer):
    file = serializers.FileField(write_only=True)
    file_url = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ComplianceDocument
        fields = ('id', 'doc_type', 'file', 'file_url', 'file_name', 'file_size', 'uploaded_at')
        read_only_fields = ('id', 'file_url', 'file_name', 'file_size', 'uploaded_at')

    def get_file_url(self, obj):
        request = self.context.get('request')
        if obj.file and request:
            return request.build_absolute_uri(obj.file.url)
        return obj.file.url if obj.file else None

    def validate_file(self, value):
        if value.size > MAX_DOC_SIZE_BYTES:
            raise serializers.ValidationError('File size must not exceed 25 MB.')
        if getattr(value, 'content_type', '') not in ALLOWED_DOC_MIME_TYPES:
            raise serializers.ValidationError('Only PDF, PNG, and JPG files are accepted.')
        return value

    def create(self, validated_data):
        file = validated_data['file']
        validated_data['file_name'] = file.name
        validated_data['file_size'] = file.size
        return super().create(validated_data)


# Full read serializer for GET /me/
class CompanyMeSerializer(serializers.ModelSerializer):
    access_tier = serializers.CharField(read_only=True)

    class Meta:
        model = Company
        fields = (
            'id', 'email', 'role', 'tier', 'access_tier', 'verification_status',
            'name', 'has_seen_onboarding', 'phone',
            'address_line1', 'address_line2', 'city', 'state',
            'zip_code', 'website',
            'submitted_at', 'reviewed_at',
        )
        read_only_fields = (
            'id', 'email', 'role', 'tier', 'verification_status',
            'has_seen_onboarding', 'submitted_at', 'reviewed_at',
        )


# Restricted update serializer — email and role are not editable
class CompanyMeUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Company
        fields = ('name', 'phone', 'address_line1', 'address_line2', 'city', 'state', 'zip_code', 'website')


class VerificationStatusSerializer(serializers.ModelSerializer):
    status = serializers.CharField(source='verification_status', read_only=True)

    class Meta:
        model = Company
        fields = ('status', 'rejection_reason', 'info_requested', 'submitted_at', 'reviewed_at')


class ForgotPasswordSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def send_otp(self):
        email = self.validated_data['email']
        try:
            user = User.objects.get(email__iexact=email)
        except User.DoesNotExist:
            return  # silently do nothing to avoid email enumeration

        code = issue_otp(user, OtpCode.Purpose.PASSWORD_RESET)
        # stay silent at the limit too — an error would reveal the account exists
        if code:
            send_otp_email(user, code)


class ResetPasswordSerializer(serializers.Serializer):
    reset_token = serializers.UUIDField()
    new_password = serializers.CharField(write_only=True, min_length=8)
    confirm_password = serializers.CharField(write_only=True, min_length=8)

    def validate_new_password(self, value):
        validate_password(value)
        return value

    def validate(self, attrs):
        if attrs['new_password'] != attrs['confirm_password']:
            raise serializers.ValidationError({'confirm_password': 'Passwords do not match.'})

        try:
            otp = OtpCode.objects.select_related('user').get(
                reset_token=attrs['reset_token'],
                purpose=OtpCode.Purpose.PASSWORD_RESET,
            )
        except OtpCode.DoesNotExist:
            raise serializers.ValidationError({'reset_token': 'Invalid or expired reset token.'})

        # Reuse expires_at — reset token inherits the same 15-min window
        # Don't check otp.used here — the OTP was already marked used during /otp/verify/
        # The reset_token is the second-stage credential — save() clears it so it works once
        if timezone.now() > otp.expires_at:
            raise serializers.ValidationError({'reset_token': 'Invalid or expired reset token.'})

        attrs['_user'] = otp.user
        attrs['_otp'] = otp
        return attrs

    @transaction.atomic
    def save(self):
        user = self.validated_data['_user']
        otp = self.validated_data['_otp']
        # conditional update so two parallel requests cannot both use the token
        claimed = OtpCode.objects.filter(pk=otp.pk, reset_token=otp.reset_token).update(reset_token=None)
        if not claimed:
            raise serializers.ValidationError({'reset_token': 'Invalid or expired reset token.'})
        user.set_password(self.validated_data['new_password'])
        user.save(update_fields=['password'])
        # any other outstanding reset token is void once the password changes
        OtpCode.objects.filter(user=user, reset_token__isnull=False).update(reset_token=None)


# Sends a login 2FA OTP after credentials are verified — used by LoginView
class LoginOtpSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)

    def validate(self, attrs):
        from django.contrib.auth import authenticate
        user = authenticate(email=attrs['email'], password=attrs['password'])
        if not user:
            raise serializers.ValidationError({'detail': 'Invalid email or password.'})
        if not user.is_active:
            raise serializers.ValidationError({
                'detail': 'Email not verified. Please verify your email first.',
                'code': 'email_not_verified',
            })
        attrs['_user'] = user
        return attrs

    def send_otp(self):
        user = self.validated_data['_user']

        # Pending paid accounts can log in; they get Free access until an admin verifies them
        code = issue_otp(user, OtpCode.Purpose.LOGIN_2FA)
        if not code:
            raise Throttled(detail='Too many login codes requested. Please try again later.')
        send_login_2fa_otp(user, code)


# Universal OTP verifier — handles email_verification, login_2fa, password_reset
class VerifyOtpSerializer(serializers.Serializer):
    email = serializers.EmailField()
    otp_code = serializers.CharField(max_length=6)
    purpose = serializers.ChoiceField(choices=OtpCode.Purpose.choices)

    def validate(self, attrs):
        try:
            user = User.objects.get(email__iexact=attrs['email'])
        except User.DoesNotExist:
            raise serializers.ValidationError({'email': 'No account found with this email.'})

        purpose = attrs['purpose']

        # email_verification and password_reset both work on inactive accounts
        if purpose == OtpCode.Purpose.LOGIN_2FA and not user.is_active:
            raise serializers.ValidationError({
                'detail': 'Email not verified. Please verify your email first.',
                'code': 'email_not_verified',
            })

        # issuing a code marks older ones used, so at most one is live
        otp = OtpCode.objects.filter(user=user, purpose=purpose, used=False).order_by('-created_at').first()
        if not otp or not otp.is_valid():
            raise serializers.ValidationError({'otp_code': 'Code has expired or already been used.'})

        # count the attempt before comparing so parallel guesses cannot exceed the limit
        counted = OtpCode.objects.filter(
            pk=otp.pk, attempts__lt=OtpCode.MAX_ATTEMPTS
        ).update(attempts=F('attempts') + 1)
        if not counted:
            raise serializers.ValidationError({
                'otp_code': 'Too many incorrect attempts. Please request a new code.',
            })
        if not secrets.compare_digest(otp.code.encode(), attrs['otp_code'].encode()):
            raise serializers.ValidationError({'otp_code': 'Invalid code.'})

        attrs['_user'] = user
        attrs['_otp'] = otp
        return attrs

    def save(self):
        user = self.validated_data['_user']
        otp = self.validated_data['_otp']
        purpose = self.validated_data['purpose']

        # conditional update so a code can only be redeemed once
        if not OtpCode.objects.filter(pk=otp.pk, used=False).update(used=True):
            raise serializers.ValidationError({'otp_code': 'Code has expired or already been used.'})

        if purpose == OtpCode.Purpose.EMAIL_VERIFICATION:
            user.is_active = True
            user.save(update_fields=['is_active'])
            # Free (Tier 1A): a confirmed email verifies the account.
            # Paid plans (Tier 1B / Tier 2) stay pending until an admin marks them
            # verified after payment. Only sign-up states are touched, so an admin's
            # rejected / needs-info decision is never overwritten.
            company = getattr(user, 'company', None)
            if company and company.verification_status in (
                Company.VerificationStatus.UNVERIFIED,
                Company.VerificationStatus.BASIC,
                Company.VerificationStatus.PENDING,
            ):
                company.verification_status = (
                    Company.VerificationStatus.VERIFIED
                    if company.tier == Company.Tier.BULLETIN_BOARD
                    else Company.VerificationStatus.PENDING
                )
                company.save(update_fields=['verification_status', 'updated_at'])
            send_welcome_email(user, user.company)
            return {
                'verified': True,
                'company_id': str(user.company.id),
                # lets the sign-up screen tell paid plans they're waiting on payment
                'tier': user.company.tier,
                'verification_status': user.company.verification_status,
            }

        if purpose == OtpCode.Purpose.LOGIN_2FA:
            refresh = RefreshToken.for_user(user)
            # a new login signs every other browser out
            refresh[SESSION_CLAIM] = start_session(user)
            company = getattr(user, 'company', None)
            if company:
                refresh['role'] = company.role
                refresh['tier'] = company.tier
                refresh['verification_status'] = company.verification_status
                refresh['company_name'] = company.name
                refresh['has_seen_onboarding'] = company.has_seen_onboarding
            refresh['user_id'] = str(user.id)
            refresh['email'] = user.email
            data = {
                'access': str(refresh.access_token),
                'refresh': str(refresh),
                'user_id': str(user.id),
                'email': user.email,
            }
            if company:
                data.update({
                    'role': company.role,
                    'tier': company.tier,
                    'verification_status': company.verification_status,
                    'company_name': company.name,
                    'has_seen_onboarding': company.has_seen_onboarding,
                })
            return data

        if purpose == OtpCode.Purpose.PASSWORD_RESET:
            import uuid as _uuid
            reset_token = _uuid.uuid4()
            otp.reset_token = reset_token
            otp.save(update_fields=['reset_token'])
            return {'reset_token': str(reset_token)}


class ChangePasswordSerializer(serializers.Serializer):
    old_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True, min_length=8)
    confirm_password = serializers.CharField(write_only=True, min_length=8)

    def validate_new_password(self, value):
        validate_password(value)
        return value

    def validate(self, attrs):
        if attrs['new_password'] != attrs['confirm_password']:
            raise serializers.ValidationError({'confirm_password': 'Passwords do not match.'})
        if attrs['old_password'] == attrs['new_password']:
            raise serializers.ValidationError({'new_password': 'New password must differ from the old password.'})
        return attrs

    def save(self, user):
        if not user.check_password(self.validated_data['old_password']):
            raise serializers.ValidationError({'old_password': 'Incorrect password.'})
        user.set_password(self.validated_data['new_password'])
        user.save(update_fields=['password'])
