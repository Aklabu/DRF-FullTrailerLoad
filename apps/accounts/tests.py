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
