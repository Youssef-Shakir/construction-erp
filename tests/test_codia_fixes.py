"""
Codia fix list (Dec 2026): attachments on every document type, persistent
sessions, fixed assets, cost splitting, project transfers, DataEntry
ownership, the standard Excel sheet import, projects list paging.
"""
from datetime import date
from decimal import Decimal
from io import BytesIO, StringIO

import pytest
from django.conf import settings as django_settings
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook

from apps.accounting.models import Account
from apps.advances.models import CashAdvance
from apps.core.attachments import attachments_for
from apps.core.money import clear_cache
from apps.expenses.models import Expense
from apps.invoicing.models import Bill, Invoice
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
        'materials': Account.objects.get(code='5000'),
        'labor': Account.objects.get(code='5100'),
        'project': Project.objects.get(code='PRJ001'),
        'project2': Project.objects.get(code='PRJ002'),
    }


def make_user(django_user_model, email, group=None, superuser=False):
    if superuser:
        return django_user_model.objects.create_superuser(email=email, password='x', first_name='صاحب', last_name='الشركة')
    user = django_user_model.objects.create_user(email=email, password='x', first_name='موظف', last_name=email[:3])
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
def clerk2(django_user_model, books):
    return make_user(django_user_model, 'other@example.com', 'DataEntry')


def pdf_file(name='contract.pdf'):
    return SimpleUploadedFile(name, b'%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n', content_type='application/pdf')


def xlsx_file(name='boq.xlsx'):
    wb = Workbook()
    wb.active.append(['بند', 'كمية'])
    out = BytesIO()
    wb.save(out)
    return SimpleUploadedFile(name, out.getvalue(), content_type=XLSX)


def upload(client, obj, *files):
    return client.post(reverse('core:attachment_upload'), {
        'content_type_id': ContentType.objects.get_for_model(type(obj)).pk,
        'object_id': obj.pk, 'file': list(files)})


# ===========================================================================
# 1. Bugs
# ===========================================================================
class TestAttachmentTargets:
    def test_project_accepts_pdf_and_xlsx(self, client, books, owner):
        client.force_login(owner)
        resp = upload(client, books['project'], pdf_file(), xlsx_file())
        assert resp.status_code == 200
        names = sorted(a.original_filename for a in attachments_for(books['project']))
        assert names == ['boq.xlsx', 'contract.pdf']
        page = client.get(reverse('projects:detail', args=[books['project'].pk]))
        assert 'boq.xlsx' in page.content.decode()

    @pytest.mark.parametrize('kind', ['invoice', 'bill', 'advance', 'funding'])
    def test_every_document_with_an_attachments_tab(self, client, books, owner, kind):
        today = timezone.localdate()
        if kind == 'invoice':
            obj = Invoice.objects.first()
        elif kind == 'bill':
            obj = Bill.objects.first()
        elif kind == 'advance':
            from apps.core.models import Partner
            obj = CashAdvance.objects.create(project=books['project'], recipient=Partner.objects.get(code='EMP001'),
                                             date=today, purpose='x', amount=D('10'), amount_base=D('10'))
        else:
            obj = OwnerFunding.objects.create(date=today, account=books['cash'], amount=D('10'), amount_base=D('10'))
        client.force_login(owner)
        assert upload(client, obj, pdf_file()).status_code == 200
        assert len(list(attachments_for(obj))) == 1

    def test_unknown_models_still_refused(self, client, books, owner):
        client.force_login(owner)
        resp = client.post(reverse('core:attachment_upload'), {
            'content_type_id': ContentType.objects.get_for_model(Account).pk,
            'object_id': books['cash'].pk, 'file': pdf_file()})
        assert resp.status_code == 404


class TestSessions:
    def test_sessions_are_stored_in_the_database(self, client, owner):
        from django.contrib.sessions.models import Session
        assert django_settings.SESSION_ENGINE == 'django.contrib.sessions.backends.db'
        client.force_login(owner)
        key = client.cookies[django_settings.SESSION_COOKIE_NAME].value
        assert Session.objects.filter(session_key=key).exists()
        # a "restart": a brand-new client process with only the browser cookie
        from django.test import Client
        fresh = Client()
        fresh.cookies[django_settings.SESSION_COOKIE_NAME] = key
        assert fresh.get(reverse('dashboard:home')).status_code == 200

    def test_placeholder_secret_key_refused_in_production(self):
        import subprocess, sys, os
        env = {**os.environ, 'DEBUG': 'False', 'SECRET_KEY': 'change-me-long-random-string',
               'DJANGO_SETTINGS_MODULE': 'config.settings'}
        out = subprocess.run([sys.executable, '-c', 'import django; django.setup()'], env=env,
                             capture_output=True, text=True, cwd=django_settings.BASE_DIR)
        assert out.returncode != 0 and 'SECRET_KEY' in out.stderr


class TestDates:
    def test_baghdad(self):
        assert django_settings.TIME_ZONE == 'Asia/Baghdad' and django_settings.USE_TZ


# ===========================================================================
# 2. Accounting gaps
# ===========================================================================
def lines_of(entry):
    return sorted((l.account.code, l.debit, l.credit, l.project_id) for l in entry.lines.all())


class TestFixedAssets:
    def test_asset_account_offered_and_posts_to_balance_sheet(self, client, books, owner):
        roller = Account.objects.get(code='1530')
        client.force_login(owner)
        page = client.get(reverse('expenses:create')).content.decode()
        assert 'شراء أصل' in page and '1530' in page
        resp = client.post(reverse('expenses:create'), {
            'project': books['project'].pk, 'date': '2026-11-20', 'description': 'شراء رولر',
            'amount': '12,000,000', 'account': roller.pk, 'paid_from': 'cash'})
        assert resp.status_code == 302, resp.content.decode()[:500]
        exp = Expense.objects.get(description='شراء رولر')
        exp.post(owner)
        assert ('1530', D('12000000'), D('0'), books['project'].pk) in lines_of(exp.journal_entry)
        assert exp.is_asset_purchase

    def test_other_asset_accounts_still_refused(self, books, owner):
        from django.core.exceptions import ValidationError
        exp = Expense(date=date(2026, 11, 20), description='x', amount=D('5'), amount_base=D('5'),
                      account=books['cash'], project=books['project'])
        with pytest.raises(ValidationError):
            exp.full_clean(exclude=['expense_number'])


class TestSplit:
    def test_split_amounts_add_up(self):
        from apps.expenses.services import split_amounts
        a = split_amounts(D('1000000'), [D(1), D(1), D(1)])
        assert sum(a) == D('1000000') and a[0] == a[1]
        assert split_amounts(D('900'), [D(50), D(30), D(20)]) == [D('450'), D('270'), D('180')]

    def test_equal_split_creates_drafts(self, client, books, owner):
        client.force_login(owner)
        resp = client.post(reverse('expenses:split'), {
            'date': '2026-11-30', 'description': 'إيجار المكتب', 'total': '3,000,000',
            'account': books['labor'].pk, 'paid_from': 'cash', 'mode': 'equal',
            'share_project': [books['project'].pk, books['project2'].pk]})
        assert resp.status_code == 302, resp.content.decode()[:800]
        rows = Expense.objects.filter(split_ref__startswith='SPL-')
        assert rows.count() == 2 and {r.amount for r in rows} == {D('1500000')}
        assert all(r.status == 'draft' for r in rows)
        assert {r.project_id for r in rows} == {books['project'].pk, books['project2'].pk}

    def test_percent_must_total_100(self, client, books, owner):
        client.force_login(owner)
        p1, p2 = books['project'].pk, books['project2'].pk
        resp = client.post(reverse('expenses:split'), {
            'date': '2026-11-30', 'description': 'مولدة', 'total': '1000',
            'account': books['labor'].pk, 'paid_from': 'cash', 'mode': 'percent',
            'share_project': [p1, p2], f'pct_{p1}': '60', f'pct_{p2}': '30'})
        assert resp.status_code == 200 and '100%' in resp.content.decode()
        resp = client.post(reverse('expenses:split'), {
            'date': '2026-11-30', 'description': 'مولدة', 'total': '1000',
            'account': books['labor'].pk, 'paid_from': 'cash', 'mode': 'percent',
            'share_project': [p1, p2], f'pct_{p1}': '70', f'pct_{p2}': '30'})
        assert resp.status_code == 302
        assert sorted(Expense.objects.filter(description__startswith='مولدة').values_list('amount', flat=True)) == [D('300'), D('700')]


class TestTransfer:
    def _posted(self, books, owner):
        exp = Expense.objects.create(date=date(2026, 11, 20), project=books['project'], account=books['materials'],
                                     description='اسمنت', amount=D('500000'), amount_base=D('500000'))
        exp.post(owner)
        return exp

    def test_transfer_reverses_and_reposts(self, client, books, owner):
        from django.db.models import Sum
        from apps.accounting.models import JournalLine

        def cost(p):
            agg = JournalLine.objects.filter(project=p, account__code='5000', entry__is_posted=True) \
                .aggregate(d=Sum('debit'), c=Sum('credit'))
            return (agg['d'] or 0) - (agg['c'] or 0)
        before1, before2 = cost(books['project']), cost(books['project2'])
        exp = self._posted(books, owner)
        old = exp.journal_entry
        client.force_login(owner)
        resp = client.post(reverse('expenses:transfer', args=[exp.pk]),
                           {'project': books['project2'].pk, 'reason': 'سُجّل خطأ'})
        assert resp.status_code == 302
        exp.refresh_from_db(); old.refresh_from_db()
        assert exp.project == books['project2'] and old.is_reversed
        assert ('5000', D('500000'), D('0'), books['project2'].pk) in lines_of(exp.journal_entry)
        t = exp.transfers.get()
        assert t.from_project == books['project'] and t.to_project == books['project2'] and t.transferred_by == owner
        page = client.get(reverse('expenses:detail', args=[exp.pk])).content.decode()
        assert 'سجل النقل' in page and 'سُجّل خطأ' in page
        assert cost(books['project']) == before1
        assert cost(books['project2']) == before2 + D('500000')
        assert exp.history.count() >= 2

    def test_transfer_needs_reason_and_posting_rights(self, client, books, owner, clerk):
        exp = self._posted(books, owner)
        from apps.accounting.posting import PostingError
        with pytest.raises(PostingError):
            exp.transfer_to(books['project2'], user=owner, reason='')
        client.force_login(clerk)
        client.post(reverse('expenses:transfer', args=[exp.pk]), {'project': books['project2'].pk, 'reason': 'x'})
        exp.refresh_from_db()
        assert exp.project == books['project']


# ===========================================================================
# 3. Roles and workflow
# ===========================================================================
class TestDataEntryOwnership:
    def _draft(self, books, user, **kw):
        data = dict(date=date(2026, 11, 20), project=books['project'], account=books['materials'],
                    description='رمل', amount=D('1000'), amount_base=D('1000'), created_by=user)
        data.update(kw)
        return Expense.objects.create(**data)

    def _edit(self, client, exp, description):
        return client.post(reverse('expenses:edit', args=[exp.pk]), {
            'project': exp.project_id, 'date': '2026-11-20', 'description': description,
            'amount': '1000', 'account': exp.account_id, 'paid_from': 'cash'})

    def test_clerk_edits_only_own_drafts(self, client, books, clerk, clerk2):
        mine, theirs = self._draft(books, clerk), self._draft(books, clerk2)
        client.force_login(clerk)
        self._edit(client, mine, 'رمل ناعم')
        self._edit(client, theirs, 'تلاعب')
        mine.refresh_from_db(); theirs.refresh_from_db()
        assert mine.description == 'رمل ناعم' and theirs.description == 'رمل'
        assert client.get(reverse('expenses:edit', args=[theirs.pk])).status_code == 302
        page = client.get(reverse('expenses:detail', args=[theirs.pk])).content.decode()
        assert reverse('expenses:edit', args=[theirs.pk]) not in page
        page = client.get(reverse('expenses:detail', args=[mine.pk])).content.decode()
        assert reverse('expenses:edit', args=[mine.pk]) in page

    def test_clerk_cannot_post_cancel_or_edit_posted(self, client, books, clerk, owner):
        exp = self._draft(books, clerk)
        client.force_login(clerk)
        client.post(reverse('expenses:post', args=[exp.pk]))
        exp.refresh_from_db()
        assert exp.status == 'draft'
        exp.post(owner)
        self._edit(client, exp, 'بعد الترحيل')
        client.post(reverse('expenses:cancel', args=[exp.pk]))
        exp.refresh_from_db()
        assert exp.status == 'posted' and exp.description == 'رمل'

    def test_owner_and_accountant_edit_any_draft(self, client, books, clerk, owner):
        exp = self._draft(books, clerk)
        client.force_login(owner)
        self._edit(client, exp, 'صححه المالك')
        exp.refresh_from_db()
        assert exp.description == 'صححه المالك'

    def test_clerk_can_upload_to_own_draft(self, client, books, clerk):
        exp = self._draft(books, clerk)
        client.force_login(clerk)
        assert upload(client, exp, pdf_file()).status_code == 200

    def test_created_and_posted_by_in_list(self, client, books, clerk, owner):
        exp = self._draft(books, clerk, receipt_number='R-77')
        exp.post(owner)
        client.force_login(owner)
        page = client.get(reverse('expenses:list') + '?q=R-77').content.decode()
        assert clerk.get_full_name() in page and owner.get_full_name() in page


class TestDuplicatesPerProject:
    def test_same_receipt_on_other_project_is_not_a_duplicate(self, books):
        from apps.expenses.services import duplicate_ids, find_duplicates
        kw = dict(date=date(2026, 11, 20), account=books['materials'], description='x',
                  amount=D('7000'), amount_base=D('7000'), receipt_number='9')
        a = Expense.objects.create(project=books['project'], **kw)
        b = Expense.objects.create(project=books['project2'], **kw)
        assert duplicate_ids([a, b]) == set()
        c = Expense.objects.create(project=books['project'], **kw)
        assert duplicate_ids([a, b, c]) == {a.pk, c.pk}
        assert list(find_duplicates('9', D('7000'), date(2026, 11, 20), exclude_pk=a.pk, project=books['project'])) == [c]

    def test_form_warns_for_same_project(self, client, books, owner):
        Expense.objects.create(project=books['project'], date=date(2026, 11, 20), account=books['materials'],
                               description='x', amount=D('7000'), amount_base=D('7000'), receipt_number='9')
        client.force_login(owner)
        data = {'project': books['project'].pk, 'receipt_number': '9', 'date': '2026-11-20',
                'description': 'y', 'amount': '7,000', 'account': books['materials'].pk, 'paid_from': 'cash'}
        assert client.post(reverse('expenses:create'), data).status_code == 200   # warned
        data['project'] = books['project2'].pk
        assert client.post(reverse('expenses:create'), data).status_code == 302


# ===========================================================================
# 4. Excel import (the company's standard sheet)
# ===========================================================================
def standard_sheet(rows, total=None, after=()):
    wb = Workbook()
    ws = wb.active
    ws.append(['شركة البناء - كشف المصروفات'])
    ws.append(['المشروع: مدرسة', None, None, 'الشهر: 11'])
    ws.append([])
    ws.append(['ت', 'رقم الوصل', 'تاريخ الوصل', 'نوع المصاريف', 'المبلغ'])
    for i, r in enumerate(rows, start=1):
        ws.append([i, *r])
    ws.append([None, None, None, 'مجموع المصروفات', total])
    for r in after:
        ws.append(list(r))
    out = BytesIO()
    wb.save(out)
    return SimpleUploadedFile('kashf.xlsx', out.getvalue(), content_type=XLSX)


def preview(client, books, rows, **kw):
    data = {'step': 'upload', 'project': books['project'].pk, 'paid_from': 'cash', 'file': standard_sheet(rows, **kw)}
    resp = client.post(reverse('expenses:import'), data)
    assert resp.status_code == 200
    return resp


def confirm(client, result, overrides=None):
    """Post the preview back as the browser would: every selectable row as shown."""
    data = {'step': 'confirm'}
    for i, row in enumerate(result.rows):
        if row.selectable and row.include:
            data[f'row_{i}_include'] = '1'
        data[f'row_{i}_date'] = row.date.isoformat() if row.date else ''
        data[f'row_{i}_account'] = row.account_id or ''
    data.update(overrides or {})
    return client.post(reverse('expenses:import'), data)


class TestStandardSheetImport:
    def test_reads_between_header_and_total(self, client, books, clerk):
        client.force_login(clerk)
        resp = preview(client, books, [
            ('101', timezone.datetime(2026, 11, 20), 'اسمنت مقاوم', 1500000),
            ('102', timezone.datetime(2026, 11, 21), 'اجور عمال', 250000),
            ('103', timezone.datetime(2026, 11, 22), 'نقل حصو', 75000),
        ], total=1825000, after=[(None, None, None, 'ملاحظة', 999)])
        result = resp.context['result']
        assert [r.receipt_number for r in result.rows] == ['101', '102', '103']   # nothing after the total
        assert [r.serial for r in result.rows] == ['1', '2', '3']
        assert result.total == D('1825000')
        assert resp.context['state']['total_in_sheet'] == '1825000.00'
        assert not Expense.objects.exists()                                     # preview only

    def test_keyword_suggestions_and_create(self, client, books, clerk):
        client.force_login(clerk)
        result = preview(client, books, [
            ('101', timezone.datetime(2026, 11, 20), 'اسمنت مقاوم', 1500000),
            ('102', timezone.datetime(2026, 11, 21), 'اجور عمال', 250000),
            ('103', timezone.datetime(2026, 11, 22), 'نقل حصو', 75000),
        ]).context['result']
        codes = {a.pk: a.code for a in Account.objects.all()}
        assert [codes[r.account_id] for r in result.rows] == ['5000', '5100', '5300']
        assert all(r.suggestion == 'keyword' for r in result.rows)
        resp = confirm(client, result)
        assert resp.status_code == 302
        rows = list(Expense.objects.order_by('receipt_number'))
        assert [e.account.code for e in rows] == ['5000', '5100', '5300']
        assert all(e.status == 'draft' and e.project == books['project'] and e.created_by == clerk for e in rows)
        assert rows[0].description == 'اسمنت مقاوم'

    def test_user_can_change_account_and_untick(self, client, books, clerk):
        client.force_login(clerk)
        result = preview(client, books, [
            ('1', timezone.datetime(2026, 11, 20), 'شي غريب', 100),
            ('2', timezone.datetime(2026, 11, 20), 'اسمنت', 200),
        ]).context['result']
        assert result.rows[0].account_id is None and result.rows[0].errors == ['اختر الحساب']
        resp = confirm(client, result, {'row_0_account': books['labor'].pk, 'row_1_include': ''})
        assert resp.status_code == 302
        exp = Expense.objects.get()
        assert exp.account == books['labor'] and exp.description == 'شي غريب'

    def test_learns_from_earlier_expenses(self, client, books, clerk):
        Expense.objects.create(date=date(2026, 10, 1), project=books['project'], account=books['labor'],
                               description='اسمنت', amount=D('1'), amount_base=D('1'))
        client.force_login(clerk)
        result = preview(client, books, [('7', timezone.datetime(2026, 11, 20), 'اسمنت', 300)]).context['result']
        assert result.rows[0].account_id == books['labor'].pk and result.rows[0].suggestion == 'history'

    def test_flags_dates_empty_and_damaged_rows(self, client, books, clerk):
        client.force_login(clerk)
        result = preview(client, books, [
            ('1', timezone.datetime(2024, 3, 1), 'اسمنت', 100),       # year out of range
            ('2', '30/6/2026', 'اسمنت', 200),                         # text date
            ('3', 'أمس', 'اسمنت', 300),                                # unreadable
            ('4', None, None, None),                                   # numbered but empty
            ('5', timezone.datetime(2026, 6, 1), 'وصل تالف', 400),     # damaged
            ('6', timezone.datetime(2026, 6, 1), 'اسمنت', 500),
        ]).context['result']
        by = {r.serial: r for r in result.rows}
        assert any('2024' in e for e in by['1'].errors)
        assert by['2'].date == date(2026, 6, 30) and by['2'].date_flag == 'text' and by['2'].warnings and not by['2'].errors
        assert by['3'].errors and by['3'].date is None
        assert by['4'].status == 'empty' and not by['4'].include
        assert by['5'].status == 'damaged' and not by['5'].include
        assert result.flagged_dates == 3
        # rows with errors block the import until fixed or unticked
        resp = confirm(client, result)
        assert resp.status_code == 200 and not Expense.objects.exists()
        resp = confirm(client, resp.context['result'], {'row_0_date': '2025-03-01', 'row_2_include': ''})
        assert resp.status_code == 302
        assert sorted(Expense.objects.values_list('receipt_number', flat=True)) == ['1', '2', '6']
        assert Expense.objects.get(receipt_number='1').date == date(2025, 3, 1)

    def test_skips_lines_already_in_the_project(self, client, books, clerk):
        Expense.objects.create(date=date(2026, 1, 5), project=books['project'], account=books['materials'],
                               description='اسمنت', receipt_number='500', amount=D('900'), amount_base=D('900'))
        # same line on another project doesn't count
        Expense.objects.create(date=date(2026, 1, 5), project=books['project2'], account=books['materials'],
                               description='رمل', receipt_number='501', amount=D('10'), amount_base=D('10'))
        client.force_login(clerk)
        result = preview(client, books, [
            ('500', timezone.datetime(2026, 11, 20), 'اسمنت', 900),   # same receipt, amount, description
            ('500', timezone.datetime(2026, 11, 20), 'اسمنت', 950),   # different amount -> new
            ('501', timezone.datetime(2026, 11, 20), 'رمل', 10),
        ]).context['result']
        assert [r.status for r in result.rows] == ['existing', 'ok', 'ok']
        assert result.rows[0].existing
        assert confirm(client, result).status_code == 302
        assert Expense.objects.filter(project=books['project'], receipt_number='500').count() == 2
        assert Expense.objects.filter(project=books['project'], receipt_number='501').count() == 1

    def test_missing_header_and_template(self, client, books, clerk):
        client.force_login(clerk)
        wb = Workbook(); wb.active.append(['a', 'b']); out = BytesIO(); wb.save(out)
        resp = client.post(reverse('expenses:import'), {
            'step': 'upload', 'project': books['project'].pk, 'paid_from': 'cash',
            'file': SimpleUploadedFile('x.xlsx', out.getvalue())})
        assert 'رقم الوصل' in resp.content.decode() and resp.context['result'] is None
        from openpyxl import load_workbook
        tpl = load_workbook(BytesIO(client.get(reverse('expenses:import') + '?template=1').content)).active
        rows = [[c.value for c in r] for r in tpl.iter_rows()]
        assert ['ت', 'رقم الوصل', 'تاريخ الوصل', 'نوع المصاريف', 'المبلغ'] in rows
        assert any('مجموع المصروفات' in (v or '') for r in rows for v in r if isinstance(v, str))

    def test_cancel_clears_preview(self, client, books, clerk):
        client.force_login(clerk)
        preview(client, books, [('1', timezone.datetime(2026, 11, 20), 'اسمنت', 100)])
        assert 'expense_import' in client.session
        client.post(reverse('expenses:import'), {'step': 'cancel'})
        assert 'expense_import' not in client.session


# ===========================================================================
# 5. UI
# ===========================================================================
class TestProjectList:
    def test_forty_projects_paged_with_filters_kept(self, client, books, owner):
        for i in range(40):
            Project.objects.create(code=f'B{i:03d}', name=f'بناية رقم {i}', status='active')
        client.force_login(owner)
        resp = client.get(reverse('projects:list'), {'q': 'بناية رقم', 'sort': 'code'})
        page = resp.content.decode()
        assert len(resp.context['projects']) == 25 and resp.context['total_count'] == 40
        assert 'q=%D8%A8%D9%86%D8%A7%D9%8A%D8%A9+%D8%B1%D9%82%D9%85' in page and 'sort=code' in page
        assert [p.code for p in resp.context['projects']][:2] == ['B000', 'B001']
        resp2 = client.get(reverse('projects:list'), {'q': 'بناية رقم', 'sort': 'code', 'page': 2})
        assert len(resp2.context['projects']) == 15

    def test_costs_column(self, client, books, owner):
        exp = Expense.objects.create(date=date(2026, 11, 20), project=books['project'], account=books['materials'],
                                     description='x', amount=D('123456'), amount_base=D('123456'))
        exp.post(owner)
        client.force_login(owner)
        resp = client.get(reverse('projects:list'), {'q': books['project'].code})
        project = [p for p in resp.context['projects'] if p.pk == books['project'].pk][0]
        assert project.costs >= D('123456')


# ===========================================================================
# Upload failures are logged and reported; check_uploads diagnoses the server
# ===========================================================================
class TestUploadDiagnostics:
    def test_storage_failure_logged_with_traceback_and_shown(self, client, books, owner, caplog, monkeypatch):
        from django.core.files.storage import FileSystemStorage

        def boom(*a, **k):
            raise OSError('bucket unreachable')
        monkeypatch.setattr(FileSystemStorage, '_save', boom)
        client.force_login(owner)
        with caplog.at_level('ERROR', logger='apps.core.views'):
            resp = upload(client, books['project'], pdf_file())
        assert resp.status_code == 500 and resp['X-Swap-Error'] == '1'
        assert 'تعذّر حفظ الملف' in resp.content.decode()
        rec = [r for r in caplog.records if 'Attachment upload failed' in r.getMessage()][0]
        assert rec.exc_info and 'contract.pdf' in rec.getMessage() and 'project' in rec.getMessage()
        assert not list(attachments_for(books['project']))

    def test_check_uploads_command(self, books, owner, django_user_model):
        django_user_model.objects.create_superuser(email='root@x.com', password='x', first_name='r', last_name='r')
        exp = Expense.objects.create(date=date(2026, 11, 20), project=books['project'], account=books['materials'],
                                     description='x', amount=D('5'), amount_base=D('5'))
        out = StringIO()
        call_command('check_uploads', '--test-upload', f'--project={books["project"].pk}',
                     f'--expense={exp.pk}', stdout=out)
        text = out.getvalue()
        assert 'All upload checks passed' in text
        assert text.count('is in the attachments list') == 4
        from apps.core.models import Attachment
        assert not Attachment.objects.exists()          # cleaned up

    def test_storage_only_reports_unwritable_media_root(self, tmp_path, settings):
        ro = tmp_path / 'ro'
        ro.mkdir()
        ro.chmod(0o555)
        settings.MEDIA_ROOT = str(ro / 'media')
        from django.core.files.storage import default_storage

        out = StringIO()
        try:
            with pytest.raises(CommandError):
                call_command('check_uploads', '--storage-only', stdout=out)
        finally:
            ro.chmod(0o755)
        text = out.getvalue()
        assert 'MEDIA_ROOT' in text and 'writable by this user: False' in text and 'WRITE failed' in text
