from django import forms
from django.forms.models import BaseInlineFormSet
from django.forms.formsets import DELETION_FIELD_NAME

SMALL_TEXTAREA = forms.Textarea(attrs={'rows': 2, 'cols': 40})


from django import forms
from .models import *
from .admin_forms import SMALL_TEXTAREA

class YatraForm(forms.ModelForm):
    class Meta:
        model = Yatra
        fields = "__all__"
        widgets = {
            'description': SMALL_TEXTAREA,
        }


class YatraFormFieldForm(forms.ModelForm):
    class Meta:
        model = YatraFormField
        fields = "__all__"
        widgets = {
            'options': SMALL_TEXTAREA,
        }


class YatraJourneyForm(forms.ModelForm):
    class Meta:
        model = YatraJourney
        fields = "__all__"
        widgets = {
            'remarks': SMALL_TEXTAREA,
        }


class YatraAccommodationForm(forms.ModelForm):
    class Meta:
        model = YatraAccommodation
        fields = "__all__"
        widgets = {
            'address': SMALL_TEXTAREA,
            'notes': SMALL_TEXTAREA,
        }


class YatraCustomFieldValueForm(forms.ModelForm):
    class Meta:
        model = YatraCustomFieldValue
        fields = "__all__"
        widgets = {
            'value': SMALL_TEXTAREA,
        }

class YatraContactCategoryForm(forms.ModelForm):
    class Meta:
        model = YatraContactCategory
        fields = "__all__"
        widgets = {
            'numbers': forms.Textarea(attrs={
                'rows': 2,
                'cols': 50,
                "style": "width: 95%;",
                'placeholder': 'Comma-separated numbers, e.g. 1234567890, Dr. Ramesh:1234567891'
            }),
        }


class YatraImportantNoteForm(forms.ModelForm):
    class Meta:
        model = YatraImportantNote
        fields = "__all__"
        widgets = {
            "note": forms.Textarea(attrs={
                'rows': 2,
                'cols': 40,
                "style": "width: 95%;",
                "placeholder": "Enter point-wise note"
            })
        }


def installment_is_locked(installment):
    if not installment or not installment.pk:
        return False

    from yatra_registration.models import YatraRegistrationInstallment

    return YatraRegistrationInstallment.objects.filter(installment_id=installment.pk).exists()


class PhaseInstallmentForm(forms.ModelForm):
    """Configure installments while preserving historical payment details."""

    # Once a registration references an installment, its identity, amount,
    # and ordering must remain stable. Dates are intentionally left editable
    # because the payment window may need to be adjusted operationally.
    LOCKED_FIELDS = ('label', 'amount', 'order', 'start_date')

    class Meta:
        model = YatraInstallment
        fields = ['label', 'amount', 'order', 'start_date', 'end_date']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if installment_is_locked(self.instance):
            for field in self.LOCKED_FIELDS:
                if field in self.fields:
                    self.fields[field].disabled = True

    def clean(self):
        cleaned = super().clean()
        if not self.instance or not self.instance.pk:
            return cleaned

        # Once a registration has an installment record, its definition is
        # historical data. Editing it would silently rewrite what that
        # registration owes and what the UI displays. Create a new phase or
        # installment for a changed price/deadline instead.
        if installment_is_locked(self.instance):
            changed = [
                field for field in self.Meta.fields
                if field in self.LOCKED_FIELDS
                and cleaned.get(field) != getattr(self.instance, field)
            ]
            if changed:
                raise forms.ValidationError(
                    'This installment is already linked to a registration and cannot be edited. '
                    'Create a new installment or a new price phase instead.'
                )

        return cleaned


class ProtectedInstallmentFormSet(BaseInlineFormSet):
    """Allow deleting unused installments, but protect historical ones."""

    def add_fields(self, form, index):
        super().add_fields(form, index)
        if DELETION_FIELD_NAME in form.fields and installment_is_locked(form.instance):
            form.fields[DELETION_FIELD_NAME].disabled = True
            form.fields[DELETION_FIELD_NAME].help_text = 'Locked: linked to a registration.'

    def clean(self):
        super().clean()
        blocked = [
            form.instance
            for form in self.deleted_forms
            if installment_is_locked(form.instance)
        ]
        if blocked:
            raise forms.ValidationError(
                'An installment linked to a registration cannot be deleted. '
                'Create a new installment for future pricing changes.'
            )


class ProtectedPhaseFormSet(BaseInlineFormSet):
    """Allow deleting phases only when nothing has been registered against them."""

    def add_fields(self, form, index):
        super().add_fields(form, index)
        instance = form.instance
        if not instance.pk:
            return

        from yatra_registration.models import YatraRegistration, YatraRegistrationInstallment

        if (
            YatraRegistration.objects.filter(phase_id=instance.pk).exists()
            or YatraRegistrationInstallment.objects.filter(
                installment__phase_id=instance.pk,
            ).exists()
        ) and DELETION_FIELD_NAME in form.fields:
            form.fields[DELETION_FIELD_NAME].disabled = True
            form.fields[DELETION_FIELD_NAME].help_text = 'Locked: registrations or payments exist.'

    def clean(self):
        super().clean()
        from yatra_registration.models import YatraRegistration, YatraRegistrationInstallment

        blocked = [
            form.instance
            for form in self.deleted_forms
            if form.instance.pk and (
                YatraRegistration.objects.filter(phase_id=form.instance.pk).exists()
                or YatraRegistrationInstallment.objects.filter(
                    installment__phase_id=form.instance.pk,
                ).exists()
            )
        ]
        if blocked:
            raise forms.ValidationError(
                'A phase with registrations cannot be deleted.'
            )
