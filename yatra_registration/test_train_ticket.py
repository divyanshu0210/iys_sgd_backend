import json
from datetime import date, datetime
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
from yatra.models import Yatra, YatraJourney, YatraAccommodation, YatraCustomField, YatraCustomFieldValue
from yatra_registration.models import YatraRegistration, RegistrationJourney, RegistrationAccommodation, RegistrationCustomFieldValue, RailwayPNR, RailwayPNRPassenger, TicketDocument, TicketPoolEntry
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
    def test_route_coverage_matches_name_only_station_labels(self):
        from yatra_registration.ticket_admin_views import _route_station_position
        route = [
            {'stnCode': 'PUNE', 'stnName': 'PUNE JN'},
            {'stnCode': 'BBS', 'stnName': 'BHUBANESWAR'},
        ]
        self.assertEqual(_route_station_position('PUNE JN', route), 0)
        self.assertEqual(_route_station_position('BHUBANESWAR', route), 1)

    def test_route_name_matching_does_not_conflate_station_codes(self):
        from yatra_registration.ticket_admin_views import _route_station_position
        route = [
            {'stnCode': 'BBS', 'stnName': 'BHUBANESWAR'},
            {'stnCode': 'BBSN', 'stnName': 'BHUBANESWAR NEW JN'},
        ]
        self.assertEqual(_route_station_position('BHUBANESWAR (BBS)', route), 0)
        self.assertEqual(_route_station_position('BHUBANESWAR NEW JN (BBSN)', route), 1)

    def test_ticket_journey_warnings_check_train_route_and_run_date(self):
        from yatra_registration.ticket_admin_views import _ticket_journey_warnings
        journey = SimpleNamespace(mode_of_travel='Train', train_number='11019', from_location='Lonavala (LNL)', to_location='Bhubaneswar (BBS)', start_datetime=datetime(2027, 1, 22, 16, 30))
        route = [{'stnCode': 'START', 'day': '1'}, {'stnCode': 'LNL', 'day': '1'}, {'stnCode': 'SC', 'day': '2'}, {'stnCode': 'BBS', 'day': '2'}, {'stnCode': 'END', 'day': '2'}]
        ticket = {'train_number': '11019', 'from_location': 'Secunderabad (SC)', 'to_location': 'Bhubaneswar (BBS)', 'journey_date': '2027-01-23'}
        self.assertEqual(_ticket_journey_warnings(journey, ticket, route), [])
        self.assertTrue(_ticket_journey_warnings(journey, {**ticket, 'train_number': '12345'}, route))
        self.assertTrue(_ticket_journey_warnings(journey, {**ticket, 'from_location': 'Bhubaneswar (BBS)', 'to_location': 'End (END)'}, route))
        self.assertTrue(_ticket_journey_warnings(journey, {**ticket, 'journey_date': '2027-01-24'}, route))
        self.assertTrue(_ticket_journey_warnings(journey, {'train_number': '11019', 'from_location': 'Start (START)', 'to_location': 'Lonavala (LNL)', 'journey_date': '2027-01-22'}, route))
        self.assertTrue(_ticket_journey_warnings(journey, ticket, None))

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

    @patch('yatra_registration.ticket_admin_views.get_train_info')
    def test_link_ticket_requires_explicit_confirmation_for_mismatch(self, train_info):
        train_info.return_value = {'data': {'route': [{'stnCode': 'LNL', 'day': '1'}, {'stnCode': 'SC', 'day': '2'}, {'stnCode': 'BBS', 'day': '2'}]}}
        journey = YatraJourney.objects.create(yatra=self.yatra, type='onward', from_location='Lonavala (LNL)', to_location='Bhubaneswar (BBS)', start_datetime='2027-01-22T16:30:00+05:30', end_datetime='2027-01-23T23:30:00+05:30', mode_of_travel='Train', train_number='11019')
        document = TicketDocument.objects.create(yatra=self.yatra, filename='ticket.pdf', sha256='c' * 64, pdf_file=SimpleUploadedFile('ticket.pdf', b'%PDF-example'))
        data = {'train_number': '99999', 'from_location': 'Lonavala (LNL)', 'to_location': 'Secunderabad (SC)', 'journey_date': '2027-01-22'}
        entry = TicketPoolEntry.objects.create(yatra=self.yatra, document=document, pnr='1234567890', ticket_data=data)
        url = reverse('admin:yatra_ticket_pool_link', args=[self.yatra.pk])
        payload = {'journey_id': str(journey.pk), 'ticket_ids': [str(entry.pk)]}
        result = self.client.post(url, json.dumps(payload), content_type='application/json')
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()['warnings'][0]['id'], str(entry.pk))
        entry.refresh_from_db()
        self.assertIsNone(entry.journey_id)
        payload['approved_mismatches'] = [str(entry.pk)]
        result = self.client.post(url, json.dumps(payload), content_type='application/json')
        self.assertEqual(result.status_code, 200)
        entry.refresh_from_db()
        self.assertEqual(entry.journey_id, journey.pk)

    def test_upload_and_link_reject_non_train_journeys(self):
        journey = YatraJourney.objects.create(yatra=self.yatra, type='onward', from_location='Pune', to_location='BBS', start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30', mode_of_travel='Bus')
        document = TicketDocument.objects.create(yatra=self.yatra, filename='ticket.pdf', sha256='d' * 64, pdf_file=SimpleUploadedFile('ticket.pdf', b'%PDF-example'))
        entry = TicketPoolEntry.objects.create(yatra=self.yatra, document=document, pnr='1234567890')
        response = self.client.post(self.preview_url, {'journey_id': str(journey.pk), 'ticket': SimpleUploadedFile('ticket.pdf', b'%PDF-example')})
        self.assertEqual(response.status_code, 400)
        self.assertIn('train journeys', response.json()['error'])
        link_url = reverse('admin:yatra_ticket_pool_link', args=[self.yatra.pk])
        response = self.client.post(link_url, json.dumps({'journey_id': str(journey.pk), 'ticket_ids': [str(entry.pk)], 'approved_mismatches': [str(entry.pk)]}), content_type='application/json')
        self.assertEqual(response.status_code, 400)
        entry.refresh_from_db()
        self.assertIsNone(entry.journey_id)
        self.assertEqual(self.client.post(self.preview_url, {}).status_code, 400)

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

    def test_registration_coverage_includes_manual_journeys_and_accommodation(self):
        journey = YatraJourney.objects.create(
            yatra=self.yatra, type='onward', from_location='Pune', to_location='BBS',
            start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30',
        )
        unused_journey = YatraJourney.objects.create(
            yatra=self.yatra, type='return', from_location='BBS', to_location='Pune',
            start_datetime='2026-11-20T20:30:00+05:30', end_datetime='2026-11-21T00:10:00+05:30',
        )
        accommodation = YatraAccommodation.objects.create(
            yatra=self.yatra, place_name='Guest House',
            checkin_datetime='2026-11-17T12:00:00+05:30', checkout_datetime='2026-11-20T12:00:00+05:30',
        )
        RegistrationJourney.objects.create(registration=self.registration, journey=journey)
        RegistrationAccommodation.objects.create(registration=self.registration, accommodation=accommodation)
        field = YatraCustomField.objects.create(yatra=self.yatra, field_name='Mentor')
        value = YatraCustomFieldValue.objects.create(custom_field=field, value='Group A')
        RegistrationCustomFieldValue.objects.create(registration=self.registration, custom_field=field, custom_field_value=value)
        result = self.client.get(reverse('admin:yatra_ticket_pool', args=[self.yatra.pk])).json()
        registration = next(item for item in result['registrations'] if item['id'] == str(self.registration.pk))
        self.assertEqual(registration['journeys'], [])  # Allocation alone is not a PNR assignment.
        self.assertEqual(len(registration['allocated_journeys']), 1)
        self.assertEqual(registration['accommodations'], ['Guest House'])
        groups = {item['id']: item for item in result['journey_coverage']}
        self.assertEqual([item['id'] for item in groups[str(journey.pk)]['registrations']], [str(self.registration.pk)])
        self.assertEqual(groups[str(unused_journey.pk)]['registrations'], [])
        self.assertEqual(result['accommodation_coverage'][0]['registrations'][0]['id'], str(self.registration.pk))
        custom = result['custom_field_coverage'][0]
        self.assertEqual((custom['label'], custom['assigned']), ('Mentor', 1))
        self.assertEqual([(item['label'], item['count']) for item in custom['values']], [('Group A', 1)])

    def test_sidebar_management_creates_edits_and_deletes_with_impact_checks(self):
        for kind, fields in [
            ('journey', {'type': 'onward', 'from_location': 'Pune', 'to_location': 'BBS', 'start_datetime': '2026-11-17T20:30', 'end_datetime': '2026-11-19T00:10', 'mode_of_travel': 'Bus', 'remarks': 'Example'}),
            ('accommodation', {'place_name': 'Guest House', 'address': 'Example', 'checkin_datetime': '2026-11-17T12:00', 'checkout_datetime': '2026-11-20T12:00', 'contact_person': 'Manager', 'contact_number': '123', 'notes': 'Example'}),
        ]:
            url = reverse('admin:yatra_manage_items', args=[self.yatra.pk, kind])
            created = self.client.post(url, json.dumps({'action': 'save', 'fields': fields}), content_type='application/json')
            self.assertEqual(created.status_code, 200, created.content)
            item_id = created.json()['id']
            item = self.client.get(url).json()['items'][0]
            self.assertEqual(item['id'], item_id)
            self.assertEqual(item['fields'], {**fields, 'train_number': ''} if kind == 'journey' else fields)
            fields = {**fields, 'notes' if kind == 'accommodation' else 'remarks': 'Updated'}
            self.assertEqual(self.client.post(url, json.dumps({'action': 'save', 'id': item_id, 'fields': fields}), content_type='application/json').status_code, 200)
            obj = (YatraJourney if kind == 'journey' else YatraAccommodation).objects.get(pk=item_id)
            if kind == 'journey':
                RegistrationJourney.objects.create(registration=self.registration, journey=obj)
            else:
                RegistrationAccommodation.objects.create(registration=self.registration, accommodation=obj)
            stale = self.client.post(url, json.dumps({'action': 'delete', 'id': item_id, 'impact': item['impact']}), content_type='application/json')
            self.assertEqual(stale.status_code, 409)
            impact = self.client.get(url).json()['items'][0]['impact']
            self.assertEqual(impact['allocations'], 1)
            self.assertEqual(self.client.post(url, json.dumps({'action': 'delete', 'id': item_id, 'impact': impact}), content_type='application/json').status_code, 200)
            self.assertFalse((YatraJourney if kind == 'journey' else YatraAccommodation).objects.filter(pk=item_id).exists())

    def test_bulk_save_managed_removals_check_state_and_remove_linked_data(self):
        journey = YatraJourney.objects.create(yatra=self.yatra, type='onward', from_location='Pune', to_location='BBS', start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30')
        accommodation = YatraAccommodation.objects.create(yatra=self.yatra, place_name='Guest House', checkin_datetime='2026-11-17T12:00:00+05:30', checkout_datetime='2026-11-20T12:00:00+05:30')
        field = YatraCustomField.objects.create(yatra=self.yatra, field_name='Group')
        value = YatraCustomFieldValue.objects.create(custom_field=field, value='A')
        RegistrationJourney.objects.create(registration=self.registration, journey=journey)
        RegistrationAccommodation.objects.create(registration=self.registration, accommodation=accommodation)
        RegistrationCustomFieldValue.objects.create(registration=self.registration, custom_field=field, custom_field_value=value)
        document = TicketDocument.objects.create(yatra=self.yatra, filename='ticket.pdf', sha256='d' * 64, pdf_file=SimpleUploadedFile('ticket.pdf', b'%PDF-example'))
        ticket = TicketPoolEntry.objects.create(yatra=self.yatra, document=document, journey=journey, pnr='1234567890')
        deletions = []
        for kind in ('journey', 'accommodation', 'customfield'):
            item = self.client.get(reverse('admin:yatra_manage_items', args=[self.yatra.pk, kind])).json()['items'][0]
            self.assertIn(str(self.registration.pk), item['affected_registration_ids'])
            deletions.append({'kind': kind, 'id': item['id'], 'impact': item['impact'], 'removal_state': item['removal_state']})
        url = reverse('admin:yatra_registration_bulk_edit', args=[self.yatra.pk])
        stale = [{**item} for item in deletions]
        stale[0]['removal_state'] = {**stale[0]['removal_state'], 'tickets': []}
        self.client.post(url, {'deleted_managed': json.dumps(stale)})
        self.assertTrue(YatraJourney.objects.filter(pk=journey.pk).exists())
        self.assertTrue(YatraAccommodation.objects.filter(pk=accommodation.pk).exists())
        self.assertTrue(YatraCustomField.objects.filter(pk=field.pk).exists())
        response = self.client.post(url, {'deleted_managed': json.dumps(deletions)})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(YatraJourney.objects.filter(pk=journey.pk).exists())
        self.assertFalse(YatraAccommodation.objects.filter(pk=accommodation.pk).exists())
        self.assertFalse(YatraCustomField.objects.filter(pk=field.pk).exists())
        self.assertFalse(TicketPoolEntry.objects.filter(pk=ticket.pk).exists())
        self.assertTrue(TicketDocument.objects.filter(pk=document.pk).exists())

    def test_sidebar_management_requires_model_permissions(self):
        staff = User.objects.create_user('limited-manager', is_staff=True)
        from django.contrib.auth.models import Permission
        staff.user_permissions.add(Permission.objects.get(codename='change_yatraregistration'))
        self.client.force_login(staff)
        for kind in ('journey', 'accommodation', 'customfield', 'customvalue'):
            url = reverse('admin:yatra_manage_items', args=[self.yatra.pk, kind])
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertEqual(self.client.post(url, json.dumps({'action': 'save', 'fields': {}}), content_type='application/json').status_code, 403)

    def test_custom_fields_and_values_preserve_assignments_and_check_delete_impact(self):
        field_url = reverse('admin:yatra_manage_items', args=[self.yatra.pk, 'customfield'])
        value_url = reverse('admin:yatra_manage_items', args=[self.yatra.pk, 'customvalue'])
        field_data = {'field_name': 'Group', 'field_type': 'choice', 'is_multiple': False, 'order': 0}
        result = self.client.post(field_url, json.dumps({'action': 'save', 'fields': field_data}), content_type='application/json')
        self.assertEqual(result.status_code, 200, result.content)
        field = YatraCustomField.objects.get(pk=result.json()['id'])
        value_data = {'custom_field': str(field.pk), 'value': 'Group A'}
        result = self.client.post(value_url, json.dumps({'action': 'save', 'fields': value_data}), content_type='application/json')
        self.assertEqual(result.status_code, 200, result.content)
        value = YatraCustomFieldValue.objects.get(pk=result.json()['id'])
        assignment = RegistrationCustomFieldValue.objects.create(registration=self.registration, custom_field=field, custom_field_value=value)
        value_data['value'] = 'Group B'
        self.assertEqual(self.client.post(value_url, json.dumps({'action': 'save', 'id': str(value.pk), 'fields': value_data}), content_type='application/json').status_code, 200)
        value.refresh_from_db()
        self.assertEqual(value.value, 'Group B')
        self.assertTrue(RegistrationCustomFieldValue.objects.filter(pk=assignment.pk, custom_field_value=value).exists())
        another = YatraCustomField.objects.create(yatra=self.yatra, field_name='Other')
        moved = self.client.post(value_url, json.dumps({'action': 'save', 'id': str(value.pk), 'fields': {'custom_field': str(another.pk), 'value': 'Group B'}}), content_type='application/json')
        self.assertEqual(moved.status_code, 400)
        impact = next(item['impact'] for item in self.client.get(field_url).json()['items'] if item['id'] == str(field.pk))
        self.assertEqual(impact, {'values': 1, 'assignments': 1})
        stale = self.client.post(field_url, json.dumps({'action': 'delete', 'id': str(field.pk), 'impact': {'values': 1, 'assignments': 0}}), content_type='application/json')
        self.assertEqual(stale.status_code, 409)
        self.assertTrue(RegistrationCustomFieldValue.objects.filter(pk=assignment.pk).exists())
        self.assertEqual(self.client.post(field_url, json.dumps({'action': 'delete', 'id': str(field.pk), 'impact': impact}), content_type='application/json').status_code, 200)
        self.assertFalse(RegistrationCustomFieldValue.objects.filter(pk=assignment.pk).exists())

    def test_create_and_edit_custom_field_with_values_together(self):
        url = reverse('admin:yatra_manage_items', args=[self.yatra.pk, 'customfield'])
        fields = {'field_name': 'Group', 'field_type': 'choice', 'is_multiple': False, 'order': 0}
        response = self.client.post(url, json.dumps({'action': 'save', 'fields': fields, 'new_values': ['Group A', 'Group B']}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        field = YatraCustomField.objects.get(pk=response.json()['id'])
        self.assertEqual(set(field.values.values_list('value', flat=True)), {'Group A', 'Group B'})
        response = self.client.post(url, json.dumps({'action': 'save', 'id': str(field.pk), 'fields': fields, 'new_values': ['Group C']}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(field.values.values_list('value', flat=True)), {'Group A', 'Group B', 'Group C'})
        response = self.client.post(url, json.dumps({'action': 'save', 'fields': {**fields, 'field_name': 'Invalid'}, 'new_values': ['']}), content_type='application/json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(YatraCustomField.objects.filter(yatra=self.yatra, field_name='Invalid').exists())

    def test_creating_field_with_values_requires_value_permission(self):
        from django.contrib.auth.models import Permission
        staff = User.objects.create_user('limited-field-creator', is_staff=True)
        staff.user_permissions.add(*Permission.objects.filter(codename__in=['change_yatraregistration', 'add_yatracustomfield']))
        self.client.force_login(staff)
        url = reverse('admin:yatra_manage_items', args=[self.yatra.pk, 'customfield'])
        fields = {'field_name': 'Group', 'field_type': 'choice', 'is_multiple': False, 'order': 0}
        response = self.client.post(url, json.dumps({'action': 'save', 'fields': fields, 'new_values': ['A']}), content_type='application/json')
        self.assertEqual(response.status_code, 403)
        self.assertFalse(YatraCustomField.objects.filter(yatra=self.yatra, field_name='Group').exists())

    def test_delete_saved_ticket_preserves_shared_document_and_removes_assignment(self):
        journey = YatraJourney.objects.create(
            yatra=self.yatra, type='onward', from_location='Pune', to_location='BBS',
            start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30',
        )
        document = TicketDocument.objects.create(
            yatra=self.yatra, filename='tickets.pdf', sha256='a' * 64,
            pdf_file=SimpleUploadedFile('tickets.pdf', b'%PDF-example'),
        )
        entry = TicketPoolEntry.objects.create(yatra=self.yatra, document=document, journey=journey, pnr='1234567890')
        other = TicketPoolEntry.objects.create(yatra=self.yatra, document=document, journey=journey, pnr='1234567891')
        allocation = RegistrationJourney.objects.create(registration=self.registration, journey=journey, vehicle_number='1234567890', seat_number='S1/2')
        pnr = RailwayPNR.objects.create(journey=journey, pnr=entry.pnr)
        passenger = RailwayPNRPassenger.objects.create(pnr_record=pnr, serial_number=1, ticket_name='First Person', registration_journey=allocation)
        url = reverse('admin:yatra_ticket_pool_delete', args=[self.yatra.pk, entry.pk])
        impact = self.client.get(url).json()['impact']
        self.assertEqual(impact, {'passenger_assignments': 1, 'passenger_ids': [f'{passenger.pk}:{allocation.pk}']})
        other_yatra = Yatra.objects.create(title='Other', description='Test', location='Test', capacity=5, start_date=date(2026, 11, 1), end_date=date(2026, 11, 30))
        self.assertEqual(self.client.post(reverse('admin:yatra_ticket_pool_delete', args=[other_yatra.pk, entry.pk])).status_code, 404)
        staff = User.objects.create_user('ticket-delete-staff', is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.post(url).status_code, 403)
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(url, json.dumps({'impact': impact}), content_type='application/json').status_code, 200)
        self.assertFalse(TicketPoolEntry.objects.filter(pk=entry.pk).exists())
        self.assertTrue(TicketPoolEntry.objects.filter(pk=other.pk).exists())
        self.assertTrue(TicketDocument.objects.filter(pk=document.pk).exists())
        self.assertTrue(document.pdf_file.storage.exists(document.pdf_file.name))
        allocation.refresh_from_db()
        self.assertIsNone(allocation.vehicle_number)
        self.assertIsNone(allocation.seat_number)
        self.assertIsNone(RailwayPNRPassenger.objects.get(pk=passenger.pk).registration_journey_id)

    def test_delete_ticket_preserves_journey_and_other_ticket_segments(self):
        journey = YatraJourney.objects.create(
            yatra=self.yatra, type='onward', from_location='Pune', to_location='BBS',
            start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30',
        )
        document = TicketDocument.objects.create(yatra=self.yatra, filename='tickets.pdf', sha256='b' * 64, pdf_file=SimpleUploadedFile('tickets.pdf', b'%PDF-example'))
        entry = TicketPoolEntry.objects.create(yatra=self.yatra, document=document, journey=journey, pnr='1234567890')
        allocation = RegistrationJourney.objects.create(registration=self.registration, journey=journey)
        pnr = RailwayPNR.objects.create(journey=journey, pnr=entry.pnr)
        other_pnr = RailwayPNR.objects.create(journey=journey, pnr='1234567891')
        first = RailwayPNRPassenger.objects.create(pnr_record=pnr, serial_number=1, ticket_name='First', registration_journey=allocation)
        other = RailwayPNRPassenger.objects.create(pnr_record=other_pnr, serial_number=1, ticket_name='First', registration_journey=allocation)
        url = reverse('admin:yatra_ticket_pool_delete', args=[self.yatra.pk, entry.pk])
        impact = self.client.get(url).json()['impact']
        self.assertEqual(impact, {'passenger_assignments': 1, 'passenger_ids': [f'{first.pk}:{allocation.pk}']})
        stale = self.client.post(url, json.dumps({'impact': {'passenger_assignments': 0, 'passenger_ids': []}}), content_type='application/json')
        self.assertEqual(stale.status_code, 409)
        self.assertTrue(TicketPoolEntry.objects.filter(pk=entry.pk).exists())
        result = self.client.post(url, json.dumps({'impact': impact}), content_type='application/json')
        self.assertEqual(result.status_code, 200)
        self.assertTrue(RegistrationJourney.objects.filter(pk=allocation.pk).exists())
        self.assertTrue(YatraJourney.objects.filter(pk=journey.pk).exists())
        self.assertIsNone(RailwayPNRPassenger.objects.get(pk=first.pk).registration_journey_id)
        self.assertEqual(RailwayPNRPassenger.objects.get(pk=other.pk).registration_journey_id, allocation.pk)
        self.assertTrue(TicketDocument.objects.filter(pk=document.pk).exists())

    def test_preview_matches_only_unique_exact_names_and_does_not_write(self):
        journey = YatraJourney.objects.create(yatra=self.yatra, type='onward', from_location='Boarding (BBB)', to_location='Destination (CCC)', start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30', mode_of_travel='Train')
        fake_pdf = SimpleNamespace(is_encrypted=False, pages=[SimpleNamespace(extract_text=lambda **kwargs: TICKET_TEXT)])
        with patch('pypdf.PdfReader', return_value=fake_pdf):
            result = self.client.post(self.preview_url, {'journey_id': str(journey.pk), 'ticket': SimpleUploadedFile('ticket.pdf', b'%PDF-example', content_type='application/pdf')})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()['passengers'][0]['suggested_registration'], str(self.registration.pk))
        self.assertIsNone(result.json()['passengers'][1]['suggested_registration'])
        self.assertEqual(YatraJourney.objects.count(), 1)

        other_user = User.objects.create_user('same-ticket-name')
        other, _ = Profile.objects.get_or_create(user=other_user)
        other.first_name, other.last_name = 'First', 'Person'
        other.save()
        YatraRegistration.objects.create(yatra=self.yatra, registered_for=other, registered_by=other, status='partial')
        with patch('pypdf.PdfReader', return_value=fake_pdf):
            result = self.client.post(self.preview_url, {'journey_id': str(journey.pk), 'ticket': SimpleUploadedFile('ticket.pdf', b'%PDF-example', content_type='application/pdf')})
        self.assertIsNone(result.json()['passengers'][0]['suggested_registration'])

    @patch('yatra_registration.ticket_admin_views.get_train_info', return_value={'success': True, 'data': {'route': [{'stnCode': 'BBB'}, {'stnCode': 'CCC'}]}})
    def test_multiple_pdfs_are_combined_and_duplicates_rejected(self, _train_info):
        journey = YatraJourney.objects.create(yatra=self.yatra, type='onward', from_location='Boarding (BBB)', to_location='Destination (CCC)', start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30', mode_of_travel='Train')
        fake_pdf = SimpleNamespace(is_encrypted=False, pages=[SimpleNamespace(extract_text=lambda **kwargs: TICKET_TEXT)])
        second_pdf = SimpleNamespace(is_encrypted=False, pages=[SimpleNamespace(extract_text=lambda **kwargs: TICKET_TEXT.replace('1234567890', '9876543210'))])
        def uploads():
            return [SimpleUploadedFile('first.pdf', b'%PDF-first'), SimpleUploadedFile('second.pdf', b'%PDF-second')]
        with patch('pypdf.PdfReader', side_effect=[fake_pdf, second_pdf]):
            response = self.client.post(self.preview_url, {'journey_id': str(journey.pk), 'ticket': uploads()})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual([ticket['pnr'] for ticket in data['tickets']], ['1234567890', '9876543210'])
        self.assertEqual([ticket['source_file'] for ticket in data['tickets']], ['first.pdf', 'second.pdf'])
        self.assertEqual(len(data['groups']), 1)
        with patch('pypdf.PdfReader', side_effect=[fake_pdf, fake_pdf]):
            response = self.client.post(self.preview_url, {'journey_id': str(journey.pk), 'ticket': uploads()})
        self.assertEqual(response.status_code, 400)
        self.assertIn('appears more than once', response.json()['error'])

    def test_multiple_pdfs_report_the_invalid_file(self):
        journey = YatraJourney.objects.create(yatra=self.yatra, type='onward', from_location='Boarding (BBB)', to_location='Destination (CCC)', start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30', mode_of_travel='Train')
        fake_pdf = SimpleNamespace(is_encrypted=False, pages=[SimpleNamespace(extract_text=lambda **kwargs: TICKET_TEXT)])
        with patch('pypdf.PdfReader', return_value=fake_pdf):
            response = self.client.post(self.preview_url, {'journey_id': str(journey.pk), 'ticket': [
                SimpleUploadedFile('good.pdf', b'%PDF-good'), SimpleUploadedFile('bad.pdf', b'not-a-pdf'),
            ]})
        self.assertEqual(response.status_code, 400)
        self.assertIn('bad.pdf', response.json()['error'])

    @patch('yatra_registration.ticket_admin_views.get_train_info', return_value={'success': True, 'data': {'route': [{'stnCode': 'BBB'}, {'stnCode': 'CCC'}]}})
    def test_saved_ticket_pool_link_reopen_and_private_download(self, _train_info):
        journey = YatraJourney.objects.create(yatra=self.yatra, type='onward', from_location='Boarding (BBB)', to_location='Destination (CCC)', start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30', mode_of_travel='Train')
        fake_pdf = SimpleNamespace(is_encrypted=False, pages=[SimpleNamespace(extract_text=lambda **kwargs: TICKET_TEXT)])
        with patch('pypdf.PdfReader', return_value=fake_pdf):
            response = self.client.post(self.preview_url, {'journey_id': str(journey.pk), 'ticket': SimpleUploadedFile('ticket.pdf', b'%PDF-private-example')})
        self.assertEqual(response.status_code, 200)
        entry = TicketPoolEntry.objects.get(pk=response.json()['pool_entry_id'])
        self.assertEqual(TicketDocument.objects.count(), 1)
        pool_url = reverse('admin:yatra_ticket_pool', args=[self.yatra.pk])
        pool = self.client.get(pool_url).json()['tickets']
        self.assertEqual(pool[0]['unmatched_names'], ['FIRST PERSON', 'SECOND PERSON'])
        self.assertEqual(pool[0]['status_counts'], {'confirmed': 1, 'rac': 0, 'waiting': 1, 'unknown': 0})
        self.assertIsNone(pool[0]['journey_id'])
        link_url = reverse('admin:yatra_ticket_pool_link', args=[self.yatra.pk])
        linked = self.client.post(link_url, json.dumps({'journey_id': str(journey.pk), 'ticket_ids': [str(entry.pk)], 'approved_mismatches': [str(entry.pk)]}), content_type='application/json')
        self.assertEqual(linked.status_code, 200)
        allocation = RegistrationJourney.objects.create(registration=self.registration, journey=journey)
        pnr = RailwayPNR.objects.create(journey=journey, pnr=entry.pnr)
        RailwayPNRPassenger.objects.create(pnr_record=pnr, serial_number=1, ticket_name='FIRST PERSON', registration_journey=allocation)
        RailwayPNRPassenger.objects.create(pnr_record=pnr, serial_number=2, ticket_name='SECOND PERSON', current_status='RAC')
        pool_response = self.client.get(pool_url).json()
        pool = pool_response['tickets']
        self.assertEqual(pool[0]['unmatched_names'], ['SECOND PERSON'])
        self.assertEqual(pool[0]['status_counts'], {'confirmed': 1, 'rac': 1, 'waiting': 0, 'unknown': 0})
        self.assertEqual(pool[0]['assigned_passengers'][0]['name'], 'FIRST PERSON')
        self.assertEqual(pool[0]['assigned_passengers'][0]['serial_number'], 1)
        coverage = next(item for item in pool_response['registrations'] if item['id'] == str(self.registration.pk))
        self.assertEqual(coverage['journeys'][0]['pnrs'], [entry.pnr])
        another_pnr = RailwayPNR.objects.create(journey=journey, pnr='1234567891')
        RailwayPNRPassenger.objects.create(pnr_record=another_pnr, serial_number=1, ticket_name='FIRST PERSON', registration_journey=allocation, current_status='RAC')
        pool_response = self.client.get(pool_url).json()
        self.assertEqual(pool_response['partially_confirmed'][str(journey.pk)], 1)
        coverage = next(item for item in pool_response['registrations'] if item['id'] == str(self.registration.pk))
        self.assertEqual(coverage['journeys'][0]['pnrs'], [entry.pnr, another_pnr.pnr])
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
            self.assertRedirects(response, f'{save_url}?saved=1')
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

    def test_bulk_save_removes_only_requested_ticket_without_selected_rows(self):
        journey = YatraJourney.objects.create(
            yatra=self.yatra, type='onward', from_location='Lonavala', to_location='Bhubaneswar',
            start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30',
        )
        document = TicketDocument.objects.create(yatra=self.yatra, filename='tickets.pdf', sha256='c' * 64, pdf_file=SimpleUploadedFile('tickets.pdf', b'%PDF-example'))
        entry = TicketPoolEntry.objects.create(yatra=self.yatra, document=document, journey=journey, pnr='7004271503')
        other_entry = TicketPoolEntry.objects.create(yatra=self.yatra, document=document, journey=journey, pnr='7004272298')
        allocation = RegistrationJourney.objects.create(registration=self.registration, journey=journey, vehicle_number=entry.pnr, seat_number='S1/2')
        pnr = RailwayPNR.objects.create(journey=journey, pnr=entry.pnr)
        other_pnr = RailwayPNR.objects.create(journey=journey, pnr=other_entry.pnr)
        passenger = RailwayPNRPassenger.objects.create(pnr_record=pnr, serial_number=1, ticket_name='First Person', registration_journey=allocation)
        other_passenger = RailwayPNRPassenger.objects.create(pnr_record=other_pnr, serial_number=1, ticket_name='First Person', registration_journey=allocation)
        impact = self.client.get(reverse('admin:yatra_ticket_pool_delete', args=[self.yatra.pk, entry.pk])).json()['impact']
        deletion = {'id': str(entry.pk), 'journey_id': str(journey.pk), 'pnr': entry.pnr, 'impact': impact}
        url = reverse('admin:yatra_registration_bulk_edit', args=[self.yatra.pk])
        stale = dict(deletion, impact={'passenger_assignments': 0, 'passenger_ids': []})
        self.client.post(url, {'deleted_tickets': json.dumps([stale])})
        self.assertTrue(TicketPoolEntry.objects.filter(pk=entry.pk).exists())
        response = self.client.post(url, {'deleted_tickets': json.dumps([deletion])})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(TicketPoolEntry.objects.filter(pk=entry.pk).exists())
        self.assertFalse(RailwayPNR.objects.filter(pk=pnr.pk).exists())
        self.assertFalse(RailwayPNRPassenger.objects.filter(pk=passenger.pk).exists())
        self.assertTrue(TicketPoolEntry.objects.filter(pk=other_entry.pk).exists())
        self.assertTrue(RailwayPNRPassenger.objects.filter(pk=other_passenger.pk, registration_journey=allocation).exists())
        allocation.refresh_from_db()
        self.assertIsNone(allocation.vehicle_number)
        self.assertIsNone(allocation.seat_number)
        self.assertTrue(TicketDocument.objects.filter(pk=document.pk).exists())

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

    def test_reassign_ticket_checks_previous_devotee_and_preserves_both_journeys(self):
        journey = YatraJourney.objects.create(yatra=self.yatra, type='onward', from_location='Lonavala', to_location='Bhubaneswar', start_datetime='2026-11-17T20:30:00+05:30', end_datetime='2026-11-19T00:10:00+05:30')
        other_user = User.objects.create_user('new-ticket-devotee')
        other_profile, _ = Profile.objects.get_or_create(user=other_user)
        other_registration = YatraRegistration.objects.create(yatra=self.yatra, registered_for=other_profile, registered_by=other_profile, status='partial')
        old_allocation = RegistrationJourney.objects.create(registration=self.registration, journey=journey, vehicle_number='7004271503', seat_number='S1/2')
        new_allocation = RegistrationJourney.objects.create(registration=other_registration, journey=journey)
        pnr = RailwayPNR.objects.create(journey=journey, pnr='7004271503')
        passenger = RailwayPNRPassenger.objects.create(pnr_record=pnr, serial_number=1, ticket_name='First Person', registration_journey=old_allocation)
        ticket = {'journey_id': str(journey.pk), 'pnr': pnr.pnr, 'passengers': [{'serial_number': 1, 'name': 'First Person', 'already_assigned': True, 'assigned_registration': str(self.registration.pk), 'registration': str(other_registration.pk)}]}
        url = reverse('admin:yatra_registration_bulk_edit', args=[self.yatra.pk])
        data = {'selected_regs': [str(self.registration.pk), str(other_registration.pk)], f'keep_journey_{self.registration.pk}_{old_allocation.pk}': '1', f'keep_journey_{other_registration.pk}_{new_allocation.pk}': '1', 'ticket_payload': json.dumps([ticket])}
        stale = {**data, 'selected_regs': [str(other_registration.pk)]}
        self.client.post(url, stale)
        passenger.refresh_from_db()
        self.assertEqual(passenger.registration_journey_id, old_allocation.pk)
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        passenger.refresh_from_db()
        self.assertEqual(passenger.registration_journey_id, new_allocation.pk)
        self.assertTrue(RegistrationJourney.objects.filter(pk=old_allocation.pk).exists())
        self.assertTrue(RegistrationJourney.objects.filter(pk=new_allocation.pk).exists())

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
