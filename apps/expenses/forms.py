"""
Forms for expenses app.
"""
from decimal import Decimal

from django import forms
from .models import Expense, ExpenseBatch, PaperReceipt
from .services import expense_accounts, find_duplicates, grouped_account_choices
from apps.core.models import Partner
from apps.core.forms import MoneyField, enable_quick_create, MoneyInput
from apps.projects.models import Project
from apps.projects.forms import selectable_projects
from apps.advances.models import CashAdvance
from apps.accounting.models import Account
from apps.core.money import format_money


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
        field_classes = {'amount': MoneyField}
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
                exclude_pk=self.instance.pk, project=cleaned.get('project'),
            ))
            if self.duplicates and not cleaned.get('confirm_duplicate'):
                numbers = '، '.join(d.expense_number for d in self.duplicates)
                raise forms.ValidationError(
                    f'يوجد مصروف على نفس المشروع بنفس رقم الوصل والمبلغ والتاريخ ({numbers}) - قد يكون مكرراً. '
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
        help_text='يُقترح للصفوف التي لا تطابق أي قاعدة - ويمكن تغيير الحساب لكل صف في المعاينة',
        widget=forms.Select(attrs={'class': 'form-select', 'data-searchable': ''}))
    paid_from = forms.ChoiceField(choices=Expense.PAID_FROM_CHOICES, initial=Expense.PAID_FROM_CASH,
                                  label='دُفعت من',
                                  widget=forms.Select(attrs={'class': 'form-select', 'data-paid-from': ''}))
    advance = forms.ModelChoiceField(queryset=CashAdvance.objects.none(), required=False, label='السلفة',
                                     widget=forms.Select(attrs={'class': 'form-select'}))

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
        field_classes = {'amount': MoneyField}
        widgets = {
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'project': forms.Select(attrs={'class': 'form-select'}),
            'account': forms.Select(attrs={'class': 'form-select'}),
            'description': forms.TextInput(attrs={'class': 'form-input'}),
            'receipt_number': forms.TextInput(attrs={'class': 'form-input'}),
            'amount': MoneyInput(),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields['date'].required = False
        self.fields['project'].queryset = selectable_projects(self)
        self.fields['project'].required = False
        self.fields['account'].queryset = expense_accounts()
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
        field_classes = {'amount': MoneyField}
        widgets = {
            'vendor_name': forms.TextInput(attrs={'class': 'form-input'}),
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'amount': MoneyInput(),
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


class ExpenseSplitForm(forms.Form):
    """
    One shared cost (rent, salaries, generator) split across projects.
    The per-project rows (tick + percentage) are posted as
    share_project=<pk> and pct_<pk>; see ExpenseSplitForm.shares().
    """
    MODE_CHOICES = [('equal', 'بالتساوي'), ('percent', 'بالنسبة المئوية')]

    date = forms.DateField(label='التاريخ', widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}, format='%Y-%m-%d'))
    description = forms.CharField(label='الوصف', max_length=200,
                                  widget=forms.TextInput(attrs={'class': 'form-input', 'placeholder': 'مثال: إيجار المكتب - شهر 11'}))
    total = MoneyField(label='المبلغ الكلي', min_value=Decimal('0.01'))
    account = forms.ModelChoiceField(queryset=Account.objects.none(), label='الحساب',
                                     widget=forms.Select(attrs={'class': 'form-select', 'data-searchable': ''}))
    receipt_number = forms.CharField(label='رقم الوصل', max_length=50, required=False,
                                     widget=forms.TextInput(attrs={'class': 'form-input'}))
    paid_from = forms.ChoiceField(choices=Expense.PAID_FROM_CHOICES, initial=Expense.PAID_FROM_CASH, label='دُفع من',
                                  widget=forms.Select(attrs={'class': 'form-select', 'data-paid-from': ''}))
    advance = forms.ModelChoiceField(queryset=CashAdvance.objects.none(), required=False, label='السلفة',
                                     widget=forms.Select(attrs={'class': 'form-select'}))
    mode = forms.ChoiceField(choices=MODE_CHOICES, initial='equal', label='طريقة التوزيع',
                             widget=forms.RadioSelect(attrs={'data-split-mode': ''}))

    def __init__(self, *args, user=None, projects=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['account'].queryset = expense_accounts()
        self.fields['account'].choices = grouped_account_choices(user)
        self.fields['advance'].queryset = CashAdvance.objects.filter(status='posted').select_related('recipient')
        self.projects = list(projects if projects is not None else Project.objects.filter(status='active').order_by('code'))
        self._shares = []

    def rows(self):
        """Project rows for the template, with what was ticked / typed."""
        data = self.data if self.is_bound else {}
        ticked = set(data.getlist('share_project')) if hasattr(data, 'getlist') else set()
        return [{'project': p, 'checked': str(p.pk) in ticked, 'pct': data.get(f'pct_{p.pk}', '')}
                for p in self.projects]

    def clean(self):
        cleaned = super().clean()
        from apps.core.money import parse_money
        by_pk = {str(p.pk): p for p in self.projects}
        ticked = [pk for pk in self.data.getlist('share_project') if pk in by_pk]
        if len(ticked) < 2:
            raise forms.ValidationError('اختر مشروعين على الأقل لتوزيع المبلغ عليهما')
        if cleaned.get('mode') == 'percent':
            shares = []
            for pk in ticked:
                try:
                    pct = Decimal(parse_money(self.data.get(f'pct_{pk}', '')) or '0')
                except Exception:
                    pct = Decimal('0')
                if pct <= 0:
                    raise forms.ValidationError(f'أدخل نسبة للمشروع {by_pk[pk].code}')
                shares.append((by_pk[pk], pct))
            if sum(p for _x, p in shares) != Decimal('100'):
                raise forms.ValidationError(f'مجموع النسب {sum(p for _x, p in shares)}% - يجب أن يكون 100%')
        else:
            shares = [(by_pk[pk], Decimal('1')) for pk in ticked]
        if cleaned.get('paid_from') == Expense.PAID_FROM_ADVANCE:
            advance = cleaned.get('advance')
            if not advance:
                self.add_error('advance', 'اختر السلفة')
            elif cleaned.get('total') and cleaned['total'] > advance.remaining:
                self.add_error('total', f'المبلغ أكبر من المتبقي في السلفة ({format_money(advance.remaining)})')
        self._shares = shares
        return cleaned

    @property
    def shares(self):
        return self._shares


class ExpenseTransferForm(forms.Form):
    """Move a posted expense to another project (reverse + re-post, with a reason)."""
    project = forms.ModelChoiceField(queryset=Project.objects.none(), required=False, label='إلى المشروع',
                                     empty_label='بدون مشروع (مصروف على الشركة)',
                                     widget=forms.Select(attrs={'class': 'form-select', 'data-searchable': ''}))
    reason = forms.CharField(label='سبب النقل', max_length=255,
                             widget=forms.TextInput(attrs={'class': 'form-input', 'placeholder': 'مثال: سُجّل على المشروع الخطأ'}))

    def __init__(self, *args, expense=None, **kwargs):
        super().__init__(*args, **kwargs)
        qs = Project.objects.exclude(status='cancelled').order_by('code')
        if expense is not None and expense.project_id:
            qs = qs.exclude(pk=expense.project_id)
        self.fields['project'].queryset = qs


class BulkExpenseHeaderForm(forms.Form):
    """
    What all rows of a bulk entry share: project, how they were paid, and the
    date used for rows that leave their own date empty.
    """
    project = forms.ModelChoiceField(queryset=Project.objects.none(), required=False, label='المشروع',
                                     empty_label='بدون مشروع (مصاريف الشركة)',
                                     widget=forms.Select(attrs={'class': 'form-select', 'data-searchable': ''}))
    date = forms.DateField(label='التاريخ الافتراضي',
                           widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}, format='%Y-%m-%d'))
    paid_from = forms.ChoiceField(choices=Expense.PAID_FROM_CHOICES, initial=Expense.PAID_FROM_CASH, label='دُفعت من',
                                  widget=forms.Select(attrs={'class': 'form-select', 'data-paid-from': ''}))
    advance = forms.ModelChoiceField(queryset=CashAdvance.objects.none(), required=False, label='السلفة',
                                     widget=forms.Select(attrs={'class': 'form-select'}))
    confirm_duplicate = forms.BooleanField(required=False, label='الحفظ رغم التكرار')
    post_now = forms.BooleanField(required=False, label='ترحيل مباشرة (بدون المرور على المراجعة)')

    def __init__(self, *args, can_post=False, **kwargs):
        super().__init__(*args, **kwargs)
        if not can_post:
            del self.fields['post_now']
        self.fields['project'].queryset = selectable_projects(self)
        self.fields['advance'].queryset = CashAdvance.objects.filter(status='posted').select_related('recipient', 'project')

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('paid_from') == Expense.PAID_FROM_ADVANCE:
            if not cleaned.get('advance'):
                self.add_error('advance', 'اختر السلفة التي دُفعت منها المصاريف')
        else:
            cleaned['advance'] = None
        return cleaned


class BulkExpenseRowForm(forms.Form):
    """One line of the bulk entry sheet. A completely empty line is skipped."""
    date = forms.DateField(required=False, label='التاريخ',
                           widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}, format='%Y-%m-%d'))
    receipt_number = forms.CharField(required=False, max_length=50, label='رقم الوصل',
                                     widget=forms.TextInput(attrs={'class': 'form-input', 'inputmode': 'numeric',
                                                                   'autocomplete': 'off'}))
    description = forms.CharField(required=False, max_length=255, label='الوصف',
                                  widget=forms.TextInput(attrs={'class': 'form-input', 'autocomplete': 'off'}))
    account = forms.ModelChoiceField(queryset=Account.objects.none(), required=False, label='الحساب',
                                     widget=forms.Select(attrs={'class': 'form-select'}))
    amount = MoneyField(required=False, label='المبلغ', min_value=Decimal('0.01'))

    def __init__(self, *args, account_queryset=None, account_choices=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['account'].queryset = account_queryset if account_queryset is not None else expense_accounts()
        if account_choices is not None:
            self.fields['account'].choices = account_choices

    def is_blank(self):
        data = getattr(self, 'cleaned_data', {})
        return not any(data.get(f) for f in ('receipt_number', 'description', 'account', 'amount'))

    def clean(self):
        cleaned = super().clean()
        if self.is_blank():
            return cleaned
        for field, msg in (('description', 'أدخل الوصف'), ('account', 'اختر الحساب'), ('amount', 'أدخل المبلغ')):
            if not cleaned.get(field) and field not in self.errors:
                self.add_error(field, msg)
        return cleaned


class BaseBulkExpenseRowFormSet(forms.BaseFormSet):
    def filled(self):
        """(row number, cleaned_data) of the non-empty rows."""
        return [(i + 1, f.cleaned_data) for i, f in enumerate(self.forms)
                if getattr(f, 'cleaned_data', None) and not f.is_blank()]

    def clean(self):
        if any(self.errors):
            return
        if not self.filled():
            raise forms.ValidationError('أدخل مصروفاً واحداً على الأقل')


BULK_MAX_ROWS = 200
BulkExpenseRowFormSet = forms.formset_factory(
    BulkExpenseRowForm, formset=BaseBulkExpenseRowFormSet,
    extra=5, max_num=BULK_MAX_ROWS, validate_max=True, absolute_max=BULK_MAX_ROWS,
)
