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
from django.core.management import call_command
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
