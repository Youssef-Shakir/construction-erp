"""
Forms for expenses app.
"""
from decimal import Decimal

from django import forms
from .models import Expense, ExpenseBatch, PaperReceipt
from .services import expense_accounts, find_duplicates, grouped_account_choices
from apps.core.models import Partner
from apps.core.forms import MoneyField, enable_quick_create
from apps.projects.models import Project
from apps.projects.forms import selectable_projects
from apps.advances.models import CashAdvance
from apps.accounting.models import Account


class ExpenseForm(forms.ModelForm):
    """
    Form for creating/editing expenses. Field order follows a paper receipt:
    project -> receipt number -> date -> description -> amount -> account.

    Pass `user` to put that user's most recently used accounts first. A
    possible duplicate (same receipt number, amount and date) stops the save
    once with a warning; ticking `confirm_duplicate` saves anyway.
    """
    amount = MoneyField(label='المبلغ', min_value=Decimal('0.01'))
    confirm_duplicate = forms.BooleanField(required=False, label='الحفظ رغم التكرار')

    class Meta:
        model = Expense
        fields = ['project', 'receipt_number', 'date', 'description', 'amount', 'account',
                  'paid_from', 'advance', 'partner']
        widgets = {
            'project': forms.Select(attrs={'class': 'form-select', 'data-searchable': ''}),
            'receipt_number': forms.TextInput(attrs={'class': 'form-input', 'inputmode': 'numeric',
                                                     'autocomplete': 'off'}),
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}, format='%Y-%m-%d'),
            'description': forms.Textarea(attrs={'class': 'form-input', 'rows': 2}),
            'account': forms.Select(attrs={'class': 'form-select', 'data-searchable': ''}),
            'paid_from': forms.Select(attrs={'class': 'form-select', 'data-paid-from': ''}),
            'advance': forms.Select(attrs={'class': 'form-select'}),
            'partner': forms.Select(attrs={'class': 'form-select'}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.duplicates = []

        self.fields['project'].queryset = selectable_projects(self)
        self.fields['project'].required = False

        self.fields['advance'].queryset = CashAdvance.objects.filter(
            status='posted'
        ).select_related('project', 'recipient')
        self.fields['advance'].required = False

        # Only expense accounts; recently used ones first
        self.fields['account'].queryset = expense_accounts()
        self.fields['account'].choices = grouped_account_choices(user)

        # Paid to: any supplier, customer or employee - new ones can be added from the form
        self.fields['partner'].queryset = Partner.objects.filter(is_active=True)
        self.fields['partner'].required = False
        self.fields['partner'].label = 'الجهة المدفوع لها'
        enable_quick_create(self.fields['partner'], default='supplier')

        self.fields['paid_from'].required = False

        if self.initial.get('advance') and not self.is_bound:
            self.initial['paid_from'] = Expense.PAID_FROM_ADVANCE

    def clean(self):
        cleaned = super().clean()
        advance = cleaned.get('advance')
        paid_from = cleaned.get('paid_from')
        if not paid_from:   # older clients / API-less posts: infer from the advance
            paid_from = Expense.PAID_FROM_ADVANCE if advance else Expense.PAID_FROM_CASH
            cleaned['paid_from'] = paid_from
        if paid_from and paid_from != Expense.PAID_FROM_ADVANCE and advance:
            # The advance select is hidden unless "employee advance" is chosen
            cleaned['advance'] = None
            self.instance.advance = None
        elif paid_from == Expense.PAID_FROM_ADVANCE and not advance:
            self.add_error('advance', 'اختر السلفة التي دُفع منها المصروف')

        if not self.errors:
            self.duplicates = list(find_duplicates(
                cleaned.get('receipt_number'), cleaned.get('amount'), cleaned.get('date'),
                exclude_pk=self.instance.pk,
            ))
            if self.duplicates and not cleaned.get('confirm_duplicate'):
                numbers = '، '.join(d.expense_number for d in self.duplicates)
                raise forms.ValidationError(
                    f'يوجد مصروف بنفس رقم الوصل والمبلغ والتاريخ ({numbers}) - قد يكون مكرراً. '
                    'تأكد ثم اختر "الحفظ رغم التكرار".',
                    code='duplicate',
                )
        return cleaned


class ExpenseImportForm(forms.Form):
    """Upload an Excel sheet of receipts; every row becomes a draft expense."""
    file = forms.FileField(label='ملف Excel (.xlsx)',
                           widget=forms.ClearableFileInput(attrs={'accept': '.xlsx', 'class': 'form-input'}))
    project = forms.ModelChoiceField(queryset=Project.objects.none(), label='المشروع',
                                     widget=forms.Select(attrs={'class': 'form-select', 'data-searchable': ''}))
    default_account = forms.ModelChoiceField(
        queryset=Account.objects.none(), required=False, label='الحساب الافتراضي',
        help_text='يُستخدم عندما لا يطابق "نوع المصاريف" اسم حساب',
        widget=forms.Select(attrs={'class': 'form-select', 'data-searchable': ''}))
    default_date = forms.DateField(required=False, label='التاريخ إن كان فارغاً',
                                   widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}))
    paid_from = forms.ChoiceField(choices=Expense.PAID_FROM_CHOICES, initial=Expense.PAID_FROM_CASH,
                                  label='دُفعت من',
                                  widget=forms.Select(attrs={'class': 'form-select', 'data-paid-from': ''}))
    advance = forms.ModelChoiceField(queryset=CashAdvance.objects.none(), required=False, label='السلفة',
                                     widget=forms.Select(attrs={'class': 'form-select'}))
    skip_duplicates = forms.BooleanField(required=False, initial=True, label='تخطي الصفوف المكررة')

    MAX_SIZE = 5 * 1024 * 1024

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['project'].queryset = selectable_projects(self)
        self.fields['default_account'].queryset = expense_accounts()
        self.fields['advance'].queryset = CashAdvance.objects.filter(
            status='posted').select_related('recipient')

    def clean_file(self):
        f = self.cleaned_data['file']
        if not f.name.lower().endswith('.xlsx'):
            raise forms.ValidationError('الملف يجب أن يكون بصيغة ‎.xlsx')
        if f.size > self.MAX_SIZE:
            raise forms.ValidationError('حجم الملف أكبر من 5 ميغابايت')
        return f

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('paid_from') == Expense.PAID_FROM_ADVANCE and not cleaned.get('advance'):
            self.add_error('advance', 'اختر السلفة')
        return cleaned


class ExpenseLineForm(forms.ModelForm):
    """
    One row in a bulk expense entry sheet against a cash advance.
    A blank row (nothing filled in) is simply ignored by the formset.
    """

    class Meta:
        model = Expense
        fields = ['date', 'project', 'account', 'description', 'receipt_number', 'amount']
        widgets = {
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'project': forms.Select(attrs={'class': 'form-select'}),
            'account': forms.Select(attrs={'class': 'form-select'}),
            'description': forms.TextInput(attrs={'class': 'form-input'}),
            'receipt_number': forms.TextInput(attrs={'class': 'form-input'}),
            'amount': forms.NumberInput(attrs={'class': 'form-input money', 'step': '0.01', 'min': '0.01'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields['date'].required = False
        self.fields['project'].queryset = selectable_projects(self)
        self.fields['project'].required = False
        self.fields['account'].queryset = Account.objects.filter(
            account_type__code='expense',
            is_active=True
        ).order_by('code')
        self.fields['account'].required = False
        self.fields['description'].required = False
        self.fields['amount'].required = False


class ExpenseBatchHeaderForm(forms.ModelForm):
    """Header info for a bulk expense-lines document (مستند مصاريف)."""

    class Meta:
        model = ExpenseBatch
        fields = ['date', 'memo']
        widgets = {
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'memo': forms.TextInput(attrs={'class': 'form-input', 'placeholder': 'بيان عام للمستند (اختياري)'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['memo'].required = False


# Starts with a single row; more rows are added dynamically in the browser
# (see advance_expense_lines.html) by cloning formset.empty_form and bumping
# TOTAL_FORMS - not by rendering a fixed batch of blank rows server-side.
ExpenseLineFormSet = forms.formset_factory(ExpenseLineForm, extra=1, can_delete=True)


class PaperReceiptForm(forms.ModelForm):
    """Form for creating paper receipts."""

    class Meta:
        model = PaperReceipt
        fields = ['vendor_name', 'date', 'amount', 'description', 'received_from', 'notes']
        widgets = {
            'vendor_name': forms.TextInput(attrs={'class': 'form-input'}),
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'amount': forms.NumberInput(attrs={'class': 'form-input money', 'step': '0.01', 'min': '0.01'}),
            'description': forms.TextInput(attrs={'class': 'form-input'}),
            'received_from': forms.Select(attrs={'class': 'form-select'}),
            'notes': forms.Textarea(attrs={'class': 'form-input', 'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['received_from'].queryset = Partner.objects.filter(
            type='employee',
            is_active=True
        )
        enable_quick_create(self.fields['received_from'], 'employee')
