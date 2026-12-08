"""
Expense models for Construction ERP.

Handles:
- Expense: Can be advance-linked, direct project, or company expense
- PaperReceipt: Register for tracking physical receipts
"""
from decimal import Decimal
from django.db import models, transaction
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone
from simple_history.models import HistoricalRecords

from apps.core.models import AuditMixin, Partner
from apps.core.sequences import next_document_number
from apps.projects.models import Project
from apps.advances.models import CashAdvance
from apps.accounting.models import Journal, JournalEntry, Account
from apps.accounting.posting import create_journal_entry, reverse_entry, PostingError, locked_document
from apps.core.money import format_money

# Fixed-asset accounts (15xx: 1530 equipment, 1560 devices...) may be charged
# from the expense form: buying a roller or a drone is paid like an expense
# but debits an asset, so it shows on the balance sheet, not as a project cost.
FIXED_ASSET_PREFIX = '15'


def expense_account_choices():
    return (models.Q(account_type__code='expense')
            | models.Q(account_type__code='asset', code__startswith=FIXED_ASSET_PREFIX))


class ExpenseBatch(AuditMixin, models.Model):
    """
    A single accounting document that groups several expense lines charged
    against one cash advance ("مستند مصاريف - فقرات").

    Instead of every expense line owning its own journal entry, posting the
    batch creates ONE journal entry: one debit line per expense line (each
    keeping its own project/account/description/receipt number) and a single
    aggregated credit line to the Advances-to-PMs control account.
    """
    STATUS_CHOICES = [
        ('draft', 'مسودة'),
        ('posted', 'مرحّل'),
        ('cancelled', 'ملغي'),
    ]

    batch_number = models.CharField('رقم المستند', max_length=50, unique=True, blank=True)
    advance = models.ForeignKey(
        CashAdvance,
        on_delete=models.PROTECT,
        related_name='expense_batches',
        verbose_name='السلفة',
    )
    date = models.DateField('التاريخ')
    memo = models.CharField('البيان', max_length=255, blank=True)
    status = models.CharField('الحالة', max_length=20, choices=STATUS_CHOICES, default='draft')

    # Accounting link - the ONE entry that records every line in this batch
    journal_entry = models.OneToOneField(
        JournalEntry,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='expense_batch',
        verbose_name='القيد المحاسبي',
    )

    history = HistoricalRecords()

    class Meta:
        verbose_name = 'مستند مصاريف'
        verbose_name_plural = 'مستندات المصاريف'
        ordering = ['-date', '-batch_number']

    def __str__(self):
        return f'{self.batch_number} - {self.advance.advance_number}'

    def save(self, *args, **kwargs):
        if not self.batch_number:
            self.batch_number = next_document_number('EXPB', ExpenseBatch, 'batch_number')
        super().save(*args, **kwargs)

    @property
    def total_amount(self):
        """Sum of all line amounts, regardless of status."""
        result = self.lines.aggregate(total=models.Sum('amount'))
        return result['total'] or Decimal('0.00')

    @property
    def line_count(self):
        return self.lines.count()

    @locked_document
    def post(self, user=None):
        """
        Post every line in this batch together as ONE journal entry:
        - Debit: each line's expense account (its own project, amount)
        - Credit: Advances to PMs (partner=advance.recipient), once, for the total
        """
        if self.status != 'draft':
            raise PostingError('يمكن ترحيل المسودات فقط')

        lines_qs = list(self.lines.all())
        if not lines_qs:
            raise PostingError('لا يوجد فقرات مصروفات في هذا المستند')

        if self.advance.status != 'posted':
            raise PostingError('السلفة يجب أن تكون مرحّلة')

        total = sum((line.amount for line in lines_qs), Decimal('0.00'))
        self.advance.lock()
        if total > self.advance.remaining:
            raise PostingError(
                f'إجمالي المستند ({format_money(total)}) أكبر من المتبقي في السلفة ({format_money(self.advance.remaining)})'
            )

        try:
            credit_account = Account.objects.get(code='1200')  # Advances to PMs
        except Account.DoesNotExist:
            raise PostingError('الحسابات المطلوبة غير موجودة')

        try:
            journal = Journal.objects.get(code='CASH')
        except Journal.DoesNotExist:
            raise PostingError('يومية النقدية غير موجودة')

        with transaction.atomic():
            entry_lines = [
                {
                    'account': line.account,
                    'debit': line.amount,
                    'partner': line.partner,
                    'project': line.project,
                    'description': line.description[:100],
                }
                for line in lines_qs
            ]
            entry_lines.append({
                'account': credit_account,
                'credit': total,
                'partner': self.advance.recipient,
                'description': f'مصاريف سلفة - مستند {self.batch_number}',
            })

            entry = create_journal_entry(
                journal=journal,
                date=self.date,
                lines=entry_lines,
                reference=self.batch_number,
                memo=self.memo or f'مصاريف سلفة {self.advance.advance_number} - {self.advance.recipient.name}',
                user=user,
                auto_post=True,
            )

            self.journal_entry = entry
            self.status = 'posted'
            self.save()

            for line in lines_qs:
                line.status = 'posted'
                line.save()

        return entry

    @locked_document
    def cancel(self, user=None):
        """Cancel the batch by reversing its single shared journal entry."""
        if self.status != 'posted':
            raise PostingError('يمكن إلغاء المستندات المرحّلة فقط')

        with transaction.atomic():
            if self.journal_entry:
                reverse_entry(self.journal_entry, timezone.localdate(), user)

            self.status = 'cancelled'
            self.save()

            for line in self.lines.all():
                line.status = 'cancelled'
                line.save()


class Expense(AuditMixin, models.Model):
    """
    Expense record.

    Types (determined by fields):
    - Advance-linked: advance is set (credits Advances to PMs)
    - Direct project: project is set, advance is null (credits Cash/Bank)
    - Company: project is null, advance is null (credits Cash/Bank)

    `paid_from` says where the money came from: the cash box, the bank, or an
    employee's cash advance. It picks the credit account when posting.
    """
    STATUS_CHOICES = [
        ('draft', 'مسودة'),
        ('posted', 'مرحّل'),
        ('cancelled', 'ملغي'),
    ]
    PAID_FROM_CASH = 'cash'
    PAID_FROM_BANK = 'bank'
    PAID_FROM_ADVANCE = 'advance'
    PAID_FROM_CHOICES = [
        (PAID_FROM_CASH, 'الصندوق (نقداً)'),
        (PAID_FROM_BANK, 'البنك'),
        (PAID_FROM_ADVANCE, 'سلفة موظف'),
    ]
    # Credit account per source (advance -> Advances to PMs control account)
    PAID_FROM_ACCOUNT = {PAID_FROM_CASH: '1000', PAID_FROM_BANK: '1010', PAID_FROM_ADVANCE: '1200'}

    expense_number = models.CharField('رقم المصروف', max_length=50, unique=True, blank=True)
    date = models.DateField('التاريخ')

    # Optional links
    project = models.ForeignKey(
        Project,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='expenses',
        verbose_name='المشروع',
    )
    advance = models.ForeignKey(
        CashAdvance,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='expenses',
        verbose_name='السلفة',
    )
    batch = models.ForeignKey(
        ExpenseBatch,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='lines',
        verbose_name='مستند الفقرات',
    )

    # Expense details
    account = models.ForeignKey(
        Account,
        on_delete=models.PROTECT,
        limit_choices_to=expense_account_choices,
        related_name='expenses',
        verbose_name='حساب المصروف',
    )
    partner = models.ForeignKey(
        Partner,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='expenses',
        verbose_name='المورد',
    )
    description = models.TextField('الوصف')
    receipt_number = models.CharField('رقم الوصل', max_length=50, blank=True)
    paid_from = models.CharField(
        'دُفع من', max_length=10, choices=PAID_FROM_CHOICES, default=PAID_FROM_CASH,
    )
    # Shared cost split across projects (rent, salaries, generator): every
    # share carries the same SPL- reference so the split can be seen whole.
    split_ref = models.CharField('رقم التوزيع', max_length=30, blank=True, db_index=True)

    # Amount fields
    amount = models.DecimalField('المبلغ', max_digits=18, decimal_places=2)
    currency = models.CharField('العملة', max_length=3, default='SAR')
    amount_base = models.DecimalField('المبلغ الأساسي', max_digits=18, decimal_places=2)

    status = models.CharField('الحالة', max_length=20, choices=STATUS_CHOICES, default='draft')

    # Accounting link
    journal_entry = models.OneToOneField(
        JournalEntry,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='expense',
        verbose_name='القيد المحاسبي',
    )

    history = HistoricalRecords()

    class Meta:
        verbose_name = 'مصروف'
        verbose_name_plural = 'المصروفات'
        ordering = ['-date', '-expense_number']

    def __str__(self):
        return f'{self.expense_number} - {self.description[:30]}'

    def save(self, *args, **kwargs):
        if not self.expense_number:
            self.expense_number = next_document_number('EXP', Expense, 'expense_number')

        if not self.amount_base:
            self.amount_base = self.amount

        super().save(*args, **kwargs)

    def clean(self):
        if self.amount is None or self.amount <= 0:
            raise ValidationError('المبلغ يجب أن يكون أكبر من صفر')

        # An expense linked to an advance is always paid from it; "paid from
        # advance" without picking the advance can't be posted.
        if self.advance_id:
            self.paid_from = self.PAID_FROM_ADVANCE
        elif self.paid_from == self.PAID_FROM_ADVANCE:
            raise ValidationError({'advance': 'اختر السلفة التي دُفع منها المصروف'})

        # An advance may fund expenses on any project, not only the project it
        # was issued for. If the expense doesn't specify its own project,
        # default it to the advance's project as a convenience; otherwise the
        # PM's chosen project is kept as-is (no forced match).
        if self.advance and not self.project:
            self.project = self.advance.project

        # Can't exceed advance remaining
        if self.advance:
            remaining = self.advance.remaining
            if self.pk:  # Editing existing
                existing = Expense.objects.get(pk=self.pk)
                if existing.status == 'posted':
                    remaining += existing.amount
            if self.amount > remaining:
                raise ValidationError(f'المبلغ ({format_money(self.amount)}) أكبر من المتبقي في السلفة ({format_money(remaining)})')

    @property
    def expense_type(self):
        """Return expense type for display."""
        if self.advance:
            return 'سلفة'
        elif self.project:
            return 'مشروع'
        else:
            return 'شركة'

    @property
    def is_asset_purchase(self):
        return self.account.account_type.code == 'asset' if self.account_id else False

    @property
    def credits_cash_account(self):
        """Code of the cash/bank account this expense takes money from (None for advances)."""
        if self.advance_id or self.paid_from == self.PAID_FROM_ADVANCE:
            return None
        return self.PAID_FROM_ACCOUNT.get(self.paid_from)

    @property
    def posted_by(self):
        entry = self.effective_journal_entry
        return entry.posted_by if entry else None

    @property
    def effective_journal_entry(self):
        """
        The journal entry that actually recorded this expense: its own
        entry, or - if it's a line in a bulk expense-lines document - the
        batch's single shared entry.
        """
        if self.journal_entry:
            return self.journal_entry
        if self.batch_id:
            return self.batch.journal_entry
        return None

    @locked_document
    def post(self, user=None):
        """
        Post the expense, creating the journal entry.

        If advance-linked:
        - Debit: Expense account (project)
        - Credit: Advances to PMs (partner=advance.recipient)

        If direct (no advance):
        - Debit: Expense account (project or none)
        - Credit: Cash
        """
        if self.batch_id:
            raise PostingError('هذا المصروف ضمن مستند مصاريف - يُرحّل المستند بالكامل من صفحته')

        if self.status != 'draft':
            raise PostingError('يمكن ترحيل المسودات فقط')

        if self.advance and self.advance.status != 'posted':
            raise PostingError('السلفة يجب أن تكون مرحّلة')

        if self.paid_from == self.PAID_FROM_ADVANCE and not self.advance:
            raise PostingError('اختر السلفة التي دُفع منها المصروف')

        if self.amount <= 0:
            raise PostingError('المبلغ يجب أن يكون أكبر من صفر')

        # Re-check the advance balance under a lock: other drafts may have
        # been posted against the same advance since this one was created.
        if self.advance:
            self.advance.lock()
            if self.amount > self.advance.remaining:
                raise PostingError(
                    f'المبلغ ({format_money(self.amount)}) أكبر من المتبقي في السلفة ({format_money(self.advance.remaining)})'
                )

        # Credit side: Advances to PMs (partner = employee), Bank or Cash
        source = self.PAID_FROM_ADVANCE if self.advance else self.paid_from
        try:
            credit_account = Account.objects.get(code=self.PAID_FROM_ACCOUNT.get(source, '1000'))
        except Account.DoesNotExist:
            raise PostingError('الحسابات المطلوبة غير موجودة')
        credit_partner = self.advance.recipient if self.advance else None

        # Bank-paid expenses go to the bank journal when there is one
        journal = None
        if source == self.PAID_FROM_BANK:
            journal = Journal.objects.filter(code='BANK', is_active=True).first()
        if journal is None:
            try:
                journal = Journal.objects.get(code='CASH')
            except Journal.DoesNotExist:
                raise PostingError('يومية النقدية غير موجودة')

        with transaction.atomic():
            lines = [
                {
                    'account': self.account,
                    'debit': self.amount,
                    'partner': self.partner,
                    'project': self.project,
                    'description': self.description[:100],
                },
                {
                    'account': credit_account,
                    'credit': self.amount,
                    'partner': credit_partner,
                    'project': self.project if self.advance else None,
                    'description': f'مصروف {self.expense_number}',
                },
            ]

            entry = create_journal_entry(
                journal=journal,
                date=self.date,
                lines=lines,
                reference=self.expense_number,
                memo=f'مصروف - {self.description[:50]}',
                user=user,
                auto_post=True,
            )

            self.journal_entry = entry
            self.status = 'posted'
            self.save()

        return entry

    @locked_document
    def transfer_to(self, project, user=None, reason='', date=None):
        """
        Move a POSTED expense to another project. Posted entries are never
        edited: the entry is reversed and re-posted with the new project,
        and an ExpenseTransfer row records who, when, why and both entries.
        """
        if self.status != 'posted':
            raise PostingError('يمكن نقل المصروفات المرحّلة فقط - المسودة تُعدّل مباشرة')
        if self.batch_id:
            raise PostingError('هذا المصروف ضمن مستند مصاريف بقيد مشترك - لا يمكن نقله وحده')
        if project is not None and project.pk == self.project_id:
            raise PostingError('المصروف مسجّل على هذا المشروع أصلاً')
        reason = (reason or '').strip()
        if not reason:
            raise PostingError('اكتب سبب النقل')
        old_entry = self.journal_entry
        if old_entry is None:
            raise PostingError('لا يوجد قيد لهذا المصروف')
        date = date or timezone.localdate()
        old_project_id = self.project_id

        with transaction.atomic():
            lines = [
                {
                    'account': line.account,
                    'debit': line.debit,
                    'credit': line.credit,
                    'partner': line.partner,
                    'project': project if line.project_id == old_project_id and line.project_id else line.project,
                    'description': line.description,
                }
                for line in old_entry.lines.select_related('account', 'partner', 'project').order_by('line_number')
            ]
            # The expense (debit) line always carries the expense's project
            for line in lines:
                if line['account'].pk == self.account_id and line['debit']:
                    line['project'] = project
            memo = f'نقل {self.expense_number} إلى {project.code if project else "الشركة"}: {reason}'
            reversal = reverse_entry(old_entry, date, user, memo=f'نقل {self.expense_number} - إلغاء القيد السابق')
            new_entry = create_journal_entry(
                journal=old_entry.journal, date=date, lines=lines,
                reference=self.expense_number, memo=memo[:255], user=user, auto_post=True,
            )
            transfer = ExpenseTransfer.objects.create(
                expense=self, from_project_id=old_project_id, to_project=project, date=date,
                reason=reason[:255], old_entry=old_entry, reversal_entry=reversal, new_entry=new_entry,
                transferred_by=user,
            )
            self.project = project
            self.journal_entry = new_entry
            self.updated_by = user
            self._change_reason = memo[:100]
            self.save()
        return transfer

    @locked_document
    def cancel(self, user=None):
        """Cancel the expense by reversing the journal entry."""
        if self.batch_id:
            raise PostingError('هذا المصروف ضمن مستند مصاريف - يُلغى المستند بالكامل من صفحته')

        if self.status != 'posted':
            raise PostingError('يمكن إلغاء المصروفات المرحّلة فقط')

        with transaction.atomic():
            if self.journal_entry:
                reverse_entry(self.journal_entry, self.date, user)

            self.status = 'cancelled'
            self.save()


class ExpenseTransfer(models.Model):
    """
    Audit trail of a posted expense moved to another project.

    The original journal entry is reversed (never edited) and a new entry
    with the same lines - tagged with the new project - takes its place.
    """
    expense = models.ForeignKey(Expense, on_delete=models.PROTECT, related_name='transfers',
                                verbose_name='المصروف')
    from_project = models.ForeignKey(Project, on_delete=models.PROTECT, null=True, blank=True,
                                     related_name='+', verbose_name='من مشروع')
    to_project = models.ForeignKey(Project, on_delete=models.PROTECT, null=True, blank=True,
                                   related_name='+', verbose_name='إلى مشروع')
    date = models.DateField('تاريخ النقل')
    reason = models.CharField('السبب', max_length=255)
    old_entry = models.ForeignKey(JournalEntry, on_delete=models.PROTECT, related_name='+',
                                  verbose_name='القيد الأصلي')
    reversal_entry = models.ForeignKey(JournalEntry, on_delete=models.PROTECT, related_name='+',
                                       verbose_name='قيد الإلغاء')
    new_entry = models.ForeignKey(JournalEntry, on_delete=models.PROTECT, related_name='+',
                                  verbose_name='القيد الجديد')
    transferred_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                       related_name='+', verbose_name='نقله')
    transferred_at = models.DateTimeField('وقت النقل', auto_now_add=True)

    class Meta:
        verbose_name = 'نقل مصروف بين المشاريع'
        verbose_name_plural = 'نقل المصروفات بين المشاريع'
        ordering = ['-transferred_at']

    def __str__(self):
        return f'{self.expense.expense_number}: {self.from_project} -> {self.to_project}'


class PaperReceipt(models.Model):
    """
    Register for tracking physical receipts.
    Receipts can be matched to expenses later.
    """
    receipt_number = models.CharField('رقم الإيصال', max_length=50, unique=True, blank=True)
    expense = models.ForeignKey(
        Expense,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='receipts',
        verbose_name='المصروف',
    )

    vendor_name = models.CharField('اسم المورد', max_length=255)
    date = models.DateField('تاريخ الإيصال')
    amount = models.DecimalField('المبلغ', max_digits=18, decimal_places=2)
    description = models.CharField('الوصف', max_length=255, blank=True)

    received_from = models.ForeignKey(
        Partner,
        on_delete=models.SET_NULL,
        null=True,
        limit_choices_to={'type': 'employee'},
        related_name='submitted_receipts',
        verbose_name='مستلم من',
    )
    received_at = models.DateTimeField('تاريخ الاستلام', auto_now_add=True)
    matched = models.BooleanField('تم المطابقة', default=False)
    notes = models.TextField('ملاحظات', blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'إيصال ورقي'
        verbose_name_plural = 'الإيصالات الورقية'
        ordering = ['-date', '-receipt_number']

    def __str__(self):
        return f'{self.receipt_number} - {self.vendor_name}'

    def save(self, *args, **kwargs):
        if not self.receipt_number:
            self.receipt_number = next_document_number('RCP', PaperReceipt, 'receipt_number')

        # Auto-match status
        if self.expense:
            self.matched = True

        super().save(*args, **kwargs)
