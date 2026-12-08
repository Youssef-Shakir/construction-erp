"""
Forms for advances app.
"""
from django import forms
from .models import CashAdvance, AdvanceReturn
from apps.core.models import Partner
from apps.core.forms import enable_quick_create, MoneyField, MoneyInput
from apps.projects.models import Project
from apps.projects.forms import selectable_projects


class CashAdvanceForm(forms.ModelForm):
    """Form for creating/editing cash advances."""

    class Meta:
        model = CashAdvance
        fields = ['project', 'recipient', 'date', 'amount', 'purpose']
        field_classes = {'amount': MoneyField}
        widgets = {
            'project': forms.Select(attrs={'class': 'form-select'}),
            'recipient': forms.Select(attrs={'class': 'form-select'}),
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'amount': MoneyInput(),
            'purpose': forms.Textarea(attrs={'class': 'form-input', 'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['project'].queryset = selectable_projects(self)
        self.fields['recipient'].queryset = Partner.objects.filter(
            type='employee',
            is_active=True
        )
        enable_quick_create(self.fields['recipient'], 'employee')


class AdvanceReturnForm(forms.ModelForm):
    """Form for creating advance returns."""

    class Meta:
        model = AdvanceReturn
        fields = ['advance', 'date', 'amount', 'notes']
        field_classes = {'amount': MoneyField}
        widgets = {
            'advance': forms.Select(attrs={'class': 'form-select'}),
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'amount': MoneyInput(),
            'notes': forms.Textarea(attrs={'class': 'form-input', 'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Only show posted advances with remaining balance
        self.fields['advance'].queryset = CashAdvance.objects.filter(
            status='posted'
        ).select_related('project', 'recipient')
