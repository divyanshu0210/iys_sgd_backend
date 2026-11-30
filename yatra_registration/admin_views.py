# yatra_registration/admin_views.py

import json
import re
import uuid

from django.shortcuts import get_object_or_404, render, redirect
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models.functions import Coalesce, Lower
from django.db.models import Value

from yatra.models import (
    Yatra, YatraAccommodation, YatraJourney,
    YatraCustomFieldValue, YatraCustomField
)
from .models import (
    YatraRegistration, RegistrationAccommodation,
    RegistrationJourney, RegistrationCustomFieldValue,
    RailwayPNR, RailwayPNRPassenger, TicketPoolEntry,
)


def _station_code(value):
    match = re.search(r'\(([A-Z0-9]{2,6})\)\s*$', str(value or ''), re.I)
    return match.group(1).upper() if match else ''


@staff_member_required
def bulk_edit_view(request, yatra_id):
    yatra = get_object_or_404(Yatra, id=yatra_id)

    registrations = YatraRegistration.objects.filter(
        yatra=yatra,
        status__in=["partial", "paid", "attended"]
    ).select_related('registered_for').prefetch_related(
        'accommodation_allocations__accommodation',
        'journey_allocations__journey',
        'journey_allocations__railway_pnr_passengers__pnr_record',
        'custom_values__custom_field_value__custom_field',
    ).order_by(
        Lower(Coalesce('registered_for__first_name', Value(''))),
        Lower(Coalesce('registered_for__last_name', Value(''))),
        'id',
    )

    # Pre-build lookup for displaying selected custom field values
    custom_field_assignments = {}
    for reg in registrations:
        custom_field_assignments[reg.id] = {
            cfv.custom_field_value.custom_field_id: cfv.custom_field_value
            for cfv in reg.custom_values.all()
        }

    if request.method == "POST":
        selected_ids = request.POST.getlist("selected_regs")
        target_regs = registrations.filter(id__in=selected_ids)
        updated = 0

        try:
            ticket_payload = json.loads(request.POST.get('ticket_payload') or '[]')
            removed_passengers = json.loads(request.POST.get('removed_ticket_passengers') or '[]')
            deleted_tickets = json.loads(request.POST.get('deleted_tickets') or '[]')
            deleted_managed = json.loads(request.POST.get('deleted_managed') or '[]')
            journey_moves = json.loads(request.POST.get('journey_moves') or '[]')
            if not isinstance(ticket_payload, list):
                raise ValueError
            if not isinstance(removed_passengers, list):
                raise ValueError
            if not isinstance(deleted_tickets, list) or len(deleted_tickets) > 100:
                raise ValueError
            if any(not isinstance(item, dict) or not isinstance(item.get('impact'), dict) for item in deleted_tickets):
                raise ValueError
            deleted_ids = [uuid.UUID(str(item['id'])) for item in deleted_tickets]
            if len(set(deleted_ids)) != len(deleted_ids):
                raise ValueError
            if not isinstance(deleted_managed, list) or len(deleted_managed) > 100:
                raise ValueError
            if any(not isinstance(item, dict) or item.get('kind') not in ('journey', 'accommodation', 'customfield') or not isinstance(item.get('impact'), dict) for item in deleted_managed):
                raise ValueError
            if not isinstance(journey_moves, list) or len(journey_moves) > 100:
                raise ValueError
            if any(not isinstance(item, dict) for item in journey_moves):
                raise ValueError
            journey_moves = [
                {
                    'source_registration': uuid.UUID(str(item['source_registration'])),
                    'target_registration': uuid.UUID(str(item['target_registration'])),
                    'journey_id': uuid.UUID(str(item['journey_id'])),
                }
                for item in journey_moves
            ]
            if any(item['source_registration'] == item['target_registration'] for item in journey_moves):
                raise ValueError
            if len({(item['source_registration'], item['journey_id']) for item in journey_moves}) != len(journey_moves):
                raise ValueError
            managed_keys = [(item['kind'], uuid.UUID(str(item['id']))) for item in deleted_managed]
            if len(set(managed_keys)) != len(managed_keys):
                raise ValueError
            removed_passengers = {uuid.UUID(str(value)) for value in removed_passengers}
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            messages.error(request, 'The ticket review data was invalid. Please upload and review the PDF again.')
            return redirect(request.path)
        if deleted_tickets and not request.user.has_perm('yatra_registration.change_yatraregistration'):
            raise PermissionDenied
        managed_models = {'journey': YatraJourney, 'accommodation': YatraAccommodation, 'customfield': YatraCustomField}
        if deleted_managed and not request.user.has_perm('yatra_registration.change_yatraregistration'):
            raise PermissionDenied
        for kind, _ in managed_keys:
            if not request.user.has_perm(f'yatra.delete_{managed_models[kind]._meta.model_name}'):
                raise PermissionDenied
        if not selected_ids and not deleted_tickets and not deleted_managed and not journey_moves:
            messages.warning(request, "No devotees selected.")
            return redirect(request.path)

        selected_reg_ids = {str(reg.pk) for reg in target_regs}
        move_reg_ids = {
            str(value)
            for item in journey_moves
            for value in (item['source_registration'], item['target_registration'])
        }
        if not move_reg_ids.issubset(selected_reg_ids):
            messages.error(request, 'Select both the current and target devotee before saving a journey move.')
            return redirect(request.path)

        # ------------------ Preload all possible objects ------------------
        # Existing accommodations and journeys for all selected registrations
        acc_allocs = RegistrationAccommodation.objects.filter(
            registration__in=target_regs
        ).select_related('accommodation')
        acc_alloc_map = {str(a.id): a for a in acc_allocs}

        journey_allocs = RegistrationJourney.objects.filter(
            registration__in=target_regs
        ).select_related('journey')
        journey_alloc_map = {str(j.id): j for j in journey_allocs}

        # All new accommodation/journey IDs in POST
        new_acc_ids = set()
        new_journey_ids = set()
        new_cf_val_ids = set()
        for key, val in request.POST.items():
            if key.startswith("new_acc_id_"):
                new_acc_ids.add(val)
            elif key.startswith("new_journey_id_"):
                new_journey_ids.add(val)
            elif key.startswith("cf_") and val:
                new_cf_val_ids.add(val)
        new_journey_ids.update(
            str(ticket.get('journey_id'))
            for ticket in ticket_payload
            if ticket.get('journey_id')
        )

        # Preload all new accommodation, journey, custom values
        acc_objs = YatraAccommodation.objects.filter(id__in=new_acc_ids)
        acc_obj_map = {str(a.id): a for a in acc_objs}

        journey_objs = YatraJourney.objects.filter(yatra=yatra, id__in=new_journey_ids)
        journey_obj_map = {str(j.id): j for j in journey_objs}

        cf_val_objs = YatraCustomFieldValue.objects.filter(id__in=new_cf_val_ids)
        cf_val_map = {str(c.id): c for c in cf_val_objs}

        with transaction.atomic():
            from .ticket_admin_views import _managed_impact, _managed_removal_state
            Yatra.objects.select_for_update().get(pk=yatra.pk)
            move_allocations = {}
            if journey_moves:
                move_journey_ids = {item['journey_id'] for item in journey_moves}
                move_source_ids = {item['source_registration'] for item in journey_moves}
                locked_moves = list(
                    RegistrationJourney.objects.select_for_update().filter(
                        registration_id__in=move_source_ids,
                        journey_id__in=move_journey_ids,
                        registration__yatra=yatra,
                    )
                )
                move_allocations = {
                    (allocation.registration_id, allocation.journey_id): allocation
                    for allocation in locked_moves
                }
                for item in journey_moves:
                    source_key = (item['source_registration'], item['journey_id'])
                    target_exists = RegistrationJourney.objects.filter(
                        registration_id=item['target_registration'],
                        journey_id=item['journey_id'],
                        registration__yatra=yatra,
                    ).exists()
                    if source_key not in move_allocations or target_exists:
                        messages.error(request, 'A journey move is no longer valid. Refresh the page and try again.')
                        return redirect(request.path)
            managed_objects = []
            for deletion, (kind, object_id) in zip(deleted_managed, managed_keys):
                obj = managed_models[kind].objects.select_for_update().filter(yatra=yatra, pk=object_id).first()
                if not obj or _managed_impact(kind, obj) != deletion['impact'] or _managed_removal_state(kind, obj) != deletion.get('removal_state'):
                    messages.error(request, 'A managed item or its assignments changed. Refresh and review your changes before saving.')
                    return redirect(request.path)
                if kind == 'customfield' and deletion['impact'].get('values') and not request.user.has_perm('yatra.delete_yatracustomfieldvalue'):
                    raise PermissionDenied
                if kind == 'journey' and (str(obj.pk) in new_journey_ids or any(str(ticket.get('journey_id') or '') == str(obj.pk) for ticket in ticket_payload) or any(str(ticket.get('journey_id') or '') == str(obj.pk) for ticket in deleted_tickets)):
                    messages.error(request, 'A journey pending removal also has pending ticket or journey changes. Undo one of those changes before saving.')
                    return redirect(request.path)
                if kind == 'accommodation' and str(obj.pk) in new_acc_ids:
                    messages.error(request, 'An accommodation pending removal also has a new assignment. Undo one of those changes before saving.')
                    return redirect(request.path)
                managed_objects.append((kind, obj))
            # Check all removals before changing any rows, including the journey
            # and exact passenger assignments the user saw when marking them.
            locked_entries = {str(entry.pk): entry for entry in TicketPoolEntry.objects.select_for_update().filter(yatra=yatra, pk__in=deleted_ids)}
            deletion_allocations = {}
            for deletion in deleted_tickets:
                entry = locked_entries.get(str(deletion['id']))
                if not entry or str(entry.journey_id or '') != str(deletion.get('journey_id') or '') or entry.pnr != deletion.get('pnr'):
                    messages.error(request, 'A ticket changed or was removed. Refresh and review your changes before saving.')
                    return redirect(request.path)
                rows = RailwayPNRPassenger.objects.select_for_update(of=('self',)).filter(
                    pnr_record__journey_id=entry.journey_id, pnr_record__pnr=entry.pnr,
                    registration_journey__journey_id=entry.journey_id,
                    registration_journey__registration__yatra=yatra,
                ) if entry.journey_id else RailwayPNRPassenger.objects.none()
                assigned = list(rows.values_list('pk', 'registration_journey_id'))
                deletion_allocations[str(entry.pk)] = {allocation_id for _, allocation_id in assigned}
                impact = {'passenger_assignments': len(assigned), 'passenger_ids': sorted(f'{pk}:{allocation_id}' for pk, allocation_id in assigned)}
                if deletion['impact'] != impact or any(str(ticket.get('pool_entry_id') or '') == str(entry.pk) for ticket in ticket_payload):
                    messages.error(request, 'Ticket assignments changed or are under review. Refresh and review your changes before saving.')
                    return redirect(request.path)
            selected_reg_ids = {str(reg.pk) for reg in target_regs}
            for ticket in ticket_payload:
                for passenger in ticket.get('passengers', []):
                    new_registration = str(passenger.get('registration') or '')
                    if not new_registration and not passenger.get('explicit_unassign'):
                        continue
                    previous_registration = str(passenger.get('assigned_registration') or '')
                    existing = RailwayPNRPassenger.objects.select_for_update(of=('self',)).filter(
                        pnr_record__journey_id=ticket.get('journey_id'), pnr_record__pnr=ticket.get('pnr'),
                        serial_number=passenger.get('serial_number'),
                    ).select_related('registration_journey').first()
                    actual_registration = str(existing.registration_journey.registration_id) if existing and existing.registration_journey_id else ''
                    if actual_registration != previous_registration or (previous_registration and previous_registration != new_registration and previous_registration not in selected_reg_ids):
                        messages.error(request, 'A ticket assignment changed. Refresh and review it again before saving.')
                        return redirect(request.path)

            # Only detach passengers belonging to selected registrations in
            # this Yatra. The shared PNR and its other passengers remain.
            RailwayPNRPassenger.objects.filter(
                pk__in=removed_passengers,
                registration_journey__registration__in=target_regs,
                registration_journey__journey__yatra=yatra,
            ).update(registration_journey=None)
            for reg in target_regs:
                changed = False

                # ------------------ ACCOMMODATIONS ------------------
                keep_acc_uuids = [
                    k.split('_')[-1] for k in request.POST if k.startswith(f'keep_acc_{reg.id}_')
                ]
                deleted_acc = reg.accommodation_allocations.exclude(id__in=keep_acc_uuids).delete()[0]
                if deleted_acc:
                    changed = True

                # Update existing allocations
                to_update_acc = []
                for key in request.POST:
                    if key.startswith("acc_room_"):
                        alloc_id = key.split("_")[-1]
                        if alloc_id not in keep_acc_uuids:
                            continue
                        alloc = acc_alloc_map.get(alloc_id)
                        if not alloc or alloc.registration_id != reg.id:
                            continue
                        new_room = request.POST.get(f"acc_room_{alloc_id}", "").strip() or None
                        new_bed = request.POST.get(f"acc_bed_{alloc_id}", "").strip() or None
                        if alloc.room_number != new_room or alloc.bed_number != new_bed:
                            alloc.room_number = new_room
                            alloc.bed_number = new_bed
                            to_update_acc.append(alloc)
                            changed = True
                if to_update_acc:
                    RegistrationAccommodation.objects.bulk_update(to_update_acc, ["room_number", "bed_number"])

                # Add new allocations
                new_acc_alloc_objs = []
                # For new accommodations
                for key, value in request.POST.items():
                    if key.startswith("new_acc_id_"):
                        # key = "new_acc_id_<reg_id>_<uid>"
                        rest = key[len("new_acc_id_"):]  # "<reg_id>_<uid>"
                        reg_in_key, uid = rest.split("_", 1)  # only split first "_"
                        if str(reg.id) != reg_in_key:
                            continue

                        acc_uuid = value
                        try:
                            # acc_obj = YatraAccommodation.objects.get(id=acc_uuid)
                            acc_obj = acc_obj_map.get(acc_uuid)
                        except YatraAccommodation.DoesNotExist:
                            continue

                        room = request.POST.get(f"new_acc_room_{reg.id}_{uid}", "").strip() or None
                        bed = request.POST.get(f"new_acc_bed_{reg.id}_{uid}", "").strip() or None

                        new_acc_alloc_objs.append(
                            RegistrationAccommodation(
                                registration=reg,
                                accommodation=acc_obj,
                                room_number=room,
                                bed_number=bed
                            )
                        )
                        changed = True


                if new_acc_alloc_objs:
                    RegistrationAccommodation.objects.bulk_create(new_acc_alloc_objs)

                # ------------------ JOURNEYS ------------------
                keep_journey_uuids = [
                    k.split("_")[-1] for k in request.POST if k.startswith(f"keep_journey_{reg.id}_")
                ]
                deleted_journey = reg.journey_allocations.exclude(id__in=keep_journey_uuids).delete()[0]
                if deleted_journey:
                    changed = True

                # Update existing allocations
                to_update_journey = []
                for key in request.POST:
                    if key.startswith("veh_"):
                        alloc_id = key.split("_")[-1]
                        if alloc_id not in keep_journey_uuids:
                            continue
                        alloc = journey_alloc_map.get(alloc_id)
                        if not alloc or alloc.registration_id != reg.id:
                            continue
                        new_veh = request.POST.get(f"veh_{alloc_id}", "").strip() or None
                        new_seat = request.POST.get(f"seat_{alloc_id}", "").strip() or None
                        if alloc.vehicle_number != new_veh or alloc.seat_number != new_seat:
                            alloc.vehicle_number = new_veh
                            alloc.seat_number = new_seat
                            to_update_journey.append(alloc)
                            changed = True
                if to_update_journey:
                    RegistrationJourney.objects.bulk_update(to_update_journey, ["vehicle_number", "seat_number"])

                # Add new journeys
                new_journey_alloc_objs = []
                # For new journeys
                for key, value in request.POST.items():
                    if key.startswith("new_journey_id_"):
                        rest = key[len("new_journey_id_"):]  # "<reg_id>_<uid>"
                        reg_in_key, uid = rest.split("_", 1)
                        if str(reg.id) != reg_in_key:
                            continue

                        journey_uuid = value
                        try:
                            # journey_obj = YatraJourney.objects.get(id=journey_uuid)
                            journey_obj = journey_obj_map.get(journey_uuid)
                        except YatraJourney.DoesNotExist:
                            continue

                        vehicle = request.POST.get(f"new_veh_{reg.id}_{uid}", "").strip() or None
                        seat = request.POST.get(f"new_seat_{reg.id}_{uid}", "").strip() or None

                        new_journey_alloc_objs.append(
                            RegistrationJourney(
                                registration=reg,
                                journey=journey_obj,
                                vehicle_number=vehicle,
                                seat_number=seat
                            )
                        )
                        changed = True

                if new_journey_alloc_objs:
                    RegistrationJourney.objects.bulk_create(new_journey_alloc_objs)

                # ------------------ CUSTOM FIELDS ------------------
                new_cf_vals = []
                for cf in yatra.custom_fields.all():
                    val_id = request.POST.get(f"cf_{cf.id}_{reg.id}")
                    current = reg.custom_values.filter(custom_field=cf).first()
                    current_val_id = str(current.custom_field_value_id) if current else None
                    if val_id != current_val_id:
                        if val_id:
                            value_obj = cf_val_map.get(val_id)
                            if value_obj:
                                new_cf_vals.append(
                                    RegistrationCustomFieldValue(
                                        registration=reg,
                                        custom_field=value_obj.custom_field,
                                        custom_field_value=value_obj
                                    )
                                )
                                changed = True
                        else:
                            reg.custom_values.filter(custom_field=cf).delete()
                            changed = True
                if new_cf_vals:
                    # Avoid duplicates
                    RegistrationCustomFieldValue.objects.bulk_create(new_cf_vals, ignore_conflicts=True)

                if changed:
                    updated += 1

            # Move the existing allocation after ordinary row processing so
            # the source allocation is not deleted and the target row cannot
            # accidentally remove it for lacking a posted keep field.
            for item in journey_moves:
                allocation = move_allocations[(item['source_registration'], item['journey_id'])]
                allocation.registration_id = item['target_registration']
                allocation.save(update_fields=['registration'])
                updated += 1

            # ------------------ RAILWAY PNRs ------------------
            # A logical YatraJourney may contain several ticket PNRs when
            # confirmed seats were obtained for separate route segments.
            for ticket in ticket_payload:
                journey_id = str(ticket.get('journey_id') or '')
                pnr = str(ticket.get('pnr') or '').strip()
                journey = journey_obj_map.get(journey_id)
                if not journey or not re.fullmatch(r'\d{10}', pnr):
                    raise ValueError('Invalid journey or PNR in ticket review data.')
                if ticket.get('pool_entry_id') and not TicketPoolEntry.objects.filter(
                    pk=ticket['pool_entry_id'], yatra=yatra, pnr=pnr, journey=journey,
                ).exists():
                    raise ValueError('The saved ticket is not linked to this journey.')

                assignments = {
                    str(item.get('serial_number')): item
                    for item in ticket.get('passengers', [])
                    if item.get('registration')
                }
                pnr_record, _ = RailwayPNR.objects.update_or_create(
                    journey=journey,
                    pnr=pnr,
                    defaults={
                        'train_number': str(ticket.get('train_number') or ''),
                        'train_name': str(ticket.get('train_name') or ''),
                        'from_location': str(ticket.get('from_location') or ''),
                        'to_location': str(ticket.get('to_location') or ''),
                        'journey_date': ticket.get('journey_date') or None,
                        'class_code': str(ticket.get('class_code') or ''),
                        'quota': str(ticket.get('quota') or ''),
                        'chart_status': str(ticket.get('chart_status') or ''),
                        'raw_response': ticket,
                    },
                )
                for passenger in ticket.get('passengers', []):
                    serial = int(passenger.get('serial_number'))
                    assignment = assignments.get(str(serial))
                    registration_journey = None
                    if assignment:
                        registration_id = str(assignment.get('registration') or '')
                        if registration_id not in {str(reg.id) for reg in target_regs}:
                            raise ValueError('Ticket assignment contains an unselected registration.')
                        registration_journey = RegistrationJourney.objects.filter(
                            registration_id=registration_id,
                            journey=journey,
                        ).first()
                        if registration_journey is None:
                            raise ValueError('Ticket assignment has no selected journey allocation.')
                    defaults = {
                        'ticket_name': str(passenger.get('name') or ''),
                        'booking_status': str(passenger.get('booking_status') or ''),
                        'booking_details': str(passenger.get('booking_details') or ''),
                        'current_status': str(passenger.get('status') or ''),
                        'current_details': str(passenger.get('current_details') or passenger.get('status') or ''),
                        'coach': str(passenger.get('coach') or ''),
                        'berth_number': str(passenger.get('berth_number') or ''),
                        'berth_code': str(passenger.get('berth_code') or ''),
                        'raw_data': passenger,
                    }
                    # An unmatched row in a later import must not silently
                    # erase a previously confirmed passenger mapping.
                    if registration_journey:
                        defaults['registration_journey'] = registration_journey
                    elif passenger.get('explicit_unassign') is True:
                        previous_registration = str(passenger.get('assigned_registration') or '')
                        if previous_registration not in {str(reg.id) for reg in target_regs}:
                            raise ValueError('Ticket removal contains an unselected registration.')
                        existing = RailwayPNRPassenger.objects.filter(pnr_record=pnr_record, serial_number=serial).select_related('registration_journey').first()
                        if not existing or not existing.registration_journey or str(existing.registration_journey.registration_id) != previous_registration:
                            raise ValueError('The passenger assignment changed. Refresh and review the ticket again.')
                        defaults['registration_journey'] = None
                    RailwayPNRPassenger.objects.update_or_create(
                        pnr_record=pnr_record,
                        serial_number=serial,
                        defaults=defaults,
                    )

            for entry in locked_entries.values():
                if entry.journey_id:
                    RegistrationJourney.objects.filter(pk__in=deletion_allocations[str(entry.pk)], vehicle_number=entry.pnr).update(vehicle_number=None, seat_number=None)
                    RailwayPNR.objects.filter(journey_id=entry.journey_id, pnr=entry.pnr).delete()
                entry.delete()
            for kind, obj in managed_objects:
                if kind == 'journey':
                    TicketPoolEntry.objects.filter(yatra=yatra, journey=obj).delete()
                obj.delete()

        messages.success(request, f"Saved changes: {updated} devotee(s) updated, {len(deleted_tickets)} ticket(s) and {len(deleted_managed)} managed item(s) removed.")
        return redirect(f'{request.path}?saved=1')

    # Assigned PNR cards follow the boarding-station order in the full train
    # route. This is intentionally separate from sidebar ticket-pool sorting.
    ticket_route_orders = {}
    ticket_stat_filters = {}
    for reg in registrations:
        for allocation in reg.journey_allocations.all():
            journey_filters = ticket_stat_filters.setdefault(str(allocation.journey_id), {
                'name_mismatch': {'registration_ids': [], 'passenger_ids': []},
                'not_fully_confirmed': {'registration_ids': [], 'passenger_ids': []},
                'rac': {'registration_ids': [], 'passenger_ids': []},
                'waiting': {'registration_ids': [], 'passenger_ids': []},
            })
            journey_statuses = set()
            for passenger in allocation.railway_pnr_passengers.all():
                raw_response = passenger.pnr_record.raw_response or {}
                if not isinstance(raw_response, dict):
                    raw_response = {}
                route = raw_response.get('route_stations') or raw_response.get('route') or []
                if not isinstance(route, list):
                    route = []
                route = [stop for stop in route if isinstance(stop, dict)]
                positions = {
                    str(stop.get('code') or stop.get('stnCode') or '').upper(): index
                    for index, stop in enumerate(route)
                    if stop.get('code') or stop.get('stnCode')
                }
                ticket_route_orders[str(passenger.id)] = positions.get(
                    _station_code(passenger.pnr_record.from_location),
                    999999,
                )
                status = (passenger.current_status or passenger.current_details or '').upper()
                category = 'rac' if 'RAC' in status else 'waiting' if 'WAIT' in status or 'WL' in status else 'confirmed' if 'CNF' in status or 'CONF' in status else 'unknown'
                journey_statuses.add(category)
                if category in ('rac', 'waiting'):
                    journey_filters[category]['registration_ids'].append(str(reg.id))
                    journey_filters[category]['passenger_ids'].append(str(passenger.id))
                registered_name = re.sub(r'\s+', ' ', reg.registered_for.full_name() or '').strip().casefold()
                ticket_name = re.sub(r'\s+', ' ', passenger.ticket_name or '').strip().casefold()
                if registered_name and ticket_name and registered_name != ticket_name:
                    journey_filters['name_mismatch']['registration_ids'].append(str(reg.id))
                    journey_filters['name_mismatch']['passenger_ids'].append(str(passenger.id))
            if journey_statuses and journey_statuses != {'confirmed'}:
                journey_filters['not_fully_confirmed']['registration_ids'].append(str(reg.id))
            for filter_data in journey_filters.values():
                for key in filter_data:
                    filter_data[key] = sorted(set(filter_data[key]))

    # GET request — show form
    context = {
        'title': f"Bulk Edit — {yatra.title} ({registrations.count()} devotees)",
        'yatra': yatra,
        'registrations': registrations,
        'accommodations': YatraAccommodation.objects.filter(yatra=yatra),
        'journeys': YatraJourney.objects.filter(yatra=yatra),
        'custom_fields': yatra.custom_fields.all().prefetch_related('values'),
        'custom_field_assignments': custom_field_assignments,
        'ticket_route_orders': ticket_route_orders,
        'ticket_stat_filters': ticket_stat_filters,
        'opts': YatraRegistration._meta,
    }

    return render(request, "admin/yatra_registration/bulk_edit.html", context)
