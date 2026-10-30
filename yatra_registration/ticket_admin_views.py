"""Ticket preview and explicitly confirmed Yatra journey creation."""
import json
import re

from django import forms
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_POST

from yatra.models import Yatra, YatraJourney
from yatra_registration.models import YatraRegistration
from yatra_registration.train_ticket import parse_ticket_text


def _require_registration_change(request):
    if not request.user.has_perm('yatra_registration.change_yatraregistration'):
        raise PermissionDenied


def _normalize_name(value):
    return re.sub(r'\s+', ' ', (value or '').strip()).casefold()


@require_POST
def preview_train_ticket(request, yatra_id):
    _require_registration_change(request)
    yatra = get_object_or_404(Yatra, pk=yatra_id)
    upload = request.FILES.get('ticket')
    if not upload or upload.size > 5 * 1024 * 1024:
        return JsonResponse({'error': 'Select a PDF up to 5 MB.'}, status=400)
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
    except ImportError:
        return JsonResponse({'error': 'Ticket reader is not installed. Install requirements.txt.'}, status=503)
    try:
        if upload.read(5) != b'%PDF-':
            raise ValueError('The selected file is not a PDF.')
        upload.seek(0)
        pdf = PdfReader(upload, strict=False)
        if pdf.is_encrypted or len(pdf.pages) > 5:
            raise ValueError('Password-protected PDFs and PDFs over five pages are not supported.')
        ticket = parse_ticket_text('\n'.join(page.extract_text(extraction_mode='layout') or '' for page in pdf.pages))
    except (ValueError, PdfReadError, EOFError):
        return JsonResponse({'error': 'Could not read this ticket. Use a text-based IRCTC PDF with journey and passenger details.'}, status=400)

    registrations = YatraRegistration.objects.filter(
        yatra=yatra, status__in=['partial', 'paid', 'attended']
    ).select_related('registered_for').order_by('registered_for__first_name', 'registered_for__last_name', 'id')
    choices = []
    names = {}
    for reg in registrations:
        profile = reg.registered_for
        regular_name = profile.full_name()
        initiated_name = (profile.initiated_name or '').strip() if profile.is_initiated else ''
        label = regular_name or initiated_name or str(profile.pk)
        choices.append({'id': str(reg.pk), 'name': label, 'member_id': profile.member_id})
        for name in {regular_name, initiated_name} - {''}:
            names.setdefault(_normalize_name(name), set()).add(str(reg.pk))
    for passenger in ticket['passengers']:
        matches = names.get(_normalize_name(passenger['name']), set())
        passenger['suggested_registration'] = next(iter(matches)) if len(matches) == 1 else None
    ticket['registrations'] = choices
    return JsonResponse(ticket)


class TicketJourneyForm(forms.ModelForm):
    class Meta:
        model = YatraJourney
        fields = ('type', 'from_location', 'to_location', 'start_datetime', 'end_datetime')

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('start_datetime') and cleaned.get('end_datetime') and cleaned['end_datetime'] < cleaned['start_datetime']:
            raise forms.ValidationError('Arrival cannot be earlier than departure.')
        return cleaned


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
    start_label = timezone.localtime(journey.start_datetime).strftime('%d %b %Y %H:%M')
    return JsonResponse({'id': str(journey.pk), 'label': f'{journey.get_type_display()}: {journey.from_location} → {journey.to_location} ({start_label}) — Train {train_number} {train_name}'})
