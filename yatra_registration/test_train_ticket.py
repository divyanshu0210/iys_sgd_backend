import json
from datetime import date
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.files.storage import FileSystemStorage
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from userProfile.models import Profile
from yatra.models import Yatra, YatraJourney
from yatra_registration.models import YatraRegistration, RegistrationJourney, RailwayPNR, RailwayPNRPassenger, TicketDocument, TicketPoolEntry
from yatra_registration.train_ticket import group_ticket_segments, parse_ticket_document, parse_ticket_text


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
    def test_layout_with_spaces_in_confirmed_status(self):
        page = '''# Name Age Gender Booking Status Current Status
1.  FIRST PERSON    29 M    CNF /S6/16/SIDE UPPER     CNF  /S6/16/SIDE UPPER
LONAVALA (LNL) LONAVALA (LNL) SECUNDERABAD JN. (SC)
Start Date* 22-Jan-2027 Departure* N.A. Arrival* N.A.
7004271503 11019 / KONARK EXPRESS SLEEPER CLASS (SL)
'''
        passenger = parse_ticket_document([page])[0]['passengers'][0]
        self.assertEqual(passenger['status'], 'CNF/S6/16/SIDE UPPER')
        self.assertEqual(passenger['seat'], 'S6/16/SIDE UPPER')

    def test_ticket_with_unknown_times_does_not_invent_midnight(self):
        page = '''# Name Age Gender Booking Status Current Status
1. FIRST PERSON 29 M CNF/S1/1/UPPER CNF/S1/1/UPPER
LONAVALA (LNL) LONAVALA (LNL) SECUNDERABAD JN. (SC)
Start Date* 22-Jan-2027 Departure* N.A. Arrival* N.A.
7004271503 11019 / KONARK EXPRESS SLEEPER CLASS (SL)
'''
        ticket = parse_ticket_document([page])[0]
        self.assertEqual(ticket['journey_date'], '2027-01-22')
        self.assertEqual(ticket['start_datetime'], '')
        self.assertEqual(ticket['end_datetime'], '')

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


class TicketSegmentGroupingTests(SimpleTestCase):
    def test_overlapping_tickets_on_same_train_run_share_one_journey(self):
        route = {'data': {'trainInfo': {'train_no': '11019'}, 'route': [
            {'stnCode': 'LNL', 'day': '1'}, {'stnCode': 'SC', 'day': '2'}, {'stnCode': 'BBS', 'day': '2'},
        ]}}
        tickets = [
            {'pnr': '1111111111', 'train_number': '11019', 'journey_date': '2027-01-22', 'from_location': 'Lonavala (LNL)', 'to_location': 'Secunderabad (SC)', 'passengers': [{'name': 'First'}]},
            {'pnr': '2222222222', 'train_number': '11019', 'journey_date': '2027-01-22', 'from_location': 'Lonavala (LNL)', 'to_location': 'Bhubaneswar (BBS)', 'passengers': [{'name': 'Second'}]},
            {'pnr': '3333333333', 'train_number': '11019', 'journey_date': '2027-01-23', 'from_location': 'Secunderabad (SC)', 'to_location': 'Bhubaneswar (BBS)', 'passengers': [{'name': 'First'}]},
            {'pnr': '4444444444', 'train_number': '11019', 'journey_date': '2027-01-24', 'from_location': 'Secunderabad (SC)', 'to_location': 'Bhubaneswar (BBS)', 'passengers': [{'name': 'First'}]},
        ]
        groups = group_ticket_segments(tickets, route)
        self.assertEqual([group['ticket_count'] for group in groups], [3, 1])
        self.assertEqual(groups[0]['to_location'], 'Bhubaneswar (BBS)')

    def test_contiguous_pnrs_on_same_train_form_one_logical_group(self):
        tickets = [
            {
                'pnr': '7004271503', 'train_number': '11019',
                'from_location': 'LONAVALA (LNL)',
                'to_location': 'SECUNDERABAD JN. (SC)',
                'passengers': [{'name': 'HARSHWARDHAN KAL'}],
            },
            {
                'pnr': '7004272298', 'train_number': '11019',
                'from_location': 'SECUNDERABAD JN. (SC)',
                'to_location': 'BHUBANESWAR (BBS)',
                'passengers': [{'name': 'HARSHWARDHAN KAL'}],
            },
        ]
        groups = group_ticket_segments(tickets, {
            'data': {'route': [{'stnCode': 'LNL'}, {'stnCode': 'SC'}, {'stnCode': 'BBS'}]}
        })
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['ticket_count'], 2)
        self.assertEqual(groups[0]['from_location'], 'LONAVALA (LNL)')
        self.assertEqual(groups[0]['to_location'], 'BHUBANESWAR (BBS)')


@skipUnless(apps.is_installed('django.contrib.admin'), 'Requires admin settings')
class TicketAdminTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ticket_storage_dir = TemporaryDirectory(prefix='ticket-tests-')
        cls.ticket_storage_patch = patch.object(
            TicketDocument._meta.get_field('pdf_file'), 'storage',
            FileSystemStorage(location=cls.ticket_storage_dir.name),
        )
        cls.ticket_storage_patch.start()

    @classmethod
    def tearDownClass(cls):
        cls.ticket_storage_patch.stop()
        cls.ticket_storage_dir.cleanup()
        super().tearDownClass()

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

    def test_bulk_edit_registrations_are_sorted_case_insensitively_by_name(self):
        for username, first, last in [('sort-z', 'zoe', 'Alpha'), ('sort-a', 'alice', 'Zulu'), ('sort-b', 'Alice', 'Brown')]:
            user = User.objects.create_user(username)
            profile, _ = Profile.objects.get_or_create(user=user)
            profile.first_name, profile.last_name = first, last
            profile.save()
            YatraRegistration.objects.create(yatra=self.yatra, registered_for=profile, registered_by=profile, status='partial')
        response = self.client.get(reverse('admin:yatra_registration_bulk_edit', args=[self.yatra.pk]))
        names = [(reg.registered_for.first_name, reg.registered_for.last_name) for reg in response.context['registrations']]
        self.assertEqual(names, [('Alice', 'Brown'), ('alice', 'Zulu'), ('First', 'Person'), ('zoe', 'Alpha')])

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

    @patch('yatra_registration.ticket_admin_views.get_train_info', return_value={'success': True, 'data': {'route': [{'stnCode': 'BBB'}, {'stnCode': 'CCC'}]}})
    def test_multiple_pdfs_are_combined_and_duplicates_rejected(self, _train_info):
        fake_pdf = SimpleNamespace(is_encrypted=False, pages=[SimpleNamespace(extract_text=lambda **kwargs: TICKET_TEXT)])
        second_pdf = SimpleNamespace(is_encrypted=False, pages=[SimpleNamespace(extract_text=lambda **kwargs: TICKET_TEXT.replace('1234567890', '9876543210'))])
        def uploads():
            return [SimpleUploadedFile('first.pdf', b'%PDF-first'), SimpleUploadedFile('second.pdf', b'%PDF-second')]
        with patch('pypdf.PdfReader', side_effect=[fake_pdf, second_pdf]):
            response = self.client.post(self.preview_url, {'ticket': uploads()})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual([ticket['pnr'] for ticket in data['tickets']], ['1234567890', '9876543210'])
        self.assertEqual([ticket['source_file'] for ticket in data['tickets']], ['first.pdf', 'second.pdf'])
        self.assertEqual(len(data['groups']), 1)
        with patch('pypdf.PdfReader', side_effect=[fake_pdf, fake_pdf]):
            response = self.client.post(self.preview_url, {'ticket': uploads()})
        self.assertEqual(response.status_code, 400)
        self.assertIn('appears more than once', response.json()['error'])

    def test_multiple_pdfs_report_the_invalid_file(self):
        fake_pdf = SimpleNamespace(is_encrypted=False, pages=[SimpleNamespace(extract_text=lambda **kwargs: TICKET_TEXT)])
        with patch('pypdf.PdfReader', return_value=fake_pdf):
            response = self.client.post(self.preview_url, {'ticket': [
                SimpleUploadedFile('good.pdf', b'%PDF-good'), SimpleUploadedFile('bad.pdf', b'not-a-pdf'),
            ]})
        self.assertEqual(response.status_code, 400)
        self.assertIn('bad.pdf', response.json()['error'])

    @patch('yatra_registration.ticket_admin_views.get_train_info', return_value={'success': True, 'data': {'route': [{'stnCode': 'BBB'}, {'stnCode': 'CCC'}]}})
    def test_saved_ticket_pool_link_reopen_and_private_download(self, _train_info):
        fake_pdf = SimpleNamespace(is_encrypted=False, pages=[SimpleNamespace(extract_text=lambda **kwargs: TICKET_TEXT)])
        with patch('pypdf.PdfReader', return_value=fake_pdf):
            response = self.client.post(self.preview_url, {'ticket': SimpleUploadedFile('ticket.pdf', b'%PDF-private-example')})
        self.assertEqual(response.status_code, 200)
        entry = TicketPoolEntry.objects.get(pk=response.json()['pool_entry_id'])
        self.assertEqual(TicketDocument.objects.count(), 1)
        pool_url = reverse('admin:yatra_ticket_pool', args=[self.yatra.pk])
        pool = self.client.get(pool_url).json()['tickets']
        self.assertEqual(pool[0]['unmatched_names'], ['FIRST PERSON', 'SECOND PERSON'])
        self.assertIsNone(pool[0]['journey_id'])
        journey = YatraJourney.objects.create(
            yatra=self.yatra, type='onward', from_location='Boarding (BBB)', to_location='Destination (CCC)',
            start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30',
        )
        link_url = reverse('admin:yatra_ticket_pool_link', args=[self.yatra.pk])
        linked = self.client.post(link_url, json.dumps({'journey_id': str(journey.pk), 'ticket_ids': [str(entry.pk)]}), content_type='application/json')
        self.assertEqual(linked.status_code, 200)
        allocation = RegistrationJourney.objects.create(registration=self.registration, journey=journey)
        pnr = RailwayPNR.objects.create(journey=journey, pnr=entry.pnr)
        RailwayPNRPassenger.objects.create(pnr_record=pnr, serial_number=1, ticket_name='FIRST PERSON', registration_journey=allocation)
        pool = self.client.get(pool_url).json()['tickets']
        self.assertEqual(pool[0]['unmatched_names'], ['SECOND PERSON'])
        self.assertEqual(pool[0]['assigned_passengers'][0]['name'], 'FIRST PERSON')
        self.assertEqual(pool[0]['assigned_passengers'][0]['serial_number'], 1)
        open_url = reverse('admin:yatra_ticket_pool_open', args=[self.yatra.pk])
        reopened = self.client.post(open_url, json.dumps({'ticket_ids': [str(entry.pk)]}), content_type='application/json').json()['tickets'][0]
        self.assertEqual(reopened['saved_journey_id'], str(journey.pk))
        self.assertEqual(reopened['passengers'][0]['suggested_registration'], str(self.registration.pk))
        self.assertTrue(reopened['passengers'][0]['already_assigned'])
        download_url = reverse('admin:yatra_ticket_document', args=[self.yatra.pk, entry.document_id])
        download = self.client.get(download_url)
        self.assertEqual(b''.join(download.streaming_content), b'%PDF-private-example')
        self.assertIn('no-store', download['Cache-Control'])
        staff = User.objects.create_user('ticket-download-staff', is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.get(download_url).status_code, 403)

    def test_confirmed_journey_is_created_and_duplicates_rejected(self):
        payload = {'type': 'onward', 'from_location': 'Boarding (BBB)', 'to_location': 'Destination (CCC)', 'start_datetime': '2026-11-17T20:30', 'end_datetime': '2026-11-19T00:10', 'train_number': '22589', 'train_name': 'Example Express'}
        result = self.client.post(self.create_url, json.dumps(payload), content_type='application/json')
        self.assertEqual(result.status_code, 200)
        journey = YatraJourney.objects.get(pk=result.json()['id'])
        self.assertEqual(journey.remarks, 'Train 22589: Example Express')
        self.assertEqual(self.client.post(self.create_url, json.dumps(payload), content_type='application/json').status_code, 409)
        self.assertEqual(YatraJourney.objects.count(), 1)

    def test_view_and_edit_journey_preserve_other_fields(self):
        payload = {'type': 'onward', 'from_location': 'Boarding (BBB)', 'to_location': 'Destination (CCC)', 'start_datetime': '2026-11-17T20:30', 'end_datetime': '2026-11-19T00:10', 'train_number': '22589', 'train_name': 'Example Express'}
        created = self.client.post(self.create_url, json.dumps(payload), content_type='application/json')
        journey = YatraJourney.objects.get(pk=created.json()['id'])
        url = reverse('admin:yatra_ticket_journey_detail', args=[self.yatra.pk, journey.pk])
        self.assertEqual(self.client.get(url).json()['from_location'], 'Boarding (BBB)')
        payload['to_location'] = 'New destination (DDD)'
        response = self.client.post(url, json.dumps(payload), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        journey.refresh_from_db()
        self.assertEqual(journey.to_location, 'New destination (DDD)')
        self.assertEqual(journey.remarks, 'Train 22589: Example Express')

    def test_delete_journey_requires_matching_impact_and_deletes_linked_records(self):
        journey = YatraJourney.objects.create(
            yatra=self.yatra, type='onward', from_location='Lonavala', to_location='Bhubaneswar',
            start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30',
        )
        allocation = RegistrationJourney.objects.create(registration=self.registration, journey=journey)
        pnr = RailwayPNR.objects.create(journey=journey, pnr='7004271503')
        passenger = RailwayPNRPassenger.objects.create(pnr_record=pnr, serial_number=1, ticket_name='First Person', registration_journey=allocation)
        detail = reverse('admin:yatra_ticket_journey_detail', args=[self.yatra.pk, journey.pk])
        url = reverse('admin:yatra_ticket_journey_delete', args=[self.yatra.pk, journey.pk])
        impact = self.client.get(detail).json()['impact']
        self.assertEqual(impact, {'allocations': 1, 'pnrs': 1, 'passengers': 1})
        stale = {**impact, 'passengers': 0}
        self.assertEqual(self.client.post(url, json.dumps({'impact': stale}), content_type='application/json').status_code, 409)
        self.assertTrue(YatraJourney.objects.filter(pk=journey.pk).exists())
        response = self.client.post(url, json.dumps({'impact': impact}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(YatraJourney.objects.filter(pk=journey.pk).exists())
        self.assertFalse(RegistrationJourney.objects.filter(pk=allocation.pk).exists())
        self.assertFalse(RailwayPNR.objects.filter(pk=pnr.pk).exists())
        self.assertFalse(RailwayPNRPassenger.objects.filter(pk=passenger.pk).exists())
        self.assertTrue(YatraRegistration.objects.filter(pk=self.registration.pk).exists())

    def test_delete_journey_requires_permission_and_same_yatra(self):
        journey = YatraJourney.objects.create(
            yatra=self.yatra, type='onward', from_location='Lonavala', to_location='Bhubaneswar',
            start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30',
        )
        other_yatra = Yatra.objects.create(title='Other', description='Test', location='Test', capacity=5, start_date=date(2026, 11, 1), end_date=date(2026, 11, 30))
        impact = {'allocations': 0, 'pnrs': 0, 'passengers': 0}
        foreign_url = reverse('admin:yatra_ticket_journey_delete', args=[other_yatra.pk, journey.pk])
        self.assertEqual(self.client.post(foreign_url, json.dumps({'impact': impact}), content_type='application/json').status_code, 404)
        staff = User.objects.create_user('limited-ticket-staff', is_staff=True)
        from django.contrib.auth.models import Permission
        staff.user_permissions.add(Permission.objects.get(codename='change_yatraregistration'))
        self.client.force_login(staff)
        url = reverse('admin:yatra_ticket_journey_delete', args=[self.yatra.pk, journey.pk])
        self.assertEqual(self.client.post(url, json.dumps({'impact': impact}), content_type='application/json').status_code, 403)
        self.assertTrue(YatraJourney.objects.filter(pk=journey.pk).exists())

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

    def test_split_tickets_are_both_saved_and_displayed_for_one_registration(self):
        journey = YatraJourney.objects.create(
            yatra=self.yatra, type='onward', from_location='Lonavala', to_location='Bhubaneswar',
            start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30',
        )
        tickets = []
        for pnr, origin, destination, seat in (
            ('7004271503', 'Lonavala', 'Secunderabad', 'S5/78/UPPER'),
            ('7004272298', 'Secunderabad', 'Bhubaneswar', 'S5/66/MIDDLE'),
        ):
            tickets.append({
                'journey_id': str(journey.pk), 'pnr': pnr,
                'from_location': origin, 'to_location': destination,
                'passengers': [{'serial_number': 1, 'name': 'First Person',
                                'status': f'CNF/{seat}', 'seat': seat,
                                'registration': str(self.registration.pk)}],
            })
        url = reverse('admin:yatra_registration_bulk_edit', args=[self.yatra.pk])
        response = self.client.post(url, {
            'selected_regs': [str(self.registration.pk)],
            f'new_journey_id_{self.registration.pk}_test': str(journey.pk),
            f'new_veh_{self.registration.pk}_test': tickets[0]['pnr'],
            f'new_seat_{self.registration.pk}_test': tickets[0]['passengers'][0]['seat'],
            'ticket_payload': json.dumps(tickets),
        })
        self.assertEqual(response.status_code, 302)
        allocation = RegistrationJourney.objects.get(registration=self.registration, journey=journey)
        self.assertEqual(RailwayPNR.objects.filter(journey=journey).count(), 2)
        self.assertEqual(
            set(RailwayPNRPassenger.objects.filter(registration_journey=allocation).values_list('pnr_record__pnr', flat=True)),
            {'7004271503', '7004272298'},
        )
        page = self.client.get(url)
        self.assertContains(page, '7004271503')
        self.assertContains(page, '7004272298')

    def test_remove_one_ticket_assignment_preserves_journey_and_other_passengers(self):
        journey = YatraJourney.objects.create(
            yatra=self.yatra, type='onward', from_location='Lonavala', to_location='Bhubaneswar',
            start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30',
        )
        allocation = RegistrationJourney.objects.create(registration=self.registration, journey=journey)
        pnr = RailwayPNR.objects.create(journey=journey, pnr='7004271503')
        passenger = RailwayPNRPassenger.objects.create(pnr_record=pnr, serial_number=1, ticket_name='First Person', registration_journey=allocation)
        other = RailwayPNRPassenger.objects.create(pnr_record=pnr, serial_number=2, ticket_name='Other Person')
        url = reverse('admin:yatra_registration_bulk_edit', args=[self.yatra.pk])
        response = self.client.post(url, {
            'selected_regs': [str(self.registration.pk)],
            f'keep_journey_{self.registration.pk}_{allocation.pk}': '1',
            'removed_ticket_passengers': json.dumps([str(passenger.pk)]),
        })
        self.assertEqual(response.status_code, 302)
        passenger.refresh_from_db()
        self.assertIsNone(passenger.registration_journey_id)
        self.assertTrue(RegistrationJourney.objects.filter(pk=allocation.pk).exists())
        self.assertTrue(RailwayPNRPassenger.objects.filter(pk=other.pk).exists())
        self.assertTrue(RailwayPNR.objects.filter(pk=pnr.pk).exists())

    def test_review_can_explicitly_unassign_passenger_without_removing_journey(self):
        journey = YatraJourney.objects.create(
            yatra=self.yatra, type='onward', from_location='Lonavala', to_location='Bhubaneswar',
            start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30',
        )
        allocation = RegistrationJourney.objects.create(registration=self.registration, journey=journey)
        pnr = RailwayPNR.objects.create(journey=journey, pnr='7004271503')
        passenger = RailwayPNRPassenger.objects.create(pnr_record=pnr, serial_number=1, ticket_name='First Person', registration_journey=allocation)
        ticket = {'journey_id': str(journey.pk), 'pnr': pnr.pnr, 'passengers': [
            {'serial_number': 1, 'name': 'First Person', 'explicit_unassign': True, 'assigned_registration': str(self.registration.pk)},
        ]}
        response = self.client.post(reverse('admin:yatra_registration_bulk_edit', args=[self.yatra.pk]), {
            'selected_regs': [str(self.registration.pk)],
            f'keep_journey_{self.registration.pk}_{allocation.pk}': '1',
            'ticket_payload': json.dumps([ticket]),
        })
        self.assertEqual(response.status_code, 302)
        passenger.refresh_from_db()
        self.assertIsNone(passenger.registration_journey_id)
        self.assertTrue(RegistrationJourney.objects.filter(pk=allocation.pk).exists())

    def test_remove_journey_unassigns_its_ticket_passengers(self):
        journey = YatraJourney.objects.create(
            yatra=self.yatra, type='onward', from_location='Lonavala', to_location='Bhubaneswar',
            start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30',
        )
        allocation = RegistrationJourney.objects.create(registration=self.registration, journey=journey)
        pnr = RailwayPNR.objects.create(journey=journey, pnr='7004271503')
        passenger = RailwayPNRPassenger.objects.create(pnr_record=pnr, serial_number=1, ticket_name='First Person', registration_journey=allocation)
        url = reverse('admin:yatra_registration_bulk_edit', args=[self.yatra.pk])
        self.assertEqual(self.client.post(url, {'selected_regs': [str(self.registration.pk)]}).status_code, 302)
        passenger.refresh_from_db()
        self.assertIsNone(passenger.registration_journey_id)
        self.assertFalse(RegistrationJourney.objects.filter(pk=allocation.pk).exists())
        self.assertTrue(RailwayPNR.objects.filter(pk=pnr.pk).exists())
