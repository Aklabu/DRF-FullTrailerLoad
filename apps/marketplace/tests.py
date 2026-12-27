from datetime import timedelta
from unittest.mock import patch

from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import Company, User
from apps.notifications.models import Notification, NotificationPreferences

from .models import Bid, Booking, Load


class MarketplaceTestCase(TestCase):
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

    def make_load(self, **extra):
        return Load.objects.create(
            poster=self.shipper, origin='A', destination='B', pickup_date='2027-01-01',
            delivery_date='2027-01-03', cubic_feet=5, equipment_type='Box Truck',
            pricing_mode='open_bidding', **extra,
        )

    def setUp(self):
        self.shipper, self.shipper_api = self.make_user('shipper', 'shipper')
        self.carrier, self.carrier_api = self.make_user('carrier', 'carrier')
        self.rival, self.rival_api = self.make_user('rival', 'carrier')
        self.load = self.make_load(status='bidding')

    def make_bid(self, carrier=None, status='pending', load=None, **extra):
        return Bid.objects.create(
            load=load or self.load, carrier=carrier or self.carrier, amount=100, status=status, **extra,
        )

    def act(self, bid, action, **data):
        return self.shipper_api.post(
            f'/api/marketplace/loads/{bid.load_id}/bids/{bid.id}/{action}/', data, format='json',
        )

    def types_for(self, user):
        return list(Notification.objects.filter(recipient=user).values_list('type', flat=True))


class BidStateTests(MarketplaceTestCase):
    def test_settled_bids_cannot_change(self):
        for status in ('accepted', 'rejected', 'withdrawn'):
            bid = self.make_bid(status=status)
            for action in ('reject', 'counter', 'accept'):
                with self.subTest(status=status, action=action):
                    self.assertEqual(self.act(bid, action, counter_amount='50').status_code, 400)
                    bid.refresh_from_db()
                    self.assertEqual(bid.status, status)

    def test_active_bids_can_be_countered_and_rejected(self):
        bid = self.make_bid()
        self.assertEqual(self.act(bid, 'counter', counter_amount='90').status_code, 200)
        self.assertEqual(self.act(bid, 'counter', counter_amount='80').status_code, 200)
        self.assertEqual(self.act(bid, 'reject').status_code, 200)

    def test_closed_load_accepts_no_bid_actions(self):
        bid = self.make_bid(status='countered', counter_amount=90)
        self.load.status = 'expired'
        self.load.save()
        self.assertEqual(self.act(bid, 'accept').status_code, 400)
        self.assertEqual(self.act(bid, 'counter', counter_amount='50').status_code, 400)
        res = self.carrier_api.post(f'/api/marketplace/loads/{self.load.id}/bids/mine/accept-counter/')
        self.assertEqual(res.status_code, 400)

    def test_all_tab_lists_every_bid_newest_first(self):
        statuses = ['pending', 'accepted', 'rejected', 'withdrawn']
        bids = []
        for hours_ago, status in enumerate(statuses):
            bid = self.make_bid(status=status, load=self.make_load(status='bidding'))
            Bid.objects.filter(id=bid.id).update(placed_at=timezone.now() - timedelta(hours=hours_ago))
            bids.append(bid)
        data = self.carrier_api.get('/api/marketplace/carrier/my-bids/', {'tab': 'all'}).data['data']
        self.assertEqual([b['id'] for b in data['bids']], [str(b.id) for b in bids])
        self.assertEqual(data['counts'], {'all': 4, 'active': 1, 'won': 1, 'lost': 1, 'withdrawn': 1})

    def test_my_bids_are_paged_ten_at_a_time(self):
        for _ in range(12):
            self.make_bid(load=self.make_load(status='bidding'))
        url = '/api/marketplace/carrier/my-bids/'
        first = self.carrier_api.get(url, {'tab': 'all'}).data['data']
        second = self.carrier_api.get(url, {'tab': 'all', 'page': 2}).data['data']
        self.assertEqual((len(first['bids']), len(second['bids'])), (10, 2))
        self.assertEqual((first['total_pages'], first['count'], first['counts']['all']), (2, 12, 12))
        self.assertFalse({b['id'] for b in first['bids']} & {b['id'] for b in second['bids']})
        # past the end falls back to the last page
        self.assertEqual(self.carrier_api.get(url, {'tab': 'all', 'page': 9}).data['data']['page'], 2)

    def test_latest_bid_returned_after_rebid(self):
        old = self.make_bid(status='withdrawn')
        Bid.objects.filter(id=old.id).update(placed_at=timezone.now() - timedelta(hours=1))
        latest = self.make_bid()
        res = self.carrier_api.get(f'/api/marketplace/loads/{self.load.id}/bids/mine/')
        self.assertEqual(res.data['data']['id'], str(latest.id))


class BidOutcomeNotificationTests(MarketplaceTestCase):
    def test_accept_notifies_winner_and_losers_only(self):
        withdrawn = self.make_bid(self.rival, status='withdrawn')
        losing = self.make_bid(self.rival)
        res = self.act(self.make_bid(), 'accept')
        self.assertEqual(res.status_code, 201)
        note = Notification.objects.get(recipient=self.carrier)
        self.assertEqual((note.type, note.category, note.target_kind), ('bid_accepted', 'bids', 'booking'))
        self.assertEqual(str(note.target_id), res.data['data']['booking_id'])
        self.assertIn(self.load.job_id, note.body)
        self.assertEqual(self.types_for(self.rival), ['bid_rejected'])
        withdrawn.refresh_from_db()
        losing.refresh_from_db()
        self.assertEqual((withdrawn.status, losing.status), ('withdrawn', 'rejected'))

    def test_accept_counter_notifies_losers(self):
        self.make_bid(status='countered', counter_amount=90)
        self.make_bid(self.rival)
        res = self.carrier_api.post(f'/api/marketplace/loads/{self.load.id}/bids/mine/accept-counter/')
        self.assertEqual(res.status_code, 201)
        self.assertEqual(self.types_for(self.rival), ['bid_rejected'])
        self.assertEqual(self.types_for(self.shipper), ['counter_accepted'])

    def test_reject_respects_preference(self):
        NotificationPreferences.objects.filter(user=self.carrier).update(bid_rejected=False)
        self.act(self.make_bid(), 'reject')
        self.act(self.make_bid(self.rival), 'reject')
        self.assertEqual(self.types_for(self.carrier), [])
        self.assertEqual(self.types_for(self.rival), ['bid_rejected'])


class ReferenceTests(MarketplaceTestCase):
    def test_job_id_retries_on_collision(self):
        taken = int(self.load.job_id[-6:])
        free = (taken + 1) % 10 ** 6
        with patch('apps.marketplace.models.secrets.randbelow', side_effect=[taken, taken, free]):
            load = self.make_load()
        self.assertEqual(load.job_id, f'FTL-{timezone.now().year}-{free:06d}')
        self.assertLessEqual(len(load.job_id), 15)

    def test_booking_ref_not_reused_after_deletion(self):
        first, second = (self.book(self.make_load()) for _ in range(2))
        first.delete()
        third = self.book(self.make_load())
        self.assertEqual(int(third.booking_ref[-5:]), int(second.booking_ref[-5:]) + 1)

    def test_booking_ref_retries_on_collision(self):
        first = self.book(self.make_load())
        nxt = first.booking_ref[:-1] + '9'
        with patch.object(Booking, '_generate_booking_ref', side_effect=[first.booking_ref, nxt]):
            self.assertEqual(self.book(self.make_load()).booking_ref, nxt)

    def test_unrelated_integrity_error_is_not_hidden(self):
        booking = self.book(self.make_load())
        with self.assertRaises(IntegrityError), transaction.atomic():
            Booking.objects.create(
                load=booking.load, bid=booking.bid, shipper=self.shipper, carrier=self.carrier, agreed_price=1,
            )

    def book(self, load):
        return Booking.objects.create(
            load=load, bid=self.make_bid(load=load), shipper=self.shipper, carrier=self.carrier, agreed_price=1,
        )


# Booking page "Message" button: each party messages the other, in a conversation tied to the booked load
class BookingMessagingTests(MarketplaceTestCase):
    def setUp(self):
        super().setUp()
        self.booking = Booking.objects.create(
            load=self.load, bid=self.make_bid(), shipper=self.shipper, carrier=self.carrier, agreed_price=1,
        )

    def detail(self, api):
        res = api.get(f'/api/marketplace/bookings/{self.booking.id}/')
        self.assertEqual(res.status_code, 200)
        return res.data['data']

    def test_booking_tells_each_party_which_side_they_are_on(self):
        for api, side, other in ((self.shipper_api, 'shipper', 'carrier'), (self.carrier_api, 'carrier', 'shipper')):
            with self.subTest(side=side):
                data = self.detail(api)
                self.assertEqual(data['viewer_side'], side)
                self.assertEqual(data['load']['id'], str(self.load.id))
                self.assertEqual(data[other]['role'], other)

    def test_parties_message_each_other_in_one_conversation_for_the_booking(self):
        from apps.messaging.models import Conversation
        for api, me in ((self.carrier_api, 'carrier'), (self.shipper_api, 'shipper')):
            data = self.detail(api)
            other = data['shipper' if me == 'carrier' else 'carrier']
            res = api.post('/api/messages/send/', {
                'recipient_id': other['id'], 'load_id': data['load']['id'], 'body': f'hi from {me}',
            }, format='multipart')
            self.assertEqual(res.status_code, 201, res.data)

        conv = Conversation.objects.get()
        self.assertEqual({conv.participant_a, conv.participant_b}, {self.shipper, self.carrier})
        # both messages are tagged with the booked job
        self.assertEqual([m.load for m in conv.messages.all()], [self.load, self.load])
        inbox = self.carrier_api.get('/api/messages/').data['data']
        self.assertIn(self.load.job_id, str(inbox))


# verified alone is not enough — Marketplace endpoints are Tier 2 only
class JobDetailsTests(MarketplaceTestCase):
    def setUp(self):
        super().setUp()
        self.booking = Booking.objects.create(
            load=self.load, bid=self.make_bid(), shipper=self.shipper, carrier=self.carrier, agreed_price=1,
        )
        self.url = f'/api/marketplace/bookings/{self.booking.id}/job-details/'

    def details(self, **changes):
        data = {
            'pickup_address': '12 Oak St', 'pickup_city': 'Dhaka', 'pickup_state': 'DH', 'pickup_zip': '1207',
            'pickup_date': '2027-01-01', 'pickup_time_from': '08:00', 'pickup_time_to': '10:00',
            'pickup_contact_name': 'Rahim', 'pickup_contact_phone': '555-0100',
            'delivery_address': '9 Lake Rd', 'delivery_city': 'Khulna', 'delivery_state': 'KH', 'delivery_zip': '9100',
            'delivery_date': '2027-01-03', 'delivery_time_from': '09:00',
            'cubic_feet': 500, 'item_count': 40, 'shipment_description': '3-bedroom home',
            'special_instructions': 'Piano on the 2nd floor',
        }
        return {**data, **changes}

    def test_mover_submits_details_and_the_carrier_sees_them(self):
        res = self.shipper_api.put(self.url, self.details(), format='json')
        self.assertEqual(res.status_code, 201, res.data)

        data = self.carrier_api.get(self.url).data['data']
        self.assertEqual((data['pickup_address'], data['pickup_time_from']), ('12 Oak St', '08:00:00'))
        self.assertIsNone(data['delivery_time_to'])
        booking = self.carrier_api.get(f'/api/marketplace/bookings/{self.booking.id}/').data['data']
        self.assertEqual(booking['job_details']['special_instructions'], 'Piano on the 2nd floor')
        self.assertEqual(self.types_for(self.carrier), ['job_details'])

    def test_resubmitting_updates_the_same_details(self):
        self.shipper_api.put(self.url, self.details(), format='json')
        res = self.shipper_api.put(self.url, self.details(pickup_address='14 Oak St'), format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.booking.__class__.objects.get().job_details.pickup_address, '14 Oak St')
        notice = Notification.objects.get(recipient=self.carrier, is_read=False, title='Job details updated')
        self.assertTrue(notice.meta['updated'])

    def test_carrier_can_submit_and_the_mover_is_notified(self):
        self.assertIsNone(self.shipper_api.get(self.url).data['data'])
        res = self.carrier_api.put(self.url, self.details(), format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['data']['submitted_by_company'], 'carrier')
        self.assertEqual(self.types_for(self.shipper), ['job_details'])
        self.assertEqual(self.types_for(self.carrier), [])
        # the mover can then correct them, and the carrier hears about it
        self.shipper_api.put(self.url, self.details(pickup_zip='1209'), format='json')
        self.assertEqual(self.shipper_api.get(self.url).data['data']['submitted_by_company'], 'shipper')
        self.assertEqual(self.types_for(self.carrier), ['job_details'])

    def test_only_parties_to_the_booking_can_submit_or_read(self):
        self.assertEqual(self.rival_api.put(self.url, self.details(), format='json').status_code, 403)
        self.assertEqual(self.rival_api.get(self.url).status_code, 403)

    def test_schedule_must_make_sense(self):
        cases = {
            'delivery_date': {'delivery_date': '2026-12-31'},
            'pickup_time_to': {'pickup_time_to': '07:00'},
            'delivery_time_from': {'delivery_date': '2027-01-01', 'delivery_time_from': '07:30'},
            'pickup_address': {'pickup_address': ''},
        }
        for field, change in cases.items():
            with self.subTest(field=field):
                res = self.shipper_api.put(self.url, self.details(**change), format='json')
                self.assertEqual(res.status_code, 400)
                self.assertIn(field, res.data['errors'])

    def test_completed_job_details_are_locked(self):
        self.booking.status = Booking.Status.COMPLETED
        self.booking.save()
        self.assertEqual(self.shipper_api.put(self.url, self.details(), format='json').status_code, 400)


class MyLoadsListTests(MarketplaceTestCase):
    url = '/api/marketplace/my-loads/'

    def test_my_loads_are_paged_ten_at_a_time(self):
        for _ in range(11):
            self.make_load(status='open')
        first = self.shipper_api.get(self.url).data['data']
        second = self.shipper_api.get(self.url, {'page': 2}).data['data']
        # 11 new loads plus the one from setUp
        self.assertEqual((len(first['loads']), len(second['loads'])), (10, 2))
        self.assertEqual((first['total_pages'], first['count']), (2, 12))
        self.assertFalse({l['id'] for l in first['loads']} & {l['id'] for l in second['loads']})
        self.assertEqual(self.shipper_api.get(self.url, {'page': 9}).data['data']['page'], 2)

    def test_tab_counts_cover_every_status_whatever_tab_is_open(self):
        self.make_load(status='open')
        self.make_load(status='expired')
        data = self.shipper_api.get(self.url, {'status': 'expired'}).data['data']
        self.assertEqual(len(data['loads']), 1)
        self.assertEqual(data['counts'], {
            'all': 3, 'open': 1, 'bidding': 1, 'booked': 0, 'completed': 0, 'expired': 1,
        })


class MarketplaceTierPermissionTests(TestCase):
    def check(self, perm, role, tier, status='verified'):
        from types import SimpleNamespace
        from apps.accounts.models import Company
        from apps.marketplace.permissions import IsVerifiedCarrier, IsVerifiedShipperOrBroker
        company = Company(role=role, tier=tier, verification_status=status)
        user = SimpleNamespace(is_authenticated=True, company=company)
        cls = IsVerifiedCarrier if perm == 'carrier' else IsVerifiedShipperOrBroker
        return cls().has_permission(SimpleNamespace(user=user), None)

    def test_only_verified_marketplace_tier_passes(self):
        for tier in ('bulletin_board', 'bulletin_plus'):
            self.assertFalse(self.check('shipper', 'shipper', tier))
            self.assertFalse(self.check('carrier', 'carrier', tier))
        self.assertTrue(self.check('shipper', 'shipper', 'full_marketplace'))
        self.assertTrue(self.check('shipper', 'broker', 'full_marketplace'))
        self.assertTrue(self.check('carrier', 'carrier', 'full_marketplace'))
        self.assertFalse(self.check('carrier', 'carrier', 'full_marketplace', status='pending'))
