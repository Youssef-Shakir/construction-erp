"""
Owner funding, "paid from" on expenses, the DataEntry role limits, the bulk
review queue, Excel import/export of expenses, duplicate warnings, money
formatting (IQD) and the list / project / dashboard UI additions.
"""
from datetime import timedelta
from decimal import Decimal
from io import BytesIO, StringIO

import pytest
from django.conf import settings as django_settings
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook, load_workbook

from apps.accounting.models import Account
from apps.accounting.posting import get_account_balance, get_trial_balance
from apps.advances.models import CashAdvance
from apps.core.models import CompanySettings, DocumentRejection, Partner
from apps.core.money import clear_cache
from apps.expenses.models import Expense
from apps.payments.models import OwnerFunding
from apps.projects.models import Project

D = Decimal
XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


@pytest.fixture(autouse=True)
def _money_cache():
    clear_cache()
    yield
    clear_cache()


@pytest.fixture
def books(db, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path / 'media'
    call_command('seed_demo', stdout=StringIO())
    return {
        'cash': Account.objects.get(code='1000'),
        'bank': Account.objects.get(code='1010'),
        'owner': Account.objects.get(code='3200'),
        'materials': Account.objects.get(code='5000'),
        'labor': Account.objects.get(code='5100'),
        'project': Project.objects.get(code='PRJ001'),
        'employee': Partner.objects.get(code='EMP001'),
    }


def make_user(django_user_model, email, group=None, superuser=False):
    if superuser:
        return django_user_model.objects.create_superuser(email=email, password='x', first_name='صاحب', last_name='الشركة')
    user = django_user_model.objects.create_user(email=email, password='x', first_name='موظف', last_name=group or '')
    if group:
        user.groups.add(Group.objects.get_or_create(name=group)[0])
    return user


@pytest.fixture
def owner(django_user_model, books):
    return make_user(django_user_model, 'owner@example.com', 'BusinessManager')


@pytest.fixture
def clerk(django_user_model, books):
    return make_user(django_user_model, 'clerk@example.com', 'DataEntry')


@pytest.fixture
def accountant(django_user_model, books):
    return make_user(django_user_model, 'acc@example.com', 'Accountant')


def expense(books, user=None, **kw):
    data = dict(date=timezone.localdate(), project=books['project'], account=books['materials'],
                description='اسمنت', amount=D('1000'), amount_base=D('1000'), created_by=user)
    data.update(kw)
    return Expense.objects.create(**data)


def fund(books, amount, account='cash', user=None):
    f = OwnerFunding.objects.create(date=timezone.localdate(), account=books[account], amount=D(amount),
                                    amount_base=D(amount), memo='إيداع')
    f.post(user=user)
    return f


def sheet(rows, headers=('رقم الوصل', 'تاريخ الوصل', 'نوع المصاريف', 'المبلغ')):
    wb = Workbook()
    ws = wb.active
    ws.append(['كشف مصاريف الموقع'])      # a title row above the headers is fine
    ws.append(list(headers))
    for r in rows:
        ws.append(list(r))
    out = BytesIO()
    wb.save(out)
    return SimpleUploadedFile('expenses.xlsx', out.getvalue(), content_type=XLSX)


# ===========================================================================
class TestSettings:
    def test_baghdad_time_zone(self):
        assert django_settings.TIME_ZONE == 'Asia/Baghdad'

    def test_default_dates_use_local_date(self, client, clerk):
        client.force_login(clerk)
        resp = client.get(reverse('expenses:create'))
        assert resp.context['form'].initial['date'] == timezone.localdate()


# ===========================================================================
class TestOwnerFunding:
    def test_post_debits_cash_credits_owner_account(self, books, owner):
        f = fund(books, '5000000', user=owner)
        lines = {l.account.code: l for l in f.journal_entry.lines.all()}
        assert lines['1000'].debit == D('5000000') and lines['3200'].credit == D('5000000')
        assert get_account_balance(books['cash']) == D('5000000')
        assert get_account_balance(books['owner']) == D('5000000')
        assert get_trial_balance()['is_balanced']

    def test_bank_funding_and_cancel_reverses(self, books, owner):
        f = fund(books, '250000', account='bank', user=owner)
        assert get_account_balance(books['bank']) == D('250000')
        f.cancel(user=owner)
        f.refresh_from_db()
        assert f.status == 'cancelled' and f.journal_entry.is_reversed
        assert get_account_balance(books['bank']) == D('0')

    def test_screen_create_and_post(self, client, books, owner):
        client.force_login(owner)
        resp = client.post(reverse('payments:funding_create'), {
            'date': timezone.localdate().isoformat(), 'account': books['cash'].pk,
            'amount': '1,500,000', 'memo': 'تمويل الموقع'})
        f = OwnerFunding.objects.get()
        assert resp.status_code == 302 and f.amount == D('1500000') and f.status == 'draft'
        client.post(reverse('payments:funding_post', args=[f.pk]))
        f.refresh_from_db()
        assert f.status == 'posted'
        assert client.get(reverse('payments:funding_list')).status_code == 200
        assert client.get(reverse('payments:funding_detail', args=[f.pk])).status_code == 200

    def test_data_entry_cannot_open_owner_funding(self, client, clerk):
        client.force_login(clerk)
        assert client.get(reverse('payments:funding_create')).status_code == 302
        assert client.get(reverse('payments:funding_list')).status_code == 302


class TestNegativeCashWarning:
    def test_draft_expense_shows_shortfall(self, client, books, owner):
        fund(books, '300', user=owner)
        exp = expense(books, amount=D('1000'))
        client.force_login(owner)
        resp = client.get(reverse('expenses:detail', args=[exp.pk]))
        shortfall = resp.context['shortfall']
        assert shortfall['balance'] == D('300') and shortfall['after'] == D('-700')
        assert 'سيجعل رصيد' in resp.content.decode()

    def test_posting_into_negative_warns_and_dashboard_flags_it(self, client, books, owner):
        exp = expense(books, amount=D('1000'))
        client.force_login(owner)
        resp = client.post(reverse('expenses:post', args=[exp.pk]), follow=True)
        msgs = [str(m) for m in resp.context['messages']]
        assert any('بالسالب' in m for m in msgs)
        exp.refresh_from_db()
        assert exp.status == 'posted'          # a warning, not a block
        home = client.get(reverse('dashboard:home'))
        assert any('بالسالب' in i['text'] and i['level'] == 'danger' for i in home.context['attention'])

    def test_no_warning_when_covered(self, books, owner):
        from apps.payments.services import shortfall_for
        fund(books, '5000', user=owner)
        assert shortfall_for(expense(books, amount=D('1000'))) is None


# ===========================================================================
class TestPaidFrom:
    @pytest.mark.parametrize('paid_from,code', [('cash', '1000'), ('bank', '1010')])
    def test_credit_account_follows_paid_from(self, books, owner, paid_from, code):
        exp = expense(books, paid_from=paid_from)
        exp.post(user=owner)
        credit = exp.journal_entry.lines.get(credit__gt=0)
        assert credit.account.code == code

    def test_advance_expense_credits_advances_account(self, books, owner):
        adv = CashAdvance.objects.create(project=books['project'], recipient=books['employee'],
                                         date=timezone.localdate(), purpose='موقع', amount=D('5000'), amount_base=D('5000'))
        fund(books, '5000', user=owner)
        adv.post(user=owner)
        exp = expense(books, advance=adv, paid_from='advance')
        exp.post(user=owner)
        credit = exp.journal_entry.lines.get(credit__gt=0)
        assert credit.account.code == '1200' and credit.partner == books['employee']

    def test_form_requires_advance_for_advance_source(self, client, books, clerk):
        client.force_login(clerk)
        resp = client.post(reverse('expenses:create'), {
            'date': timezone.localdate().isoformat(), 'project': books['project'].pk,
            'account': books['materials'].pk, 'amount': '100', 'description': 'x', 'paid_from': 'advance'})
        assert resp.status_code == 200 and 'advance' in resp.context['form'].errors

    def test_form_drops_advance_when_paid_from_cash(self, client, books, clerk, owner):
        adv = CashAdvance.objects.create(project=books['project'], recipient=books['employee'],
                                         date=timezone.localdate(), purpose='موقع', amount=D('5000'), amount_base=D('5000'))
        adv.post(user=owner)
        client.force_login(clerk)
        client.post(reverse('expenses:create'), {
            'date': timezone.localdate().isoformat(), 'project': books['project'].pk, 'advance': adv.pk,
            'account': books['materials'].pk, 'amount': '100', 'description': 'بنزين', 'paid_from': 'bank'})
        exp = Expense.objects.get(description='بنزين')
        assert exp.paid_from == 'bank' and exp.advance is None


# ===========================================================================
class TestDataEntryRole:
    def test_drafts_and_attachments_only(self, client, books, clerk, owner):
        client.force_login(clerk)
        resp = client.post(reverse('expenses:create'), {
            'date': timezone.localdate().isoformat(), 'project': books['project'].pk,
            'account': books['materials'].pk, 'amount': '250,000', 'description': 'رمل'})
        assert resp.status_code == 302
        exp = Expense.objects.get(description='رمل')
        assert exp.amount == D('250000') and exp.created_by == clerk

        # upload to own draft: allowed
        resp = client.post(reverse('core:attachment_upload'), {
            'content_type_id': __import__('django.contrib.contenttypes.models', fromlist=['ContentType'])
            .ContentType.objects.get_for_model(Expense).pk,
            'object_id': exp.pk, 'file': SimpleUploadedFile('r.pdf', b'%PDF-1.4\n%%EOF', content_type='application/pdf')})
        assert resp.status_code == 200

        # post / cancel / review: refused
        client.post(reverse('expenses:post', args=[exp.pk]))
        exp.refresh_from_db()
        assert exp.status == 'draft'
        assert client.get(reverse('dashboard:review')).status_code == 302
        client.post(reverse('dashboard:review_action'), {'selected': [f'expense:{exp.pk}'], 'action': 'post'})
        exp.refresh_from_db()
        assert exp.status == 'draft'

        exp.post(user=owner)
        client.post(reverse('expenses:cancel', args=[exp.pk]))
        exp.refresh_from_db()
        assert exp.status == 'posted'
        # posted: no edit
        resp = client.post(reverse('expenses:edit', args=[exp.pk]), {
            'date': timezone.localdate().isoformat(), 'account': books['materials'].pk,
            'amount': '1', 'description': 'changed'})
        exp.refresh_from_db()
        assert exp.description == 'رمل' and exp.amount == D('250000')

    def test_own_home_page_without_money(self, client, books, clerk):
        expense(books, user=clerk, description='مسودتي')
        client.force_login(clerk)
        resp = client.get(reverse('dashboard:home'))
        html = resp.content.decode()
        assert 'مسودتي' in html and 'المال المتوفر لديك' not in html
        assert resp.context['drafts_count'] == 1

    def test_sidebar_hides_reports(self, client, clerk):
        client.force_login(clerk)
        html = client.get(reverse('dashboard:home')).content.decode()
        assert reverse('accounting:trial_balance') not in html
        assert reverse('payments:funding_list') not in html


# ===========================================================================
class TestReviewQueue:
    def test_only_owner_sees_it(self, client, accountant, owner):
        client.force_login(accountant)
        assert client.get(reverse('dashboard:review')).status_code == 302
        client.force_login(owner)
        assert client.get(reverse('dashboard:review')).status_code == 200

    def test_bulk_post(self, client, books, owner, clerk):
        fund(books, '10000', user=owner)
        a, b = expense(books, user=clerk), expense(books, user=clerk, amount=D('2000'))
        client.force_login(owner)
        resp = client.get(reverse('dashboard:review'))
        assert {r['key'] for r in resp.context['rows']} >= {f'expense:{a.pk}', f'expense:{b.pk}'}
        client.post(reverse('dashboard:review_action'),
                    {'selected': [f'expense:{a.pk}', f'expense:{b.pk}'], 'action': 'post'})
        a.refresh_from_db(); b.refresh_from_db()
        assert a.status == b.status == 'posted'
        assert a.posted_by == owner
        assert get_trial_balance()['is_balanced']

    def test_one_failure_does_not_block_the_rest(self, client, books, owner, clerk):
        adv = CashAdvance.objects.create(project=books['project'], recipient=books['employee'],
                                         date=timezone.localdate(), purpose='x', amount=D('100'), amount_base=D('100'))
        bad = expense(books, advance=adv, paid_from='advance', amount=D('50'))   # advance not posted yet
        good = expense(books)
        client.force_login(owner)
        resp = client.post(reverse('dashboard:review_action'),
                           {'selected': [f'expense:{bad.pk}', f'expense:{good.pk}'], 'action': 'post'}, follow=True)
        bad.refresh_from_db(); good.refresh_from_db()
        assert bad.status == 'draft' and good.status == 'posted'
        assert any(bad.expense_number in str(m) for m in resp.context['messages'])

    def test_reject_then_fix(self, client, books, owner, clerk):
        from apps.dashboard.review import pending_count
        baseline = pending_count()            # seed_demo's own draft invoice / bill
        exp = expense(books, user=clerk, receipt_number='77')
        client.force_login(owner)
        client.post(reverse('dashboard:review_action'), {'selected': [f'expense:{exp.pk}'], 'action': 'reject', 'reason': ''})
        assert not DocumentRejection.objects.exists()          # reason required
        client.post(reverse('dashboard:review_action'),
                    {'selected': [f'expense:{exp.pk}'], 'action': 'reject', 'reason': 'المبلغ لا يطابق الوصل'})
        assert DocumentRejection.objects.filter(resolved_at__isnull=True).count() == 1
        assert not [r for r in client.get(reverse('dashboard:review')).context['rows'] if r['key'] == f'expense:{exp.pk}']
        assert client.get(reverse('dashboard:home')).context['pending_review'] == baseline

        client.force_login(clerk)
        home = client.get(reverse('dashboard:home'))
        assert [r['number'] for r in home.context['rejected']] == [exp.expense_number]
        assert 'المبلغ لا يطابق الوصل' in home.content.decode()
        client.post(reverse('expenses:edit', args=[exp.pk]), {
            'date': exp.date.isoformat(), 'project': books['project'].pk, 'account': books['materials'].pk,
            'amount': '1100', 'description': 'اسمنت', 'receipt_number': '77'})
        assert not DocumentRejection.objects.filter(resolved_at__isnull=True).exists()
        client.force_login(owner)
        assert client.get(reverse('dashboard:home')).context['pending_review'] == baseline + 1

    def test_owner_dashboard_card(self, client, books, owner, clerk):
        from apps.dashboard.review import pending_count
        expense(books, user=clerk)
        client.force_login(owner)
        html = client.get(reverse('dashboard:home')).content.decode()
        assert f'بانتظار الترحيل ({pending_count()})' in html and pending_count() >= 1
        assert reverse('dashboard:review') in html


# ===========================================================================
class TestExcelImport:
    def test_creates_drafts_for_project(self, client, books, clerk):
        client.force_login(clerk)
        resp = client.post(reverse('expenses:import'), {
            'project': books['project'].pk, 'paid_from': 'cash', 'skip_duplicates': 'on',
            'file': sheet([
                ('101', '2026-11-20', 'مصروفات المواد', 1500000),
                (102, '21/11/2026', '5100', '250,000'),
                ('103', timezone.datetime(2026, 11, 22), 'مصروفات النقل', 75000.0),
            ])})
        assert resp.status_code == 302
        rows = list(Expense.objects.order_by('receipt_number'))
        assert [e.receipt_number for e in rows] == ['101', '102', '103']
        assert all(e.status == 'draft' and e.project == books['project'] and e.created_by == clerk for e in rows)
        assert [e.account.code for e in rows] == ['5000', '5100', '5300']
        assert rows[0].amount == D('1500000') and rows[1].date.isoformat() == '2026-11-21'

    def test_bad_row_creates_nothing(self, client, books, clerk):
        client.force_login(clerk)
        resp = client.post(reverse('expenses:import'), {
            'project': books['project'].pk, 'paid_from': 'cash',
            'file': sheet([('1', '2026-11-20', 'مصروفات المواد', 100), ('2', 'أمس', 'مصروفات المواد', 'abc')])})
        assert resp.status_code == 200 and not Expense.objects.exists()
        result = resp.context['result']
        assert result.row_errors and result.row_errors[0].line == 4

    def test_unknown_kind_uses_default_account(self, client, books, clerk):
        client.force_login(clerk)
        client.post(reverse('expenses:import'), {
            'project': books['project'].pk, 'paid_from': 'cash', 'default_account': books['labor'].pk,
            'file': sheet([('9', '2026-11-20', 'أجور حراسة', 40000)])})
        exp = Expense.objects.get()
        assert exp.account == books['labor'] and exp.description == 'أجور حراسة'

    def test_duplicates_skipped(self, client, books, clerk):
        expense(books, receipt_number='500', amount=D('900'), date=timezone.datetime(2026, 11, 20).date())
        client.force_login(clerk)
        resp = client.post(reverse('expenses:import'), {
            'project': books['project'].pk, 'paid_from': 'cash', 'skip_duplicates': 'on',
            'file': sheet([('500', '2026-11-20', 'مصروفات المواد', 900),     # in the database
                           ('501', '2026-11-20', 'مصروفات المواد', 10),
                           ('501', '2026-11-20', 'مصروفات المواد', 10)])})   # twice in the file
        assert resp.status_code == 200            # stays on the page to show the duplicates
        assert Expense.objects.filter(receipt_number='501').count() == 1
        assert Expense.objects.filter(receipt_number='500').count() == 1
        assert len(resp.context['result'].skipped) == 2

    def test_missing_headers(self, client, books, clerk):
        client.force_login(clerk)
        resp = client.post(reverse('expenses:import'), {
            'project': books['project'].pk, 'paid_from': 'cash',
            'file': sheet([('x', 'y')], headers=('a', 'b'))})
        assert resp.context['result'].errors and not Expense.objects.exists()

    def test_template_download(self, client, clerk):
        client.force_login(clerk)
        resp = client.get(reverse('expenses:import') + '?template=1')
        ws = load_workbook(BytesIO(resp.content)).active
        assert [c.value for c in ws[1]] == ['رقم الوصل', 'تاريخ الوصل', 'نوع المصاريف', 'المبلغ']


# ===========================================================================
class TestDuplicateWarning:
    def post(self, client, books, **extra):
        data = {'date': '2026-11-20', 'project': books['project'].pk, 'account': books['materials'].pk,
                'amount': '900', 'description': 'حديد', 'receipt_number': '42'}
        data.update(extra)
        return client.post(reverse('expenses:create'), data)

    def test_warns_then_saves_on_confirm(self, client, books, clerk):
        client.force_login(clerk)
        assert self.post(client, books).status_code == 302
        resp = self.post(client, books)
        assert resp.status_code == 200 and resp.context['form'].duplicates
        assert 'قد يكون مكرراً' in resp.content.decode()
        assert Expense.objects.count() == 1
        assert self.post(client, books, confirm_duplicate='on').status_code == 302
        assert Expense.objects.count() == 2

    def test_different_amount_is_not_a_duplicate(self, client, books, clerk):
        client.force_login(clerk)
        self.post(client, books)
        assert self.post(client, books, amount='901').status_code == 302


# ===========================================================================
class TestExpenseFormAndList:
    def test_save_and_add_another_keeps_fields(self, client, books, clerk):
        client.force_login(clerk)
        resp = client.post(reverse('expenses:create'), {
            'date': '2026-11-20', 'project': books['project'].pk, 'account': books['materials'].pk,
            'amount': '10', 'description': 'a', 'receipt_number': 'R-9', 'save_add': '1'})
        url = resp['Location']
        assert url.startswith(reverse('expenses:create'))
        form = client.get(url).context['form']
        assert form.initial['project'] == books['project']
        assert form.initial['date'].isoformat() == '2026-11-20'
        assert form.initial['receipt_number'] == 'R-9'

    def test_field_order_and_recent_accounts_first(self, client, books, clerk):
        expense(books, user=clerk, account=books['labor'])
        client.force_login(clerk)
        form = client.get(reverse('expenses:create')).context['form']
        assert list(form.fields)[:6] == ['project', 'receipt_number', 'date', 'description', 'amount', 'account']
        groups = form.fields['account'].choices
        assert groups[1][0] == 'الأكثر استخداماً' and groups[1][1][0][0] == books['labor'].pk

    def test_list_filters_total_and_columns(self, client, books, clerk, owner):
        today = timezone.localdate()
        expense(books, user=clerk, amount=D('100'), date=today)
        expense(books, user=clerk, amount=D('200'), date=today - timedelta(days=40))
        posted = expense(books, user=clerk, amount=D('300'), date=today)
        posted.post(user=owner)
        expense(books, amount=D('999'), project=None, date=today)
        client.force_login(owner)
        resp = client.get(reverse('expenses:list'), {
            'project': books['project'].pk, 'date_from': (today - timedelta(days=7)).isoformat(),
            'date_to': today.isoformat()})
        assert resp.context['summary'] == {'count': 2, 'total': D('400')}
        html = resp.content.decode()
        assert 'الإجمالي' in html and clerk.get_full_name() in html and owner.get_full_name() in html
        assert f'title="5000 - مصروفات المواد"' in html

    def test_excel_export_respects_filters(self, client, books, owner):
        expense(books, amount=D('100'), receipt_number='A')
        expense(books, amount=D('50'), project=None, receipt_number='B')
        client.force_login(owner)
        resp = client.get(reverse('expenses:list'), {'project': books['project'].pk, 'export': 'xlsx'})
        assert resp['Content-Type'] == XLSX
        ws = load_workbook(BytesIO(resp.content)).active
        values = [[c.value for c in row] for row in ws.iter_rows()]
        assert values[0][0] == 'رقم المصروف'
        assert [r[3] for r in values[1:] if r[0] and r[0].startswith('EXP')] == ['A']
        assert values[-1][8] == 100


# ===========================================================================
class TestMoneyFormatting:
    def test_iqd_has_no_decimals(self, books):
        from apps.core.templatetags.erp_extras import amount
        assert amount(D('1500.00')) == '1,500.00'
        s = CompanySettings.get_settings()
        s.currency = 'IQD'
        s.save()
        assert amount(D('1500000.00')) == '1,500,000'

    def test_money_field_parses_separators_and_arabic_digits(self):
        from apps.core.forms import MoneyField
        f = MoneyField()
        assert f.clean('1,500,000') == D('1500000')
        assert f.clean('٢٥٠٠') == D('2500')

    def test_body_carries_decimals(self, client, books, clerk):
        s = CompanySettings.get_settings()
        s.currency = 'IQD'
        s.save()
        client.force_login(clerk)
        assert 'data-money-decimals="0"' in client.get(reverse('dashboard:home')).content.decode()


# ===========================================================================
class TestTemplatesAndProjects:
    def test_multiline_comments_do_not_leak(self, books):
        html = render_to_string('partials/history_tab.html', {'history_records': []})
        assert 'Required context' not in html
        html = render_to_string('partials/attachment_tab.html', {'attachments': [], 'content_type_id': 1, 'object_id': 1})
        assert 'Required context' not in html and 'Three ways' not in html

    def test_project_without_customer(self, client, owner):
        client.force_login(owner)
        resp = client.post(reverse('projects:create'), {'code': 'P-NC', 'name': 'بدون عميل', 'status': 'active'})
        assert resp.status_code == 302
        project = Project.objects.get(code='P-NC')
        assert project.customer is None
        resp = client.get(reverse('projects:detail', args=[project.pk]))
        assert resp.status_code == 200
        assert resp.context['has_details'] is False
        assert 'تفاصيل المشروع' not in resp.content.decode()

    def test_project_page_counts_and_breakdown(self, client, books, owner):
        expense(books, amount=D('100'))
        expense(books, amount=D('50'))
        expense(books, amount=D('70'), account=books['labor']).post(user=owner)
        client.force_login(owner)
        resp = client.get(reverse('projects:detail', args=[books['project'].pk]))
        assert resp.context['active_tab'] == 'expenses'
        assert resp.context['counts']['expenses'] == 3
        rows = {r['account__code']: r for r in resp.context['breakdown']}
        assert rows['5000']['draft'] == D('150') and rows['5100']['posted'] == D('70')
        assert resp.context['breakdown_total']['total'] == D('220')
        assert 'tab-count' in resp.content.decode()


class TestCashbox:
    def test_running_balance(self, client, books, owner):
        fund(books, '1000', user=owner)
        e = expense(books, amount=D('400'))
        e.post(user=owner)
        client.force_login(owner)
        resp = client.get(reverse('payments:cashbox'), {'account': '1000'})
        balances = [r['balance'] for r in resp.context['rows']]
        assert balances == [D('1000'), D('600')]
        assert resp.context['closing'] == D('600')

    def test_data_entry_blocked(self, client, clerk):
        client.force_login(clerk)
        assert client.get(reverse('payments:cashbox')).status_code == 302
