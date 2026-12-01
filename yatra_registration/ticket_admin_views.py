"""Ticket preview and explicitly confirmed Yatra journey creation."""
import json
import re
import hashlib
import uuid
import logging
from datetime import date, timedelta

from django import forms
from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.db import transaction
from django.http import FileResponse, JsonResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_POST, require_http_methods

from yatra.models import Yatra, YatraJourney, YatraAccommodation, YatraCustomField, YatraCustomFieldValue
from yatra_registration.models import (
    RailwayPNR,
    RailwayPNRPassenger,
    RegistrationJourney,
    RegistrationAccommodation,
    RegistrationCustomFieldValue,
    TicketDocument,
    TicketPoolEntry,
    YatraRegistration,
)
from helpers.railkit import PNR_REFRESH_COOLDOWN, RailKitError, get_train_info, refresh_pnr_record
from yatra_registration.train_ticket import group_ticket_segments, parse_ticket_document

logger = logging.getLogger(__name__)
ADMIN_PNR_REFRESH_COOLDOWN = timedelta(minutes=30)


def _require_registration_change(request):
    if not request.user.has_perm('yatra_registration.change_yatraregistration'):
        raise PermissionDenied


def _normalize_name(value):
    return re.sub(r'\s+', ' ', (value or '').strip()).casefold()


def _station_code(value):
    match = re.search(r'\(([A-Z0-9]{2,6})\)\s*$', str(value or ''), re.I)
    return match.group(1).upper() if match else ''


def _station_name(value):
    """Normalize a station name without conflating distinct station codes."""
    name = re.sub(r'\([^)]*\)', '', str(value or '')).upper()
    name = re.sub(r'\b(?:JUNCTION|JN)\b', '', name)
    return re.sub(r'[^A-Z0-9]+', ' ', name).strip()


def _route_station_position(value, route):
    code = _station_code(value)
    if code:
        for index, stop in enumerate(route):
            stop_code = str(stop.get('stnCode') or stop.get('code') or '').upper()
            if stop_code == code:
                return index

    name = _station_name(value)
    if not name:
        return None
    for index, stop in enumerate(route):
        stop_name = _station_name(stop.get('stnName') or stop.get('name'))
        if stop_name == name:
            return index
    return None


def _ticket_is_fully_confirmed(passengers):
    passengers = passengers or []
    return bool(passengers) and all(
        re.search(
            r'\b(?:CNF|CONFIRMED)\b',
            ' '.join(
                str(passenger.get(field) or '')
                for field in ('status', 'current_status', 'current_details', 'booking_status')
            ),
            re.IGNORECASE,
        )
        for passenger in passengers
    )


def _promote_existing_pnr_from_upload(pnr_record, ticket):
    """Promote an unlocked PNR when a re-upload proves every row is CNF."""
    if pnr_record.status_locked or not _ticket_is_fully_confirmed(ticket.get('passengers')):
        return False
    with transaction.atomic():
        pnr_record = RailwayPNR.objects.select_for_update().get(pk=pnr_record.pk)
        if pnr_record.status_locked:
            return False
        pnr_record.train_number = str(ticket.get('train_number') or pnr_record.train_number or '')
        pnr_record.train_name = str(ticket.get('train_name') or pnr_record.train_name or '')
        pnr_record.from_location = str(ticket.get('from_location') or pnr_record.from_location or '')
        pnr_record.to_location = str(ticket.get('to_location') or pnr_record.to_location or '')
        pnr_record.raw_response = ticket
        pnr_record.status_locked = True
        pnr_record.save(update_fields=[
            'train_number', 'train_name', 'from_location', 'to_location',
            'raw_response', 'status_locked', 'updated_at',
        ])
        for passenger in ticket.get('passengers') or []:
            serial = int(passenger.get('serial_number'))
            row = RailwayPNRPassenger.objects.filter(
                pnr_record=pnr_record, serial_number=serial,
            ).first()
            defaults = {
                'ticket_name': str(passenger.get('name') or ''),
                'booking_status': str(passenger.get('booking_status') or ''),
                'current_status': str(passenger.get('status') or ''),
                'current_details': str(passenger.get('current_details') or passenger.get('status') or ''),
                'berth_number': str(passenger.get('berth_number') or passenger.get('seat') or ''),
                'berth_code': str(passenger.get('berth_code') or ''),
                'raw_data': passenger,
            }
            if row is None:
                RailwayPNRPassenger.objects.create(
                    pnr_record=pnr_record, serial_number=serial, **defaults,
                )
            else:
                for field, value in defaults.items():
                    setattr(row, field, value)
                row.save(update_fields=[*defaults.keys()])
    return True


def _create_or_reconcile_pnr_from_upload(journey, ticket):
    """Persist the parsed PNR immediately when a ticket is read.

    Uploads are source data, so they create the PNR/passenger rows before any
    devotee matching is saved.  A locked PNR remains authoritative.  An
    unlocked PNR also keeps its existing refreshed values, except when the
    new upload proves that every passenger is confirmed; then it is promoted
    and locked.
    """
    pnr = str(ticket.get('pnr') or '').strip()
    if not journey or not re.fullmatch(r'\d{10}', pnr):
        return None
    passengers = ticket.get('passengers') or []
    fully_confirmed = _ticket_is_fully_confirmed(passengers)
    pnr_defaults = {
        'train_number': str(ticket.get('train_number') or ''),
        'train_name': str(ticket.get('train_name') or ''),
        'from_location': str(ticket.get('from_location') or ''),
        'to_location': str(ticket.get('to_location') or ''),
        'journey_date': ticket.get('journey_date') or None,
        'class_code': str(ticket.get('class_code') or ''),
        'quota': str(ticket.get('quota') or ''),
        'chart_status': str(ticket.get('chart_status') or ''),
        'raw_response': ticket,
        'status_locked': fully_confirmed,
    }
    pnr_record = RailwayPNR.objects.select_for_update().filter(
        journey=journey, pnr=pnr,
    ).first()
    existing_pnr = pnr_record is not None
    promote_existing_pnr = bool(
        existing_pnr and not pnr_record.status_locked and fully_confirmed
    )
    if pnr_record is None:
        pnr_record = RailwayPNR.objects.create(
            journey=journey, pnr=pnr, **pnr_defaults,
        )
    elif promote_existing_pnr:
        for field, value in pnr_defaults.items():
            setattr(pnr_record, field, value)
        pnr_record.save(update_fields=[*pnr_defaults.keys(), 'updated_at'])

    for passenger in passengers:
        serial = int(passenger.get('serial_number'))
        passenger_defaults = {
            'ticket_name': str(passenger.get('name') or ''),
            'booking_status': str(passenger.get('booking_status') or ''),
            'booking_details': str(passenger.get('booking_details') or ''),
            'current_status': str(passenger.get('status') or ''),
            'current_details': str(passenger.get('current_details') or passenger.get('status') or ''),
            'coach': str(passenger.get('coach') or ''),
            'berth_number': str(passenger.get('berth_number') or passenger.get('seat') or ''),
            'berth_code': str(passenger.get('berth_code') or ''),
            'raw_data': passenger,
        }
        existing_passenger = RailwayPNRPassenger.objects.filter(
            pnr_record=pnr_record, serial_number=serial,
        ).first()
        if existing_pnr and existing_passenger and not promote_existing_pnr:
            # Do not overwrite data that may have been refreshed from RailKit.
            continue
        if existing_passenger is None:
            RailwayPNRPassenger.objects.create(
                pnr_record=pnr_record,
                serial_number=serial,
                **passenger_defaults,
            )
        else:
            for field, value in passenger_defaults.items():
                setattr(existing_passenger, field, value)
            existing_passenger.save(update_fields=[*passenger_defaults.keys()])
    return pnr_record


def _passenger_status_category(status):
    status = re.sub(r'\s+', '', str(status or '').upper())
    if re.match(r'^(?:CNF|CONFIRMED)(?:\b|/|\d)', status):
        return 'confirmed'
    if re.match(r'^RAC(?:\b|/|\d)', status):
        return 'rac'
    if re.match(r'^(?:[A-Z]*WL|W/L|WAITING)', status):
        return 'waiting'
    return 'unknown'


def _registration_choices(yatra):
    registrations = YatraRegistration.objects.filter(
        yatra=yatra, status__in=['partial', 'paid', 'attended']
    ).select_related('registered_for').order_by('registered_for__first_name', 'registered_for__last_name', 'id')
    choices, names = [], {}
    for reg in registrations:
        profile = reg.registered_for
        regular_name = profile.full_name()
        initiated_name = (profile.initiated_name or '').strip() if profile.is_initiated else ''
        choices.append({'id': str(reg.pk), 'name': regular_name or initiated_name or str(profile.pk), 'member_id': profile.member_id})
        for name in {regular_name, initiated_name} - {''}:
            names.setdefault(_normalize_name(name), set()).add(str(reg.pk))
    return choices, names


def _suggest_registrations(tickets, choices, names):
    for ticket in tickets:
        for passenger in ticket['passengers']:
            matches = names.get(_normalize_name(passenger['name']), set())
            passenger['suggested_registration'] = next(iter(matches)) if len(matches) == 1 else None
        ticket['registrations'] = choices


def _apply_saved_passenger_assignments(entry, ticket, saved_by_ticket=None):
    if not entry.journey_id:
        return
    if saved_by_ticket is None:
        saved = RailwayPNRPassenger.objects.filter(
            pnr_record__journey_id=entry.journey_id, pnr_record__pnr=entry.pnr,
            registration_journey__isnull=False,
        ).select_related('registration_journey')
    else:
        saved = saved_by_ticket.get((entry.journey_id, entry.pnr), [])
    by_serial = {row.serial_number: row for row in saved}
    for passenger in ticket['passengers']:
        actual = by_serial.get(passenger.get('serial_number'))
        if actual:
            registration_id = str(actual.registration_journey.registration_id)
            passenger['suggested_registration'] = registration_id
            passenger['already_assigned'] = True
            passenger['assigned_registration'] = registration_id


@require_POST
def preview_train_ticket(request, yatra_id):
    _require_registration_change(request)
    yatra = get_object_or_404(Yatra, pk=yatra_id)
    try:
        journey_id = uuid.UUID(str(request.POST.get('journey_id', '')))
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Select a train journey before uploading tickets.'}, status=400)
    journey = get_object_or_404(YatraJourney, pk=journey_id, yatra=yatra)
    if (journey.mode_of_travel or '').strip().casefold() != 'train':
        return JsonResponse({'error': 'Train tickets can only be uploaded for train journeys.'}, status=400)
    uploads = request.FILES.getlist('ticket')
    if not uploads:
        return JsonResponse({'error': 'Select at least one ticket PDF.'}, status=400)
    if len(uploads) > 20 or any(upload.size > 5 * 1024 * 1024 for upload in uploads) or sum(upload.size for upload in uploads) > 25 * 1024 * 1024:
        return JsonResponse({'error': 'Select up to 20 PDFs, each up to 5 MB and 25 MB total.'}, status=400)
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
    except ImportError:
        return JsonResponse({'error': 'Ticket reader is not installed. Install requirements.txt.'}, status=503)
    tickets = []
    documents = {}
    total_pages = 0
    seen_pnrs = set()
    for upload in uploads:
        try:
            if upload.read(5) != b'%PDF-':
                raise ValueError('The selected file is not a PDF.')
            upload.seek(0)
            pdf = PdfReader(upload, strict=False)
            if pdf.is_encrypted or len(pdf.pages) > 50:
                raise ValueError('Password-protected PDFs and PDFs over 50 pages are not supported.')
            total_pages += len(pdf.pages)
            if total_pages > 100:
                return JsonResponse({'error': 'The selected PDFs contain more than 100 pages in total.'}, status=400)
            parsed = parse_ticket_document([
                page.extract_text(extraction_mode='layout') or '' for page in pdf.pages
            ])
            upload.seek(0)
            content = upload.read()
            digest = hashlib.sha256(content).hexdigest()
            documents[digest] = (upload.name, content)
            for item in parsed:
                if item['pnr'] in seen_pnrs:
                    return JsonResponse({'error': f"PNR {item['pnr']} appears more than once in the selected files. Remove the duplicate and try again."}, status=400)
                seen_pnrs.add(item['pnr'])
                item['source_file'] = upload.name
                item['_document_sha'] = digest
                tickets.append(item)
        except (ValueError, PdfReadError, EOFError):
            return JsonResponse({'error': f'Could not read {upload.name}. Use a text-based IRCTC PDF, without password protection, up to 50 pages.'}, status=400)

    choices, names = _registration_choices(yatra)
    _suggest_registrations(tickets, choices, names)
    train_infos = {}
    route_warning = ''
    for train_number in {ticket.get('train_number') for ticket in tickets}:
        try:
            if train_number:
                train_infos[train_number] = get_train_info(train_number)
        except RailKitError as exc:
            route_warning = str(exc)
    groups = group_ticket_segments(
        tickets,
        train_infos.get(tickets[0].get('train_number')) if tickets else None,
    )
    route_stations = []
    route_info = train_infos.get(tickets[0].get('train_number')) if tickets else None
    for stop in ((route_info or {}).get('data', {}).get('route') or []):
        route_stations.append({
            'code': stop.get('stnCode', ''),
            'name': stop.get('stnName', ''),
            'value': f"{stop.get('stnName', '').strip()} ({stop.get('stnCode', '')})",
            'arrival': stop.get('arrival', ''),
            'departure': stop.get('departure', ''),
            'day': stop.get('day', ''),
        })
    for ticket in tickets:
        ticket.pop('_route_start', None)
        ticket.pop('_route_end', None)
        ticket['route_stations'] = route_stations
    written_files = []
    try:
        with transaction.atomic():
            saved_documents = {}
            for digest, (filename, content) in documents.items():
                document, created = TicketDocument.objects.get_or_create(
                    yatra=yatra, sha256=digest,
                    defaults={'filename': filename[:255], 'uploaded_by': request.user},
                )
                if created:
                    document.pdf_file.save(f'{yatra.pk}/{digest}.pdf', ContentFile(content), save=True)
                    written_files.append(document.pdf_file.name)
                saved_documents[digest] = document
            for ticket in tickets:
                digest = ticket.pop('_document_sha')
                stored_data = {key: value for key, value in ticket.items() if key != 'registrations'}
                entry, entry_created = TicketPoolEntry.objects.get_or_create(
                    yatra=yatra, pnr=ticket['pnr'],
                    defaults={'document': saved_documents[digest], 'ticket_data': stored_data},
                )
                if entry.journey_id:
                    existing_pnr = RailwayPNR.objects.filter(
                        journey_id=entry.journey_id, pnr=ticket['pnr'],
                    ).first()
                    if existing_pnr:
                        _promote_existing_pnr_from_upload(existing_pnr, ticket)
                ticket['pool_entry_id'] = str(entry.pk)
                ticket['new_pool_entry'] = entry_created
                ticket['saved_journey_id'] = str(entry.journey_id) if entry.journey_id else None
                _apply_saved_passenger_assignments(entry, ticket)
    except Exception:
        logger.exception('Could not save ticket documents to R2 storage')
        storage = TicketDocument._meta.get_field('pdf_file').storage
        for name in written_files:
            try:
                storage.delete(name)
            except Exception:
                logger.exception('Could not remove a newly uploaded ticket document after a failed import')
        return JsonResponse({'error': 'Could not save the ticket PDFs to R2 storage. Check the R2 configuration and try again.'}, status=503)
    if len(tickets) == 1:
        response = tickets[0]
        response['groups'] = groups
        if route_warning:
            response['route_warning'] = route_warning
        return JsonResponse(response)
    response = {'combined': True, 'tickets': tickets, 'groups': groups}
    if route_warning:
        response['route_warning'] = route_warning
    return JsonResponse(response)


@require_http_methods(['GET'])
def list_saved_tickets(request, yatra_id):
    _require_registration_change(request)
    yatra = get_object_or_404(Yatra, pk=yatra_id)
    entries = TicketPoolEntry.objects.filter(yatra=yatra).select_related('document', 'journey').order_by('-created_at')
    assigned = {}
    current_statuses = {}
    registration_assignments = {}
    pnr_lock_states = {
        (pnr.pnr, pnr.journey_id): pnr.status_locked
        for pnr in RailwayPNR.objects.filter(journey__yatra=yatra)
    }
    name_mismatches = {}
    assigned_status_rows = []
    registration_ticket_segments = {}
    for row in RailwayPNRPassenger.objects.filter(
        pnr_record__journey__yatra=yatra,
    ).select_related('pnr_record__journey__yatra', 'registration_journey__registration__registered_for'):
        pnr_record = row.pnr_record
        current_statuses.setdefault((pnr_record.pnr, pnr_record.journey_id), {})[str(row.serial_number)] = row.current_status or row.current_details
        if not row.registration_journey_id:
            continue
        assigned.setdefault((pnr_record.pnr, pnr_record.journey_id), {})[row.serial_number] = {
            'id': str(row.id), 'serial_number': row.serial_number, 'name': row.ticket_name,
        }
        registration = row.registration_journey.registration
        if registration.yatra_id != yatra.id:
            continue
        profile = registration.registered_for
        registration_name = profile.full_name() or (profile.initiated_name or '').strip() or str(profile.pk)
        if _normalize_name(row.ticket_name) != _normalize_name(registration_name):
            name_mismatches.setdefault((pnr_record.pnr, pnr_record.journey_id), set()).add(str(row.serial_number))
        assigned_status_rows.append((str(pnr_record.journey_id), str(registration.id), pnr_record.pnr, str(row.serial_number), row.current_status or row.current_details))
        registration_ticket_segments.setdefault((str(pnr_record.journey_id), str(registration.id)), []).append((pnr_record.pnr, pnr_record.from_location, pnr_record.to_location))
        journeys = registration_assignments.setdefault(str(registration.id), {})
        journey = journeys.setdefault(str(pnr_record.journey_id), {
            'label': str(pnr_record.journey), 'pnrs': set(),
        })
        journey['pnrs'].add(pnr_record.pnr)
    result = []
    ticket_statuses = {}
    journey_routes = {}
    for journey in {entry.journey for entry in entries if entry.journey_id and entry.journey and entry.journey.train_number}:
        try:
            journey_routes[journey.pk] = get_train_info(journey.train_number).get('data', {}).get('route', [])
        except RailKitError:
            journey_routes[journey.pk] = None
    partial_route_coverage = {}
    route_coverage_gaps = {}
    journeys_by_id = {str(entry.journey_id): entry.journey for entry in entries if entry.journey_id and entry.journey}
    for (journey_id, registration_id), segments in registration_ticket_segments.items():
        journey = journeys_by_id.get(journey_id)
        route = journey_routes.get(journey.pk) if journey else None
        if not journey or not route:
            continue
        journey_start = _route_station_position(journey.from_location, route)
        journey_end = _route_station_position(journey.to_location, route)
        if journey_start is None or journey_end is None or journey_start >= journey_end:
            continue
        intervals = []
        for pnr, from_location, to_location in segments:
            start = _route_station_position(from_location, route)
            end = _route_station_position(to_location, route)
            if start is not None and end is not None and start < end and end > journey_start and start < journey_end:
                intervals.append((max(start, journey_start), min(end, journey_end), pnr))
        # An earlier boarding ticket may cover the journey origin (for example
        # LNL -> VSKP covers PUNE -> VSKP), but a later-only ticket must not
        # silently hide the uncovered journey-origin segment.
        coverage_start = journey_start
        def station_label(index):
            stop = route[index] if 0 <= index < len(route) else {}
            return str(stop.get('stnName') or stop.get('name') or stop.get('stnCode') or stop.get('code') or '').strip()

        cursor = coverage_start
        gaps = []
        previous_pnr = None
        for start, end, pnr in sorted(intervals):
            if start > cursor:
                gaps.append({
                    'label': f'{station_label(cursor)} → {station_label(start)}',
                    'after_pnr': previous_pnr,
                    'before_pnr': pnr,
                })
            previous_cursor = cursor
            cursor = max(cursor, end)
            if end > previous_cursor:
                previous_pnr = pnr
            if cursor >= journey_end:
                break
        if cursor < journey_end:
            gaps.append({
                'label': f'{station_label(cursor)} → {station_label(journey_end)}',
                'after_pnr': previous_pnr,
                'before_pnr': None,
            })
        if gaps:
            partial_route_coverage.setdefault(journey_id, set()).add(registration_id)
            route_coverage_gaps.setdefault(journey_id, {})[registration_id] = gaps
    for entry in entries:
        passengers = entry.ticket_data.get('passengers', [])
        matched = assigned.get((entry.pnr, entry.journey_id), {})
        statuses = current_statuses.get((entry.pnr, entry.journey_id), {})
        status_counts = {'confirmed': 0, 'rac': 0, 'waiting': 0, 'unknown': 0}
        for passenger in passengers:
            status = statuses.get(str(passenger.get('serial_number'))) or passenger.get('status', '')
            status_counts[_passenger_status_category(status)] += 1
            ticket_statuses[(entry.pnr, str(entry.journey_id), str(passenger.get('serial_number')))] = passenger.get('status', '')
        unmatched = [p.get('name', '') for p in passengers if p.get('serial_number') not in matched]
        result.append({
            'id': str(entry.pk), 'pnr': entry.pnr,
            'from_location': entry.ticket_data.get('from_location', ''),
            'to_location': entry.ticket_data.get('to_location', ''),
            'train_number': entry.ticket_data.get('train_number', ''),
            'train_name': entry.ticket_data.get('train_name', ''),
            'journey_date': entry.ticket_data.get('journey_date', ''),
            'start_datetime': entry.ticket_data.get('start_datetime', ''),
            'class_code': entry.ticket_data.get('class_code', ''),
            'filename': entry.document.filename, 'document_id': str(entry.document_id),
            'journey_id': str(entry.journey_id) if entry.journey_id else None,
            'journey_label': str(entry.journey) if entry.journey_id else '',
            'journey_short_label': (
                f'{entry.journey.get_type_display()} ({entry.journey.from_location} → {entry.journey.to_location})'
                if entry.journey_id else ''
            ),
            'unmatched_names': unmatched,
            'passenger_names': [str(passenger.get('name') or '') for passenger in passengers],
            'assigned_passengers': list(matched.values()),
            'name_mismatch_count': len(name_mismatches.get((entry.pnr, entry.journey_id), set())),
            'passenger_count': len(passengers),
            'status_locked': bool(pnr_lock_states.get((entry.pnr, entry.journey_id), False)),
            'status_counts': status_counts,
            'journey_warnings': (
                _ticket_journey_warnings(entry.journey, entry.ticket_data, journey_routes.get(entry.journey_id))
                if entry.journey_id else []
            ),
        })
    registration_statuses = {}
    for journey_id, registration_id, pnr, serial, status in assigned_status_rows:
        status = status or ticket_statuses.get((pnr, journey_id, serial), '')
        registration_statuses.setdefault((journey_id, registration_id), set()).add(_passenger_status_category(status))
    fully_confirmed, partially_confirmed = {}, {}
    for (journey_id, _), statuses in registration_statuses.items():
        if statuses == {'confirmed'}:
            fully_confirmed[journey_id] = fully_confirmed.get(journey_id, 0) + 1
        elif statuses:
            partially_confirmed[journey_id] = partially_confirmed.get(journey_id, 0) + 1
    choices, _ = _registration_choices(yatra)
    choices_by_id = {choice['id']: choice for choice in choices}
    journey_groups = {}
    for journey in YatraJourney.objects.filter(yatra=yatra):
        start = timezone.localtime(journey.start_datetime) if timezone.is_aware(journey.start_datetime) else journey.start_datetime
        journey_groups[str(journey.id)] = {
            'id': str(journey.id),
            'label': f'{journey.get_type_display()}: {journey.from_location} → {journey.to_location} ({start:%d %b %Y})',
            'registrations': [],
        }
    accommodation_groups = {
        str(accommodation.id): {'id': str(accommodation.id), 'label': accommodation.place_name, 'registrations': []}
        for accommodation in YatraAccommodation.objects.filter(yatra=yatra)
    }
    custom_field_groups, custom_value_counts = {}, {}
    for field in YatraCustomField.objects.filter(yatra=yatra).order_by('order', 'field_name', 'id').prefetch_related('values'):
        field_id = str(field.id)
        group = {'id': field_id, 'label': field.field_name, 'assigned': 0, 'values': []}
        custom_field_groups[field_id] = group
        for value in field.values.all():
            key = (field_id, str(value.id))
            custom_value_counts[key] = {'id': str(value.id), 'label': value.value, 'count': 0}
            group['values'].append(custom_value_counts[key])
    custom_field_registrations, custom_value_registrations = {}, {}
    for assignment in RegistrationCustomFieldValue.objects.filter(
        registration_id__in=choices_by_id, custom_field_value__custom_field__yatra=yatra,
    ).select_related('custom_field_value__custom_field'):
        value = assignment.custom_field_value
        field_id, registration_id = str(value.custom_field_id), str(assignment.registration_id)
        custom_field_registrations.setdefault(field_id, set()).add(registration_id)
        key = (str(value.custom_field_id), str(value.id))
        custom_value_registrations.setdefault(key, set()).add(registration_id)
    for field_id, registrations_for_field in custom_field_registrations.items():
        custom_field_groups[field_id]['assigned'] = len(registrations_for_field)
    for key, registrations_for_value in custom_value_registrations.items():
        custom_value_counts[key]['count'] = len(registrations_for_value)
    allocated_journeys, allocated_accommodations = {}, {}
    for allocation in RegistrationJourney.objects.filter(registration_id__in=choices_by_id, journey__yatra=yatra):
        registration_id, journey_id = str(allocation.registration_id), str(allocation.journey_id)
        group = journey_groups[journey_id]
        group['registrations'].append(choices_by_id[registration_id])
        allocated_journeys.setdefault(registration_id, []).append(group['label'])
    for allocation in RegistrationAccommodation.objects.filter(registration_id__in=choices_by_id, accommodation__yatra=yatra):
        registration_id, accommodation_id = str(allocation.registration_id), str(allocation.accommodation_id)
        group = accommodation_groups[accommodation_id]
        group['registrations'].append(choices_by_id[registration_id])
        allocated_accommodations.setdefault(registration_id, []).append(group['label'])
    registrations = []
    for choice in choices:
        journeys = registration_assignments.get(choice['id'], {})
        registrations.append({
            **choice,
            'journeys': [
                {
                    'id': journey_id,
                    'label': journey['label'],
                    'pnrs': sorted(journey['pnrs']),
                    'partial_ticket_coverage': choice['id'] in partial_route_coverage.get(journey_id, set()),
                    'route_coverage_gaps': route_coverage_gaps.get(journey_id, {}).get(choice['id'], []),
                }
                for journey_id, journey in journeys.items()
            ],
            'allocated_journeys': allocated_journeys.get(choice['id'], []),
            'accommodations': allocated_accommodations.get(choice['id'], []),
        })
    return JsonResponse({
        'tickets': result, 'registrations': registrations,
        'journey_coverage': list(journey_groups.values()),
        'accommodation_coverage': list(accommodation_groups.values()),
        'custom_field_coverage': list(custom_field_groups.values()),
        'partially_confirmed': partially_confirmed,
        'fully_confirmed': fully_confirmed,
        'partial_route_coverage': {journey_id: sorted(registration_ids) for journey_id, registration_ids in partial_route_coverage.items()},
        'admin_pnr_refresh_at': yatra.admin_pnr_refresh_at.isoformat() if yatra.admin_pnr_refresh_at else None,
        'admin_pnr_refresh_cooldown_seconds': int(ADMIN_PNR_REFRESH_COOLDOWN.total_seconds()),
    })


def _ticket_ids(payload):
    ids = payload.get('ticket_ids')
    if not isinstance(ids, list) or not ids or len(ids) > 100:
        raise ValueError
    parsed = [uuid.UUID(str(value)) for value in ids]
    if len(set(parsed)) != len(parsed):
        raise ValueError
    return parsed


@require_http_methods(['GET', 'POST'])
def delete_saved_ticket(request, yatra_id, ticket_id):
    """Remove a pool ticket and permanently delete its PNR records."""
    _require_registration_change(request)
    with transaction.atomic():
        entry = get_object_or_404(TicketPoolEntry.objects.select_for_update(), pk=ticket_id, yatra_id=yatra_id)
        passengers = RailwayPNRPassenger.objects.filter(
            pnr_record__journey_id=entry.journey_id, pnr_record__pnr=entry.pnr,
            registration_journey__journey_id=entry.journey_id,
            registration_journey__registration__yatra_id=yatra_id,
        ) if entry.journey_id else RailwayPNRPassenger.objects.none()
        pnr_records = RailwayPNR.objects.select_for_update().filter(
            journey_id=entry.journey_id, pnr=entry.pnr,
        ) if entry.journey_id else RailwayPNR.objects.none()
        assigned_rows = list(passengers.select_for_update().values_list('pk', 'registration_journey_id'))
        allocation_ids = {allocation_id for _, allocation_id in assigned_rows}
        allocations = RegistrationJourney.objects.select_for_update().filter(pk__in=allocation_ids)
        list(allocations.values_list('pk', flat=True))
        impact = {'passenger_assignments': len(assigned_rows), 'passenger_ids': sorted(f'{pk}:{allocation_id}' for pk, allocation_id in assigned_rows)}
        if request.method == 'GET':
            return JsonResponse({'impact': impact, 'journey_id': str(entry.journey_id) if entry.journey_id else None, 'pnr': entry.pnr})
        try:
            payload = json.loads(request.body or b'{}')
            if not isinstance(payload, dict):
                raise ValueError
        except (ValueError, TypeError):
            return JsonResponse({'error': 'Invalid delete request.'}, status=400)
        if payload.get('only_if_unlinked') is True and entry.journey_id:
            return JsonResponse({'error': 'This ticket has since been linked to a journey.'}, status=409)
        if payload.get('impact') != impact:
            return JsonResponse({'error': 'Assignments changed. Review the ticket again before deleting.'}, status=409)
        passengers.update(registration_journey=None)
        allocations.filter(vehicle_number=entry.pnr).update(vehicle_number=None, seat_number=None)
        # The ticket is being permanently removed, so its PNR and passenger
        # rows should no longer appear under the shared YatraJourney.
        pnr_records.delete()
        entry.delete()
    return JsonResponse({'deleted': True, 'passengers_unassigned': impact['passenger_assignments']})


@require_POST
def refresh_admin_pnrs(request, yatra_id):
    """Refresh all unlocked PNRs during one shared admin refresh window."""
    _require_registration_change(request)
    now = timezone.now()
    with transaction.atomic():
        yatra = get_object_or_404(Yatra.objects.select_for_update(), pk=yatra_id)
        if yatra.admin_pnr_refresh_at:
            next_available = yatra.admin_pnr_refresh_at + ADMIN_PNR_REFRESH_COOLDOWN
            if now < next_available:
                return JsonResponse({
                    'error': 'The common PNR refresh window is still active.',
                    'admin_pnr_refresh_at': yatra.admin_pnr_refresh_at.isoformat(),
                    'next_available_at': next_available.isoformat(),
                }, status=429)
        yatra.admin_pnr_refresh_at = now
        yatra.save(update_fields=['admin_pnr_refresh_at'])

    # The admin refresh applies to the whole Yatra, not only the journey
    # currently visible in the bulk-edit screen.  A PNR is allowed once per
    # journey, so the same railway PNR can have more than one local record;
    # keep one representative record to ensure RailKit is called once per
    # unique PNR number.
    pnr_by_number = {}
    for pnr_record in RailwayPNR.objects.filter(
        journey__yatra=yatra,
        status_locked=False,
    ).order_by('pnr', 'id'):
        pnr_by_number.setdefault(pnr_record.pnr, pnr_record)
    pnrs = list(pnr_by_number.values())
    refreshed, skipped, errors = [], [], []
    for pnr_record in pnrs:
        try:
            refreshed_record = refresh_pnr_record(pnr_record, respect_cooldown=False)
            if refreshed_record.last_checked_at and refreshed_record.last_checked_at >= now:
                refreshed.append(pnr_record.pnr)
            else:
                skipped.append(pnr_record.pnr)
        except RailKitError as exc:
            errors.append({'pnr': pnr_record.pnr, 'message': str(exc)})

    next_available = now + ADMIN_PNR_REFRESH_COOLDOWN
    return JsonResponse({
        'refreshed_pnrs': refreshed,
        'skipped_pnrs': skipped,
        'errors': errors,
        'admin_pnr_refresh_at': now.isoformat(),
        'next_available_at': next_available.isoformat(),
    })


@require_POST
def open_saved_tickets(request, yatra_id):
    _require_registration_change(request)
    yatra = get_object_or_404(Yatra, pk=yatra_id)
    try:
        ids = _ticket_ids(json.loads(request.body))
    except (TypeError, ValueError, AttributeError):
        return JsonResponse({'error': 'Choose one or more saved tickets.'}, status=400)
    entries = list(TicketPoolEntry.objects.filter(yatra=yatra, pk__in=ids).select_related('document'))
    if len(entries) != len(ids):
        return JsonResponse({'error': 'Some tickets are unavailable in this Yatra.'}, status=404)
    by_id = {entry.pk: entry for entry in entries}
    entries = [by_id[entry_id] for entry_id in ids]
    tickets = []
    for entry in entries:
        ticket = dict(entry.ticket_data)
        ticket['passengers'] = [dict(passenger) for passenger in ticket.get('passengers', [])]
        ticket['pool_entry_id'] = str(entry.pk)
        ticket['saved_journey_id'] = str(entry.journey_id) if entry.journey_id else None
        ticket['source_file'] = entry.document.filename
        tickets.append(ticket)
    choices, names = _registration_choices(yatra)
    _suggest_registrations(tickets, choices, names)
    saved_by_ticket = {}
    journey_ids = {entry.journey_id for entry in entries if entry.journey_id}
    ticket_pnrs = {entry.pnr for entry in entries if entry.journey_id}
    if journey_ids and ticket_pnrs:
        saved_rows = RailwayPNRPassenger.objects.filter(
            pnr_record__journey_id__in=journey_ids,
            pnr_record__pnr__in=ticket_pnrs,
            registration_journey__isnull=False,
        ).select_related('pnr_record', 'registration_journey')
        for row in saved_rows:
            saved_by_ticket.setdefault((row.pnr_record.journey_id, row.pnr_record.pnr), []).append(row)
    route_cache = {}
    for entry, ticket in zip(entries, tickets):
        _apply_saved_passenger_assignments(entry, ticket, saved_by_ticket)
        route = None
        if entry.journey_id and entry.journey and entry.journey.train_number:
            train_number = entry.journey.train_number
            if train_number not in route_cache:
                try:
                    route_cache[train_number] = get_train_info(train_number).get('data', {}).get('route', [])
                except RailKitError:
                    route_cache[train_number] = None
            route = route_cache[train_number]
        ticket['journey_warnings'] = (
            _ticket_journey_warnings(entry.journey, entry.ticket_data, route)
            if entry.journey_id else []
        )
    first = tickets[0]
    route = [{'stnCode': stop.get('code'), 'stnName': stop.get('name'), 'day': stop.get('day')} for stop in first.get('route_stations', [])]
    groups = group_ticket_segments(tickets, {'data': {'trainInfo': {'train_no': first.get('train_number')}, 'route': route}})
    for ticket in tickets:
        ticket.pop('_route_start', None)
        ticket.pop('_route_end', None)
    return JsonResponse({'tickets': tickets, 'groups': groups})


@require_POST
def assign_saved_tickets_journey(request, yatra_id):
    _require_registration_change(request)
    yatra = get_object_or_404(Yatra, pk=yatra_id)
    try:
        payload = json.loads(request.body)
        ids = _ticket_ids(payload)
        journey_id = uuid.UUID(str(payload.get('journey_id')))
        allow_mismatches = payload.get('allow_mismatches') is True
    except (TypeError, ValueError, AttributeError):
        return JsonResponse({'error': 'Choose a journey and saved tickets.'}, status=400)
    with transaction.atomic():
        journey = get_object_or_404(YatraJourney.objects.select_for_update(), pk=journey_id, yatra=yatra)
        if (journey.mode_of_travel or '').strip().casefold() != 'train':
            return JsonResponse({'error': 'Train tickets can only be linked to train journeys.'}, status=400)
        entries = list(TicketPoolEntry.objects.select_for_update().filter(yatra=yatra, pk__in=ids))
        if len(entries) != len(ids):
            return JsonResponse({'error': 'Some tickets are unavailable in this Yatra.'}, status=404)
        if any(entry.journey_id and entry.journey_id != journey.pk for entry in entries):
            return JsonResponse({'error': 'A ticket is already linked to a different journey. Review its existing assignment first.'}, status=409)
        warnings = []
        route = None
        if journey.train_number:
            try:
                route = get_train_info(journey.train_number).get('data', {}).get('route', [])
            except RailKitError:
                pass
        for entry in entries:
            if entry.journey_id:
                continue
            reasons = _ticket_journey_warnings(journey, entry.ticket_data, route)
            if reasons:
                warnings.append({'id': str(entry.pk), 'pnr': entry.pnr, 'reasons': reasons})
        approved = payload.get('approved_mismatches', [])
        if not isinstance(approved, list) or any(not isinstance(value, str) for value in approved):
            return JsonResponse({'error': 'Invalid ticket confirmation.'}, status=400)
        if warnings and not allow_mismatches and any(item['id'] not in approved for item in warnings):
            return JsonResponse({'error': 'Some tickets need your confirmation.', 'warnings': warnings}, status=409)
        TicketPoolEntry.objects.filter(pk__in=ids, yatra=yatra, journey__isnull=True).update(journey=journey)
        # TicketPoolEntry is the upload/index record, while the railway PNR
        # tables are the normalized source used by the admin and user views.
        # Create them as soon as the uploaded ticket is accepted for this
        # journey; bulk save should only add devotee assignments afterward.
        for entry in entries:
            if not entry.journey_id:
                _create_or_reconcile_pnr_from_upload(journey, entry.ticket_data)
    return JsonResponse({'linked': len(ids), 'warnings': warnings})


@require_POST
def unlink_saved_ticket_journey(request, yatra_id, ticket_id):
    """Move a saved ticket back to the unassigned pool without deleting its PDF."""
    _require_registration_change(request)
    with transaction.atomic():
        entry = get_object_or_404(
            TicketPoolEntry.objects.select_for_update(),
            pk=ticket_id,
            yatra_id=yatra_id,
        )
        if not entry.journey_id:
            return JsonResponse({'unlinked': True, 'already_unlinked': True})
        passengers = RailwayPNRPassenger.objects.filter(
            pnr_record__journey_id=entry.journey_id,
            pnr_record__pnr=entry.pnr,
            registration_journey__journey_id=entry.journey_id,
            registration_journey__registration__yatra_id=yatra_id,
        )
        assigned_rows = list(passengers.select_for_update().values_list('pk', 'registration_journey_id'))
        allocation_ids = {allocation_id for _, allocation_id in assigned_rows}
        RegistrationJourney.objects.select_for_update().filter(pk__in=allocation_ids).filter(
            vehicle_number=entry.pnr,
        ).update(vehicle_number=None, seat_number=None)
        passengers.update(registration_journey=None)
        RailwayPNR.objects.filter(journey_id=entry.journey_id, pnr=entry.pnr).delete()
        entry.journey = None
        entry.save(update_fields=['journey'])
    return JsonResponse({'unlinked': True, 'passenger_assignments_removed': len(assigned_rows)})


def _ticket_journey_warnings(journey, ticket, route):
    """Explain any mismatch or uncertainty before a ticket is linked."""
    reasons = []
    train = str(ticket.get('train_number') or '').strip()
    if journey.mode_of_travel and journey.mode_of_travel.casefold() != 'train':
        reasons.append('This journey is not marked as a train journey.')
    if not journey.train_number:
        reasons.append('The journey has no train number to compare.')
    elif train != journey.train_number:
        reasons.append(f'Ticket train {train or "unknown"} differs from journey train {journey.train_number}.')
    def code(value):
        match = re.search(r'\(([A-Z0-9]{2,6})\)\s*$', str(value or ''), re.I)
        return match.group(1).upper() if match else ''
    route = route or [
        {
            'stnCode': stop.get('code'),
            'day': stop.get('day'),
        }
        for stop in (ticket.get('route_stations') or [])
        if stop.get('code')
    ]
    stops = {str(stop.get('stnCode', '')).upper(): (index, stop) for index, stop in enumerate(route) if stop.get('stnCode')}
    codes = [code(journey.from_location), code(journey.to_location), code(ticket.get('from_location')), code(ticket.get('to_location'))]
    if not all(value in stops for value in codes):
        reasons.append('The ticket route could not be checked against the journey route.')
    else:
        start, end, ticket_start, ticket_end = (stops[value][0] for value in codes)
        if not start < end or not ticket_start < ticket_end or not (ticket_start < end and ticket_end > start):
            reasons.append('The ticket does not overlap the selected journey route or its stations are in the wrong order.')
        try:
            journey_day = int(stops[codes[0]][1]['day'])
            ticket_day = int(stops[codes[2]][1]['day'])
            journey_date = timezone.localtime(journey.start_datetime).date() if timezone.is_aware(journey.start_datetime) else journey.start_datetime.date()
            ticket_date = date.fromisoformat(ticket.get('journey_date') or '')
            if journey_day < 1 or ticket_day < 1:
                raise ValueError
            if ticket_date - timedelta(days=ticket_day - journey_day) != journey_date:
                reasons.append('The ticket is for a different train run or travel date.')
        except (KeyError, TypeError, ValueError):
            reasons.append('The ticket travel date could not be checked against the train schedule.')
    return reasons


@require_http_methods(['GET'])
def download_ticket_document(request, yatra_id, document_id):
    _require_registration_change(request)
    document = get_object_or_404(TicketDocument, pk=document_id, yatra_id=yatra_id)
    response = FileResponse(document.pdf_file.open('rb'), as_attachment=True, filename=document.filename, content_type='application/pdf')
    response['Cache-Control'] = 'private, no-store'
    return response


class TicketJourneyForm(forms.ModelForm):
    class Meta:
        model = YatraJourney
        fields = ('type', 'from_location', 'to_location', 'start_datetime', 'end_datetime')

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('start_datetime') and cleaned.get('end_datetime') and cleaned['end_datetime'] < cleaned['start_datetime']:
            raise forms.ValidationError('Arrival cannot be earlier than departure.')
        return cleaned


class ManagedJourneyForm(TicketJourneyForm):
    class Meta:
        model = YatraJourney
        fields = ('type', 'from_location', 'to_location', 'start_datetime', 'end_datetime', 'mode_of_travel', 'train_number', 'remarks')

    def clean_train_number(self):
        number = self.cleaned_data.get('train_number', '').strip()
        if number and not re.fullmatch(r'\d{5}', number):
            raise forms.ValidationError('Train number must contain five digits.')
        return number

    def clean(self):
        cleaned = super().clean()
        mode = (cleaned.get('mode_of_travel') or '').strip()
        if not mode:
            self.add_error('mode_of_travel', 'Choose a mode of travel.')
        elif mode.casefold() == 'train' and not cleaned.get('train_number'):
            self.add_error('train_number', 'Enter the train number.')
        elif mode.casefold() != 'train':
            cleaned['train_number'] = ''
        return cleaned


@require_http_methods(['GET'])
def journey_train_route(request, yatra_id):
    _require_registration_change(request)
    get_object_or_404(Yatra, pk=yatra_id)
    if not any(request.user.has_perm(f'yatra.{action}_yatrajourney') for action in ('view', 'add', 'change')):
        raise PermissionDenied
    number = request.GET.get('train_number', '').strip()
    if not re.fullmatch(r'\d{5}', number):
        return JsonResponse({'error': 'Enter a five-digit train number.'}, status=400)
    try:
        data = get_train_info(number)['data']
    except RailKitError as exc:
        return JsonResponse({'error': str(exc)}, status=502)
    return JsonResponse({'train_info': data.get('trainInfo', {}), 'route': data.get('route', [])})


class ManagedAccommodationForm(forms.ModelForm):
    class Meta:
        model = YatraAccommodation
        fields = ('place_name', 'address', 'checkin_datetime', 'checkout_datetime', 'contact_person', 'contact_number', 'notes')

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('checkin_datetime') and cleaned.get('checkout_datetime') and cleaned['checkout_datetime'] < cleaned['checkin_datetime']:
            raise forms.ValidationError('Check-out cannot be earlier than check-in.')
        return cleaned


class ManagedCustomFieldForm(forms.ModelForm):
    class Meta:
        model = YatraCustomField
        fields = ('field_name', 'field_type', 'is_multiple', 'order')


class ManagedCustomValueForm(forms.ModelForm):
    class Meta:
        model = YatraCustomFieldValue
        fields = ('custom_field', 'value')

    def __init__(self, *args, yatra, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['custom_field'].queryset = YatraCustomField.objects.filter(yatra=yatra)


def _managed_impact(kind, obj):
    if kind == 'journey':
        return _journey_impact(obj)
    if kind == 'accommodation':
        return {'allocations': RegistrationAccommodation.objects.filter(accommodation=obj).count()}
    if kind == 'customfield':
        return {'values': obj.values.count(), 'assignments': RegistrationCustomFieldValue.objects.filter(custom_field_value__custom_field=obj).count()}
    return {'assignments': RegistrationCustomFieldValue.objects.filter(custom_field_value=obj).count()}


def _managed_removal_state(kind, obj):
    if kind == 'journey':
        return {
            'allocations': sorted(str(pk) for pk in RegistrationJourney.objects.filter(journey=obj).values_list('pk', flat=True)),
            'tickets': sorted(str(pk) for pk in TicketPoolEntry.objects.filter(journey=obj).values_list('pk', flat=True)),
            'pnrs': sorted(str(pk) for pk in RailwayPNR.objects.filter(journey=obj).values_list('pk', flat=True)),
            'passengers': sorted(f'{pk}:{allocation_id or ""}' for pk, allocation_id in RailwayPNRPassenger.objects.filter(pnr_record__journey=obj).values_list('pk', 'registration_journey_id')),
        }
    if kind == 'accommodation':
        return {'allocations': sorted(str(pk) for pk in RegistrationAccommodation.objects.filter(accommodation=obj).values_list('pk', flat=True))}
    return {
        'values': sorted(str(pk) for pk in obj.values.values_list('pk', flat=True)),
        'assignments': sorted(f'{pk}:{value_id}' for pk, value_id in RegistrationCustomFieldValue.objects.filter(custom_field_value__custom_field=obj).values_list('pk', 'custom_field_value_id')),
    }


@require_http_methods(['GET', 'POST'])
def manage_yatra_items(request, yatra_id, kind):
    _require_registration_change(request)
    models = {'journey': (YatraJourney, ManagedJourneyForm), 'accommodation': (YatraAccommodation, ManagedAccommodationForm), 'customfield': (YatraCustomField, ManagedCustomFieldForm), 'customvalue': (YatraCustomFieldValue, ManagedCustomValueForm)}
    if kind not in models:
        raise Http404
    model, form_class = models[kind]
    model_name = model._meta.model_name
    yatra = get_object_or_404(Yatra, pk=yatra_id)
    scope = {'custom_field__yatra': yatra} if kind == 'customvalue' else {'yatra': yatra}
    if request.method == 'GET':
        if not any(request.user.has_perm(f'yatra.{action}_{model_name}') for action in ('view', 'change', 'delete', 'add')):
            raise PermissionDenied
        items = []
        for obj in model.objects.filter(**scope):
            fields = {}
            for name in form_class.Meta.fields:
                value = getattr(obj, name)
                if name == 'custom_field':
                    value = str(obj.custom_field_id)
                if name.endswith('_datetime') and value:
                    value = timezone.localtime(value) if timezone.is_aware(value) else value
                    value = value.strftime('%Y-%m-%dT%H:%M')
                fields[name] = value if value is not None else ''
            impact = _managed_impact(kind, obj)
            item = {'id': str(obj.pk), 'fields': fields, 'impact': impact}
            if kind == 'journey':
                item['affected_registration_ids'] = [str(pk) for pk in RegistrationJourney.objects.filter(journey=obj).values_list('registration_id', flat=True)]
            elif kind == 'accommodation':
                item['affected_registration_ids'] = [str(pk) for pk in RegistrationAccommodation.objects.filter(accommodation=obj).values_list('registration_id', flat=True)]
            elif kind == 'customfield':
                item['affected_registration_ids'] = [str(pk) for pk in RegistrationCustomFieldValue.objects.filter(custom_field_value__custom_field=obj).values_list('registration_id', flat=True)]
            if kind in ('journey', 'accommodation', 'customfield'):
                item['removal_state'] = _managed_removal_state(kind, obj)
            items.append(item)
        result = {'items': items}
        if kind == 'customvalue':
            result['custom_fields'] = [{'id': str(field.pk), 'name': field.field_name} for field in YatraCustomField.objects.filter(yatra=yatra)]
        return JsonResponse(result)
    try:
        payload = json.loads(request.body)
        if not isinstance(payload, dict) or payload.get('action') not in ('save', 'delete'):
            raise ValueError
        item_id = uuid.UUID(str(payload['id'])) if payload.get('id') else None
        action = 'delete' if payload['action'] == 'delete' else ('change' if item_id else 'add')
        if action == 'delete' and not item_id:
            raise ValueError
    except (ValueError, TypeError, KeyError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)
    if not request.user.has_perm(f'yatra.{action}_{model_name}'):
        raise PermissionDenied
    with transaction.atomic():
        get_object_or_404(Yatra.objects.select_for_update(), pk=yatra_id)
        obj = get_object_or_404(model.objects.select_for_update(), pk=item_id, **scope) if item_id else None
        if action == 'delete':
            impact = _managed_impact(kind, obj)
            if payload.get('impact') != impact:
                return JsonResponse({'error': 'Assignments changed. Review the updated counts and try again.'}, status=409)
            if kind == 'customfield' and impact['values'] and not request.user.has_perm('yatra.delete_yatracustomfieldvalue'):
                raise PermissionDenied
            obj.delete()
            return JsonResponse({'deleted': True})
        if not isinstance(payload.get('fields'), dict):
            return JsonResponse({'error': 'Invalid details.'}, status=400)
        new_values = payload.get('new_values', []) if kind == 'customfield' else []
        if not isinstance(new_values, list) or len(new_values) > 100 or any(not isinstance(value, str) or not value.strip() or len(value) > 5000 for value in new_values):
            return JsonResponse({'error': 'Enter valid custom values (up to 100).'}, status=400)
        if new_values and not request.user.has_perm('yatra.add_yatracustomfieldvalue'):
            raise PermissionDenied
        original_field_id = obj.custom_field_id if kind == 'customvalue' and obj else None
        form_options = {'yatra': yatra} if kind == 'customvalue' else {}
        form = form_class(payload['fields'], instance=obj, **form_options)
        if not form.is_valid():
            return JsonResponse({'error': ' '.join(str(error) for errors in form.errors.values() for error in errors)}, status=400)
        if kind == 'customvalue' and item_id and form.cleaned_data['custom_field'].pk != original_field_id:
            return JsonResponse({'error': 'A value cannot be moved to another custom field.'}, status=400)
        if kind == 'journey':
            values = form.cleaned_data
            duplicates = YatraJourney.objects.filter(yatra=yatra, type=values['type'], from_location__iexact=values['from_location'], to_location__iexact=values['to_location'], start_datetime=values['start_datetime'], end_datetime=values['end_datetime'])
            if item_id:
                duplicates = duplicates.exclude(pk=item_id)
            if duplicates.exists():
                return JsonResponse({'error': 'A journey with these details already exists.'}, status=409)
        obj = form.save(commit=False)
        if kind != 'customvalue':
            obj.yatra = yatra
        obj.save()
        if new_values:
            YatraCustomFieldValue.objects.bulk_create([YatraCustomFieldValue(custom_field=obj, value=value.strip()) for value in new_values])
    return JsonResponse({'id': str(obj.pk)})


def _journey_data(journey):
    start = timezone.localtime(journey.start_datetime)
    end = timezone.localtime(journey.end_datetime)
    label = f'{journey.get_type_display()}: {journey.from_location} → {journey.to_location} ({start:%d %b %Y %H:%M})'
    if journey.mode_of_travel:
        label += f' — {journey.mode_of_travel}'
    if journey.remarks:
        label += f' — {journey.remarks}'
    return {
        'id': str(journey.pk), 'label': label, 'type': journey.type,
        'from_location': journey.from_location, 'to_location': journey.to_location,
        'start_datetime': start.strftime('%Y-%m-%dT%H:%M'),
        'end_datetime': end.strftime('%Y-%m-%dT%H:%M'),
        'mode_of_travel': journey.mode_of_travel or '', 'remarks': journey.remarks or '',
        'impact': _journey_impact(journey),
    }


def _journey_impact(journey):
    return {
        'allocations': RegistrationJourney.objects.filter(journey=journey).count(),
        'pnrs': RailwayPNR.objects.filter(journey=journey).count(),
        'passengers': RailwayPNRPassenger.objects.filter(pnr_record__journey=journey).count(),
    }


@require_http_methods(['GET', 'POST'])
def ticket_journey_detail(request, yatra_id, journey_id):
    _require_registration_change(request)
    if not any(request.user.has_perm(f'yatra.{action}_yatrajourney') for action in ('view', 'change', 'delete')):
        raise PermissionDenied
    journey = get_object_or_404(YatraJourney, pk=journey_id, yatra_id=yatra_id)
    if request.method == 'GET':
        return JsonResponse(_journey_data(journey))
    if not request.user.has_perm('yatra.change_yatrajourney'):
        raise PermissionDenied
    try:
        payload = json.loads(request.body)
        if not isinstance(payload, dict):
            raise ValueError
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid journey details.'}, status=400)
    with transaction.atomic():
        Yatra.objects.select_for_update().get(pk=yatra_id)
        journey = YatraJourney.objects.select_for_update().get(pk=journey_id, yatra_id=yatra_id)
        form = TicketJourneyForm(payload, instance=journey)
        if not form.is_valid():
            return JsonResponse({'error': ' '.join(str(error) for errors in form.errors.values() for error in errors)}, status=400)
        values = form.cleaned_data
        if YatraJourney.objects.filter(yatra_id=yatra_id, type=values['type'], from_location__iexact=values['from_location'], to_location__iexact=values['to_location'], start_datetime=values['start_datetime'], end_datetime=values['end_datetime']).exclude(pk=journey_id).exists():
            return JsonResponse({'error': 'Another journey already has these details.'}, status=409)
        journey = form.save()
    return JsonResponse(_journey_data(journey))


@require_POST
def delete_ticket_journey(request, yatra_id, journey_id):
    _require_registration_change(request)
    if not request.user.has_perm('yatra.delete_yatrajourney'):
        raise PermissionDenied
    try:
        payload = json.loads(request.body)
        expected = payload['impact']
        if not isinstance(expected, dict) or set(expected) != {'allocations', 'pnrs', 'passengers'} or any(type(value) is not int or value < 0 for value in expected.values()):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        return JsonResponse({'error': 'Review the journey before deleting it.'}, status=400)
    with transaction.atomic():
        get_object_or_404(Yatra.objects.select_for_update(), pk=yatra_id)
        journey = get_object_or_404(YatraJourney.objects.select_for_update(), pk=journey_id, yatra_id=yatra_id)
        if _journey_impact(journey) != expected:
            return JsonResponse({'error': 'Journey assignments changed. Review the updated counts and try again.'}, status=409)
        # TicketPoolEntry uses SET_NULL for ordinary journey removal so a
        # ticket can be moved to another journey. Here the journey itself is
        # being deleted, so remove its saved ticket entries as well; otherwise
        # they incorrectly remain in the pool as "No journey assigned".
        TicketPoolEntry.objects.filter(yatra_id=yatra_id, journey=journey).delete()
        journey.delete()
    return JsonResponse({'deleted': True})


@require_POST
def create_ticket_journey(request, yatra_id):
    _require_registration_change(request)
    if not request.user.has_perm('yatra.add_yatrajourney'):
        raise PermissionDenied
    yatra = get_object_or_404(Yatra, pk=yatra_id)
    try:
        payload = json.loads(request.body)
        train_number = str(payload.get('train_number', '')).strip()
        train_name = str(payload.get('train_name', '')).strip()
        if not re.fullmatch(r'\d{5}', train_number) or not train_name or len(train_name) > 100:
            raise ValueError
        form = TicketJourneyForm(payload)
        if not form.is_valid():
            details = []
            for field, errors in form.errors.items():
                label = form.fields[field].label or field.replace('_', ' ').title() if field in form.fields else 'Journey'
                details.extend(f'{label}: {error}' for error in errors)
            return JsonResponse({'error': ' '.join(details)}, status=400)
    except (ValueError, TypeError, AttributeError):
        return JsonResponse({'error': 'Invalid journey details.'}, status=400)
    with transaction.atomic():
        # Serialize creation for this Yatra, and do not silently create duplicates.
        Yatra.objects.select_for_update().get(pk=yatra.pk)
        values = form.cleaned_data
        if YatraJourney.objects.filter(yatra=yatra, type=values['type'], from_location__iexact=values['from_location'], to_location__iexact=values['to_location'], start_datetime=values['start_datetime'], end_datetime=values['end_datetime']).exists():
            return JsonResponse({'error': 'This journey already exists. Reload and select the existing journey.'}, status=409)
        journey = form.save(commit=False)
        journey.yatra = yatra
        journey.mode_of_travel = 'Train'
        journey.remarks = f'Train {train_number}: {train_name}'
        journey.save()
    return JsonResponse(_journey_data(journey))
