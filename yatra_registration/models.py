from django.db import models
from django.conf import settings
import uuid
from userProfile.models import Profile
from payment.models import Payment
from django.core.exceptions import ValidationError
from yatra.models import *
from django.utils import timezone

    
class YatraEligibility(models.Model):
    """
    Tracks whether a profile (devotee) is approved by their mentor for a specific Yatra.
    Only approved profiles can be registered for that Yatra.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    yatra = models.ForeignKey(Yatra, on_delete=models.CASCADE, related_name='eligibility_approvals')
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='yatra_eligibilities')
    approved_by = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='yatra_approvals_given')  # The mentor who approved
    is_approved = models.BooleanField(default=False)
    approved_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('yatra', 'profile')  # One approval per profile per Yatra
        verbose_name_plural = "Yatra Eligibilities"

    def __str__(self):
        return f"{self.profile} - {self.yatra.title} ({'Approved' if self.is_approved else 'Pending'})"


class YatraRegistration(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    yatra = models.ForeignKey(Yatra, on_delete=models.CASCADE)
    registered_by = models.ForeignKey(Profile, related_name='registrations_made', on_delete=models.CASCADE)
    registered_for = models.ForeignKey(Profile, related_name='registrations_received', on_delete=models.CASCADE)
    phase = models.ForeignKey(
        RegistrationPhase,
        related_name='registrations',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    is_complimentary = models.BooleanField(default=False, help_text='Payment is waived for this guest registration.')
    status = models.CharField(
        max_length=20, 
        choices=[
            ('pending', 'Not Started'),
            ('partial', 'Incomplete'),
            ('paid', 'Confirmed'),
            ('substituted', 'Substituted '),
            ('refunded', 'Refunded'),
            ('cancelled', 'Cancelled'),
            ('attended', 'Attended'),
        ],
        default='pending'
    )
    form_data = models.JSONField(default=dict, blank=True)
    registered_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    #the following fields are for substitution and cancellation tracking
    substituted_to = models.ForeignKey(Profile, null=True, blank=True, on_delete=models.SET_NULL, related_name="substituted_from")
    substitution_date = models.DateTimeField(null=True, blank=True)
    cancellation_date = models.DateTimeField(null=True, blank=True)


    class Meta:
        unique_together = ('yatra', 'registered_for')
        indexes = [
            models.Index(fields=['registered_at']),
            models.Index(fields=['status']),
            models.Index(fields=['yatra']),
            models.Index(fields=['registered_for']),
        ]

    # def __str__(self):
    #     return f"{self.registered_for} - {self.yatra.title}"
    def __str__(self):
        return f"Registration {self.id}"


    @property
    def total_amount(self):
        """Total for the registration's phase (or legacy installments)."""
        if self.is_complimentary:
            return 0
        installments = (
            self.phase.installments.all()
            if self.phase_id
            else self.yatra.installments.filter(phase__isnull=True)
        )
        return sum(inst.amount for inst in installments)

    @property
    def paid_amount(self):
        """Sum verified installments belonging to this registration's phase."""
        return sum(
            inst.installment.amount for inst in self.phase_installment_records().filter(is_paid=True)
        )

    def phase_installment_records(self):
        # Ignore stale records from other phases, including phase-less records
        # on a phase-based registration and vice versa.
        return self.installments.filter(
            installment__yatra_id=self.yatra_id,
            installment__phase_id=self.phase_id,
        )
    
    def has_any_installment_under_verification(self):
        return self.phase_installment_records().filter(
            payment__isnull=False,
            is_paid=False
        ).exists()

    @property
    def pending_amount(self):
        return self.total_amount - self.paid_amount

    def update_status(self):
        """Update registration status based on payments"""
        if self.is_complimentary:
            if self.status not in {'cancelled', 'refunded', 'substituted', 'attended'}:
                self.status = 'paid'
                self.save(update_fields=['status', 'updated_at'])
            return
        total_installments = (
            self.phase.installments.count()
            if self.phase_id
            else self.yatra.installments.filter(phase__isnull=True).count()
        )

        records = self.phase_installment_records()
        paid_installments = records.filter(is_paid=True).count()
        initiated_installments = records.filter(payment__isnull=False).count()
        if total_installments and paid_installments == total_installments:
            self.status = 'paid'
        elif initiated_installments == 0 and paid_installments == 0:
            self.status = 'pending'
        else:
            self.status = 'partial'
        self.save()


class YatraRegistrationInstallment(models.Model):
    """
    Track installment payments for each registration
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    registration = models.ForeignKey(
        YatraRegistration,
        related_name='installments',
        on_delete=models.CASCADE
    )
    installment = models.ForeignKey(YatraInstallment, on_delete=models.CASCADE,null=True, blank=True)
    is_paid = models.BooleanField(default=False)
    paid_at = models.DateTimeField(null=True, blank=True)
    
    # Link to the main payment
    payment = models.ForeignKey(
        Payment, 
        related_name='installments',
        null=True,
        blank=True,
        on_delete=models.SET_NULL
    )
    
    # Verification metadata
    verified_by = models.ForeignKey(
        Profile, 
        null=True, 
        blank=True, 
        related_name='verified_installments', 
        on_delete=models.SET_NULL
    )
    verified_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True, null=True)

    class Meta:
        unique_together = ('registration', 'installment')

    def __str__(self):
        return f"{self.registration} - {self.installment.label} ({'Paid' if self.is_paid else 'Pending'})"



# === 5. Registration-specific accommodations / journeys / custom values ===
# === Registration-specific Accommodation Assignment ===
class RegistrationAccommodation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    registration = models.ForeignKey('YatraRegistration', related_name='accommodation_allocations', on_delete=models.CASCADE)
    accommodation = models.ForeignKey(YatraAccommodation, on_delete=models.CASCADE)
    room_number = models.CharField(max_length=50, blank=True, null=True)
    bed_number = models.CharField(max_length=50, blank=True, null=True)
    notes = models.TextField(blank=True, null=True)

    class Meta:
        unique_together = ('registration', 'accommodation')

    def __str__(self):
        return f"{self.registration.registered_for} → {self.accommodation.place_name} (Room {self.room_number})"

# === Registration-specific Journey Assignment ===
class RegistrationJourney(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    registration = models.ForeignKey('YatraRegistration', related_name='journey_allocations', on_delete=models.CASCADE)
    journey = models.ForeignKey(YatraJourney, on_delete=models.CASCADE)
    vehicle_number = models.CharField(max_length=50, blank=True, null=True)
    seat_number = models.CharField(max_length=50, blank=True, null=True)
    notes = models.TextField(blank=True, null=True)

    class Meta:
        unique_together = ('registration', 'journey')

    def __str__(self):
        return f"{self.registration.registered_for} → {self.journey.type} ({self.seat_number or 'No Seat'})"


class RailwayTrainInfo(models.Model):
    """Saved RailKit train information shared across yatras."""
    train_number = models.CharField(max_length=5, primary_key=True)
    response = models.JSONField()
    fetched_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.train_number


class TicketDocument(models.Model):
    """Private original PDF; one document can contain several PNRs."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    yatra = models.ForeignKey(Yatra, related_name='ticket_documents', on_delete=models.CASCADE)
    filename = models.CharField(max_length=255)
    sha256 = models.CharField(max_length=64)
    pdf_file = models.FileField(upload_to='ticket_documents/')
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='uploaded_ticket_documents',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['yatra', 'sha256'], name='unique_ticket_document_per_yatra')]


class TicketPoolEntry(models.Model):
    """A parsed ticket, available before or after linking to a journey."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    yatra = models.ForeignKey(Yatra, related_name='ticket_pool', on_delete=models.CASCADE)
    document = models.ForeignKey(TicketDocument, related_name='tickets', on_delete=models.CASCADE)
    journey = models.ForeignKey(YatraJourney, related_name='ticket_pool', null=True, blank=True, on_delete=models.SET_NULL)
    pnr = models.CharField(max_length=10)
    ticket_data = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['yatra', 'pnr'], name='unique_ticket_pool_pnr_per_yatra')]


class RailwayPNR(models.Model):
    """One railway booking, which may cover part of a logical Yatra journey."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    journey = models.ForeignKey(
        YatraJourney, related_name='railway_pnrs', on_delete=models.CASCADE
    )
    pnr = models.CharField(max_length=10)
    train_number = models.CharField(max_length=10, blank=True)
    train_name = models.CharField(max_length=255, blank=True)
    from_location = models.CharField(max_length=255, blank=True)
    to_location = models.CharField(max_length=255, blank=True)
    journey_date = models.DateField(null=True, blank=True)
    class_code = models.CharField(max_length=20, blank=True)
    quota = models.CharField(max_length=20, blank=True)
    chart_status = models.CharField(max_length=100, blank=True)
    raw_response = models.JSONField(default=dict, blank=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    status_locked = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['journey', 'pnr'], name='unique_pnr_per_yatra_journey'
            )
        ]
        indexes = [models.Index(fields=['pnr']), models.Index(fields=['journey'])]

    def __str__(self):
        return f"{self.pnr} ({self.from_location} → {self.to_location})"


class RailwayPNRPassenger(models.Model):
    """A passenger row from a PNR, optionally mapped to a devotee allocation."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    pnr_record = models.ForeignKey(
        RailwayPNR, related_name='passengers', on_delete=models.CASCADE
    )
    serial_number = models.PositiveIntegerField()
    ticket_name = models.CharField(max_length=255)
    booking_status = models.CharField(max_length=50, blank=True)
    booking_details = models.CharField(max_length=100, blank=True)
    current_status = models.CharField(max_length=50, blank=True)
    current_details = models.CharField(max_length=100, blank=True)
    coach = models.CharField(max_length=20, blank=True)
    berth_number = models.CharField(max_length=20, blank=True)
    berth_code = models.CharField(max_length=30, blank=True)
    registration_journey = models.ForeignKey(
        RegistrationJourney,
        related_name='railway_pnr_passengers',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    raw_data = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['pnr_record', 'serial_number'],
                name='unique_pnr_passenger_serial',
            )
        ]

    def __str__(self):
        return f"{self.pnr_record.pnr} / Passenger {self.serial_number} / {self.ticket_name}"

class RegistrationCustomFieldValue(models.Model):
    registration = models.ForeignKey(
        'YatraRegistration', related_name='custom_values', on_delete=models.CASCADE
    )
    custom_field = models.ForeignKey(
        YatraCustomField, on_delete=models.CASCADE , null=True, blank=True
    )
    custom_field_value = models.ForeignKey(
        YatraCustomFieldValue, on_delete=models.CASCADE
    )

    class Meta:
        unique_together = ('registration', 'custom_field')

class RCSDownloadEvent(models.Model):
    registration = models.OneToOneField(
        "YatraRegistration",
        on_delete=models.CASCADE,
        related_name="rcs_download_event"
    )
    count = models.PositiveIntegerField(default=0)
    timestamps = models.JSONField(default=list, blank=True)
    last_downloaded_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["registration"]),
            models.Index(fields=["last_downloaded_at"]),
        ]

    def record_download(self):
        now = timezone.now()
        self.count += 1
        self.timestamps.append(now.isoformat())
        self.last_downloaded_at = now
        self.save(update_fields=["count", "timestamps", "last_downloaded_at"])

    def __str__(self):
        return f"RCS downloads: {self.count} for {self.registration_id}"
