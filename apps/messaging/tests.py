import json
import shutil
import tempfile
from datetime import timedelta
from unittest.mock import patch

from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.accounts.models import Company, User
from apps.marketplace.models import Load
from config.asgi import application

from .models import CommunityMessage, Conversation, Message

MISSING_ID = '00000000-0000-0000-0000-000000000001'


class MessagingTestCase(TestCase):
    def make_user(self, name, role):
        company = Company.objects.create(
            name=name, email=f'{name}@example.com', phone='1', address_line1='x', city='c',
            state='s', zip_code='1', role=role, tier='full_marketplace', verification_status='verified',
        )
        # unusable password keeps user creation fast
        user = User.objects.create_user(email=company.email, company=company, is_active=True)
        client = APIClient()
        client.force_authenticate(user)
        return user, client

    def make_load(self):
        return Load.objects.create(
            poster=self.shipper, origin='A', destination='B', pickup_date='2027-01-01',
            delivery_date='2027-01-03', cubic_feet=5, equipment_type='Box Truck', pricing_mode='open_bidding',
        )

    def setUp(self):
        self.shipper, self.shipper_api = self.make_user('shipper', 'shipper')
        self.carrier, self.carrier_api = self.make_user('carrier', 'carrier')

    def send(self, api=None, **data):
        return (api or self.shipper_api).post('/api/messages/send/', data, format='multipart')

    def make_conversation(self):
        first, second = sorted([self.shipper, self.carrier], key=lambda u: u.id)
        return Conversation.objects.create(participant_a=first, participant_b=second)


class SendMessageTests(MessagingTestCase):
    # one conversation per pair of users — each message carries the job it is about
    def test_all_jobs_with_the_same_user_share_one_conversation(self):
        to = self.carrier.company_id
        first_load, second_load = self.make_load(), self.make_load()
        sent = [
            self.send(recipient_id=to, load_id=first_load.id, body='about job 1'),
            self.send(recipient_id=to, load_id=second_load.id, body='about job 2'),
            self.send(self.carrier_api, recipient_id=self.shipper.company_id, body='general'),
        ]
        self.assertEqual([r.status_code for r in sent], [201, 201, 201])
        self.assertEqual(len({r.data['data']['conversation_id'] for r in sent}), 1)
        self.assertEqual(Conversation.objects.count(), 1)
        self.assertEqual(
            [r.data['data']['message']['job_id'] for r in sent],
            [first_load.job_id, second_load.job_id, None],
        )

    def test_reply_in_thread_can_tag_any_job(self):
        conv = self.make_conversation()
        load = self.make_load()
        res = self.send(conversation_id=conv.id, load_id=load.id, body='re this job')
        self.assertEqual(res.status_code, 201)
        self.assertEqual(Message.objects.get().load, load)

    def test_thread_shows_job_tags_and_lists_its_jobs(self):
        to = self.carrier.company_id
        older, newer = self.make_load(), self.make_load()
        conv_id = self.send(recipient_id=to, load_id=older.id, body='a').data['data']['conversation_id']
        self.send(recipient_id=to, body='b')
        self.send(recipient_id=to, load_id=newer.id, body='c')
        # back-to-back sends can share a timestamp, so space them out to fix the order
        for minutes, body in enumerate(['c', 'b', 'a']):
            Message.objects.filter(body=body).update(sent_at=timezone.now() - timedelta(minutes=minutes))

        data = self.carrier_api.get(f'/api/messages/{conv_id}/').data['data']
        self.assertEqual([m['job_id'] for m in data['messages']], [older.job_id, None, newer.job_id])
        self.assertEqual([j['job_id'] for j in data['conversation']['jobs']], [newer.job_id, older.job_id])

        inbox = self.carrier_api.get('/api/messages/').data['data']['conversations']
        self.assertEqual([j['job_id'] for j in inbox[0]['jobs']], [newer.job_id, older.job_id])
        # searching by either job id finds the one shared conversation
        found = self.carrier_api.get('/api/messages/', {'q': older.job_id}).data['data']['conversations']
        self.assertEqual([c['id'] for c in found], [conv_id])

    def test_invalid_targets_get_a_clear_error(self):
        to = self.carrier.company_id
        cases = {
            'You cannot message your own company.': {'recipient_id': self.shipper.company_id},
            'Load not found.': {'recipient_id': to, 'load_id': MISSING_ID},
            'Truck posting not found.': {'recipient_id': to, 'capacity_id': MISSING_ID},
            'Recipient not found or invalid.': {'recipient_id': MISSING_ID},
            'Conversation not found.': {'conversation_id': MISSING_ID},
        }
        for message, data in cases.items():
            with self.subTest(message):
                response = self.send(body='x', **data)
                self.assertEqual((response.status_code, response.data['message']), (400, message))
        self.assertFalse(Message.objects.exists())

    def test_outsider_cannot_send(self):
        _, outsider_api = self.make_user('outsider', 'carrier')
        response = self.send(outsider_api, conversation_id=self.make_conversation().id, body='x')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Message.objects.exists())


class BroadcastTests(MessagingTestCase):
    def setUp(self):
        super().setUp()
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        self.enterContext(override_settings(MEDIA_ROOT=media))

    def broadcast_payload(self, url, **data):
        async def group_send(group, event):
            sent.append(event['payload'])

        sent = []
        with patch('apps.messaging.views.get_channel_layer') as layer:
            layer.return_value.group_send = group_send
            with self.captureOnCommitCallbacks(execute=True):
                response = self.shipper_api.post(url, data, format='multipart')
                self.assertEqual(sent, [])
        self.assertEqual((response.status_code, len(sent)), (201, 1))
        json.dumps(sent[0])
        return sent[0]

    def test_payload_has_attachment_and_client_id(self):
        targets = {
            '/api/messages/send/': {'recipient_id': self.carrier.company_id},
            '/api/community/messages/send/': {},
        }
        for url, extra in targets.items():
            with self.subTest(url):
                payload = self.broadcast_payload(
                    url, client_id='temp-1', attachments=SimpleUploadedFile('rate.txt', b'abc'), **extra,
                )
                self.assertEqual(payload['client_id'], 'temp-1')
                self.assertEqual([a['name'] for a in payload['attachments']], ['rate.txt'])
                self.assertTrue(payload['attachments'][0]['url'].startswith('http'))


@override_settings(CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}})
class SocketAccessTests(MessagingTestCase):
    def setUp(self):
        super().setUp()
        self.paths = [f'/ws/messages/{self.make_conversation().id}/', '/ws/community/']

    async def open(self, path):
        socket = WebsocketCommunicator(
            application, f'{path}?token={AccessToken.for_user(self.shipper)}',
            headers=[(b'origin', b'http://localhost')],
        )
        connected, _ = await socket.connect()
        return socket, connected

    async def set_active(self, value):
        self.shipper.is_active = value
        await sync_to_async(self.shipper.save)()

    async def test_disabled_account_cannot_connect(self):
        for path in self.paths:
            await self.set_active(True)
            socket, connected = await self.open(path)
            self.assertTrue(connected)
            await socket.disconnect()
            await self.set_active(False)
            _, connected = await self.open(path)
            self.assertFalse(connected)

    async def test_account_disabled_while_connected_cannot_send(self):
        for path in self.paths:
            await self.set_active(True)
            socket, _ = await self.open(path)
            await self.set_active(False)
            await socket.send_to(text_data='{"body": "x"}')
            self.assertEqual((await socket.receive_output())['type'], 'websocket.close')
        self.assertFalse(await sync_to_async(Message.objects.exists)())
        self.assertFalse(await sync_to_async(CommunityMessage.objects.exists)())

    # a login on another browser closes this browser's open sockets and blocks reconnecting
    async def test_new_login_closes_sockets_of_the_previous_browser(self):
        from apps.accounts.sessions import SESSION_CLAIM, start_session
        for path in self.paths:
            token = AccessToken.for_user(self.shipper)
            token[SESSION_CLAIM] = await sync_to_async(start_session)(self.shipper)
            socket = WebsocketCommunicator(application, f'{path}?token={token}', headers=[(b'origin', b'http://localhost')])
            connected, _ = await socket.connect()
            self.assertTrue(connected)

            await sync_to_async(start_session)(self.shipper)
            closed = await socket.receive_output()
            self.assertEqual((closed['type'], closed['code']), ('websocket.close', 4001))

            again = WebsocketCommunicator(application, f'{path}?token={token}', headers=[(b'origin', b'http://localhost')])
            connected, _ = await again.connect()
            self.assertFalse(connected)


# Private messaging is Bulletin Plus / Marketplace, verified by an admin. Community chat stays free.
class PrivateMessagingTierTests(TestCase):
    def make_user(self, i, tier, status):
        company = Company.objects.create(
            name=f'Co {i}', email=f'm{i}@example.com', phone='1', address_line1='x',
            city='c', state='s', zip_code='1', role='shipper',
            tier=tier, verification_status=status,
        )
        return User.objects.create_user(email=company.email, password='x', company=company, is_active=True)

    def test_inbox_needs_a_verified_paid_plan(self):
        cases = [
            ('bulletin_board', 'verified', 403),
            ('bulletin_plus', 'pending', 403),
            ('full_marketplace', 'pending', 403),
            ('bulletin_plus', 'verified', 200),
            ('full_marketplace', 'verified', 200),
        ]
        for i, (tier, status, expected) in enumerate(cases):
            with self.subTest(tier=tier, status=status):
                client = APIClient()
                client.force_authenticate(self.make_user(i, tier, status))
                self.assertEqual(client.get('/api/messages/').status_code, expected)
                # the community chat is open to everyone
                self.assertEqual(client.get('/api/community/messages/').status_code, 200)


# Images and documents can be attached in both direct messages and Community Chat
@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class AttachmentUploadTests(MessagingTestCase):
    PNG = (b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89'
           b'\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82')

    def files(self):
        return [SimpleUploadedFile('photo.png', self.PNG, content_type='image/png'),
                SimpleUploadedFile('rate.pdf', b'%PDF-1.4 test', content_type='application/pdf')]

    def test_direct_message_with_image_and_document(self):
        conv = self.make_conversation()
        with patch('apps.messaging.views.broadcast_message', create=True):
            res = self.send(conversation_id=str(conv.id), attachments=self.files())
        self.assertEqual(res.status_code, 201, res.content)
        msg = Message.objects.get()
        self.assertEqual(sorted(a.name for a in msg.attachments.all()), ['photo.png', 'rate.pdf'])

    def test_community_message_with_image_and_document(self):
        res = self.shipper_api.post('/api/community/messages/send/', {'attachments': self.files()}, format='multipart')
        self.assertIn(res.status_code, (200, 201), res.content)
        msg = CommunityMessage.objects.get()
        self.assertEqual(sorted((a.name, a.type) for a in msg.attachments.all()), [('photo.png', 'image'), ('rate.pdf', 'file')])
