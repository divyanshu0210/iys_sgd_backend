import re

from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.contrib.admin import RelatedOnlyFieldListFilter
from userProfile.admin_utils import export_as_excel, format_profile_name
from .models import *
from django.urls import path
from .admin_views import *
from .ticket_admin_views import (
    preview_train_ticket, create_ticket_journey, ticket_journey_detail, delete_ticket_journey,
    list_saved_tickets, refresh_admin_pnrs, open_saved_tickets, assign_saved_tickets_journey, unlink_saved_ticket_journey, delete_saved_ticket, download_ticket_document, manage_yatra_items, journey_train_route,
)
from django.utils import timezone
from django import forms
from django.contrib import admin
from django.urls import reverse
from django.utils.html import conditional_escape, format_html, format_html_join
from django.db.models import OuterRef, Prefetch, Q, Subquery
from django.db import transaction
from userProfile.models import Bace
from django.contrib.admin import SimpleListFilter
from yatra.admin_utils import ActiveYatraAdminMixin


def _admin_station_code(value):
    match = re.search(r'\(([A-Z0-9]{2,6})\)\s*$', str(value or ''), re.I)
    return match.group(1).upper() if match else str(value or '')


def _admin_compact_seat(value):
    text = str(value or '').strip()
    if not text:
        return '—'
    return re.sub(
        r'(?:/|\s+)(?:SIDE\s+)?(?:UPPER|LOWER|MIDDLE|SU|SL|SM)\s*$',
        '',
        text,
        flags=re.I,
    ).strip()

class YatraListFilter(SimpleListFilter):
    title = 'Yatra'
    parameter_name = 'yatra'

    def lookups(self, request, model_admin):
        # show all yatras in the filter, even if no registrations exist
        from yatra.models import Yatra
        return [(y.id, y.title) for y in Yatra.objects.all()]

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(yatra_id=self.value())
        return queryset


class RegistrationBaceFilter(SimpleListFilter):
    title = 'Bace'
    parameter_name = 'bace'

    def lookups(self, request, model_admin):
        return Bace.objects.order_by('name').values_list('pk', 'name')

    def queryset(self, request, queryset):
        if not self.value():
            return queryset
        try:
            bace = Bace.objects.filter(pk=self.value()).first()
        except (TypeError, ValueError):
            return queryset.none()
        if not bace:
            return queryset.none()
        if bace.name.casefold() == 'others':
            return queryset.exclude(registered_for__center__isnull=True).exclude(
                registered_for__center='',
            ).filter(Q(_registered_for_bace__isnull=True) | Q(registered_for__center__iexact='Others'))
        return queryset.filter(registered_for__center__iexact=bace.name)
    

class RCSDownloadedFilter(SimpleListFilter):
    title = "RCS Downloaded"
    parameter_name = "rcs_downloaded"

    def lookups(self, request, model_admin):
        return (
            ("yes", "Yes"),
            ("no", "No"),
        )

    def queryset(self, request, queryset):
        value = self.value()

        if value == "yes":
            return queryset.filter(
                rcs_download_event__count__gt=0
            )

        if value == "no":
            return queryset.filter(
                rcs_download_event__isnull=True
            ) | queryset.filter(
                rcs_download_event__count=0
            )

        return queryset

# ──────────────────────────────────────────────────────────────
# FIXED & WORKING: Dynamic Custom Field Dropdown in Inline
# ──────────────────────────────────────────────────────────────

from django import forms
class RegistrationCustomFieldValueForm(forms.ModelForm):
    class Meta:
        model = RegistrationCustomFieldValue
        fields = ['custom_field', 'custom_field_value']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Safely get the custom field
        custom_field = None
        if self.instance and self.instance.pk and self.instance.custom_field:
            custom_field = self.instance.custom_field
        elif self.initial.get('custom_field'):
            try:
                custom_field = YatraCustomField.objects.get(id=self.initial['custom_field'])
            except (YatraCustomField.DoesNotExist, ValueError):
                pass

        if custom_field:
            self.fields['custom_field_value'].queryset = custom_field.values.all()
        else:
            self.fields['custom_field_value'].queryset = YatraCustomFieldValue.objects.none()


class RegistrationCustomFieldValueInline(admin.TabularInline):
    model = RegistrationCustomFieldValue
    form = RegistrationCustomFieldValueForm
    extra = 0
    fields = ['custom_field', 'custom_field_value']
    can_delete = True

    def get_formset(self, request, obj=None, **kwargs):
        if obj is None:
            return super().get_formset(request, obj, **kwargs)

        # Get all custom fields for this yatra
        yatra_fields = list(obj.yatra.custom_fields.all())
        existing_field_ids = set(
            obj.custom_values.values_list('custom_field_value__custom_field_id', flat=True)
        )
        missing_fields = [f for f in yatra_fields if f.id not in existing_field_ids]

        # We'll add missing fields as extra forms
        base_formset = super().get_formset(request, obj, **kwargs)

        class CustomFormset(base_formset):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.extra = len(missing_fields)  # Dynamic extra

                # Only touch the extra blank forms
                extra_forms = self.forms[-len(missing_fields):] if missing_fields else []
                for i, form in enumerate(extra_forms):
                    if i >= len(missing_fields):
                        break
                    field = missing_fields[i]
                    form.fields['custom_field'].initial = field.id
                    form.fields['custom_field'].queryset = YatraCustomField.objects.filter(id=field.id)
                    form.fields['custom_field_value'].queryset = field.values.all()

        return CustomFormset
    

@admin.display(description="Custom Field")
def custom_field_name(self, instance):
    if instance.custom_field_value:
        return f"{instance.custom_field_value.custom_field.field_name}: {instance.custom_field_value.value}"
    return "-"

@admin.register(YatraEligibility)
class YatraEligibilityAdmin(ActiveYatraAdminMixin, admin.ModelAdmin):
    change_list_template = "admin/active_yatra_changelist.html"
    list_display = ('yatra', 'profile_display', 'approved_by_display', 'is_approved', 'approved_at')
    list_filter = ('is_approved', 'yatra','yatra__title', 'approved_at')
    search_fields = ('profile__first_name', 'profile__last_name', 'profile__initiated_name', 'approved_by__initiated_name', 'yatra__title')
    ordering = ('-approved_at',)

    list_select_related = ('profile', 'approved_by', 'yatra')

    @admin.display(description='Profile', ordering='profile__first_name')
    def profile_display(self, obj):
        return format_profile_name(obj.profile)

    @admin.display(description='Approver', ordering='approved_by__first_name')
    def approved_by_display(self, obj):
        return format_profile_name(obj.approved_by)

    def has_add_permission(self, request):
        return False

    # Optional: also hide from change/view pages of related models
    def has_module_permission(self, request):
        return True  # Still show in admin menu


class RegistrationAccommodationInline(admin.TabularInline):
    model = RegistrationAccommodation
    extra = 0

class RegistrationJourneyInline(admin.TabularInline):
    model = RegistrationJourney
    extra = 0


class RegistrationInstallmentRelinkForm(forms.ModelForm):
    """Safely move a registration-installment record to another phase."""

    target_phase = forms.ModelChoiceField(
        queryset=RegistrationPhase.objects.none(),
        required=False,
        empty_label='Legacy / no phase',
        label='Registration phase',
        help_text='The registration and installment are updated together.',
    )

    class Meta:
        model = YatraRegistrationInstallment
        fields = ['registration', 'target_phase', 'installment']
        help_texts = {
            'installment': 'Must belong to the selected phase and the registration\'s yatra.',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        registration = getattr(self.instance, 'registration', None)
        if not registration or not registration.pk:
            return

        registration = YatraRegistration.objects.select_related('phase', 'yatra').get(pk=registration.pk)
        self.registration = registration
        self.fields['registration'].queryset = YatraRegistration.objects.filter(pk=registration.pk)
        self.fields['registration'].disabled = True

        phases = RegistrationPhase.objects.filter(yatra_id=registration.yatra_id).order_by('id')
        self.fields['target_phase'].queryset = phases
        self.initial['target_phase'] = registration.phase_id

        # Show all installments for this yatra so an admin can select the
        # target phase and target installment in one form submission. The
        # clean() method enforces that the two selections match.
        self.fields['installment'].queryset = YatraInstallment.objects.filter(
            yatra_id=registration.yatra_id,
        ).order_by('phase_id', 'order', 'id')
        self.fields['installment'].label_from_instance = lambda item: (
            f"{item.phase.name if item.phase_id else 'Legacy / no phase'} — "
            f"{item.label} (₹{item.amount})"
        )

        self.fields['installment'].initial = self.instance.installment_id

    def clean(self):
        cleaned = super().clean()
        registration = getattr(self, 'registration', None)
        phase = cleaned.get('target_phase')
        installment = cleaned.get('installment')

        if not registration or not installment:
            return cleaned

        if installment.yatra_id != registration.yatra_id:
            raise ValidationError('The installment must belong to the registration\'s yatra.')

        if installment.phase_id != (phase.pk if phase else None):
            raise ValidationError('The selected installment does not belong to the selected phase.')

        duplicate = YatraRegistrationInstallment.objects.filter(
            registration_id=registration.pk,
            installment_id=installment.pk,
        ).exclude(pk=self.instance.pk)
        if duplicate.exists():
            raise ValidationError('This registration already has a record for that installment.')

        return cleaned

    def save(self, commit=True):
        obj = super().save(commit=False)
        phase = self.cleaned_data['target_phase']

        if commit:
            with transaction.atomic():
                registration = YatraRegistration.objects.select_for_update().get(
                    pk=self.registration.pk,
                )
                registration.phase = phase
                registration.save(update_fields=['phase', 'updated_at'])

                obj.registration = registration
                obj.installment = self.cleaned_data['installment']
                obj.save(update_fields=['registration', 'installment'])

        return obj


@admin.register(YatraRegistrationInstallment)
class YatraRegistrationInstallmentAdmin(ActiveYatraAdminMixin, admin.ModelAdmin):
    """Admin tool for moving a registration's installment between price phases."""

    admin_yatra_lookup = 'registration__yatra'
    form = RegistrationInstallmentRelinkForm
    list_display = (
        'registration_display',
        'current_phase_display',
        'installment_display',
        'payment_display',
        'is_paid',
    )
    list_filter = ('is_paid', 'payment__status', 'installment__phase')
    search_fields = (
        'registration__registered_for__first_name',
        'registration__registered_for__last_name',
        'registration__registered_for__initiated_name',
        'registration__yatra__title',
        'installment__label',
        'payment__transaction_id',
    )
    list_select_related = (
        'registration__yatra',
        'registration__phase',
        'registration__registered_for',
        'installment__phase',
        'payment',
    )
    fields = ('registration', 'target_phase', 'installment', 'payment_readonly', 'is_paid')
    readonly_fields = ('payment_readonly', 'is_paid')

    @admin.display(description='Registration')
    def registration_display(self, obj):
        return f'{obj.registration.registered_for} — {obj.registration.yatra.title}'

    @admin.display(description='Current phase')
    def current_phase_display(self, obj):
        return obj.registration.phase.name if obj.registration.phase_id else 'Legacy / no phase'

    @admin.display(description='Installment')
    def installment_display(self, obj):
        return f'{obj.installment.label} (₹{obj.installment.amount})'

    @admin.display(description='Payment')
    def payment_display(self, obj):
        if not obj.payment_id:
            return 'No payment linked'
        return f'₹{obj.payment.total_amount} — {obj.payment.status}'

    @admin.display(description='Payment (unchanged)')
    def payment_readonly(self, obj):
        return self.payment_display(obj)

    def has_add_permission(self, request):
        return False

# class RegistrationCustomFieldValueInline(admin.TabularInline):
    # model = RegistrationCustomFieldValue
    # extra = 0

@admin.register(YatraRegistration)
class YatraRegistrationAdmin(ActiveYatraAdminMixin, admin.ModelAdmin):
    list_display = (
        'registered_for_display',
        'yatra',
        'registered_by_display',
        'registered_for_bace',
        'registered_for_mobile',
        'registered_for_aadhar', 
        'registered_for_age',
        'mentor_full_name',
        'registration_status',
        'registration_phase',
        'total_amount_display',
        'paid_amount_display',
        'installments_status',
        'registered_at',
        'accommodation_summary',
        'journey_summary',
        'custom_field_summary',
        'rcs_downloads'
    )
    search_fields = (
        'yatra__title',
        'registered_for__first_name',
        'registered_for__last_name',
        'registered_for__initiated_name',
        'registered_by__first_name',
        'registered_by__last_name',
        'registered_by__initiated_name',
        'phase__name',
    )
    list_filter = (
        YatraListFilter, RegistrationBaceFilter, 'status', 'registered_at', RCSDownloadedFilter,)
    ordering = ('-registered_at',)
    # list_per_page = 25            
    # show_full_result_count = False

    readonly_fields = ('total_amount_display', 'paid_amount_display', 'installments_status')
    exclude = ('is_complimentary',)

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.is_complimentary and not request.user.is_superuser:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.is_complimentary and not request.user.is_superuser:
            return False
        return super().has_delete_permission(request, obj)

    def delete_queryset(self, request, queryset):
        if not request.user.is_superuser and queryset.filter(is_complimentary=True).exists():
            raise PermissionDenied('Only superusers may delete complimentary registrations.')
        super().delete_queryset(request, queryset)

    inlines = [
        RegistrationAccommodationInline,
        RegistrationJourneyInline,
        RegistrationCustomFieldValueInline
    ]
    actions = [export_as_excel]

    @admin.display(description='Registered for', ordering='registered_for__first_name')
    def registered_for_display(self, obj):
        return format_profile_name(obj.registered_for)

    @admin.display(description='Registered by', ordering='registered_by__first_name')
    def registered_by_display(self, obj):
        return format_profile_name(obj.registered_by)

    @admin.display(description='Bace', ordering='registered_for__center', empty_value='—')
    def registered_for_bace(self, obj):
        center = obj.registered_for.center
        if center and center != 'Others':
            return obj._registered_for_bace or f'Others ({center})'
        return center or None

    @admin.display(description='Mobile no.', ordering='registered_for__mobile', empty_value='—')
    def registered_for_mobile(self, obj):
        return obj.registered_for.mobile or None

    @admin.display(description='Aadhar no.', ordering='registered_for__aadhar_card_no', empty_value='—')
    def registered_for_aadhar(self, obj):
        profile = obj.registered_for
        if not profile:
            return None
        return profile.aadhar_card_no or None


    @admin.display(description='Age', ordering='registered_for__dob', empty_value='—')
    def registered_for_age(self, obj):
        profile = obj.registered_for
        if not profile or not profile.dob:
            return None
        today = timezone.localdate()
        dob = profile.dob
        age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
        return age

    @admin.display(description="Phase", ordering='phase__name')
    def registration_phase(self, obj):
        return obj.phase.name if obj.phase_id else "Legacy / No phase"

    @admin.display(description="Status", ordering='status')
    def registration_status(self, obj):
        status_map = {
            'pending': {
                'text': 'NOT STARTED',
                'bg': '#e2e3e5',      # light gray
                'color': '#383d41',   # dark gray
                'icon': '○'
            },
            'partial': {
                'text': 'INCOMPLETE',
                'bg': '#fff3cd',      # light yellow
                'color': '#856404',   # amber/brown
                'icon': '●'
            },
            'paid': {
                'text': 'CONFIRMED',
                'bg': '#d4edda',      # light green
                'color': '#155724',   # dark green
                'icon': '✓'
            },
            'substituted': {
                'text': 'SUBSTITUTED',
                'bg': '#cce5ff',      # light blue
                'color': '#004085',   # dark blue
                'icon': '⇄'           # double arrow (substitution symbol)
            },
            'refunded': {
                'text': 'REFUNDED',
                'bg': '#f8d7da',      # light red
                'color': '#721c24',   # dark red
                'icon': '↩'           # left arrow (refund symbol)
            },
            'cancelled': {
                'text': 'CANCELLED',
                'bg': '#f8d7da',      # same light red as refunded (both negative)
                'color': '#721c24',
                'icon': '✗'
            },
            'attended': {
                'text': 'ATTENDED',
                'bg': '#d1ecf1',      # light cyan
                'color': '#0c5460',   # dark teal
                'icon': '✓✓'          # double check (completed/attended)
            },
        }
        config = status_map.get(obj.status, status_map['pending']).copy()
        if obj.is_complimentary and obj.status == 'paid':
            config['text'] = 'CONFIRMED (B)'
        
        return format_html(
            '<span style="background:{}; color:{}; padding:5px 12px; border-radius:20px; '
            'font-weight:700; font-size:11px; white-space:nowrap; display:inline-block; '
            'border:1px solid {}40; box-shadow:0 1px 2px rgba(0,0,0,0.1);">'
            '{} {}</span>',
            config['bg'], config['color'], config['color'],
            config['icon'], config['text']
        )

# ──────────────────────────────────────────────────────────────
# for bulk edit view
    change_list_template = "admin/active_yatra_changelist.html"
    
    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path('bulk-edit/<uuid:yatra_id>/ticket-preview/', self.admin_site.admin_view(preview_train_ticket), name='yatra_ticket_preview'),
            path('bulk-edit/<uuid:yatra_id>/journey-train-route/', self.admin_site.admin_view(journey_train_route), name='yatra_journey_train_route'),
            path('bulk-edit/<uuid:yatra_id>/ticket-pool/', self.admin_site.admin_view(list_saved_tickets), name='yatra_ticket_pool'),
            path('bulk-edit/<uuid:yatra_id>/ticket-pool/refresh-pnrs/', self.admin_site.admin_view(refresh_admin_pnrs), name='yatra_ticket_pool_refresh_pnrs'),
            path('bulk-edit/<uuid:yatra_id>/manage/<str:kind>/', self.admin_site.admin_view(manage_yatra_items), name='yatra_manage_items'),
            path('bulk-edit/<uuid:yatra_id>/ticket-pool/<uuid:ticket_id>/delete/', self.admin_site.admin_view(delete_saved_ticket), name='yatra_ticket_pool_delete'),
            path('bulk-edit/<uuid:yatra_id>/ticket-pool/open/', self.admin_site.admin_view(open_saved_tickets), name='yatra_ticket_pool_open'),
            path('bulk-edit/<uuid:yatra_id>/ticket-pool/link/', self.admin_site.admin_view(assign_saved_tickets_journey), name='yatra_ticket_pool_link'),
            path('bulk-edit/<uuid:yatra_id>/ticket-pool/<uuid:ticket_id>/unlink/', self.admin_site.admin_view(unlink_saved_ticket_journey), name='yatra_ticket_pool_unlink'),
            path('bulk-edit/<uuid:yatra_id>/ticket-document/<uuid:document_id>/', self.admin_site.admin_view(download_ticket_document), name='yatra_ticket_document'),
            path('bulk-edit/<uuid:yatra_id>/ticket-journey/', self.admin_site.admin_view(create_ticket_journey), name='yatra_ticket_journey'),
            path('bulk-edit/<uuid:yatra_id>/ticket-journey/<uuid:journey_id>/', self.admin_site.admin_view(ticket_journey_detail), name='yatra_ticket_journey_detail'),
            path('bulk-edit/<uuid:yatra_id>/ticket-journey/<uuid:journey_id>/delete/', self.admin_site.admin_view(delete_ticket_journey), name='yatra_ticket_journey_delete'),
            path(
                'bulk-edit/<uuid:yatra_id>/',
                self.admin_site.admin_view(bulk_edit_view),
                name='yatra_registration_bulk_edit',
            ),
        ]
        return custom_urls + urls
    
    def changelist_view(self, request, extra_context=None):
        # Get the current filtered Yatra (if any)
        yatra_id = request.GET.get('yatra__id__exact') or request.GET.get('yatra')
        yatra = None
        if yatra_id:
            try:
                yatra = Yatra.objects.get(id=yatra_id)
            except (Yatra.DoesNotExist, ValueError):
                pass

        # Pass it to the template
        extra_context = extra_context or {}
        if yatra:
            extra_context['manage_travel_url'] = reverse('admin:yatra_registration_bulk_edit', args=[yatra.id])

        return ActiveYatraAdminMixin.changelist_view(
            self, request, extra_context=extra_context
        )
#──────────────────────────────────────────────────────────────
#other amount and installment methods
    # Clean display methods (no colors, no HTML)
    def _phase_installments(self, obj):
        # The prefetched set contains every phase; only show this registration's.
        installments = getattr(obj.yatra, '_pref_yatra_installments', None)
        if installments is None:
            installments = obj.yatra.installments.all()
        return [inst for inst in installments if inst.phase_id == obj.phase_id]

    def total_amount_display(self, obj):
        if obj.is_complimentary:
            return '₹0'
        return f"₹{sum(i.amount for i in self._phase_installments(obj))}"
    
    total_amount_display.short_description = "Total Amount"

    def paid_amount_display(self, obj):
        records = getattr(obj, '_pref_installments', None)
        if records is None:
            records = obj.installments.select_related('installment')
        return f"₹{sum(i.installment.amount for i in records if i.is_paid and i.installment and i.installment.yatra_id == obj.yatra_id and i.installment.phase_id == obj.phase_id)}"
    paid_amount_display.short_description = "Paid"

    @admin.display(description="Installment Status")
    def installments_status(self, obj):
        if obj.is_complimentary:
            return 'No payment required'
        def compute():
            yatra_installments = self._phase_installments(obj)
            records = getattr(obj, '_pref_installments', None)
            if records is None:
                records = obj.installments.select_related('installment', 'payment')
            reg_installments = {ri.installment_id: ri for ri in records}

            items = []
            for inst in yatra_installments:
                ri = reg_installments.get(inst.id)

                if ri:
                    if ri.is_paid:
                        status = "Paid"
                    elif ri.payment:
                        status = "Verification Pending"
                    else:
                        status = "Due"
                else:
                    status = "Due"

                items.append(f"{inst.label} ({status})")

            return format_html_join(format_html("<br>"), "{}", ((item,) for item in items)) if items else "No installments defined"

        return self._cache(obj, 'installments', compute)

    @admin.display(description="Accommodation")
    def accommodation_summary(self, obj):
        def compute():
            allocations = getattr(obj, '_pref_accommodations', [])
            if not allocations:
                return "No accommodation assigned"

            html = ["<table style='width:100%; border-collapse:collapse; font-family:system-ui;'>"]
            html.append("""
                <tr style='background:#f7f7f7; font-weight:600;'>
                    <td style='padding:8px;'>Place</td>
                    <td style='padding:8px;width:35%;'>Room/Bed</td>
                </tr>
            """)

            for idx, a in enumerate(allocations):
                bg = "#ffffff" if idx % 2 == 0 else "#f9f9f9"
                html.append(f"""
                    <tr style="background:{bg}; border-bottom:1px solid #eee;">
                        <td style="padding:8px; font-weight:600;">{a.accommodation.place_name}</td>
                        <td style="padding:8px;">
                            Room: <strong>{a.room_number or '—'}</strong><br>
                            Bed: <strong>{a.bed_number or '—'}</strong>
                        </td>
                    </tr>
                """)

            html.append("</table>")
            return format_html("".join(html))

        return self._cache(obj, 'accommodation', compute)

    @admin.display(description="Journey")
    def journey_summary(self, obj):
        def compute():
            journeys = getattr(obj, '_pref_journeys', None)
            if journeys is None:
                journeys = list(
                    obj.journey_allocations.select_related('journey').prefetch_related(
                        'railway_pnr_passengers__pnr_record'
                    ).all()
                )
            if not journeys:
                return "No journey assigned"

            passengers_by_journey = {
                id(j): list(j.railway_pnr_passengers.all())
                for j in journeys
            }
            show_legacy_column = any(
                not passengers_by_journey[id(j)] for j in journeys
            )
            legacy_header = (
                "<td style='padding:8px;'>Vehicle/Seat</td>"
                if show_legacy_column else ""
            )

            html = ["<table style='width:100%; border-collapse:collapse; font-family:system-ui;'>"]
            html.append(f"""
                <tr style='background:#f7f7f7; font-weight:600;'>
                    <td style='padding:8px;width:25%;'>Type</td>
                    <td style='padding:8px;width:45%;'>Route</td>
                    {legacy_header}
                </tr>
            """)

            for idx, j in enumerate(journeys):
                bg = "#ffffff" if idx % 2 == 0 else "#f9f9f9"
                legacy_details = ""
                if not passengers_by_journey[id(j)]:
                    legacy_details = (
                        f"Vehicle: <strong>{conditional_escape(j.vehicle_number or '—')}</strong><br>"
                        f"Seat: <strong>{conditional_escape(_admin_compact_seat(j.seat_number))}</strong>"
                    )
                legacy_cell = (
                    f"<td style='padding:8px;'>{legacy_details}</td>"
                    if show_legacy_column else ""
                )
                html.append(f"""
                    <tr style="background:{bg}; border-bottom:1px solid #eee;">
                        <td style="padding:8px; font-weight:600;">{j.journey.type.upper()}</td>
                        <td style="padding:8px; white-space:nowrap;">{_admin_station_code(j.journey.from_location)} → {_admin_station_code(j.journey.to_location)}</td>
                        {legacy_cell}
                    </tr>
                """)

            html.append("</table>")

            # Add the same ticket-level details shown by the bulk-edit journey
            # cards, so this column reflects the actual assignment per devotee.
            for j in journeys:
                passengers = passengers_by_journey[id(j)]
                if not passengers:
                    continue
                html.append("<div style='margin:4px 0 8px; padding:2px 0; font-size:12px;'>")
                for passenger in passengers:
                    pnr = passenger.pnr_record
                    status = (
                        passenger.current_details or passenger.current_status
                        or passenger.booking_details or passenger.booking_status
                        or 'Status unavailable'
                    )
                    route = f"{_admin_station_code(pnr.from_location)} → {_admin_station_code(pnr.to_location)}"
                    status = _admin_compact_seat(status)
                    name = f": {passenger.ticket_name}" if passenger.ticket_name else ''
                    html.append(
                        f"<div style='display:flex; align-items:baseline; gap:8px; "
                        f"white-space:nowrap; border-left:3px solid #2684c7; "
                        f"padding:4px 7px; margin:3px 0; background:#fafafa;'>"
                        f"<span style='font-weight:600;'>{conditional_escape(route)}</span>"
                        f"<span style='color:#555;'>PNR {conditional_escape(pnr.pnr)} · "
                        f"P{passenger.serial_number}{conditional_escape(name)} · "
                        f"{conditional_escape(status)}</span></div>"
                    )
                html.append("</div>")

            return format_html("".join(html))

        return self._cache(obj, 'journey', compute)
    
        
    @admin.display(description="Custom Fields")
    def custom_field_summary(self, obj):
        values = getattr(obj, '_pref_custom_values', [])

        if not values:
            return "No additional info"

        html = ["<table style='width:100%; border-collapse:collapse; font-family:system-ui;'>"]

        for v in values:
            field = v.custom_field_value.custom_field.field_name
            value = v.custom_field_value.value

            html.append(f"""
                <tr style="border-bottom:1px solid #eee;">
                    <td style="padding:8px; font-weight:600; width:40%;">{field}</td>
                    <td style="padding:8px;">{value}</td>
                </tr>
            """)

        html.append("</table>")
        return format_html("".join(html))


    @admin.display(description="RCS Downloads")
    def rcs_downloads(self, obj):
        event = getattr(obj, "_pref_rcs_downloads", None)

        if not event or event.count == 0:
            return "0"

        times = [
            timezone.localtime(
                timezone.datetime.fromisoformat(ts)
            ).strftime("%d %b %Y %H:%M")
            for ts in reversed(event.timestamps)
        ]
        tooltip_html= "HISTORY\n──────────\n" + "\n".join(times)
        last = timezone.localtime(event.last_downloaded_at).strftime(
            "%d %b %Y %H:%M"
        )

        return format_html(
            """
            <span title="{}"
                style="
                    cursor: pointer;
                    border-bottom: 1px dotted #666;
                    white-space: nowrap;
                ">
                {} (last: {})
            </span>
            """,
            tooltip_html,
            event.count,
            last
        )
#──────────────────────────────────────────────────────────────
    def mentor_full_name(self, obj):
        """Return mentor full name of the person who is registered_for."""
        return format_profile_name(obj.registered_for.mentor if obj.registered_for else None)
    mentor_full_name.short_description = "Mentor Name"

# ──────────────────────────────────────────────────────────────
    def has_add_permission(self, request):
        return False

    # Optional: also hide from change/view pages of related models
    def has_module_permission(self, request):
        return True  # Still show in admin menu

    def get_queryset(self, request):
        # Apply the active/all Yatra toggle before adding the admin
        # select_related/prefetch_related optimizations below.
        qs = ActiveYatraAdminMixin.get_queryset(self, request)

        direct_bace = Bace.objects.filter(
            name__iexact=OuterRef('registered_for__center'),
        ).order_by('pk').values('name')[:1]
        qs = qs.annotate(_registered_for_bace=Subquery(direct_bace))

        return qs.select_related(
            'yatra',
            'phase',
            'registered_for',
            'registered_for__mentor',
            'registered_by',
        ).prefetch_related(
               Prefetch(
            'rcs_download_event',
            queryset=RCSDownloadEvent.objects.order_by('created_at'),
            to_attr='_pref_rcs_downloads',
            ),
            
            Prefetch(
                'installments',
                queryset=YatraRegistrationInstallment.objects.select_related('installment', 'payment'),
                to_attr='_pref_installments',
            ),
            Prefetch(
                'yatra__installments',
                to_attr='_pref_yatra_installments',
            ),
               Prefetch(
            'accommodation_allocations',
            queryset=RegistrationAccommodation.objects.select_related('accommodation'),
            to_attr='_pref_accommodations',
            ),
            Prefetch(
                'journey_allocations',
                queryset=RegistrationJourney.objects.select_related('journey').prefetch_related(
                    'railway_pnr_passengers__pnr_record'
                ),
                to_attr='_pref_journeys',
            ),
            Prefetch(
                'custom_values',
                queryset=RegistrationCustomFieldValue.objects.select_related(
                    'custom_field_value__custom_field'
                ),
                to_attr='_pref_custom_values',
            ),
        )
    
    def _cache(self, obj, key, compute_fn):
        if not hasattr(obj, '_admin_cache'):
            obj._admin_cache = {}
        if key not in obj._admin_cache:
            obj._admin_cache[key] = compute_fn()
        return obj._admin_cache[key]




