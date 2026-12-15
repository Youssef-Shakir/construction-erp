"""
Forms for payments app.
"""
from decimal import Decimal

from django import forms
from .models import CASH_BANK_CODES, CashCount, OwnerFunding, Payment, PaymentAllocation
from apps.core.models import Partner
from apps.core.forms import MoneyInput, MoneyField, enable_quick_create
from apps.accounting.models import Account


class PaymentForm(forms.ModelForm):
    """Form for creating/editing payments."""

    class Meta:
        model = Payment
        fields = ['direction', 'partner', 'date', 'account', 'amount', 'reference', 'memo']
        widgets = {
            'direction': forms.Select(attrs={'class': 'form-select'}),
            'partner': forms.Select(attrs={'class': 'form-select'}),
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'account': forms.Select(attrs={'class': 'form-select'}),
            'amount': MoneyInput(),
            'reference': forms.TextInput(attrs={'class': 'form-input'}),
            'memo': forms.Textarea(attrs={'class': 'form-input', 'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        direction = kwargs.pop('direction', None)
        super().__init__(*args, **kwargs)

        # Cash/Bank accounts only
        self.fields['account'].queryset = Account.objects.filter(
            code__in=['1000', '1010'],  # Cash and Bank
            is_active=True
        )

        # Filter partners based on direction
        if direction == 'inbound' or (self.instance and self.instance.direction == 'inbound'):
            self.fields['partner'].queryset = Partner.objects.filter(
                type='customer',
                is_active=True
            )
        elif direction == 'outbound' or (self.instance and self.instance.direction == 'outbound'):
            self.fields['partner'].queryset = Partner.objects.filter(
                type='supplier',
                is_active=True
            )
        else:
            self.fields['partner'].queryset = Partner.objects.filter(is_active=True)
        partner_type = {'inbound': 'customer', 'outbound': 'supplier'}.get(
            direction or getattr(self.instance, 'direction', ''), '')
        enable_quick_create(self.fields['partner'], partner_type)


class PaymentAllocationForm(forms.Form):
    """Form for allocating payment to documents."""
    document_id = forms.IntegerField(widget=forms.HiddenInput())
    amount = forms.DecimalField(
        max_digits=18,
        decimal_places=2,
        min_value=0,
        widget=MoneyInput()
    )


class OwnerFundingForm(forms.ModelForm):
    """Money the owner put into the cash box or the bank."""
    amount = MoneyField(label='المبلغ', min_value=Decimal('0.01'))

    class Meta:
        model = OwnerFunding
        fields = ['date', 'account', 'amount', 'memo']
        widgets = {
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}, format='%Y-%m-%d'),
            'account': forms.Select(attrs={'class': 'form-select'}),
            'memo': forms.TextInput(attrs={'class': 'form-input', 'placeholder': 'مثال: إيداع من المالك لتغطية مصاريف الموقع'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['account'].queryset = Account.objects.filter(code__in=CASH_BANK_CODES, is_active=True).order_by('code')
        self.fields['account'].empty_label = None
        self.fields['memo'].required = False


class CashboxFilterForm(forms.Form):
    account = forms.ChoiceField(choices=[('1000', 'الصندوق'), ('1010', 'البنك')], initial='1000',
                                widget=forms.Select(attrs={'class': 'form-select'}))
    date_from = forms.DateField(required=False, widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}))
    date_to = forms.DateField(required=False, widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}))


class CashCountForm(forms.ModelForm):
    """Counted cash / bank statement balance on a date (reconciliation)."""
    counted_amount = MoneyField(label='الرصيد الفعلي')

    class Meta:
        model = CashCount
        fields = ['account', 'date', 'counted_amount', 'notes']
        widgets = {
            'account': forms.Select(attrs={'class': 'form-select'}),
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}, format='%Y-%m-%d'),
            'notes': forms.TextInput(attrs={'class': 'form-input', 'placeholder': 'مثال: جرد نهاية الشهر'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['account'].queryset = Account.objects.filter(code__in=CASH_BANK_CODES, is_active=True).order_by('code')
        self.fields['account'].empty_label = None
