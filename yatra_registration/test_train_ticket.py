import json
from datetime import date
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from userProfile.models import Profile
from yatra.models import Yatra, YatraJourney
from yatra_registration.models import YatraRegistration, RegistrationJourney
from yatra_registration.train_ticket import parse_ticket_text


TICKET_TEXT = '''Electronic Reservation Slip
  FROM (AAA)              BOARDING (BBB)                    DESTINATION (CCC)
Start Date* 17-Nov-2026   Departure* 20:30 17-Nov-2026       Arrival* 00:10 19-Nov-2026
     PNR                   Train No./Name                      Class
 1234567890                22589/EXAMPLE EXP                 SLEEPER CLASS (SL)
Passenger Details
#   Name                   Age Gender    Booking Status            Current Status
1.  FIRST PERSON            29 M         CNF/S1/1/UPPER            CNF/S1/22/UPPER
2.  SECOND PERSON           23 F         WL/2                      WL/2
Acronyms:
'''


class TrainTicketParserTests(SimpleTestCase):
    def test_extracts_boarding_station_and_current_status(self):
        ticket = parse_ticket_text(TICKET_TEXT)
        self.assertEqual(ticket['from_location'], 'BOARDING (BBB)')
        self.assertEqual(ticket['to_location'], 'DESTINATION (CCC)')
        self.assertEqual(ticket['start_datetime'], '2026-11-17T20:30')
        self.assertEqual(ticket['end_datetime'], '2026-11-19T00:10')
        self.assertEqual(ticket['pnr'], '1234567890')
        self.assertEqual(ticket['passengers'][0]['seat'], 'S1/22/UPPER')
        self.assertEqual(ticket['passengers'][1]['seat'], '')

    def test_invalid_layout_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_ticket_text('Not a ticket')
        with self.assertRaises(ValueError):
            parse_ticket_text(TICKET_TEXT.replace('2.  SECOND PERSON           23 F         WL/2                      WL/2', '2.  UNREADABLE PASSENGER'))


@skipUnless(apps.is_installed('django.contrib.admin'), 'Requires admin settings')
class TicketAdminTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('ticket-admin', 'admin@example.com', 'password')
        self.client.force_login(self.user)
        self.profile, _ = Profile.objects.get_or_create(user=self.user)
        self.profile.first_name = 'First'
        self.profile.last_name = 'Person'
        self.profile.save()
        self.yatra = Yatra.objects.create(title='Test', description='Test', location='Test', capacity=5, start_date=date(2026, 11, 1), end_date=date(2026, 11, 30))
        self.registration = YatraRegistration.objects.create(yatra=self.yatra, registered_for=self.profile, registered_by=self.profile, status='partial')
        self.preview_url = reverse('admin:yatra_ticket_preview', args=[self.yatra.pk])
        self.create_url = reverse('admin:yatra_ticket_journey', args=[self.yatra.pk])

    def test_preview_matches_only_unique_exact_names_and_does_not_write(self):
        fake_pdf = SimpleNamespace(is_encrypted=False, pages=[SimpleNamespace(extract_text=lambda **kwargs: TICKET_TEXT)])
        with patch('pypdf.PdfReader', return_value=fake_pdf):
            result = self.client.post(self.preview_url, {'ticket': SimpleUploadedFile('ticket.pdf', b'%PDF-example', content_type='application/pdf')})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()['passengers'][0]['suggested_registration'], str(self.registration.pk))
        self.assertIsNone(result.json()['passengers'][1]['suggested_registration'])
        self.assertFalse(YatraJourney.objects.exists())

        other_user = User.objects.create_user('same-ticket-name')
        other, _ = Profile.objects.get_or_create(user=other_user)
        other.first_name, other.last_name = 'First', 'Person'
        other.save()
        YatraRegistration.objects.create(yatra=self.yatra, registered_for=other, registered_by=other, status='partial')
        with patch('pypdf.PdfReader', return_value=fake_pdf):
            result = self.client.post(self.preview_url, {'ticket': SimpleUploadedFile('ticket.pdf', b'%PDF-example', content_type='application/pdf')})
        self.assertIsNone(result.json()['passengers'][0]['suggested_registration'])

    def test_confirmed_journey_is_created_and_duplicates_rejected(self):
        payload = {'type': 'onward', 'from_location': 'Boarding (BBB)', 'to_location': 'Destination (CCC)', 'start_datetime': '2026-11-17T20:30', 'end_datetime': '2026-11-19T00:10', 'train_number': '22589', 'train_name': 'Example Express'}
        result = self.client.post(self.create_url, json.dumps(payload), content_type='application/json')
        self.assertEqual(result.status_code, 200)
        journey = YatraJourney.objects.get(pk=result.json()['id'])
        self.assertEqual(journey.remarks, 'Train 22589: Example Express')
        self.assertEqual(self.client.post(self.create_url, json.dumps(payload), content_type='application/json').status_code, 409)
        self.assertEqual(YatraJourney.objects.count(), 1)

    def test_invalid_upload_and_staff_without_permission_are_rejected(self):
        upload = SimpleUploadedFile('bad.pdf', b'not a pdf')
        self.assertEqual(self.client.post(self.preview_url, {'ticket': upload}).status_code, 400)
        staff = User.objects.create_user('ticket-staff', is_staff=True)
        self.client.force_login(staff)
        upload = SimpleUploadedFile('bad.pdf', b'%PDF-bad')
        self.assertEqual(self.client.post(self.preview_url, {'ticket': upload}).status_code, 403)

    def test_two_registrations_can_have_different_pnrs_for_one_journey(self):
        payload = {'type': 'onward', 'from_location': 'Boarding (BBB)', 'to_location': 'Destination (CCC)', 'start_datetime': '2026-11-17T20:30', 'end_datetime': '2026-11-19T00:10', 'train_number': '22589', 'train_name': 'Example Express'}
        created = self.client.post(self.create_url, json.dumps(payload), content_type='application/json')
        self.assertEqual(created.status_code, 200)
        journey_id = created.json()['id']
        other_user = User.objects.create_user('ticket-second-person')
        other, _ = Profile.objects.get_or_create(user=other_user)
        second_reg = YatraRegistration.objects.create(yatra=self.yatra, registered_for=other, registered_by=other, status='partial')
        save_url = reverse('admin:yatra_registration_bulk_edit', args=[self.yatra.pk])
        for registration, pnr, seat in ((self.registration, '1234567890', 'S1/22/UPPER'), (second_reg, '9876543210', 'S2/10/LOWER')):
            uid = 'test'
            response = self.client.post(save_url, {
                'selected_regs': [str(registration.pk)],
                f'new_journey_id_{registration.pk}_{uid}': journey_id,
                f'new_veh_{registration.pk}_{uid}': pnr,
                f'new_seat_{registration.pk}_{uid}': seat,
            })
            self.assertEqual(response.status_code, 302)
        self.assertEqual(
            set(RegistrationJourney.objects.filter(journey_id=journey_id).values_list('vehicle_number', 'seat_number')),
            {('1234567890', 'S1/22/UPPER'), ('9876543210', 'S2/10/LOWER')},
        )
