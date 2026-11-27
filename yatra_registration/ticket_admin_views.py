"""Ticket preview and explicitly confirmed Yatra journey creation."""
import json
import re
import hashlib
import uuid
import logging

from django import forms
from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.db import transaction
from django.http import FileResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_POST, require_http_methods

from yatra.models import Yatra, YatraJourney
from yatra_registration.models import (
    RailwayPNR,
    RailwayPNRPassenger,
    RegistrationJourney,
    TicketDocument,
    TicketPoolEntry,
    YatraRegistration,
)
from helpers.railkit import RailKitError, get_train_info
from yatra_registration.train_ticket import group_ticket_segments, parse_ticket_document

logger = logging.getLogger(__name__)


def _require_registration_change(request):
    if not request.user.has_perm('yatra_registration.change_yatraregistration'):
        raise PermissionDenied


def _normalize_name(value):
    return re.sub(r'\s+', ' ', (value or '').strip()).casefold()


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


def _apply_saved_passenger_assignments(entry, ticket):
    if not entry.journey_id:
        return
    saved = RailwayPNRPassenger.objects.filter(
        pnr_record__journey_id=entry.journey_id, pnr_record__pnr=entry.pnr,
        registration_journey__isnull=False,
    ).select_related('registration_journey')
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
                entry, _ = TicketPoolEntry.objects.get_or_create(
                    yatra=yatra, pnr=ticket['pnr'],
                    defaults={'document': saved_documents[digest], 'ticket_data': stored_data},
                )
                ticket['pool_entry_id'] = str(entry.pk)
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
    for row in RailwayPNRPassenger.objects.filter(
        pnr_record__journey__yatra=yatra, registration_journey__isnull=False,
    ).values_list('pnr_record__pnr', 'pnr_record__journey_id', 'serial_number', 'id', 'ticket_name'):
        assigned.setdefault((row[0], row[1]), {})[row[2]] = {'id': str(row[3]), 'serial_number': row[2], 'name': row[4]}
    result = []
    for entry in entries:
        passengers = entry.ticket_data.get('passengers', [])
        matched = assigned.get((entry.pnr, entry.journey_id), {})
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
            'unmatched_names': unmatched,
            'assigned_passengers': list(matched.values()),
            'passenger_count': len(passengers),
        })
    return JsonResponse({'tickets': result})


def _ticket_ids(payload):
    ids = payload.get('ticket_ids')
    if not isinstance(ids, list) or not ids or len(ids) > 100:
        raise ValueError
    parsed = [uuid.UUID(str(value)) for value in ids]
    if len(set(parsed)) != len(parsed):
        raise ValueError
    return parsed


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
    for entry, ticket in zip(entries, tickets):
        _apply_saved_passenger_assignments(entry, ticket)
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
    except (TypeError, ValueError, AttributeError):
        return JsonResponse({'error': 'Choose a journey and saved tickets.'}, status=400)
    with transaction.atomic():
        journey = get_object_or_404(YatraJourney.objects.select_for_update(), pk=journey_id, yatra=yatra)
        entries = list(TicketPoolEntry.objects.select_for_update().filter(yatra=yatra, pk__in=ids))
        if len(entries) != len(ids):
            return JsonResponse({'error': 'Some tickets are unavailable in this Yatra.'}, status=404)
        if any(entry.journey_id and entry.journey_id != journey.pk for entry in entries):
            return JsonResponse({'error': 'A ticket is already linked to a different journey. Review its existing assignment first.'}, status=409)
        TicketPoolEntry.objects.filter(pk__in=ids, yatra=yatra, journey__isnull=True).update(journey=journey)
    return JsonResponse({'linked': len(ids)})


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
