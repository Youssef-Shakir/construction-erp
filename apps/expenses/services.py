"""
Expense helpers: duplicate detection, "recently used" accounts, and the
Excel import / export of expense rows.
"""
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO

from django.db import transaction
from django.db.models import Max, Q, Sum

from apps.accounting.models import Account
from apps.core.money import money_decimals, parse_money

from .models import Expense

ZERO = Decimal('0.00')


# --------------------------------------------------------------------------
# Duplicates
# --------------------------------------------------------------------------
def find_duplicates(receipt_number, amount, on_date, exclude_pk=None):
    """
    Non-cancelled expenses with the same receipt number, amount and date -
    most likely the same paper receipt entered twice.
    """
    receipt_number = (receipt_number or '').strip()
    if not receipt_number or amount is None or on_date is None:
        return Expense.objects.none()
    qs = Expense.objects.filter(
        receipt_number__iexact=receipt_number, amount=amount, date=on_date,
    ).exclude(status='cancelled')
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    return qs.select_related('project').order_by('expense_number')


def duplicate_ids(expenses):
    """
    Of the given expenses, the pks that share (receipt number, amount, date)
    with another non-cancelled expense. One query for a whole list page.
    """
    keys = {
        (e.receipt_number.strip().lower(), e.amount, e.date)
        for e in expenses if e.receipt_number and e.status != 'cancelled'
    }
    if not keys:
        return set()
    cond = Q()
    for receipt, amount, on_date in keys:
        cond |= Q(receipt_number__iexact=receipt, amount=amount, date=on_date)
    counts = {}
    for row in Expense.objects.filter(cond).exclude(status='cancelled').values('receipt_number', 'amount', 'date'):
        key = (row['receipt_number'].strip().lower(), row['amount'], row['date'])
        counts[key] = counts.get(key, 0) + 1
    return {
        e.pk for e in expenses
        if e.receipt_number and e.status != 'cancelled'
        and counts.get((e.receipt_number.strip().lower(), e.amount, e.date), 0) > 1
    }


# --------------------------------------------------------------------------
# Accounts
# --------------------------------------------------------------------------
def expense_accounts():
    """Accounts an expense line may debit: expense accounts + fixed assets (15xx)."""
    from .models import expense_account_choices
    return (Account.objects.filter(expense_account_choices(), is_active=True)
            .select_related('account_type').order_by('code'))


def recent_account_ids(user, limit=5):
    """The expense accounts this user used most recently (falls back to everyone's)."""
    def recent(qs):
        return list(
            qs.values('account').annotate(last=Max('created_at')).order_by('-last')
            .values_list('account', flat=True)[:limit]
        )
    active = Expense.objects.filter(account__is_active=True)
    ids = recent(active.filter(created_by=user)) if user and user.is_authenticated else []
    if len(ids) < limit:
        ids += [pk for pk in recent(active) if pk not in ids][:limit - len(ids)]
    return ids


def account_label(account):
    return f'{account.code} - {account.name}'


def grouped_account_choices(user):
    """<select> choices: the 5 most recently used accounts first, then all of them."""
    accounts = list(expense_accounts())
    by_id = {a.pk: a for a in accounts}
    recent = [by_id[pk] for pk in recent_account_ids(user) if pk in by_id]
    expenses = [(a.pk, account_label(a)) for a in accounts if a.account_type.code == 'expense']
    assets = [(a.pk, account_label(a)) for a in accounts if a.account_type.code == 'asset']
    choices = [('', '---------')]
    if recent:
        choices.append(('الأكثر استخداماً', [(a.pk, account_label(a)) for a in recent]))
    choices.append(('حسابات المصروفات', expenses))
    if assets:
        choices.append(('شراء أصل (معدات، أجهزة)', assets))
    return choices


# --------------------------------------------------------------------------
# Excel import
# --------------------------------------------------------------------------
IMPORT_COLUMNS = {
    'receipt_number': 'رقم الوصل',
    'date': 'تاريخ الوصل',
    'kind': 'نوع المصاريف',
    'amount': 'المبلغ',
}
MAX_IMPORT_ROWS = 2000
ARABIC_DIGITS = str.maketrans('٠١٢٣٤٥٦٧٨٩', '0123456789')


def _norm(text):
    """Header matching that tolerates spaces, tatweel and ة/ه, أ/ا spelling."""
    text = str(text or '').strip()
    text = re.sub(r'[\sـ_:]+', '', text)
    return text.replace('ة', 'ه').replace('أ', 'ا').replace('إ', 'ا').replace('آ', 'ا').replace('ى', 'ي')


def _parse_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or '').strip().translate(ARABIC_DIGITS)
    for fmt in ('%Y-%m-%d', '%Y/%m/%d', '%d/%m/%Y', '%d-%m-%Y', '%d.%m.%Y', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _parse_amount(value):
    if value is None or value == '':
        return None
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        amount = Decimal(str(value))
    else:
        try:
            amount = Decimal(parse_money(value))
        except (InvalidOperation, ValueError):
            return None
    return amount.quantize(Decimal('0.01'))


def _cell_text(value):
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def match_account(kind, accounts):
    """'نوع المصاريف' -> expense account: by code, exact name, then partial name."""
    key = _norm(kind)
    if not key:
        return None
    for acc in accounts:
        if key == _norm(acc.code) or key == _norm(acc.name):
            return acc
    for acc in accounts:
        name = _norm(acc.name)
        if name and (key in name or name in key):
            return acc
    return None


@dataclass
class ImportRow:
    line: int                       # spreadsheet row number
    receipt_number: str = ''
    date: date = None
    kind: str = ''
    amount: Decimal = None
    account: Account = None
    errors: list = field(default_factory=list)
    duplicate_of: list = field(default_factory=list)   # expense numbers / 'صف n'
    expense: Expense = None
    skipped: bool = False


@dataclass
class ImportResult:
    rows: list = field(default_factory=list)
    errors: list = field(default_factory=list)          # file-level problems
    created: list = field(default_factory=list)

    @property
    def row_errors(self):
        return [r for r in self.rows if r.errors]

    @property
    def duplicates(self):
        return [r for r in self.rows if r.duplicate_of]

    @property
    def skipped(self):
        return [r for r in self.rows if r.skipped]

    @property
    def ok(self):
        return not self.errors and not self.row_errors

    @property
    def total(self):
        return sum((r.amount for r in self.rows if r.amount and not r.skipped), ZERO)


def read_expense_sheet(fileobj):
    """
    Rows of the first worksheet as ImportRow objects (values parsed, not yet
    validated against the database). File-level problems go in result.errors.
    """
    from openpyxl import load_workbook

    result = ImportResult()
    try:
        wb = load_workbook(fileobj, read_only=True, data_only=True)
    except Exception:
        result.errors.append('تعذّرت قراءة الملف - يجب أن يكون ملف Excel بصيغة ‎.xlsx')
        return result
    ws = wb.worksheets[0]

    wanted = {_norm(v): k for k, v in IMPORT_COLUMNS.items()}
    header_row, columns = None, {}
    rows = ws.iter_rows(values_only=True)
    for index, values in enumerate(rows, start=1):
        found = {wanted[_norm(v)]: i for i, v in enumerate(values or ()) if _norm(v) in wanted}
        if len(found) >= 2:
            header_row, columns = index, found
            break
        if index >= 15:
            break
    if header_row is None:
        wb.close()
        result.errors.append('لم يتم العثور على صف العناوين: ' + '، '.join(IMPORT_COLUMNS.values()))
        return result
    missing = [IMPORT_COLUMNS[k] for k in ('kind', 'amount') if k not in columns]
    if missing:
        wb.close()
        result.errors.append('أعمدة مطلوبة غير موجودة: ' + '، '.join(missing))
        return result

    def get(values, key):
        i = columns.get(key)
        return values[i] if i is not None and i < len(values) else None

    for line, values in enumerate(rows, start=header_row + 1):
        values = values or ()
        if all(v is None or str(v).strip() == '' for v in values):
            continue
        if len(result.rows) >= MAX_IMPORT_ROWS:
            result.errors.append(f'الملف يحتوي أكثر من {MAX_IMPORT_ROWS} صف - قسّمه إلى ملفات أصغر')
            break
        row = ImportRow(line=line)
        row.receipt_number = _cell_text(get(values, 'receipt_number')).translate(ARABIC_DIGITS)[:50]
        row.kind = _cell_text(get(values, 'kind'))
        raw_date = get(values, 'date')
        row.date = _parse_date(raw_date) if raw_date not in (None, '') else None
        if raw_date not in (None, '') and row.date is None:
            row.errors.append(f'تاريخ غير مفهوم: {raw_date}')
        raw_amount = get(values, 'amount')
        row.amount = _parse_amount(raw_amount)
        if row.amount is None:
            row.errors.append('المبلغ مفقود أو غير صحيح' + (f': {raw_amount}' if raw_amount not in (None, '') else ''))
        elif row.amount <= 0:
            row.errors.append('المبلغ يجب أن يكون أكبر من صفر')
        if not row.kind:
            row.errors.append('نوع المصاريف فارغ')
        result.rows.append(row)
    wb.close()
    if not result.rows and not result.errors:
        result.errors.append('لا توجد صفوف بيانات في الملف')
    return result


def import_expenses(fileobj, *, project, user, default_account=None, default_date=None,
                    paid_from=Expense.PAID_FROM_CASH, advance=None, skip_duplicates=True):
    """
    Read the sheet and create one DRAFT expense per row, all in one
    transaction: if any row is invalid nothing is created. Duplicates (same
    receipt number, amount and date - in the database or earlier in the file)
    are skipped when skip_duplicates, otherwise created and reported.
    """
    result = read_expense_sheet(fileobj)
    if result.errors:
        return result

    accounts = list(expense_accounts())
    seen = {}
    for row in result.rows:
        row.date = row.date or default_date
        if row.date is None:
            row.errors.append('تاريخ الوصل فارغ')
        if row.kind:
            row.account = match_account(row.kind, accounts) or default_account
            if row.account is None:
                row.errors.append(f'لا يوجد حساب مصروف باسم "{row.kind}" - اختر حساباً افتراضياً')
        if row.errors or not row.receipt_number:
            continue
        key = (row.receipt_number.lower(), row.amount, row.date)
        if key in seen:
            row.duplicate_of.append(f'صف {seen[key]}')
        else:
            seen[key] = row.line
        row.duplicate_of += [e.expense_number for e in find_duplicates(row.receipt_number, row.amount, row.date)]
        if row.duplicate_of and skip_duplicates:
            row.skipped = True

    if paid_from == Expense.PAID_FROM_ADVANCE:
        if advance is None:
            result.errors.append('اختر السلفة التي دُفعت منها المصاريف')
        elif result.total > advance.remaining:
            result.errors.append(
                f'إجمالي الملف ({result.total}) أكبر من المتبقي في السلفة {advance.advance_number} ({advance.remaining})')
    if not result.ok:
        return result

    with transaction.atomic():
        for row in result.rows:
            if row.skipped:
                continue
            expense = Expense(
                date=row.date,
                project=project,
                advance=advance if paid_from == Expense.PAID_FROM_ADVANCE else None,
                paid_from=paid_from,
                account=row.account,
                description=row.kind,
                receipt_number=row.receipt_number,
                amount=row.amount,
                amount_base=row.amount,
                created_by=user,
                updated_by=user,
            )
            expense.save()
            row.expense = expense
            result.created.append(expense)
    return result


def import_template():
    """An empty .xlsx with the expected column headers."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = 'المصاريف'
    ws.sheet_view.rightToLeft = True
    ws.append(list(IMPORT_COLUMNS.values()))
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for col, width in zip('ABCD', (14, 14, 30, 16)):
        ws.column_dimensions[col].width = width
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


# --------------------------------------------------------------------------
# Excel export
# --------------------------------------------------------------------------
def _user_name(user):
    return (user.get_full_name() or user.email) if user else ''


def export_expenses(expenses):
    """The (already filtered) expenses as an .xlsx workbook, with a total row."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = 'المصروفات'
    ws.sheet_view.rightToLeft = True
    headers = ['رقم المصروف', 'التاريخ', 'المشروع', 'رقم الوصل', 'الوصف', 'رمز الحساب', 'الحساب',
               'دُفع من', 'المبلغ', 'الحالة', 'أدخله', 'رحّله']
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)

    number_format = '#,##0' if money_decimals() == 0 else '#,##0.00'
    total = ZERO
    count = 0
    for e in expenses:
        ws.append([
            e.expense_number,
            e.date,
            f'{e.project.code} - {e.project.name}' if e.project else '',
            e.receipt_number,
            e.description,
            e.account.code,
            e.account.name,
            e.get_paid_from_display(),
            e.amount,
            e.get_status_display(),
            _user_name(e.created_by),
            _user_name(e.posted_by),
        ])
        row = ws.max_row
        ws.cell(row=row, column=2).number_format = 'yyyy-mm-dd'
        ws.cell(row=row, column=9).number_format = number_format
        if e.status != 'cancelled':
            total += e.amount
        count += 1

    ws.append([])
    ws.append(['الإجمالي (بدون الملغي)', f'{count} مصروف', '', '', '', '', '', '', total])
    last = ws.max_row
    for cell in ws[last]:
        cell.font = Font(bold=True)
    ws.cell(row=last, column=9).number_format = number_format

    for col, width in zip('ABCDEFGHIJKL', (14, 12, 28, 12, 36, 10, 22, 14, 16, 10, 18, 18)):
        ws.column_dimensions[col].width = width
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def totals(expenses_qs):
    """Count and sum of the filtered list (cancelled excluded from the sum)."""
    agg = expenses_qs.aggregate(total=Sum('amount', filter=~Q(status='cancelled')))
    return {'count': expenses_qs.count(), 'total': agg['total'] or ZERO}


# --------------------------------------------------------------------------
# Shared costs split across projects (rent, salaries, generator...)
# --------------------------------------------------------------------------
def split_amounts(total, weights):
    """
    Split `total` by `weights` (percentages or equal 1s) into amounts rounded
    to the currency's unit (whole dinars for IQD). Rounding goes to the last
    share, so the shares always add up to the total exactly.
    """
    from decimal import ROUND_DOWN
    unit = Decimal(1).scaleb(-money_decimals())
    weight_sum = sum(weights)
    if not weights or weight_sum <= 0:
        raise ValueError('no shares')
    amounts = [(total * w / weight_sum).quantize(unit, rounding=ROUND_DOWN) for w in weights[:-1]]
    amounts.append(total - sum(amounts, ZERO))
    return amounts


def split_cost(*, user, date, account, description, total, shares, paid_from=Expense.PAID_FROM_CASH,
               advance=None, partner=None, receipt_number=''):
    """
    One shared cost -> one DRAFT expense per project, all with the same
    SPL- reference. `shares` is [(project, weight)]: percentages that add up
    to 100, or equal weights for equal shares.
    """
    from apps.core.sequences import next_document_number

    amounts = split_amounts(total, [w for _p, w in shares])
    if any(a <= 0 for a in amounts):
        raise ValueError('المبلغ صغير جداً لهذا التوزيع - إحدى الحصص صفر')
    with transaction.atomic():
        ref = next_document_number('SPL', Expense, 'split_ref')
        created = []
        for (project, weight), amount in zip(shares, amounts):
            expense = Expense(
                date=date, project=project, account=account, partner=partner,
                description=f'{description} (حصة {project.code if project else "الشركة"} من {ref})',
                receipt_number=receipt_number, amount=amount, amount_base=amount,
                paid_from=paid_from, advance=advance if paid_from == Expense.PAID_FROM_ADVANCE else None,
                split_ref=ref, created_by=user, updated_by=user,
            )
            expense.full_clean(exclude=['expense_number'])
            expense.save()
            created.append(expense)
    return ref, created
