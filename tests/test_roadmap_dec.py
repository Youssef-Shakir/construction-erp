"""
Dec 2026 additions: closed periods (lock date), budget vs actual, the
DataEntry "entered today" list, posting from bulk entry, cash/bank
reconciliation, progress billing and supplier balances, media export.
"""
import io
import re
import sys
import tarfile
from datetime import date
from decimal import Decimal
from io import StringIO

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.urls import reverse

from apps.accounting.models import Account, JournalEntry
from apps.accounting.posting import PostingError
from apps.core.models import CompanySettings, Partner
from apps.core.money import clear_cache
from apps.expenses.models import Expense
from apps.invoicing.models import Bill, Invoice
from apps.payments.models import CashCount, Payment
from apps.projects.models import Project

D = Decimal


@pytest.fixture(autouse=True)
def _fresh_cache():
    clear_cache()
    yield
    clear_cache()


@pytest.fixture
def books(db, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path / 'media'
    call_command('seed_demo', stdout=StringIO())
    company = CompanySettings.get_settings()
    company.currency = 'IQD'
    company.save()
    clear_cache()
    return {
        'cash': Account.objects.get(code='1000'),
        'materials': Account.objects.get(code='5000'),
        'project': Project.objects.get(code='PRJ001'),
    }


@pytest.fixture
def owner(django_user_model, books):
    return django_user_model.objects.create_superuser(email='boss@example.com', password='x', first_name='a', last_name='b')


@pytest.fixture
def clerk(django_user_model, books):
    user = django_user_model.objects.create_user(email='clerk@example.com', password='x', first_name='c', last_name='d')
    user.groups.add(Group.objects.get_or_create(name='DataEntry')[0])
    return user


def expense(books, amount, on=date(2026, 12, 5), project=None, user=None, **kw):
    return Expense.objects.create(date=on, project=project or books['project'], account=books['materials'],
                                  description=kw.pop('description', 'x'), amount=D(amount), amount_base=D(amount),
                                  created_by=user, **kw)


def lock(until):
    company = CompanySettings.get_settings()
    company.lock_date = until
    company.save()


# ------------------------------------------------------------------ lock date
class TestLockDate:
    def test_cannot_post_into_closed_month(self, books):
        lock(date(2026, 11, 30))
        e = expense(books, '1000', on=date(2026, 11, 15))
        with pytest.raises(PostingError, match='الفترة مقفلة'):
            e.post()
        e.refresh_from_db()
        assert e.status == 'draft' and e.journal_entry is None

    def test_open_month_posts(self, books):
        lock(date(2026, 11, 30))
        e = expense(books, '1000', on=date(2026, 12, 1))
        e.post()
        assert e.status == 'posted'

    def test_cancel_of_closed_month_reverses_on_first_open_day(self, books):
        e = expense(books, '1000', on=date(2026, 11, 15))
        e.post()
        lock(date(2026, 11, 30))
        e.cancel()
        e.refresh_from_db()
        assert e.status == 'cancelled'
        assert JournalEntry.objects.order_by('-pk').first().date == date(2026, 12, 1)

    def test_settings_page_has_lock_date(self, client, owner):
        client.force_login(owner)
        assert 'lock_date' in client.get(reverse('core:company_settings')).content.decode()


# --------------------------------------------------------------------- budget
class TestBudget:
    def test_state_levels(self):
        from apps.projects.budget import budget_state
        assert budget_state(None, D('5')) is None
        assert budget_state(D('100'), D('50'))['level'] == 'ok'
        assert budget_state(D('100'), D('80'))['level'] == 'warning'
        over = budget_state(D('100'), D('130'))
        assert over['level'] == 'over' and over['bar'] == 100 and over['remaining'] == D('-30')

    def test_project_page_list_dashboard_and_save_warning(self, client, owner, books):
        project = books['project']
        project.budget = D('1000')
        project.save()
        expense(books, '850').post()
        client.force_login(owner)

        html = client.get(reverse('projects:detail', args=[project.pk])).content.decode()
        assert 'الميزانية' in html and '85%' in html and 'budget-warning' in html
        assert 'budget-chip budget-warning' in client.get(reverse('projects:list')).content.decode()
        assert f'المشروع {project.code}' in client.get(reverse('dashboard:home')).content.decode()

        resp = client.post(reverse('expenses:create'), {
            'project': project.pk, 'date': '2026-12-06', 'description': 'more', 'amount': '300',
            'account': books['materials'].pk, 'paid_from': 'cash',
        }, follow=True)
        assert 'ستتجاوز الميزانية' in resp.content.decode()

    def test_drafts_do_not_count_as_spent(self, books):
        from apps.projects.budget import project_budget
        project = books['project']
        project.budget = D('1000')
        project.save()
        expense(books, '900')  # draft
        assert project_budget(project)['spent'] == 0


# --------------------------------------------------------- entered today list
class TestEnteredToday:
    def test_clerk_sees_own_entries_with_totals(self, client, clerk, owner, books):
        expense(books, '1500', user=clerk, description='اسمنت اليوم', receipt_number='55')
        expense(books, '999', user=owner, description='ليس لي')
        client.force_login(clerk)
        html = client.get(reverse('dashboard:home')).content.decode()
        assert 'ما أدخلته اليوم' in html and 'اسمنت اليوم' in html and 'ليس لي' not in html
        assert '1,500' in html


# --------------------------------------------------- posting from bulk entry
def bulk_post(client, project, rows, **header):
    data = {'project': project.pk, 'date': '2026-12-01', 'paid_from': 'cash', 'advance': '',
            'rows-TOTAL_FORMS': str(len(rows)), 'rows-INITIAL_FORMS': '0',
            'rows-MIN_NUM_FORMS': '0', 'rows-MAX_NUM_FORMS': '200'}
    data.update(header)
    for i, row in enumerate(rows):
        for key, value in row.items():
            data[f'rows-{i}-{key}'] = value
    return client.post(reverse('expenses:bulk'), data)


class TestBulkPost:
    def test_owner_can_post_immediately(self, client, owner, books):
        client.force_login(owner)
        m = books['materials'].pk
        resp = bulk_post(client, books['project'], [
            {'description': 'a', 'account': m, 'amount': '100'},
            {'description': 'b', 'account': m, 'amount': '200'}], post_now='on')
        assert resp.status_code == 302
        statuses = Expense.objects.filter(description__in=['a', 'b']).values_list('status', flat=True)
        assert list(statuses) == ['posted', 'posted']

    def test_clerk_cannot_post_even_if_field_is_sent(self, client, clerk, books):
        client.force_login(clerk)
        assert 'post_now' not in client.get(reverse('expenses:bulk')).content.decode()
        bulk_post(client, books['project'], [{'description': 'c', 'account': books['materials'].pk, 'amount': '5'}],
                  post_now='on')
        assert Expense.objects.get(description='c').status == 'draft'

    def test_one_unpostable_row_rolls_back_all(self, client, owner, books):
        lock(date(2026, 11, 30))
        client.force_login(owner)
        m = books['materials'].pk
        resp = bulk_post(client, books['project'], [
            {'description': 'ok', 'account': m, 'amount': '10', 'date': '2026-12-02'},
            {'description': 'closed', 'account': m, 'amount': '10', 'date': '2026-11-02'}], post_now='on')
        assert resp.status_code == 200 and 'الفترة مقفلة' in resp.content.decode()
        assert not Expense.objects.filter(description__in=['ok', 'closed']).exists()


# ---------------------------------------------------------- reconciliation
class TestCashCount:
    def test_difference_against_books_on_that_date(self, client, owner, books):
        from apps.payments.models import OwnerFunding
        from apps.accounting.posting import get_account_balance
        before = get_account_balance(books['cash'], as_of_date=date(2026, 12, 5))
        funding = OwnerFunding.objects.create(date=date(2026, 12, 1), account=books['cash'], amount=D('5000'))
        funding.post()
        expense(books, '1200', on=date(2026, 12, 2)).post()
        expense(books, '300', on=date(2026, 12, 9)).post()  # after the count date
        book = before + D('3800')
        client.force_login(owner)
        resp = client.post(reverse('payments:cash_count_create'), {
            'account': books['cash'].pk, 'date': '2026-12-05', 'counted_amount': f'{book - 100:,.0f}',
            'notes': 'جرد'}, follow=True)
        count = CashCount.objects.get()
        assert count.book_balance == book and count.difference == D('-100')
        assert 'نقص 100' in resp.content.decode()
        assert 'مطابقة' in client.get(reverse('payments:cashbox')).content.decode()

    def test_clerk_cannot_record(self, client, clerk, books):
        client.force_login(clerk)
        client.post(reverse('payments:cash_count_create'), {
            'account': books['cash'].pk, 'date': '2026-12-05', 'counted_amount': '1'})
        assert not CashCount.objects.exists()


# ----------------------------------------------- progress bills, suppliers
class TestProgressBilling:
    def test_cumulative_percent_bills_only_the_increase(self, client, owner, books):
        project = books['project']
        Invoice.objects.filter(project=project).update(status='cancelled')  # seed data
        project.contract_value = D('10000000')
        project.save()
        client.force_login(owner)
        url = reverse('projects:progress_bill', args=[project.pk])
        resp = client.post(url, {'cumulative_pct': '30', 'date': '2026-12-01', 'due_days': '30'})
        first = Invoice.objects.get(description__startswith='مستخلص رقم 1')
        assert resp.status_code == 302 and first.amount == D('3000000') and first.status == 'draft'
        assert first.customer_id == project.customer_id and first.due_date == date(2026, 12, 31)

        client.post(url, {'cumulative_pct': '55', 'date': '2026-12-20', 'due_days': '15'})
        second = Invoice.objects.get(description__startswith='مستخلص رقم 2')
        assert second.amount == D('2500000')

        resp = client.post(url, {'cumulative_pct': '50', 'date': '2026-12-21', 'due_days': '15'})
        assert 'لا يوجد مبلغ للفوترة' in resp.content.decode()
        html = client.get(reverse('projects:detail', args=[project.pk])).content.decode()
        assert 'العقد والمستخلصات' in html, 'panel'
        assert '55.0%' in html, re.findall(r'تمت فوترة.{0,200}', html, re.S)

    def test_needs_contract_value(self, client, owner, books):
        client.force_login(owner)
        html = client.get(reverse('projects:progress_bill', args=[books['project'].pk])).content.decode()
        assert 'لا توجد قيمة عقد' in html

    def test_supplier_balances_on_project(self, client, owner, books):
        supplier = Partner.objects.create(name='مقاول الحديد', type='supplier')
        bill = Bill.objects.create(project=books['project'], supplier=supplier, date=date(2026, 12, 1),
                                   due_date=date(2026, 12, 30), description='حديد', amount=D('4000'),
                                   account=books['materials'])
        bill.post()
        pay = Payment.objects.create(direction='outbound', partner=supplier, date=date(2026, 12, 3),
                                     account=books['cash'], amount=D('1500'))
        pay.post()
        from apps.payments.services import allocate_payment
        allocate_payment(pay, bill, D('1500'))
        from apps.projects.billing import supplier_balances
        row = [r for r in supplier_balances(books['project']) if r['supplier'] == supplier][0]
        assert (row['billed'], row['paid'], row['remaining']) == (D('4000'), D('1500'), D('2500'))
        client.force_login(owner)
        assert 'مقاول الحديد' in client.get(reverse('projects:detail', args=[books['project'].pk])).content.decode()


# ------------------------------------------------------------- media export
class TestExportMedia:
    def test_exports_attachment_files_as_tar(self, books, monkeypatch, owner):
        from apps.core.models import Attachment
        from django.core.files.base import ContentFile
        att = Attachment(original_filename='r.pdf', uploaded_by=owner)
        att.file.save('r.pdf', ContentFile(b'%PDF-1.4 test'), save=True)

        class Out:
            buffer = io.BytesIO()
        monkeypatch.setattr(sys, 'stdout', Out)
        call_command('export_media', stderr=StringIO())
        Out.buffer.seek(0)
        with tarfile.open(fileobj=Out.buffer, mode='r:gz') as tar:
            assert att.file.name in tar.getnames()
            assert tar.extractfile(att.file.name).read() == b'%PDF-1.4 test'
