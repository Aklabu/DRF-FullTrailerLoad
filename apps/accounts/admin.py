from django import forms
from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.utils import timezone
from django.utils.html import format_html
from unfold.admin import ModelAdmin as UnfoldModelAdmin

from .models import Company, ComplianceDocument, DotMcInfo, OtpCode, User
from .notifications import (
    send_verification_approved_email,
    send_verification_rejected_email,
    send_needs_info_email,
)


# Editable inline — lets admin view and update DOT/MC numbers on the Company page
class DotMcInfoInline(admin.StackedInline):
    model = DotMcInfo
    can_delete = False
    verbose_name_plural = 'DOT / MC Info'
    extra = 0


# Read-only inline — shows uploaded compliance docs with download links
class ComplianceDocumentInline(admin.TabularInline):
    model = ComplianceDocument
    extra = 0
    readonly_fields = ('doc_type', 'file_link', 'file_name', 'file_size', 'uploaded_at')
    fields = ('doc_type', 'file_link', 'file_name', 'file_size', 'uploaded_at')

    def file_link(self, obj):
        if obj.file:
            return format_html('<a href="{}" target="_blank">Download</a>', obj.file.url)
        return '—'
    file_link.short_description = 'File'

    def has_add_permission(self, request, obj=None):
        return False


# Placeholder — email will be sent once email templates are ready
def _send_verification_email(company, action_label):
    pass


PAID_TIERS = (Company.Tier.BULLETIN_PLUS, Company.Tier.FULL_MARKETPLACE)
Payment = Company.PaymentStatus
# admin labels carry an icon; each option also gets its own color in admin-overrides.css
PAYMENT_CHOICES = (
    (Payment.AWAITING, '⏳ Awaiting payment'),
    (Payment.COMPLETED, '✅ Payment completed'),
    (Payment.RECURRING, '🔁 Recurring payment'),
)
PAID_STATUSES = (Payment.COMPLETED, Payment.RECURRING)


# Free plans have nothing to pay, so their row shows a locked "Not required" instead of the choices
class CompanyChangeListForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        field = self.fields.get('payment_status')
        if field and self.instance.pk and self.instance.tier not in PAID_TIERS and self.instance.payment_status == Payment.AWAITING:
            field.choices = ((Payment.AWAITING, 'Not required'),)
            field.disabled = True


# Records payment on paid-plan companies that don't have it yet — Free plans never pay
def _mark_paid(queryset):
    return queryset.filter(tier__in=PAID_TIERS, payment_status=Payment.AWAITING).update(
        payment_status=Payment.COMPLETED,
        payment_completed_at=timezone.now(),
    )


@admin.action(description='✅ Mark payment completed')
def mark_payment_completed(modeladmin, request, queryset):
    updated = _mark_paid(queryset)
    messages.success(request, f'Payment recorded for {updated} company/companies.')


@admin.action(description='👍 Approve as Basic (bulletin board tier)')
def approve_as_basic(modeladmin, request, queryset):
    updated = queryset.update(
        verification_status=Company.VerificationStatus.BASIC,
        tier=Company.Tier.BULLETIN_BOARD,
        reviewed_at=timezone.now(),
        rejection_reason='',
        info_requested='',
    )
    for company in queryset:
        send_verification_approved_email(company, 'Basic')
    messages.success(request, f'{updated} company/companies approved as Basic.')


@admin.action(description='⭐ Mark as Verified (payment completed)')
def approve_as_verified(modeladmin, request, queryset):
    # Verifies the company on the plan it already has (Tier 1B or Tier 2).
    # To move a company to another plan, change its Tier field first.
    updated = queryset.update(
        verification_status=Company.VerificationStatus.VERIFIED,
        reviewed_at=timezone.now(),
        rejection_reason='',
        info_requested='',
    )
    _mark_paid(queryset)
    for company in queryset:
        send_verification_approved_email(company, company.get_tier_display())
    messages.success(request, f'{updated} company/companies approved as Verified.')


# Sets status to needs_info so admin can fill in the info_requested field on the change page
@admin.action(description='ℹ️ Request more info')
def request_more_info(modeladmin, request, queryset):
    updated = queryset.update(
        verification_status=Company.VerificationStatus.NEEDS_INFO,
        reviewed_at=timezone.now(),
    )
    for company in queryset:
        send_needs_info_email(company)
    messages.warning(request, f'{updated} company/companies marked as Needs Info.')


@admin.action(description='❌ Reject')
def reject_company(modeladmin, request, queryset):
    updated = queryset.update(
        verification_status=Company.VerificationStatus.REJECTED,
        reviewed_at=timezone.now(),
    )
    for company in queryset:
        send_verification_rejected_email(company)
    messages.error(request, f'{updated} company/companies rejected.')


@admin.register(Company)
class CompanyAdmin(UnfoldModelAdmin):
    list_display = ('name', 'email', 'role', 'tier', 'verification_status', 'payment_status', 'submitted_at')
    # Name and email both open the company's detail page
    list_display_links = ('name', 'email')
    # Tier, verification and payment change straight from the list (dropdowns + Save button)
    list_editable = ('tier', 'verification_status', 'payment_status')
    list_filter = ('role', 'tier', 'verification_status', 'payment_status')
    search_fields = ('name', 'email')
    readonly_fields = ('id', 'created_at', 'updated_at', 'submitted_at', 'reviewed_at', 'payment_completed_at')
    inlines = [DotMcInfoInline, ComplianceDocumentInline]
    actions = [mark_payment_completed, approve_as_basic, approve_as_verified, request_more_info, reject_company]

    fieldsets = (
        ('Identity', {
            'fields': ('id', 'name', 'email', 'phone', 'website'),
        }),
        ('Address', {
            'fields': ('address_line1', 'address_line2', 'city', 'state', 'zip_code'),
        }),
        ('Status', {
            'fields': (
                'role', 'tier', 'verification_status',
                'rejection_reason', 'info_requested',
                'submitted_at', 'reviewed_at', 'has_seen_onboarding',
            ),
        }),
        ('Payment', {
            'fields': ('payment_status', 'payment_completed_at'),
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',),
        }),
    )

    # Payment dropdown (list and detail page) shows the icon labels; colors come from admin-overrides.css
    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == 'payment_status':
            field.choices = PAYMENT_CHOICES
        return field

    def get_changelist_form(self, request, **kwargs):
        kwargs.setdefault('form', CompanyChangeListForm)
        return super().get_changelist_form(request, **kwargs)

    # Runs for the list dropdowns and the detail page alike. When an admin changes
    # the verification status by hand, record the review date and send the same
    # email the bulk actions send, so every path behaves the same.
    def save_model(self, request, obj, form, change):
        status_changed = change and 'verification_status' in form.changed_data
        if status_changed and obj.verification_status in (
            Company.VerificationStatus.VERIFIED,
            Company.VerificationStatus.NEEDS_INFO,
            Company.VerificationStatus.REJECTED,
        ):
            obj.reviewed_at = timezone.now()
        # Paid plans are only verified after payment, so verifying one records the payment too
        if (status_changed and obj.verification_status == Company.VerificationStatus.VERIFIED
                and obj.tier in PAID_TIERS and obj.payment_status == Payment.AWAITING):
            obj.payment_status = Payment.COMPLETED
        if obj.payment_status in PAID_STATUSES and not obj.payment_completed_at:
            obj.payment_completed_at = timezone.now()
        elif obj.payment_status not in PAID_STATUSES:
            obj.payment_completed_at = None
        super().save_model(request, obj, form, change)

        if not status_changed:
            return
        if obj.verification_status == Company.VerificationStatus.VERIFIED:
            send_verification_approved_email(obj, obj.get_tier_display())
        elif obj.verification_status == Company.VerificationStatus.NEEDS_INFO:
            send_needs_info_email(obj)
        elif obj.verification_status == Company.VerificationStatus.REJECTED:
            send_verification_rejected_email(obj)


# Extends Django's built-in UserAdmin, swapping username for email
@admin.register(User)
class UserAdmin(UnfoldModelAdmin, BaseUserAdmin):
    list_display = ('email', 'company', 'is_active', 'is_staff', 'date_joined')
    list_filter = ('is_active', 'is_staff')
    search_fields = ('email', 'company__name')
    ordering = ('-date_joined',)
    readonly_fields = ('id', 'date_joined', 'last_login')
    filter_horizontal = ('groups', 'user_permissions')

    fieldsets = (
        (None, {'fields': ('id', 'email', 'password')}),
        ('Company', {'fields': ('company',)}),
        ('Permissions', {'fields': ('is_active', 'is_staff', 'is_superuser', 'groups', 'user_permissions')}),
        ('Dates', {'fields': ('date_joined', 'last_login')}),
    )

    add_fieldsets = (
        (None, {
            'classes': ('wide',),
            'fields': ('email', 'password1', 'password2', 'company', 'is_staff', 'is_active'),
        }),
    )


# Read-only — exists for debugging OTP issues, not for editing
@admin.register(OtpCode)
class OtpCodeAdmin(UnfoldModelAdmin):
    list_display = ('user_email', 'code', 'purpose', 'expires_at', 'used')
    list_filter = ('purpose', 'used')
    search_fields = ('user__email',)
    readonly_fields = ('id', 'user', 'code', 'purpose', 'created_at', 'expires_at', 'used')

    def user_email(self, obj):
        return obj.user.email
    user_email.short_description = 'User Email'
    user_email.admin_order_field = 'user__email'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
