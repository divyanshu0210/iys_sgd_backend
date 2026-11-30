import re

from django.http import JsonResponse
from django.shortcuts import render
from django.views import View
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from django.shortcuts import get_object_or_404
from yatra.serializers import *
from yatra_substitution.models import SubstitutionRequest
from .models import *
from userProfile.serializers import *
from .serializers import *
from userProfile.models import *
from userProfile.scopes import can_access_profile, profiles_for_reviewer, reviewers_for_profile
from payment.models import *
from yatra_registration.notifications import (
    notify_yatra_approval_request,
    notify_yatra_eligibility_decision,
    notify_yatra_approval_update,
)
from .models import YatraRegistration
from django.db.models import (
    F, Value, CharField, OuterRef, Exists, Q, Prefetch
)
from django.db.models.functions import Concat, Lower
from django.utils import timezone
from django.db import transaction
from uuid import UUID
from .payment_rules import payment_block_reason
from django.contrib.admin.views.decorators import staff_member_required
from django.utils.decorators import method_decorator
from helpers.railkit import PNR_REFRESH_COOLDOWN, RailKitError, refresh_pnr_record


def _ticket_boarding_route_order(passenger):
    """Return the ticket's boarding-station position in its train route."""
    raw_response = passenger.pnr_record.raw_response or {}
    if not isinstance(raw_response, dict):
        return 10**6
    route = raw_response.get('route_stations') or raw_response.get('route') or []
    if not isinstance(route, list):
        return 10**6
    positions = {
        str(stop.get('stnCode') or stop.get('code') or '').upper(): index
        for index, stop in enumerate(route)
        if isinstance(stop, dict) and (stop.get('stnCode') or stop.get('code'))
    }
    match = re.search(r'\(([A-Z0-9]{2,6})\)\s*$', passenger.pnr_record.from_location or '', re.I)
    return positions.get(match.group(1).upper(), 10**6) if match else 10**6


def _passenger_status_is_confirmed(passenger):
    return bool(re.search(
        r'\b(?:CNF|CONFIRMED)\b',
        f'{passenger.current_status or ""} {passenger.current_details or ""}',
        re.IGNORECASE,
    ))


def _user_pnr_needs_refresh(passengers):
    return not passengers or any(
        not _passenger_status_is_confirmed(passenger)
        for passenger in passengers
    )


def _travel_journey_payload(registration, request):
    """Build the journey portion used by the travel-info modal from fresh DB rows."""
    allocations = registration.journey_allocations.prefetch_related(
        "railway_pnr_passengers__pnr_record",
    ).all()
    return [
        {
            "journey": JourneySerializer(
                allocation.journey,
                context={"request": request},
            ).data,
            "vehicle_number": allocation.vehicle_number,
            "seat_number": allocation.seat_number,
            "ticket_segments": [
                {
                    "pnr": passenger.pnr_record.pnr,
                    "train_number": passenger.pnr_record.train_number,
                    "train_name": passenger.pnr_record.train_name,
                    "from_location": passenger.pnr_record.from_location,
                    "to_location": passenger.pnr_record.to_location,
                    "serial_number": passenger.serial_number,
                    "ticket_name": passenger.ticket_name,
                    "status": passenger.current_status or passenger.current_details or passenger.booking_status,
                    "details": passenger.current_details or passenger.current_status or passenger.booking_details,
                    "coach": passenger.coach,
                    "berth_number": passenger.berth_number,
                    "berth_code": passenger.berth_code,
                    "pnr_last_checked_at": (
                        passenger.pnr_record.last_checked_at.isoformat()
                        if passenger.pnr_record.last_checked_at else None
                    ),
                    "pnr_status_locked": passenger.pnr_record.status_locked,
                    "pnr_refresh_cooldown_seconds": int(PNR_REFRESH_COOLDOWN.total_seconds()),
                }
                for passenger in sorted(
                    allocation.railway_pnr_passengers.all(),
                    key=_ticket_boarding_route_order,
                )
            ],
        }
        for allocation in allocations
    ]


class RefreshTravelInfoView(APIView):
    """Refresh only one profile's unlocked/non-confirmed travel PNRs."""

    permission_classes = [IsAuthenticated]

    def post(self, request, yatra_id):
        profile_id = request.data.get("profile_id")
        if not profile_id:
            return Response({"error": "profile_id is required"}, status=400)

        yatra = get_object_or_404(Yatra, pk=yatra_id)
        requester = request.user.profile
        target = get_object_or_404(Profile, pk=profile_id)
        if (
            not request.user.is_staff
            and target.pk != requester.pk
            and not can_access_profile(requester, target)
        ):
            return Response({"error": "You do not have access to this profile."}, status=403)

        registration = get_object_or_404(
            YatraRegistration.objects.filter(
                yatra=yatra,
                registered_for=target,
            ).prefetch_related(
                "journey_allocations__railway_pnr_passengers__pnr_record",
            )
        )

        passengers_by_pnr = {}
        for allocation in registration.journey_allocations.all():
            for passenger in allocation.railway_pnr_passengers.all():
                passengers_by_pnr.setdefault(passenger.pnr_record_id, []).append(passenger)

        refreshed = []
        skipped = []
        errors = []
        pnr_records = {
            passenger.pnr_record_id: passenger.pnr_record
            for passengers in passengers_by_pnr.values()
            for passenger in passengers
        }
        for pnr_id, pnr_record in pnr_records.items():
            if not _user_pnr_needs_refresh(passengers_by_pnr.get(pnr_id, [])):
                skipped.append(pnr_record.pnr)
                continue
            try:
                before = pnr_record.last_checked_at
                refreshed_record = refresh_pnr_record(pnr_record)
                if refreshed_record.last_checked_at != before:
                    refreshed.append(pnr_record.pnr)
                else:
                    skipped.append(pnr_record.pnr)
            except RailKitError as exc:
                errors.append({"pnr": pnr_record.pnr, "message": str(exc)})

        return Response({
            "refreshed_pnrs": refreshed,
            "skipped_pnrs": skipped,
            "errors": errors,
            "journey": _travel_journey_payload(registration, request),
        })


def active_registration_phase(yatra, on_date=None):
    """Use the first installment as the registration window."""
    on_date = on_date or timezone.localdate()
    phases = []
    for phase in yatra.registration_phases.prefetch_related('installments'):
        first = next(iter(phase.installments.all()), None)
        if first and first.start_date and first.start_date <= on_date and (not first.end_date or first.end_date >= on_date):
            phases.append((first.start_date, phase.pk, phase))
    return max(phases, default=(None, None, None))[2]


def phase_for_registration(yatra, registration=None):
    """Keep an existing registration on its original phase forever."""
    if registration and registration.is_complimentary:
        return registration.phase
    if registration and registration.phase_id:
        has_phase_installment = registration.installments.filter(
            Q(is_paid=True) | (Q(payment__isnull=False) & ~Q(payment__proof='')),
            installment__phase_id=registration.phase_id,
        ).exists()
        if has_phase_installment:
            return registration.phase

        # A registration row without a phase installment has not actually
        # started that phase. It may move to the currently active phase.
        return active_registration_phase(yatra)

    if registration:
        existing_phase = (
            registration.installments
            .filter(Q(is_paid=True) | (Q(payment__isnull=False) & ~Q(payment__proof='')), installment__phase__isnull=False)
            .select_related("installment__phase")
            .first()
        )
        if existing_phase:
            return existing_phase.installment.phase

        # Preserve genuinely submitted legacy payments; an abandoned checkout
        # can move to the currently open phase.
        if registration.installments.filter(Q(is_paid=True) | (Q(payment__isnull=False) & ~Q(payment__proof='')), installment__phase__isnull=True).exists():
            return None
        return active_registration_phase(yatra)

    return active_registration_phase(yatra)


def installments_for_phase(yatra, phase=None):
    queryset = phase.installments if phase else yatra.installments.filter(phase__isnull=True)
    return list(queryset.all())


def phase_payload(phase):
    return RegistrationPhaseSummarySerializer(phase).data if phase else None


class YatraEligibilityView(APIView):
    """
    GET /yatras/<yatra_id>/eligibility/:
    List all profiles (self + mentees) with their current eligibility status for this Yatra.
    
    POST /yatras/<yatra_id>/eligibility/:
    Approve/reject eligibility for profiles.
    Expects: {
        "profile_ids": [id1, id2, ...],
        "action": "approve" | "reject",
        "notes": "Optional notes for approval"
    }
    """
    permission_classes = [IsAuthenticated]

    # def get(self, request, yatra_id):
    #     yatra = get_object_or_404(Yatra, id=yatra_id)
    #     mentor = request.user.profile

    #     # === 1. Get approved mentees from MentorRequest ===
    #     approved_requests = MentorRequest.objects.filter(
    #         to_mentor=mentor,
    #         is_approved=True
    #     ).select_related('from_user')
    #     mentees = [req.from_user for req in approved_requests]

    #     # === 2. Include self (mentor) in the list ===
    #     all_profiles = mentees + [mentor]  # self is always included

    #     # === 3. Build eligibility map ===
    #     profile_ids = [p.id for p in all_profiles]
    #     eligibilities = YatraEligibility.objects.filter(
    #         yatra=yatra,
    #         profile__id__in=profile_ids
    #     ).select_related('profile', 'approved_by')
    #     eligibility_map = {el.profile_id: el for el in eligibilities}

    #     serializer = ProfileFastSerializer(
    #     all_profiles,
    #     many=True,
    #     context={'request': request}
    #     )
    #     profiles_data = serializer.data

    #     # === 4. Build response data ===
    #     data = []
    #     for profile in all_profiles:
    #         profile_id = str(profile.id)
    #         el = eligibility_map.get(profile.id)

    #     # Append extra fields using index (safest)
    #     for idx, profile in enumerate(all_profiles):
    #         el = eligibility_map.get(profile.id)
    #         profiles_data[idx].update({
    #             'is_approved': el.is_approved if el else False,
    #             'approved_by': str(el.approved_by.member_id) if el and el.approved_by else None,
    #             'approved_at': el.approved_at.isoformat() if el and el.approved_at else None,
    #             'is_self': profile == mentor,
    #         })

    #     return Response({
    #     'yatra': {
    #         'id': str(yatra.id),
    #         'title': yatra.title,
    #     },
    #     'profiles': profiles_data,
    #     'total_mentees': len(mentees),
    #     'includes_self': True,
    # }, status=200)

    def get(self, request, yatra_id):
        yatra = get_object_or_404(Yatra, id=yatra_id)
        mentor = request.user.profile

        # =====================================================
        # 1. GET APPROVED MENTEE IDS (FAST)
        # =====================================================
        mentee_ids = list(profiles_for_reviewer(mentor))

        # Always include self
        profile_ids = mentee_ids + [mentor.id]

        # =====================================================
        # 2. FETCH ALL PROFILES IN ONE QUERY
        # =====================================================
        profiles_qs = (
            Profile.objects
            .filter(id__in=profile_ids)
            .select_related('user', 'mentor')
            .order_by(Lower('first_name'), Lower('last_name'), 'id')
        )

        # Return profiles alphabetically, with the logged-in user's profile last.
        profiles = sorted(
            profiles_qs,
            key=lambda profile: (
                profile.id == mentor.id,
                (profile.first_name or "").lower(),
                (profile.last_name or "").lower(),
                str(profile.id),
            ),
        )

        # =====================================================
        # 3. FETCH ELIGIBILITY (MINIMAL)
        # =====================================================
        eligibilities = (
            YatraEligibility.objects
            .filter(yatra=yatra, profile_id__in=profile_ids)
            .select_related('approved_by')
            .only('profile_id', 'is_approved', 'approved_by', 'approved_at')
        )
        eligibility_map = {e.profile_id: e for e in eligibilities}

        # =====================================================
        # 4. SERIALIZE (FAST SERIALIZER)
        # =====================================================
        serializer = ProfileFastSerializer(
            profiles,
            many=True,
            context={'request': request}
        )
        profiles_data = serializer.data

        # =====================================================
        # 5. MERGE ELIGIBILITY DATA (O(N), NO DB)
        # =====================================================
        for idx, profile in enumerate(profiles):
            el = eligibility_map.get(profile.id)

            profiles_data[idx].update({
                'is_approved': el.is_approved if el else False,
                'approved_by': (
                    str(el.approved_by.member_id)
                    if el and el.approved_by else None
                ),
                'approved_at': (
                    el.approved_at.isoformat()
                    if el and el.approved_at else None
                ),
                # ``approved_at`` is also the legacy eligibility creation
                # timestamp (the model predates a separate created_at field).
                # Expose it explicitly for pending approval requests.
                'request_created_at': (
                    el.approved_at.isoformat()
                    if el and not el.is_approved and el.approved_at else None
                ),
                'is_self': profile.id == mentor.id,
            })

        # =====================================================
        # 6. POLICY: if requires_approval=False, mark all as approved
        # =====================================================
        policy = getattr(yatra, 'registration_policy', None)
        requires_approval = policy.requires_approval if policy else True

        if not requires_approval:
            for idx in range(len(profiles_data)):
                profiles_data[idx].update({
                    'is_approved': True,
                    'approved_by': None,
                    'approved_at': None,
                    'is_self': profiles[idx].id == mentor.id,
                })

        # =====================================================
        # 7. RESPONSE
        # =====================================================
        return Response({
            'yatra': {
                'id': str(yatra.id),
                'title': yatra.title,
                'requires_approval': requires_approval,
            },
            'profiles': profiles_data,
            'total_mentees': len(mentee_ids),
            'includes_self': True,
        }, status=200)

    def post(self, request, yatra_id):
        yatra = get_object_or_404(Yatra, id=yatra_id)
        devotee = request.user.profile
        profile_ids = request.data.get('profile_ids', [])
        action = request.data.get('action')

        if not profile_ids:
            return Response({'error': 'profile_ids is required'}, status=400)
        if action not in ['approve', 'unapprove','request_approval']:
            return Response({'error': 'Invalid action'}, status=400)

        updated = []
        errors = []
        reviewer_update_eligibilities = []
        user_decision_eligibilities = []

        # === HANDLE REQUEST APPROVAL (SELF) ===
        if action == 'request_approval':
            if not profile_ids or str(devotee.id) not in profile_ids:
                return Response({'error': 'You can only request approval for yourself.'}, status=400)
            # Must be self
            # Use current reviewers, not historical profile requests.
            mentor = None
            if devotee.profile_verification_status == "verified":
                mentor = devotee.mentor or reviewers_for_profile(devotee).first()

            if not mentor:
                errors.append("You don't have an approved mentor to request from.")
            elif YatraEligibility.objects.filter(yatra=yatra, profile=devotee, is_approved=True).exists():
                errors.append("You are already approved for this Yatra.")
            elif YatraRegistration.objects.filter(yatra=yatra, registered_for=devotee).exists():
                errors.append("You are already registered for this Yatra.")
            else:
                eligibility, created = YatraEligibility.objects.get_or_create(
                    yatra=yatra,
                    profile=devotee,
                    defaults={
                        'approved_by': mentor,
                        'is_approved': False,
                    },
                )
                if created:
                    transaction.on_commit(
                        lambda: notify_yatra_approval_request(eligibility)
                    )

                updated.append({
                    'profile_id': str(devotee.id),
                    'action': 'request_approval',
                    'status': 'pending',
                })

                    # TODO: Send email to mentor_request.to_mentor
                    # send_yatra_approval_request_email(mentor_request.to_mentor, mentor, yatra)

            if errors:
                return Response({'errors': errors}, status=400)
            return Response({
                'message': 'Approval request sent to your mentor.',
                'updated': updated
            }, status=200)

        for pid in profile_ids:
            try:
                profile = Profile.objects.get(id=pid)
            except Profile.DoesNotExist:
                errors.append(f'Invalid profile ID: {pid}')
                continue

            # BLOCK SELF-APPROVAL
            if profile == devotee:
                errors.append(
                    f"You cannot approve yourself. Please ask your mentor to approve you for this Yatra."
                )
                continue

            # The profile may have no MentorRequest if the reviewer was
            # assigned to the Bace after the profile was verified.
            if not profiles_for_reviewer(devotee).filter(id=profile.id).exists():
                errors.append(f'{profile.full_name() or profile.user.username} is not in a Center managed by you')
                continue

            # === 4. UNAPPROVE: BLOCK IF ALREADY REGISTERED ===
            if action == 'unapprove':
                eligibility = YatraEligibility.objects.filter(
                yatra=yatra,
                profile=profile
                ).first()

                if not eligibility:
                    errors.append(f'{profile.full_name() or profile.user.username} has no eligibility record to unapprove')
                    continue
                if YatraRegistration.objects.filter(
                    yatra=yatra,
                    registered_for=profile
                ).exists():
                    errors.append(
                        f"Cannot unapprove {profile.first_name}: "
                        "They are already registered for this Yatra."
                    )
                    continue

                # Only allow unapprove if currently approved
                if not eligibility.is_approved:
                    errors.append(f'{profile.first_name} is already not approved')
                    continue
                eligibility.delete()
                user_decision_eligibilities.append(eligibility)
                reviewer_update_eligibilities.append(eligibility)
                updated.append({
                'profile_id': str(profile.id),
                'action': 'unapprove',
                'status': 'removed'
                })
                continue

            if action == 'approve':
                eligibility, created = YatraEligibility.objects.get_or_create(
                    yatra=yatra,
                    profile=profile,
                    defaults={
                        'approved_by': devotee,
                        'is_approved': False,
                    },
                )
                was_approved = eligibility.is_approved
                eligibility.is_approved = True
                eligibility.approved_by = devotee
                eligibility.save()

                if not was_approved:
                    # A reviewer may pre-approve a profile before the user
                    # submits a Yatra approval request. Do not send any
                    # notification when this eligibility was created by the
                    # reviewer action itself; the reviewer already knows the
                    # action they just performed.
                    if not created:
                        user_decision_eligibilities.append(eligibility)
                        reviewer_update_eligibilities.append(eligibility)

            updated.append({
                'profile_id': str(profile.id),
                'action': action,
                'was_created': created,
                'is_approved': eligibility.is_approved
            })

        for eligibility in user_decision_eligibilities:
            transaction.on_commit(
                lambda eligibility=eligibility, action=action: notify_yatra_eligibility_decision(
                    eligibility,
                    action == 'approve',
                    devotee,
                    withdrawn=action == 'unapprove',
                )
            )

        if reviewer_update_eligibilities:
            transaction.on_commit(
                lambda changed=tuple(reviewer_update_eligibilities), action=action: notify_yatra_approval_update(
                    changed,
                    devotee,
                    approved=action == 'approve',
                )
            )

        if errors:
            return Response({'errors': errors, 'updated': updated}, status=400)

        return Response({
            'message': f'Updated eligibility for {len(updated)} devotee(s)',
            'updated': updated
        }, status=200)
    

class YatraRegistrationView(APIView):
    """
    Handle registration creation and management
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, yatra_id):
            # return Response({"detail": "This endpoint is under maintenance."}, status=200)

            try:
                yatra = get_object_or_404(
                    Yatra.objects
                    .select_related('registration_policy')
                    .prefetch_related(
                        'form_fields',
                        'installments',
                        'registration_phases__installments',
                        'contact_categories',
                        'important_notes',
                    ),
                    id=yatra_id,
                )
                user_profile = request.user.profile

                # =====================================================
                # APPROVED MENTEES
                # =====================================================
                mentees = list(profiles_for_reviewer(user_profile))
                profile_ids = list(mentees)
                if request.user.is_superuser:
                    profile_ids.extend(YatraRegistration.objects.filter(yatra=yatra, registered_by=user_profile, is_complimentary=True).values_list('registered_for_id', flat=True))

                # =====================================================
                # POLICY CHECK
                # =====================================================
                policy = getattr(yatra, 'registration_policy', None)
                requires_approval = policy.requires_approval if policy else True
                min_rounds = policy.min_chanting_rounds if policy else 0

                # =====================================================
                # ADD SELF IF ELIGIBLE
                # =====================================================
                if not requires_approval or YatraEligibility.objects.filter(
                    yatra=yatra,
                    profile=user_profile,
                    is_approved=True
                ).exists():
                    profile_ids.insert(0, user_profile.id)

                # =====================================================
                # FAST PROFILE QUERY (ANNOTATED)
                # =====================================================
                approved_req = MentorRequest.objects.filter(
                    from_user=OuterRef('pk'),
                    is_approved=True
                )

                profiles_qs = (
                    Profile.objects
                    .filter(id__in=profile_ids)
                    .select_related('user', 'mentor')
                    .order_by(Lower('first_name'), Lower('last_name'), 'id')
                    .annotate(
                        full_name=Concat(
                            F('first_name'),
                            Value(' '),
                            F('last_name'),
                            output_field=CharField()
                        ),
                        mentor_name=Concat(
                            F('mentor__first_name'),
                            Value(' '),
                            F('mentor__last_name'),
                            output_field=CharField()
                        ),
                        is_profile_approved=Exists(approved_req),
                    )
                )

                profiles = list(profiles_qs)
                profiles_data = ProfileFastSerializer(profiles, many=True).data

                # profile_map = {p['id']: p for p in profiles_data}
                profile_map = {UUID(p['id']): p for p in profiles_data}

                # =====================================================
                # ELIGIBILITY MAP
                # =====================================================
                eligibilities = (
                    YatraEligibility.objects
                    .filter(yatra=yatra, profile_id__in=profile_ids)
                    .select_related('approved_by')
                )
                eligibility_map = {e.profile_id: e for e in eligibilities}

                # =====================================================
                # REGISTRATIONS (FULLY PREFETCHED)
                # =====================================================
                registrations = (
                    YatraRegistration.objects
                    .filter(yatra=yatra, registered_for_id__in=profile_ids)
                    .select_related('registered_for', 'phase')
                    .prefetch_related(
                        'installments__installment',
                        'installments__payment',
                        'installments__verified_by',
                        'accommodation_allocations__accommodation',
                        'journey_allocations__journey',
                        'custom_values__custom_field_value__custom_field',
                        Prefetch(
                            'journey_allocations__railway_pnr_passengers',
                            queryset=RailwayPNRPassenger.objects.select_related('pnr_record'),
                        ),
                    )
                )

                # Registration loading is intentionally DB-only. Railway PNR
                # refreshes happen only when the user opens Travel Info.
                for registration in registrations:
                    for allocation in registration.journey_allocations.all():
                        allocation._ticket_passengers_for_response = list(
                            allocation.railway_pnr_passengers.all()
                        )

                registration_map = {r.registered_for_id: r for r in registrations}
                legacy_installments = installments_for_phase(yatra)
                phase_installments = {
                    phase.id: list(phase.installments.all())
                    for phase in yatra.registration_phases.all()
                }
                # Cache the active phase once. Without this, every profile
                # with no registration recalculates it with a database query.
                active_phase = active_registration_phase(yatra)

                # =====================================================
                # SUBSTITUTION REQUESTS (BULK)
                # =====================================================
                substitution_map = {
                    s.new_registration_id: s
                    for s in SubstitutionRequest.objects.filter(
                        new_registration__in=registrations,
                        status="accepted",
                        fee_collected=False
                    )
                }

                # =====================================================
                # MERGE ALL DATA
                # =====================================================
                for pid in profile_ids:
                    pdata = profile_map.get(pid)
                    if not pdata:
                        continue

                    eligibility = eligibility_map.get(pid)
                    registration = registration_map.get(pid)
                    registration_phase = (
                        phase_for_registration(yatra, registration)
                        if registration else active_phase
                    )
                    profile_installments = (
                        phase_installments.get(registration_phase.id, [])
                        if registration_phase
                        else legacy_installments
                    )

                    pdata.update({
                        'is_eligible': True if not requires_approval else (eligibility.is_approved if eligibility else False),
                        'is_self': pid == user_profile.id,
                        'registration_phase': phase_payload(registration_phase),
                        'approved_by': (
                            str(eligibility.approved_by.member_id)
                            if eligibility and eligibility.approved_by else None
                        ),
                    })

                    if registration:
                        reg_installments = list(registration.installments.all())
                        inst_map = {i.installment_id: i for i in reg_installments}

                        paid, pending = [], []
                        # A stale record from another phase must not appear in
                        # this phase's paid/pending lists.
                        for inst in ([] if registration.is_complimentary else profile_installments):
                            record = inst_map.get(inst.id)
                            if record:
                                (paid if record.is_paid else pending).append(inst.label)

                        for inst in ([] if registration.is_complimentary else profile_installments):
                            if inst.label not in paid and inst.label not in pending:
                                pending.append(inst.label)

                        installments_info = []
                        for inst in ([] if registration.is_complimentary else profile_installments):
                            ri = inst_map.get(inst.id)
                            tag = calculate_installment_tag(ri) if ri else "due"

                            installments_info.append({
                                "label": inst.label,
                                "amount": float(inst.amount),
                                "order": inst.order,
                                "start_date": inst.start_date,
                                "end_date": inst.end_date,
                                "tag": tag,
                            })

                        pdata.update({
                            'is_registered': True,
                            'registration_id': str(registration.id),
                            'registration_status': registration.status,
                            'is_complimentary': registration.is_complimentary,
                            'form_data': registration.form_data,
                            # 'paid_amount': float(registration.paid_amount),
                            # 'pending_amount': float(registration.pending_amount),
                            'installments_paid': paid,
                            'installments_pending': pending,
                            'installments_info': installments_info,
                            'accommodation': [
                            {
                                "accommodation": AccommodationSerializer(
                                    a.accommodation, context={'request': request}
                                ).data,
                                "room_number": a.room_number,
                                "bed_number": a.bed_number,
                            }
                            for a in registration.accommodation_allocations.all()
                            ],
                            'journey': [
                                {
                                    "journey": JourneySerializer(
                                        j.journey, context={'request': request}
                                    ).data,
                                    "vehicle_number": j.vehicle_number,
                                    "seat_number": j.seat_number,
                                    "ticket_segments": [
                                        {
                                            "pnr": passenger.pnr_record.pnr,
                                            "train_number": passenger.pnr_record.train_number,
                                            "train_name": passenger.pnr_record.train_name,
                                            "from_location": passenger.pnr_record.from_location,
                                            "to_location": passenger.pnr_record.to_location,
                                            "serial_number": passenger.serial_number,
                                            "ticket_name": passenger.ticket_name,
                                            "status": passenger.current_status or passenger.current_details or passenger.booking_status,
                                            "details": passenger.current_details or passenger.current_status or passenger.booking_details,
                                            "coach": passenger.coach,
                                            "berth_number": passenger.berth_number,
                                            "berth_code": passenger.berth_code,
                                            "pnr_last_checked_at": (
                                                passenger.pnr_record.last_checked_at.isoformat()
                                                if passenger.pnr_record.last_checked_at else None
                                            ),
                                            "pnr_status_locked": passenger.pnr_record.status_locked,
                                            "pnr_refresh_cooldown_seconds": int(PNR_REFRESH_COOLDOWN.total_seconds()),
                                        }
                                        for passenger in sorted(
                                            getattr(j, '_ticket_passengers_for_response', []),
                                            key=_ticket_boarding_route_order,
                                        )
                                    ],
                                }
                                for j in registration.journey_allocations.all()
                            ],
                            'custom_fields': [
                                {
                                    "field": v.custom_field_value.custom_field.field_name,
                                    "value": v.custom_field_value.value,
                                }
                                for v in registration.custom_values.all()
                            ],
                        })

                        sub_req = substitution_map.get(registration.id)
                        pdata.update({
                            'is_substitution': bool(sub_req),
                            'pending_substitution_fees': (
                                {
                                    "cancellation_fee": float(yatra.cancellation_fee or 0),
                                    "substitution_fee": float(yatra.substitution_fee or 0),
                                    "total": float(
                                        (yatra.cancellation_fee or 0) +
                                        (yatra.substitution_fee or 0)
                                    ),
                                } if sub_req else None
                            )
                        })

                    else:
                        pdata.update({
                            'is_registered': False,
                            'registration_status': "pending",
                            'form_data': {},
                            'paid_amount': 0,
                            'pending_amount': float(sum(i.amount for i in profile_installments)),
                            'installments_paid': [],
                            'installments_pending': [i.label for i in profile_installments],
                            'installments_info': [
                                {
                                    'label': i.label,
                                    'amount': float(i.amount),
                                    'order': i.order,
                                    'start_date': i.start_date,
                                    'end_date': i.end_date,
                                    'tag': 'due',
                                }
                                for i in profile_installments
                            ],
                            'accommodation': [],
                            'journey': [],
                            'custom_fields': [],
                            'is_substitution': False,
                            'pending_substitution_fees': None,
                        })

                yatra_data = YatraSerializer(yatra, context={'request': request}).data
                response_data = {
                    "yatra": yatra_data,
                    "profiles": list(profile_map.values()),
                    "can_register_complimentary": request.user.is_superuser,
                }
                return Response(response_data)

            except Exception as e:
                raise

    @transaction.atomic
    def post(self, request, yatra_id):
        """
        Create or update registrations for multiple profiles in one request.
        Expected format:
        {
            "<profile_id>": {
                "form_fields": {...},
                "installments_selected": [...],
                "installments_paid": [...],
                "installments_details": [...],
                "hasProof": false,
                "amount": 6500
            },
            ...
        }
        """
        if not getattr(request, '_atomic_checkout', False):
            return Response({'error': 'Submit registration and payment proof together at checkout.'}, status=400)
        # Lock the Yatra while checking capacity so concurrent registrations
        # cannot both take the final place.
        yatra = get_object_or_404(Yatra.objects.select_for_update(), id=yatra_id)
        if yatra.close_yatra:
            return Response({'error': 'This Yatra is closed.'}, status=400)
        registrant = request.user.profile
        registrations_data = request.data  # dict of profile_id -> registration info

        if not isinstance(registrations_data, dict):
            return Response({'error': 'Invalid data format. Expected object of profile_id -> registration info.'},
                            status=status.HTTP_400_BAD_REQUEST)

        policy = getattr(yatra, 'registration_policy', None)
        requires_approval = policy.requires_approval if policy else True

        created_or_updated = []
        errors = []
        today = timezone.localdate()

        for profile_id, reg_data in registrations_data.items():
            try:
                profile = Profile.objects.get(id=profile_id)
            except Profile.DoesNotExist:
                errors.append(f'Invalid profile ID: {profile_id}')
                continue

            # Access is required even for Yatras that don't require approval.
            if not can_access_profile(registrant, profile):
                errors.append(f'You cannot register {profile} for this Yatra')
                continue

            existing_registration = (
                YatraRegistration.objects
                .filter(yatra=yatra, registered_for=profile)
                .select_related('phase')
                .first()
            )
            registration_phase = phase_for_registration(yatra, existing_registration)
            if existing_registration and existing_registration.is_complimentary:
                errors.append('Complimentary registrations are managed by an administrator.')
                continue
            started = bool(existing_registration and existing_registration.installments.filter(Q(is_paid=True) | (Q(payment__isnull=False) & ~Q(payment__proof=''))).exists())
            if not started:
                if not yatra.is_registration_open or yatra.close_yatra:
                    errors.append('Registration is closed for this Yatra.')
                    continue
                if yatra.registration_phases.exists() and not active_registration_phase(yatra):
                    errors.append('There is no active registration phase for this Yatra.')
                    continue
                active_count = YatraRegistration.objects.filter(yatra=yatra).exclude(
                    status__in=['cancelled', 'refunded', 'substituted']
                ).count()
                if existing_registration is None and active_count >= yatra.capacity:
                    errors.append('This Yatra is at full capacity.')
                    continue
                registration_phase = active_registration_phase(yatra)
            if existing_registration and existing_registration.status in {'cancelled', 'refunded', 'substituted', 'attended'}:
                errors.append(f'Registration for {profile} can no longer be changed.')
                continue

            phase_installments = installments_for_phase(yatra, registration_phase)
            valid_installments = {installment.label: installment for installment in phase_installments}

            # --- Eligibility check (skipped when requires_approval=False) ---
            if requires_approval and not self._check_eligibility(yatra, profile, registrant):
                errors.append(f'{profile} is not eligible for registration')
                continue

            if str(profile.pk) in getattr(request, '_complimentary_ids', set()):
                if not request.user.is_superuser or profile.marital_status != 'brahmachari_temple':
                    errors.append('Only superusers can register temple brahmacharis without payment.')
                    continue
                if existing_registration:
                    errors.append(f'{profile} already has a registration; it cannot be converted to complimentary.')
                    continue
                if not isinstance(reg_data, dict) or not isinstance(reg_data.get('form_fields', {}), dict):
                    errors.append('Invalid registration details.')
                    continue
                registration = YatraRegistration.objects.create(
                    yatra=yatra, registered_for=profile, registered_by=registrant,
                    phase=registration_phase, form_data=reg_data.get('form_fields', {}),
                    status='paid', is_complimentary=True,
                )
                created_or_updated.append(registration)
                continue

            # --- Extract fields ---
            form_fields = reg_data.get('form_fields', {})
            installments_selected = reg_data.get('installments_selected', [])

            invalid_phase_installments = [
                label for label in installments_selected if label not in valid_installments
            ]
            if invalid_phase_installments:
                errors.append(
                    f'Invalid installment(s) for the selected registration phase: '
                    f'{", ".join(invalid_phase_installments)}'
                )
                continue

            existing_labels = set()
            if existing_registration:
                existing_labels = set(
                    existing_registration.installments.filter(
                        installment__yatra=yatra,
                        installment__phase=registration_phase,
                    ).values_list(
                        'installment__label', flat=True
                    )
                )

            selected_labels = set(installments_selected)
            missing_order = []
            for index, installment in enumerate(phase_installments):
                if installment.label not in selected_labels:
                    continue
                missing_prerequisites = [
                    previous.label
                    for previous in phase_installments[:index]
                    if previous.label not in existing_labels
                    and previous.label not in selected_labels
                ]
                if missing_prerequisites:
                    missing_order.extend(missing_prerequisites)
            if missing_order:
                errors.append(
                    'Installments must be selected in order. Please select: '
                    f'{", ".join(dict.fromkeys(missing_order))}'
                )
                continue

            mandatory_indexes = [
                index
                for index, installment in enumerate(phase_installments)
                if installment.start_date and installment.start_date <= today
            ]
            required_labels = set()
            if mandatory_indexes:
                required_labels.update(
                    installment.label
                    for installment in phase_installments[: max(mandatory_indexes) + 1]
                    if not existing_registration or existing_registration.phase_id != getattr(registration_phase, 'id', None) or not payment_block_reason(existing_registration, installment, today)
                )
            missing_required = sorted(required_labels - existing_labels - set(installments_selected))
            if missing_required:
                errors.append(
                    f'The following installments are mandatory: {", ".join(missing_required)}'
                )
                continue

            # --- Create or update registration ---
            registration, created_flag = YatraRegistration.objects.get_or_create(
                yatra=yatra,
                registered_for=profile,
                defaults={
                    'registered_by': registrant,
                    'phase': registration_phase,
                    'form_data': form_fields,
                    'status': 'partial' if installments_selected else 'pending',
                }
            )

            if not created_flag:
                registration.form_data = form_fields
                if registration.phase_id != getattr(registration_phase, 'id', None):
                    registration.phase = registration_phase
                registration.save()

            # --- Handle installments ---
            for inst_label in installments_selected:
                try:
                    # Use the phase-scoped map validated above. Labels may
                    # legitimately repeat between different phases.
                    installment = valid_installments[inst_label]
                except YatraInstallment.DoesNotExist:
                    errors.append(f'Invalid installment "{inst_label}" for profile {profile}')
                    continue
                except KeyError:
                    errors.append(f'Invalid installment "{inst_label}" for profile {profile}')
                    continue

                reg_inst, _ = YatraRegistrationInstallment.objects.get_or_create(
                    registration=registration,
                    installment=installment
                )

                # Payment verification is set only by the payment review flow;
                # client-supplied installment details cannot mark it paid.

            created_or_updated.append(registration)

        # --- Return response ---
        return Response({
            'message': f'{len(created_or_updated)} registrations processed successfully',
            'errors': errors,
            'registrations': YatraRegistrationSerializer(created_or_updated, many=True).data
        }, status=status.HTTP_200_OK if created_or_updated else status.HTTP_400_BAD_REQUEST)

    def delete(self, request, yatra_id):
        """
        Cancel an existing registration.
        Expected input:
        {
            "profile_id": "<profile_uuid>"
        }
        """
        profile_id = request.data.get("profile_id")
        if not profile_id:
            return Response({"error": "profile_id is required"}, status=400)

        yatra = get_object_or_404(Yatra, id=yatra_id)
        if not yatra.is_cancellation_open or yatra.close_yatra:
            return Response({"error": "Cancellation is closed for this Yatra."}, status=400)
        profile = get_object_or_404(Profile, id=profile_id)
        requester = request.user.profile

        # ---- 1. Fetch registration ----
        try:
            registration = YatraRegistration.objects.get(
                yatra=yatra,
                registered_for=profile
            )
        except YatraRegistration.DoesNotExist:
            return Response({"error": "Registration not found"}, status=404)
        if registration.is_complimentary:
            return Response({"error": "Complimentary registrations are managed by an administrator."}, status=403)
        
        if registration.status == "attended":
            return Response(
                {"error": "Cannot cancel. Devotee has already attended the Yatra."},
                status=400
            )
        
        if registration.has_any_installment_under_verification():
            return Response(
                {
                    "error": "Cancellation is not allowed because an installment verification is pending."
                },
                status=400
    )
        
        active_substitution = (
            SubstitutionRequest.objects
            .filter(
                registration=registration,
                initiator=profile,
                status="pending",
                expires_at__gt=timezone.now()
            )
            .order_by("-created_at")
            .first()
        )

        if active_substitution:
            return Response(
                {
                    "error": "Cancellation not allowed while a substitution request is active. Try after the request is expired.",
                    "substitution_request_id": str(active_substitution.id)
                },
                status=400
            )

        # ---- 2. Check permission ----
        # Self cancel
        if requester == profile:
            allowed = True

        # Mentor cancel
        elif profiles_for_reviewer(requester).filter(pk=profile.pk).exists():
            allowed = True

        # Admin cancel
        elif requester.user.is_staff:
            allowed = True

        else:
            return Response(
                {"error": "You are not allowed to cancel this registration."},
                status=403
            )
        
        # ---- 4. Mark registration as cancelled ----
        registration.status = "cancelled"
        registration.save()

        # ---- 5. Delete allocations ----
        # registration.accommodation_allocations.all().delete()
        # registration.journey_allocations.all().delete()
        # registration.custom_values.all().delete()

        return Response({
            "message": "Registration cancelled successfully.",
            "registration_id": str(registration.id),
            "status": "cancelled"
        }, status=200)
    
    def _check_eligibility(self, yatra, profile, registrant):
        """Check if profile is eligible for registration"""
        if profile == registrant:
            try:
                eligibility = YatraEligibility.objects.get(yatra=yatra, profile=profile)
                return eligibility.is_approved
            except YatraEligibility.DoesNotExist:
                return False
        else:
            if not profiles_for_reviewer(registrant).filter(pk=profile.pk).exists():
                return False
            
            try:
                eligibility = YatraEligibility.objects.get(yatra=yatra, profile=profile)
                return eligibility.is_approved
            except YatraEligibility.DoesNotExist:
                return False

class YatraRegistrationDetailView(APIView):
    """
    GET /yatras/<yatra_id>/registrations/<profile_id>/
    → Returns form data, installments, and payment details
    """

    def get(self, request, yatra_id, profile_id):
        profile = get_object_or_404(Profile, id=profile_id)
        if not can_access_profile(request.user.profile, profile):
            return Response({"detail": "You cannot view this registration."}, status=403)
        try:
            registration = YatraRegistration.objects.get(
                yatra_id=yatra_id,
                registered_for_id=profile_id
            )
            phase = phase_for_registration(registration.yatra, registration)
            if phase and phase.pk != registration.phase_id:
                installments = installments_for_phase(registration.yatra, phase)
                return Response({
                    'id': str(registration.pk), 'form_data': registration.form_data,
                    'phase': phase_payload(phase),
                    'installments': [{'id': None, 'label': i.label, 'amount': i.amount,
                                      'order': i.order, 'start_date': i.start_date,
                                      'end_date': i.end_date, 'is_paid': False,
                                      'tag': 'due', 'payment': None} for i in installments],
                })
            serializer = YatraRegistrationDetailSerializer(registration,context={"request": request})
            return Response(serializer.data, status=status.HTTP_200_OK)

        except YatraRegistration.DoesNotExist:
            # User not registered yet — return blank structure
            yatra = get_object_or_404(Yatra, id=yatra_id)
            phase = active_registration_phase(yatra)
            installments = installments_for_phase(yatra, phase)
            installments_data = InstallmentSerializer(installments, many=True, context={'blank_mode': True}).data

            blank_data = {
                "id": None,
                "yatra": yatra.title,
                "registered_for": profile_id,
                "form_data": {},  # empty form
                "status": "not_registered",
                "registered_at": None,
                "updated_at": None,
                "phase": phase_payload(phase),
                "installments": [
                    {
                        "id": None,
                        "label": inst.label,
                        "amount": inst.amount,
                        "order": inst.order,
                        "start_date": inst.start_date,
                        "end_date": inst.end_date,
                        "is_paid": False,
                        "tag": "due",
                        "paid_at": None,
                        "verified_by": None,
                        "verified_at": None,
                        "notes": None,
                        "payment": None,
                    }
                    for inst in installments
                ],
            }
            return Response(blank_data, status=status.HTTP_200_OK)


class TrackRCSDownloadAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, registration_id):
        registration = get_object_or_404(
            YatraRegistration,
            id=registration_id
        )
        if not can_access_profile(request.user.profile, registration.registered_for):
            return Response({"detail": "You cannot access this registration."}, status=403)
        if not registration.yatra.is_rcs_download_open or registration.yatra.close_yatra:
            return Response({"detail": "RCS downloads are closed for this Yatra."}, status=400)
        event, created = RCSDownloadEvent.objects.get_or_create(
            registration=registration
        )
        event.record_download()
        return Response(
            {
                "ok": True,
                "count": event.count,
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK
        )

@method_decorator(staff_member_required, name="dispatch")
class MarkAttendanceView(View):

    def get(self, request, registration_id):
        try:
            reg = YatraRegistration.objects.get(id=registration_id)
        except YatraRegistration.DoesNotExist:
            return render(request, "attendance_result.html", {
                "title": "Invalid QR",
                "message": "No registration found.",
            })

        profile = reg.registered_for
        substitution = None

        # Already attended
        if reg.status == "attended":
            return render(request, "attendance_result.html", {
                "title": "QR Verification",
                "message": "Attendance already marked.",
                "profile": profile,
                "reg": reg,
            })

        # Not fully paid
        if reg.status != "paid":
            return render(request, "attendance_result.html", {
                "title": "QR Verification",
                "message": "Registration is not completed (payment pending).",
                "profile": profile,
                "reg": reg,
            })

        # Check for substitution
        substitution = SubstitutionRequest.objects.filter(
            target_profile=profile,
            new_registration=reg,
            status="accepted",
            fee_collected=False,
        ).first()

        if substitution:
            cancellation_fee = reg.yatra.cancellation_fee
            substitution_fee = reg.yatra.substitution_fee
            amount_to_collect = cancellation_fee + substitution_fee

            return render(request, "attendance_result.html", {
                "title": "Substitution Detected",
                "message": f"{profile.first_name} {profile.last_name} has been substituted.",
                "substitution": True,
                "amount_to_collect": amount_to_collect,
                "cancellation_fee": cancellation_fee,
                "substitution_fee": substitution_fee,
                "original_paid": reg.paid_amount,
                "substitution_id": substitution.id,
                "profile": profile,
                "reg": reg,
                "substitution_obj": substitution,  # optional, for extra info if needed
            })

        # Normal attendance marking
        reg.status = "attended"
        reg.save()

        return render(request, "attendance_result.html", {
            "title": "Attendance Marked",
            "message": f"{profile.first_name} {profile.last_name}'s attendance has been marked successfully.",
            "profile": profile,
            "reg": reg,
        })
    
    def post(self, request, registration_id):
        try:
            reg = YatraRegistration.objects.get(id=registration_id)
        except YatraRegistration.DoesNotExist:
            return JsonResponse({
                "success": False,
                "message": "Registration not found."
            })

        profile = reg.registered_for

        # Prevent re-attendance
        if reg.status == "attended":
            return JsonResponse({
                "success": True,
                "message": "Attendance already marked."
            })

        if reg.status != "paid":
            return JsonResponse({
                "success": False,
                "message": "Registration incomplete (payment pending)."
            })

        # Substitution case
        substitution = SubstitutionRequest.objects.filter(
            new_registration=reg,
            status="accepted",
            fee_collected=False,
        ).first()

        if substitution:
            substitution.fee_collected = True
            substitution.save()

        reg.status = "attended"
        reg.save()

        return JsonResponse({
            "success": True,
            "message": "Attendance marked successfully."
        })
