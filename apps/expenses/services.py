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
from apps.core.money import format_money

ZERO = Decimal('0.00')


# --------------------------------------------------------------------------
# Duplicates
# --------------------------------------------------------------------------
def find_duplicates(receipt_number, amount, on_date, exclude_pk=None, project=None):
    """
    Non-cancelled expenses of the same project (or both company-level) with
    the same receipt number, amount and date - most likely the same paper
    receipt entered twice.
    """
    receipt_number = (receipt_number or '').strip()
    if not receipt_number or amount is None or on_date is None:
        return Expense.objects.none()
    project_id = getattr(project, 'pk', project)
    qs = Expense.objects.filter(
        receipt_number__iexact=receipt_number, amount=amount, date=on_date, project_id=project_id,
    ).exclude(status='cancelled')
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    return qs.select_related('project').order_by('expense_number')


def duplicate_ids(expenses):
    """
    Of the given expenses, the pks that share (project, receipt number,
    amount, date) with another non-cancelled expense. One query per page.
    """
    def key(e):
        return (e.project_id, e.receipt_number.strip().lower(), e.amount, e.date)

    live = [e for e in expenses if e.receipt_number and e.status != 'cancelled']
    keys = {key(e) for e in live}
    if not keys:
        return set()
    cond = Q()
    for project_id, receipt, amount, on_date in keys:
        cond |= Q(project_id=project_id, receipt_number__iexact=receipt, amount=amount, date=on_date)
    counts = {}
    for row in Expense.objects.filter(cond).exclude(status='cancelled').values(
            'project_id', 'receipt_number', 'amount', 'date'):
        k = (row['project_id'], row['receipt_number'].strip().lower(), row['amount'], row['date'])
        counts[k] = counts.get(k, 0) + 1
    return {e.pk for e in live if counts.get(key(e), 0) > 1}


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
# Excel import - the company's standard receipts sheet
#
#   ... title rows ...
#   ت | رقم الوصل | تاريخ الوصل | نوع المصاريف | المبلغ     <- header row
#   1 |   101     | 2026-06-30  | اسمنت مقاوم  | 1,250,000
#   ...
#   مجموع المصروفات | ... total ...                        <- stop here
#
# Step 1 reads the sheet into rows with flags and a suggested account each;
# step 2 (after the user has checked the preview) creates the drafts.
# --------------------------------------------------------------------------
IMPORT_COLUMNS = {
    'serial': 'ت',
    'receipt_number': 'رقم الوصل',
    'date': 'تاريخ الوصل',
    'kind': 'نوع المصاريف',
    'amount': 'المبلغ',
}
HEADER_MARKER = 'رقم الوصل'
END_MARKER = 'مجموع المصروفات'
DAMAGED_MARKER = 'تالف'
VALID_YEARS = (2025, 2026)
MAX_IMPORT_ROWS = 2000
ARABIC_DIGITS = str.maketrans('٠١٢٣٤٥٦٧٨٩', '0123456789')

# Keyword rules: words in "نوع المصاريف" -> words in the account name
# (Arabic or English) or its code. First rule that finds an account wins.
KEYWORD_RULES = [
    (('اسمنت', 'سمنت', 'رمل', 'حصو', 'حصى', 'سبيس', 'حديد', 'شيش', 'طابوق', 'بلوك', 'كاشي', 'سيراميك',
      'مرمر', 'جبس', 'بورك', 'خشب', 'صبغ', 'اصباغ', 'انابيب', 'بوري', 'كيبل', 'اسلاك', 'مواد', 'قير', 'مسامير'),
     ('مواد', 'materials', '5000')),
    (('اجور', 'اجرة عمال', 'عمال', 'عماله', 'خلفه', 'خلفة', 'يوميه', 'يومية', 'راتب', 'رواتب', 'مقاول ثانوي',
      'نجار', 'حداد', 'كهربائي', 'سباك', 'لباخ', 'بناء'),
     ('عمال', 'labor', 'labour', '5100')),
    (('شفل', 'حفاره', 'حفارة', 'رافعه', 'رافعة', 'كرين', 'بلدوزر', 'كريدر', 'رولر', 'مولده', 'مولدة',
      'خباطه', 'خباطة', 'هزاز', 'معدات', 'تصليح', 'صيانه', 'صيانة', 'ادوات'),
     ('معدات', 'equipment', '5200')),
    (('نقل', 'تحميل', 'تنزيل', 'حمل', 'قلاب', 'سياره', 'سيارة', 'بنزين', 'كاز', 'وقود', 'زيت', 'تانكر', 'ماء'),
     ('نقل', 'transport', '5300')),
    (('قرطاسيه', 'قرطاسية', 'طباعه', 'طباعة', 'استنساخ', 'انترنت', 'رصيد', 'ضيافه', 'ضيافة', 'شاي', 'غداء',
      'طعام', 'اكل', 'ايجار', 'كهرباء', 'معامله', 'معاملة', 'رسوم'),
     ('ادار', 'admin', '5400')),
]


def _norm(text):
    """Matching that tolerates spaces, tatweel and ة/ه, أ/ا, ى/ي spelling."""
    text = str(text or '').strip().lower()
    text = re.sub(r'[\sـ_:]+', '', text)
    return text.replace('ة', 'ه').replace('أ', 'ا').replace('إ', 'ا').replace('آ', 'ا').replace('ى', 'ي')


def _norm_words(text):
    """Like _norm but keeps word boundaries (for keyword search)."""
    text = str(text or '').strip().lower()
    text = re.sub(r'[ـ_:]+', '', text)
    return ' ' + re.sub(r'\s+', ' ', text.replace('ة', 'ه').replace('أ', 'ا').replace('إ', 'ا')
                        .replace('آ', 'ا').replace('ى', 'ي')) + ' '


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


def parse_sheet_date(value):
    """
    (date or None, flag) for a "تاريخ الوصل" cell. flag is '' for a real
    Excel date, 'text' when the date was typed as text (30/6/2026: parsed,
    but the user should check it), 'invalid' when it can't be read.
    """
    if value is None or value == '':
        return None, 'missing'
    if isinstance(value, datetime):
        return value.date(), ''
    if isinstance(value, date):
        return value, ''
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 30000 < value < 60000:           # an Excel serial day number
            from openpyxl.utils.datetime import from_excel
            return from_excel(value).date(), ''
        return None, 'invalid'
    text = str(value).strip().translate(ARABIC_DIGITS).replace('\\', '/')
    for fmt in ('%d/%m/%Y', '%d-%m-%Y', '%d.%m.%Y', '%Y-%m-%d', '%Y/%m/%d', '%d/%m/%y', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(text, fmt).date(), 'text'
        except ValueError:
            continue
    return None, 'invalid'


def date_problem(on_date):
    """Arabic error for a date the import must not accept, or ''."""
    if on_date is None:
        return 'التاريخ فارغ أو غير مفهوم'
    if not VALID_YEARS[0] <= on_date.year <= VALID_YEARS[-1]:
        return f'السنة {on_date.year} خارج {VALID_YEARS[0]}–{VALID_YEARS[-1]}'
    return ''


def match_account(kind, accounts):
    """'نوع المصاريف' -> account by code or exact name, then by partial name."""
    key = _norm(kind)
    if not key:
        return None
    for acc in accounts:
        if key == _norm(acc.code) or key == _norm(acc.name):
            return acc
    for acc in accounts:
        name = _norm(acc.name)
        if len(name) >= 3 and (key in name or name in key):
            return acc
    return None


def keyword_account(kind, accounts):
    """
    Account suggested by KEYWORD_RULES, or None. The keyword that appears
    FIRST in the description wins: "نقل حصو" is transport, "حصو" alone is
    materials.
    """
    words = _norm_words(kind)
    hits = []
    for order, (keywords, targets) in enumerate(KEYWORD_RULES):
        positions = [words.find(_norm_words(k).strip()) for k in keywords]
        positions = [p for p in positions if p != -1]
        if positions:
            hits.append((min(positions), order, targets))
    for _pos, _order, targets in sorted(hits):
        for acc in accounts:
            haystack = _norm(acc.name) + ' ' + _norm(getattr(acc, 'name_en', '')) + ' ' + acc.code
            if any(_norm(t) in haystack for t in targets):
                return acc
    return None


class AccountSuggester:
    """
    Suggested account for a description, best source first:
      1. the account used last time for the same description (this project,
         then any project) - learns the company's own habits;
      2. an account whose code or name matches the description;
      3. KEYWORD_RULES;
      4. the default account picked on the upload form.
    """

    def __init__(self, project=None, default=None):
        self.accounts = list(expense_accounts())
        self.by_id = {a.pk: a for a in self.accounts}
        self.default = default
        self.history = {}
        qs = (Expense.objects.exclude(status='cancelled')
              .values('description', 'account_id', 'project_id').order_by('-date', '-pk')[:5000])
        project_id = getattr(project, 'pk', None)
        for row in qs:
            key = _norm(row['description'])
            if row['account_id'] not in self.by_id:
                continue
            if row['project_id'] == project_id:
                self.history.setdefault(('p', key), row['account_id'])
            self.history.setdefault(('a', key), row['account_id'])

    def suggest(self, kind):
        """(account or None, source) - source: history / name / keyword / default / ''."""
        key = _norm(kind)
        for scope in ('p', 'a'):
            acc_id = self.history.get((scope, key))
            if acc_id:
                return self.by_id[acc_id], 'history'
        acc = match_account(kind, self.accounts)
        if acc:
            return acc, 'name'
        acc = keyword_account(kind, self.accounts)
        if acc:
            return acc, 'keyword'
        if self.default is not None:
            return self.default, 'default'
        return None, ''


SUGGESTION_LABELS = {
    'history': 'كما سُجّل سابقاً',
    'name': 'مطابق لاسم الحساب',
    'keyword': 'كلمة مفتاحية',
    'default': 'الحساب الافتراضي',
}


@dataclass
class ImportRow:
    line: int                       # spreadsheet row number
    serial: str = ''                # the "ت" column
    receipt_number: str = ''
    raw_date: str = ''
    date: date = None
    date_flag: str = ''             # '', 'text', 'invalid', 'missing'
    kind: str = ''
    amount: Decimal = None
    account_id: int = None
    suggestion: str = ''
    status: str = 'ok'              # ok / empty / damaged / existing
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    existing: list = field(default_factory=list)     # expense numbers already in the project
    include: bool = True

    def to_dict(self):
        return {
            'line': self.line, 'serial': self.serial, 'receipt_number': self.receipt_number,
            'raw_date': self.raw_date, 'date': self.date.isoformat() if self.date else '',
            'date_flag': self.date_flag, 'kind': self.kind,
            'amount': str(self.amount) if self.amount is not None else '',
            'account_id': self.account_id, 'suggestion': self.suggestion, 'status': self.status,
            'existing': self.existing,
        }

    @classmethod
    def from_dict(cls, d):
        row = cls(line=d['line'], serial=d['serial'], receipt_number=d['receipt_number'],
                  raw_date=d['raw_date'], date_flag=d['date_flag'], kind=d['kind'],
                  account_id=d['account_id'], suggestion=d['suggestion'], status=d['status'],
                  existing=list(d.get('existing') or []))
        row.date = date.fromisoformat(d['date']) if d['date'] else None
        row.amount = Decimal(d['amount']) if d['amount'] else None
        row.include = d.get('include', row.status == 'ok')
        return row

    @property
    def selectable(self):
        """Rows already in the project, empty or damaged rows can't be imported."""
        return self.status == 'ok'

    @property
    def suggestion_label(self):
        return SUGGESTION_LABELS.get(self.suggestion, '')


@dataclass
class ImportResult:
    rows: list = field(default_factory=list)
    errors: list = field(default_factory=list)          # file-level problems
    created: list = field(default_factory=list)
    total_in_sheet: Decimal = None                      # the "مجموع المصروفات" figure, if any

    @property
    def included(self):
        return [r for r in self.rows if r.include and r.selectable]

    @property
    def row_errors(self):
        return [r for r in self.included if r.errors]

    @property
    def ok(self):
        return not self.errors and not self.row_errors

    @property
    def total(self):
        return sum((r.amount for r in self.included if r.amount), ZERO)

    def count(self, status):
        return sum(1 for r in self.rows if r.status == status)

    @property
    def flagged_dates(self):
        return sum(1 for r in self.rows if r.selectable and (r.date_flag or date_problem(r.date)))


def _find_header(rows):
    """(row index, {column key: cell index}) of the row containing "رقم الوصل"."""
    wanted = {_norm(v): k for k, v in IMPORT_COLUMNS.items()}
    marker = _norm(HEADER_MARKER)
    for index, values in rows:
        cells = [_norm(v) for v in (values or ())]
        if marker in cells:
            return index, {wanted[c]: i for i, c in enumerate(cells) if c in wanted}
        if index >= 40:
            break
    return None, {}


def read_expense_sheet(fileobj):
    """
    Rows of the first worksheet between the header row (the one containing
    "رقم الوصل") and the "مجموع المصروفات" row, parsed and flagged but not
    yet checked against the database.
    """
    from openpyxl import load_workbook

    result = ImportResult()
    try:
        wb = load_workbook(fileobj, read_only=True, data_only=True)
    except Exception:
        result.errors.append('تعذّرت قراءة الملف - يجب أن يكون ملف Excel بصيغة ‎.xlsx')
        return result
    ws = wb.worksheets[0]
    rows = enumerate(ws.iter_rows(values_only=True), start=1)
    header_row, columns = _find_header(rows)
    if header_row is None:
        wb.close()
        result.errors.append(f'لم يتم العثور على صف العناوين (الصف الذي فيه "{HEADER_MARKER}")')
        return result
    missing = [IMPORT_COLUMNS[k] for k in ('kind', 'amount') if k not in columns]
    if missing:
        wb.close()
        result.errors.append('أعمدة مطلوبة غير موجودة: ' + '، '.join(missing))
        return result

    def get(values, key):
        i = columns.get(key)
        return values[i] if i is not None and i < len(values) else None

    end = _norm(END_MARKER)
    damaged = _norm(DAMAGED_MARKER)
    for line, values in rows:
        values = values or ()
        texts = [_norm(v) for v in values]
        if any(end in t for t in texts if t):
            amounts = [_parse_amount(v) for v in values if isinstance(v, (int, float, Decimal))]
            result.total_in_sheet = next((a for a in reversed(amounts) if a), None)
            break
        if all(v is None or str(v).strip() == '' for v in values):
            continue
        if len(result.rows) >= MAX_IMPORT_ROWS:
            result.errors.append(f'الملف يحتوي أكثر من {MAX_IMPORT_ROWS} صف - قسّمه إلى ملفات أصغر')
            break
        row = ImportRow(line=line)
        row.serial = _cell_text(get(values, 'serial'))
        row.receipt_number = _cell_text(get(values, 'receipt_number')).translate(ARABIC_DIGITS)[:50]
        row.kind = _cell_text(get(values, 'kind'))[:200]
        raw_date = get(values, 'date')
        row.raw_date = raw_date.strftime('%Y-%m-%d') if isinstance(raw_date, (date, datetime)) else _cell_text(raw_date)
        row.date, row.date_flag = parse_sheet_date(raw_date)
        row.amount = _parse_amount(get(values, 'amount'))

        if any(damaged in t for t in texts if t):
            row.status = 'damaged'
        elif not row.kind and not row.amount:
            row.status = 'empty'
        result.rows.append(row)
    wb.close()
    if not result.rows and not result.errors:
        result.errors.append('لا توجد صفوف بيانات بين صف العناوين و"مجموع المصروفات"')
    return result


def existing_in_project(project, rows):
    """
    {(receipt, amount, description): [expense numbers]} for rows already in
    the project (any non-cancelled expense with the same receipt number,
    amount and description). One query.
    """
    keys = {(r.receipt_number.lower(), r.amount, _norm(r.kind)) for r in rows if r.amount is not None}
    if not keys:
        return {}
    amounts = {k[1] for k in keys}
    found = {}
    qs = (Expense.objects.filter(project=project, amount__in=amounts).exclude(status='cancelled')
          .values_list('receipt_number', 'amount', 'description', 'expense_number'))
    for receipt, amount, description, number in qs:
        key = ((receipt or '').strip().lower(), amount, _norm(description))
        if key in keys:
            found.setdefault(key, []).append(number)
    return found


def validate_row(row, accounts_by_id):
    """Fill row.errors / row.warnings for a row that would be imported."""
    row.errors, row.warnings = [], []
    if not row.selectable:
        return
    problem = date_problem(row.date)
    if problem:
        row.errors.append(problem)
    elif row.date_flag == 'text':
        row.warnings.append(f'التاريخ مكتوب كنص "{row.raw_date}" - تأكد منه')
    if row.amount is None:
        row.errors.append('المبلغ مفقود أو غير صحيح')
    elif row.amount <= 0:
        row.errors.append('المبلغ يجب أن يكون أكبر من صفر')
    if not row.kind:
        row.errors.append('نوع المصاريف فارغ')
    if not row.account_id or row.account_id not in accounts_by_id:
        row.errors.append('اختر الحساب')


def prepare_import(fileobj, *, project, default_account=None):
    """Step 1: read, flag, find rows already in the project, suggest accounts."""
    result = read_expense_sheet(fileobj)
    if result.errors:
        return result
    suggester = AccountSuggester(project, default_account)
    existing = existing_in_project(project, result.rows)
    seen = {}
    for row in result.rows:
        if row.status != 'ok':
            row.include = False
            continue
        key = (row.receipt_number.lower(), row.amount, _norm(row.kind))
        if key in existing:
            row.status, row.existing, row.include = 'existing', existing[key], False
            continue
        account, row.suggestion = suggester.suggest(row.kind)
        row.account_id = account.pk if account else None
        validate_row(row, suggester.by_id)
        if row.receipt_number and key in seen:
            row.warnings.append(f'مكرر في الملف (الصف {seen[key]})')
        seen.setdefault(key, row.line)
    return result


def apply_choices(result, data):
    """Step 2: the user's ticks, dates and accounts from the preview form."""
    accounts_by_id = {a.pk: a for a in expense_accounts()}
    for i, row in enumerate(result.rows):
        if not row.selectable:
            row.include = False
            continue
        row.include = bool(data.get(f'row_{i}_include'))
        raw = (data.get(f'row_{i}_date') or '').strip()
        if raw:
            try:
                new_date = date.fromisoformat(raw)
            except ValueError:
                new_date = None
            if new_date != row.date:
                row.date, row.date_flag = new_date, ''
        acc = (data.get(f'row_{i}_account') or '').strip()
        row.account_id = int(acc) if acc.isdigit() else None
        validate_row(row, accounts_by_id)
    return accounts_by_id


def create_imported(result, *, project, user, accounts_by_id, paid_from=Expense.PAID_FROM_CASH, advance=None):
    """Create the ticked rows as DRAFT expenses, all or nothing."""
    if paid_from == Expense.PAID_FROM_ADVANCE:
        if advance is None:
            result.errors.append('اختر السلفة التي دُفعت منها المصاريف')
        elif result.total > advance.remaining:
            result.errors.append(
                f'إجمالي الصفوف المختارة ({format_money(result.total)}) أكبر من المتبقي في السلفة '
                f'{advance.advance_number} ({format_money(advance.remaining)})')
    if not result.included:
        result.errors.append('لم يتم اختيار أي صف')
    if not result.ok:
        return result
    with transaction.atomic():
        # rows added to the project by someone else since the preview
        existing = existing_in_project(project, result.included)
        for row in result.included:
            if (row.receipt_number.lower(), row.amount, _norm(row.kind)) in existing:
                continue
            expense = Expense(
                date=row.date, project=project,
                advance=advance if paid_from == Expense.PAID_FROM_ADVANCE else None,
                paid_from=paid_from, account=accounts_by_id[row.account_id],
                description=row.kind, receipt_number=row.receipt_number,
                amount=row.amount, amount_base=row.amount,
                created_by=user, updated_by=user,
            )
            expense.save()
            result.created.append(expense)
    return result


def import_template():
    """An empty .xlsx in the company's standard layout."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = 'المصاريف'
    ws.sheet_view.rightToLeft = True
    ws.append(['كشف المصروفات'])
    ws.append(['اسم المشروع:'])
    ws.append([])
    ws.append(list(IMPORT_COLUMNS.values()))
    for cell in ws[4]:
        cell.font = Font(bold=True)
    ws.append([1, '', '', '', ''])
    ws.append([])
    ws.append(['', '', '', END_MARKER, '=SUM(E5:E5)'])
    for col, width in zip('ABCDE', (6, 14, 14, 34, 16)):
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


# ---------------------------------------------------------------------------
# Bulk entry: many expenses of one project typed in a grid at once
# ---------------------------------------------------------------------------
def bulk_duplicates(project, rows):
    """
    Row numbers that look like a receipt entered twice: same receipt number,
    amount and date as an existing expense of the project, or as another row
    of the same sheet. Returns {row_no: 'reason'}.
    """
    found = {}
    seen = {}
    for row_no, d in rows:
        receipt = (d.get('receipt_number') or '').strip()
        if not receipt:
            continue
        key = (receipt.lower(), d['amount'], d['date'])
        if key in seen:
            found[row_no] = f'مكرر مع السطر {seen[key]}'
            continue
        seen[key] = row_no
        existing = list(find_duplicates(receipt, d['amount'], d['date'], project=project)[:3])
        if existing:
            found[row_no] = 'موجود مسبقاً: ' + '، '.join(e.expense_number for e in existing)
    return found


def create_bulk_expenses(*, user, project, paid_from, advance, rows, post=False):
    """
    `rows` is [(row_no, {'date', 'receipt_number', 'description', 'account',
    'amount'})]. Creates one DRAFT expense per row - and posts them when
    `post` (callers check the user may post) - all or nothing. Raises
    ValidationError naming the row when one is invalid or can't be posted.
    """
    from django.core.exceptions import ValidationError
    from apps.accounting.posting import PostingError

    total = sum((d['amount'] for _n, d in rows), Decimal('0'))
    if paid_from == Expense.PAID_FROM_ADVANCE and advance is not None and total > advance.remaining:
        raise ValidationError(
            f'إجمالي المصاريف ({format_money(total)}) أكبر من المتبقي في السلفة '
            f'{advance.advance_number} ({format_money(advance.remaining)})')
    created = []
    with transaction.atomic():
        for row_no, d in rows:
            expense = Expense(
                date=d['date'], project=project, account=d['account'],
                description=d['description'].strip(), receipt_number=(d.get('receipt_number') or '').strip(),
                amount=d['amount'], amount_base=d['amount'],
                paid_from=paid_from, advance=advance if paid_from == Expense.PAID_FROM_ADVANCE else None,
                created_by=user, updated_by=user,
            )
            try:
                expense.full_clean(exclude=['expense_number'])
            except ValidationError as exc:
                raise ValidationError(f'السطر {row_no}: ' + ' '.join(exc.messages))
            expense.save()
            if post:
                try:
                    expense.post(user=user)
                except PostingError as exc:
                    raise ValidationError(f'السطر {row_no}: {exc}')
            created.append(expense)
    return created
