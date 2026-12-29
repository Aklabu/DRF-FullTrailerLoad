from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from .models import Company, OtpCode, User
from .otp import issue_otp

LOCMEM = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
PASSWORD = 'Str0ng-pass-91'


# a fast hasher keeps the suite quick
@override_settings(CACHES=LOCMEM, PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class AuthSecurityTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        company = Company.objects.create(
            name='Acme', email='a@example.com', phone='1', address_line1='x',
            city='c', state='s', zip_code='1', role='shipper',
            tier='bulletin_board', verification_status='basic',
        )
        self.user = User.objects.create_user(
            email='a@example.com', password=PASSWORD, company=company, is_active=True,
        )

    def post(self, path, **data):
        return self.client.post(f'/api/accounts/{path}', data, format='json')

    def verify(self, code, purpose='login_2fa'):
        return self.post('otp/verify/', email=self.user.email, otp_code=code, purpose=purpose)

    def wrong(self, code):
        return '000000' if code != '000000' else '111111'

    def test_login_code_works_once(self):
        self.assertEqual(self.post('login/', email=self.user.email, password=PASSWORD).status_code, 200)
        code = self.user.otp_codes.first().code
        self.assertIn(code, mail.outbox[0].body)
        self.assertIn('access', self.verify(code).data['data'])
        self.assertEqual(self.verify(code).status_code, 400)

    def test_correct_code_works_on_last_attempt(self):
        code = issue_otp(self.user, 'login_2fa')
        for _ in range(4):
            self.assertEqual(self.verify(self.wrong(code)).status_code, 400)
        self.assertEqual(self.verify(code).status_code, 200)

    def test_code_locks_after_five_wrong_guesses(self):
        code = issue_otp(self.user, 'password_reset')
        for _ in range(5):
            self.verify(self.wrong(code), 'password_reset')
        res = self.verify(code, 'password_reset')
        self.assertEqual(res.status_code, 400)
        self.assertIn('Too many', str(res.data['errors']['otp_code']))

    def test_new_code_replaces_old_one(self):
        first = issue_otp(self.user, 'login_2fa')
        with patch('apps.accounts.otp.secrets.randbelow', return_value=(int(first) + 1) % 10 ** 6):
            second = issue_otp(self.user, 'login_2fa')
        self.assertEqual(self.verify(first).status_code, 400)
        self.assertEqual(self.verify(second).status_code, 200)

    def test_code_requests_are_capped(self):
        for _ in range(12):
            self.assertEqual(self.post('password/forgot/', email=self.user.email).status_code, 200)
        self.assertEqual(len(mail.outbox), 10)

    def test_login_reports_when_code_limit_is_reached(self):
        for _ in range(10):
            issue_otp(self.user, 'login_2fa')
        res = self.post('login/', email=self.user.email, password=PASSWORD)
        self.assertEqual(res.status_code, 429)

    def test_password_guessing_is_throttled_across_addresses(self):
        codes = [
            self.client.post(
                '/api/accounts/login/', {'email': self.user.email, 'password': 'bad'},
                format='json', HTTP_X_FORWARDED_FOR=f'10.0.0.{i}',
            ).status_code
            for i in range(11)
        ]
        self.assertEqual(codes, [400] * 10 + [429])

    def test_ip_limit_ignores_spoofed_forwarded_header(self):
        codes = [
            self.client.post(
                '/api/accounts/password/forgot/', {'email': f'u{i}@example.com'},
                format='json', HTTP_X_FORWARDED_FOR=f'1.1.1.{i}, 9.9.9.9',
            ).status_code
            for i in range(31)
        ]
        self.assertEqual(codes[29:], [200, 429])

    def test_login_survives_cache_outage(self):
        with patch('rest_framework.throttling.SimpleRateThrottle.allow_request', side_effect=ConnectionError):
            with self.assertLogs('apps.accounts.throttles', level='ERROR'):
                res = self.post('login/', email=self.user.email, password=PASSWORD)
        self.assertEqual(res.status_code, 200)

    def test_reset_token_is_single_use(self):
        token = self.verify(issue_otp(self.user, 'password_reset'), 'password_reset').data['data']['reset_token']
        body = {'reset_token': token, 'new_password': 'N3w-secret-55', 'confirm_password': 'N3w-secret-55'}
        self.assertEqual(self.post('password/reset/', **body).status_code, 200)
        body.update(new_password='An0ther-pass-7', confirm_password='An0ther-pass-7')
        self.assertEqual(self.post('password/reset/', **body).status_code, 400)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('N3w-secret-55'))

    def test_resend_verification(self):
        self.user.is_active = False
        self.user.save()
        self.assertEqual(self.post('otp/resend/', email=self.user.email).status_code, 200)
        code = OtpCode.objects.get(user=self.user, used=False).code
        self.assertEqual(self.verify(code, 'email_verification').status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_resend_is_silent_for_active_unknown_and_deactivated(self):
        self.assertEqual(self.post('otp/resend/', email=self.user.email).status_code, 200)
        self.assertEqual(self.post('otp/resend/', email='nobody@example.com').status_code, 200)
        issue_otp(self.user, 'login_2fa')
        self.user.is_active = False
        self.user.save()
        self.assertEqual(self.post('otp/resend/', email=self.user.email).status_code, 200)
        self.assertEqual(mail.outbox, [])


# confirming the sign-up email verifies the account on every tier
@override_settings(CACHES=LOCMEM, PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class EmailVerificationStatusTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def make_user(self, tier, status, email):
        company = Company.objects.create(
            name='Acme', email=email, phone='1', address_line1='x',
            city='c', state='s', zip_code='1', role='shipper',
            tier=tier, verification_status=status,
        )
        return User.objects.create_user(email=email, password=PASSWORD, company=company, is_active=False)

    def confirm(self, user):
        code = issue_otp(user, 'email_verification')
        return self.client.post('/api/accounts/otp/verify/', {
            'email': user.email, 'otp_code': code, 'purpose': 'email_verification',
        }, format='json')

    def test_free_is_verified_but_paid_plans_wait_for_admin(self):
        cases = [
            ('bulletin_board', 'basic', 'verified'),
            ('bulletin_plus', 'pending', 'pending'),
            ('full_marketplace', 'pending', 'pending'),
            ('bulletin_plus', 'basic', 'pending'),  # older paid sign-ups
        ]
        for i, (tier, start, expected) in enumerate(cases):
            with self.subTest(tier=tier, start=start):
                user = self.make_user(tier, start, f'u{i}@example.com')
                self.assertEqual(self.confirm(user).status_code, 200)
                user.refresh_from_db()
                user.company.refresh_from_db()
                self.assertTrue(user.is_active)
                self.assertEqual(user.company.verification_status, expected)
                self.assertEqual(user.company.tier, tier)

    def test_admin_verify_keeps_the_plan(self):
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import RequestFactory
        from .admin import approve_as_verified
        user = self.make_user('bulletin_plus', 'pending', 'plus@example.com')
        request = RequestFactory().post('/')
        request.session = {}
        request._messages = FallbackStorage(request)
        approve_as_verified(None, request, Company.objects.filter(pk=user.company.pk))
        user.company.refresh_from_db()
        self.assertEqual(user.company.verification_status, 'verified')
        self.assertEqual(user.company.tier, 'bulletin_plus')

    def test_admin_decisions_are_not_overwritten(self):
        for i, status in enumerate(['rejected', 'needs_info']):
            with self.subTest(status=status):
                user = self.make_user('full_marketplace', status, f'r{i}@example.com')
                self.assertEqual(self.confirm(user).status_code, 200)
                user.company.refresh_from_db()
                self.assertEqual(user.company.verification_status, status)


# Companies list: name + email link to the detail page; tier / status editable inline
@override_settings(CACHES=LOCMEM, PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class CompanyAdminListTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(email='boss@example.com', password=PASSWORD)
        self.client.force_login(self.admin)
        self.company = Company.objects.create(
            name='Acme', email='acme@example.com', phone='1', address_line1='x',
            city='c', state='s', zip_code='1', role='shipper',
            tier='bulletin_plus', verification_status='pending',
        )

    def test_list_links_email_and_shows_dropdowns(self):
        html = self.client.get('/admin/accounts/company/').content.decode()
        detail = f'/admin/accounts/company/{self.company.pk}/change/'
        self.assertGreaterEqual(html.count(detail), 2)  # name + email
        self.assertIn('name="form-0-tier"', html)
        self.assertIn('name="form-0-verification_status"', html)

    def test_inline_verify_sets_review_date_and_emails(self):
        res = self.client.post('/admin/accounts/company/', {
            'form-TOTAL_FORMS': '1', 'form-INITIAL_FORMS': '1',
            'form-0-id': str(self.company.pk),
            'form-0-tier': 'full_marketplace',
            'form-0-verification_status': 'verified',
            'form-0-payment_status': 'awaiting',
            '_save': 'Save',
        })
        self.assertEqual(res.status_code, 302)
        self.company.refresh_from_db()
        self.assertEqual(self.company.tier, 'full_marketplace')
        self.assertEqual(self.company.verification_status, 'verified')
        self.assertIsNotNone(self.company.reviewed_at)
        self.assertEqual(len(mail.outbox), 1)
        # verifying a paid plan records the payment too
        self.assertEqual(self.company.payment_status, 'completed')
        self.assertIsNotNone(self.company.payment_completed_at)

    def make_free_company(self):
        return Company.objects.create(
            name='Free Co', email='free@example.com', phone='1', address_line1='x',
            city='c', state='s', zip_code='1', role='carrier',
            tier='bulletin_board', verification_status='verified',
        )

    def test_payment_column_is_a_dropdown_in_place_of_reviewed_at(self):
        self.make_free_company()
        html = self.client.get('/admin/accounts/company/').content.decode()
        self.assertNotIn('column-reviewed_at', html)
        self.assertIn('name="form-0-payment_status"', html)
        self.assertIn('name="form-1-payment_status"', html)
        for label in ('⏳ Awaiting payment', '✅ Payment completed', '🔁 Recurring payment'):
            self.assertIn(label, html)
        self.assertIn('Not required', html)  # Free row is locked

    def test_payment_dropdown_saves_and_dates_the_payment(self):
        res = self.client.post('/admin/accounts/company/', {
            'form-TOTAL_FORMS': '1', 'form-INITIAL_FORMS': '1',
            'form-0-id': str(self.company.pk),
            'form-0-tier': 'bulletin_plus',
            'form-0-verification_status': 'pending',
            'form-0-payment_status': 'completed',
            '_save': 'Save',
        })
        self.assertEqual(res.status_code, 302)
        self.company.refresh_from_db()
        self.assertEqual(self.company.payment_status, 'completed')
        self.assertIsNotNone(self.company.payment_completed_at)
        self.assertEqual(self.company.verification_status, 'pending')

        self.client.post('/admin/accounts/company/', {
            'form-TOTAL_FORMS': '1', 'form-INITIAL_FORMS': '1',
            'form-0-id': str(self.company.pk),
            'form-0-tier': 'bulletin_plus',
            'form-0-verification_status': 'pending',
            'form-0-payment_status': 'awaiting',
            '_save': 'Save',
        })
        self.company.refresh_from_db()
        self.assertEqual(self.company.payment_status, 'awaiting')
        self.assertIsNone(self.company.payment_completed_at)

    def test_recurring_payment_counts_as_paid_and_keeps_its_date(self):
        def save(payment, verification='pending'):
            return self.client.post('/admin/accounts/company/', {
                'form-TOTAL_FORMS': '1', 'form-INITIAL_FORMS': '1',
                'form-0-id': str(self.company.pk),
                'form-0-tier': 'full_marketplace',
                'form-0-verification_status': verification,
                'form-0-payment_status': payment,
                '_save': 'Save',
            })
        self.assertEqual(save('completed').status_code, 302)
        self.company.refresh_from_db()
        first_paid = self.company.payment_completed_at
        # switching to a recurring plan keeps the original payment date
        save('recurring')
        self.company.refresh_from_db()
        self.assertEqual((self.company.payment_status, self.company.payment_completed_at), ('recurring', first_paid))
        # verifying keeps recurring rather than overwriting it with completed
        save('recurring', 'verified')
        self.company.refresh_from_db()
        self.assertEqual(self.company.payment_status, 'recurring')

    def test_mark_payment_completed_action_skips_free_plans(self):
        free = self.make_free_company()
        res = self.client.post('/admin/accounts/company/', {
            'action': 'mark_payment_completed',
            '_selected_action': [str(self.company.pk), str(free.pk)],
        })
        self.assertEqual(res.status_code, 302)
        self.company.refresh_from_db()
        free.refresh_from_db()
        self.assertEqual(self.company.payment_status, 'completed')
        self.assertIsNotNone(self.company.payment_completed_at)
        self.assertEqual(free.payment_status, 'awaiting')


# Paid plans only unlock once an admin verifies the account (after payment); until then it's Free access.
@override_settings(CACHES=LOCMEM, PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class AccessTierTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def make_company(self, tier, status, email='a@example.com'):
        return Company.objects.create(
            name='Acme', email=email, phone='1', address_line1='x',
            city='c', state='s', zip_code='1', role='shipper',
            tier=tier, verification_status=status,
        )

    def test_access_tier_follows_verification(self):
        cases = [
            ('bulletin_board', 'verified', 'bulletin_board'),
            ('bulletin_plus', 'pending', 'bulletin_board'),
            ('full_marketplace', 'pending', 'bulletin_board'),
            ('full_marketplace', 'needs_info', 'bulletin_board'),
            ('full_marketplace', 'rejected', 'bulletin_board'),
            ('bulletin_plus', 'verified', 'bulletin_plus'),
            ('full_marketplace', 'verified', 'full_marketplace'),
        ]
        for i, (tier, status, expected) in enumerate(cases):
            with self.subTest(tier=tier, status=status):
                company = self.make_company(tier, status, email=f'c{i}@example.com')
                self.assertEqual(company.access_tier, expected)

    def test_pending_paid_account_can_log_in_and_sees_its_access_tier(self):
        company = self.make_company('full_marketplace', 'pending')
        user = User.objects.create_user(email=company.email, password=PASSWORD, company=company, is_active=True)

        res = self.client.post('/api/accounts/login/', {'email': user.email, 'password': PASSWORD}, format='json')
        self.assertEqual(res.status_code, 200, res.content)

        self.client.force_authenticate(user)
        me = self.client.get('/api/accounts/me/').json()['data']
        self.assertEqual(me['tier'], 'full_marketplace')
        self.assertEqual(me['access_tier'], 'bulletin_board')


# Emails are case-insensitive: stored lowercase, and any capitalisation works at login.
@override_settings(CACHES=LOCMEM, PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class EmailCaseInsensitiveTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        company = Company.objects.create(
            name='Case Co', email='mixed@example.com', phone='1', address_line1='x',
            city='c', state='s', zip_code='1', role='shipper',
            tier='bulletin_board', verification_status='basic',
        )
        # created with capitals, as an admin or an older sign-up might have
        self.user = User.objects.create_user(
            email='  Mixed.Case@Example.COM ', password=PASSWORD, company=company, is_active=True,
        )

    def post(self, path, **data):
        return self.client.post(f'/api/accounts/{path}', data, format='json')

    def test_email_is_stored_lowercase(self):
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'mixed.case@example.com')

    def test_login_works_with_any_capitalisation(self):
        for typed in ['mixed.case@example.com', 'MIXED.CASE@EXAMPLE.COM', 'Mixed.Case@example.com']:
            res = self.post('login/', email=typed, password=PASSWORD)
            self.assertEqual(res.status_code, 200, typed)

    def test_login_code_verifies_with_different_capitalisation(self):
        self.post('login/', email='MIXED.CASE@example.com', password=PASSWORD)
        code = self.user.otp_codes.first().code
        res = self.post('otp/verify/', email='mixed.CASE@EXAMPLE.com', otp_code=code, purpose='login_2fa')
        self.assertIn('access', res.data['data'])

    def test_wrong_password_still_rejected(self):
        self.assertEqual(self.post('login/', email='MIXED.CASE@EXAMPLE.COM', password='nope-nope-1').status_code, 400)

    def test_cannot_register_same_email_with_different_capitals(self):
        data = dict(role='shipper', tier='bulletin_board', company_name='Dup',
                    email='MIXED.case@EXAMPLE.com', phone='1', address_line1='x', city='c',
                    state='IL', zip_code='1', password=PASSWORD)
        res = self.client.post('/api/accounts/register/', data, format='multipart')
        self.assertEqual(res.status_code, 400)
        self.assertIn('already exists', str(res.data))

    def test_forgot_password_finds_account_with_different_capitals(self):
        self.post('password/forgot/', email='MIXED.CASE@EXAMPLE.COM')
        self.assertTrue(self.user.otp_codes.filter(purpose='password_reset').exists())


# "Request upgrade" emails the FTL team and never changes the plan by itself
@override_settings(CACHES=LOCMEM, PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class UpgradeRequestTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.company = Company.objects.create(
            name='Upgrade Movers', email='up@example.com', phone='555', address_line1='1 Main',
            city='Austin', state='TX', zip_code='73301', role='shipper',
            tier='bulletin_board', verification_status='verified',
        )
        self.user = User.objects.create_user(email='up@example.com', password=PASSWORD, company=self.company, is_active=True)
        self.client.force_authenticate(self.user)

    def request(self, tier):
        return self.client.post('/api/accounts/me/upgrade-request/', {'tier': tier}, format='json')

    def test_request_emails_the_team_and_keeps_the_plan(self):
        res = self.request('bulletin_plus')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, ['Info@Fulltrailerload.com'])
        self.assertIn('Upgrade Movers', msg.subject)
        self.assertIn('Bulletin Plus', msg.subject)
        for detail in ['up@example.com', '555', 'Austin', 'Moving Company', '/admin/accounts/company/']:
            self.assertIn(detail, msg.body)
        self.company.refresh_from_db()
        self.assertEqual(self.company.tier, 'bulletin_board')  # unchanged until FTL approves

    def test_cannot_request_current_or_lower_plan(self):
        self.company.tier = 'full_marketplace'
        self.company.save()
        self.assertEqual(self.request('bulletin_plus').status_code, 400)
        self.assertEqual(self.request('full_marketplace').status_code, 400)
        self.assertEqual(len(mail.outbox), 0)

    def test_rejects_free_or_unknown_plan(self):
        self.assertEqual(self.request('bulletin_board').status_code, 400)
        self.assertEqual(self.request('gold').status_code, 400)

    def test_requires_sign_in(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.request('bulletin_plus').status_code, 401)

    def test_email_failure_is_reported(self):
        with patch('apps.services.notifications.send_mail', side_effect=OSError('smtp down')):
            res = self.request('full_marketplace')
        self.assertEqual(res.status_code, 503)


# One browser per account: each login replaces the previous one, whose tokens then stop working
@override_settings(
    CACHES=LOCMEM,
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'],
    CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}},
)
class SingleSessionTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        company = Company.objects.create(
            name='Acme', email='s@example.com', phone='1', address_line1='x',
            city='c', state='s', zip_code='1', role='shipper',
            tier='bulletin_board', verification_status='verified',
        )
        self.user = User.objects.create_user(email=company.email, password=PASSWORD, company=company, is_active=True)

    def login(self):
        code = issue_otp(self.user, 'login_2fa')
        res = self.client.post('/api/accounts/otp/verify/', {
            'email': self.user.email, 'otp_code': code, 'purpose': 'login_2fa',
        }, format='json')
        self.assertEqual(res.status_code, 200)
        return res.data['data']

    def check(self, access):
        return APIClient().get('/api/accounts/me/session/', HTTP_AUTHORIZATION=f'Bearer {access}')

    def refresh(self, refresh):
        return APIClient().post('/api/accounts/token/refresh/', {'refresh': refresh}, format='json')

    def test_new_login_signs_out_the_previous_browser(self):
        first = self.login()
        self.assertEqual(self.check(first['access']).status_code, 200)

        second = self.login()
        res = self.check(first['access'])
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.data['errors']['code'], 'session_replaced')
        self.assertIn('another browser', res.data['message'])
        self.assertEqual(self.check(second['access']).status_code, 200)

    def test_replaced_browser_cannot_refresh_but_current_one_can(self):
        first = self.login()
        second = self.login()

        res = self.refresh(first['refresh'])
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.data['errors']['code'], 'session_replaced')

        # rotated tokens keep the session, so the current browser stays signed in
        rotated = self.refresh(second['refresh']).data
        self.assertEqual(self.check(rotated['access']).status_code, 200)
        self.assertEqual(self.refresh(rotated['refresh']).status_code, 200)

    def test_logout_ends_the_session_on_the_server(self):
        tokens = self.login()
        res = APIClient().post(
            '/api/accounts/logout/', {'refresh': tokens['refresh']},
            format='json', HTTP_AUTHORIZATION=f'Bearer {tokens["access"]}',
        )
        self.assertEqual(res.status_code, 204)
        self.assertEqual(self.check(tokens['access']).status_code, 401)

    def test_tokens_from_before_this_feature_work_until_the_next_login(self):
        from rest_framework_simplejwt.tokens import AccessToken
        legacy = str(AccessToken.for_user(self.user))
        self.assertEqual(self.check(legacy).status_code, 200)
        self.login()
        self.assertEqual(self.check(legacy).status_code, 401)
