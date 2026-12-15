"""
Dec 2026: IQD amounts without decimals everywhere, money boxes that accept
"1,500,000" (and are no longer <input type=number>), bulk expense entry,
the payment-allocation row mix-up, and the company logo as app icon.
"""
from datetime import date
from decimal import Decimal
from io import BytesIO, StringIO

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse
from PIL import Image

from apps.accounting.models import Account
from apps.advances.models import CashAdvance
from apps.core.models import CompanySettings, Partner
from apps.core.money import clear_cache
from apps.expenses.models import Expense
from apps.invoicing.forms import InvoiceForm
from apps.projects.models import Project

D = Decimal


@pytest.fixture(autouse=True)
def _fresh_cache():
    from django.core.cache import cache
    clear_cache()
    cache.clear()
    yield
    clear_cache()
    cache.clear()


@pytest.fixture
def books(db, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path / 'media'
    call_command('seed_demo', stdout=StringIO())
    company = CompanySettings.get_settings()
    company.currency = 'IQD'
    company.save()
    clear_cache()
    return {
        'materials': Account.objects.get(code='5000'),
        'labor': Account.objects.get(code='5100'),
        'project': Project.objects.get(code='PRJ001'),
    }


@pytest.fixture
def owner(django_user_model, books):
    return django_user_model.objects.create_superuser(email='boss@example.com', password='x',
                                                      first_name='a', last_name='b')


def bulk_post(client, project, rows, **header):
    data = {
        'project': project.pk if project else '', 'date': '2026-12-01', 'paid_from': 'cash', 'advance': '',
        'rows-TOTAL_FORMS': str(len(rows)), 'rows-INITIAL_FORMS': '0',
        'rows-MIN_NUM_FORMS': '0', 'rows-MAX_NUM_FORMS': '200',
    }
    data.update(header)
    for i, row in enumerate(rows):
        for key, value in row.items():
            data[f'rows-{i}-{key}'] = value
    return client.post(reverse('expenses:bulk'), data)


# ---------------------------------------------------------------- IQD digits
class TestIqdDigits:
    def test_advance_page_shows_no_fils(self, client, owner, books):
        employee = Partner.objects.create(name='موظف', type='employee')
        adv = CashAdvance.objects.create(project=books['project'], recipient=employee, date=date(2026, 12, 1),
                                         purpose='x', amount=D('1500000'))
        client.force_login(owner)
        html = client.get(reverse('advances:detail', args=[adv.pk])).content.decode()
        assert '1,500,000' in html
        assert '1500000.00' not in html and '1,500,000.00' not in html

    def test_validation_message_uses_grouping(self, books):
        from apps.core.money import format_money
        assert format_money(D('2500000.00')) == '2,500,000'

    def test_amount_boxes_are_text_and_accept_commas(self, books):
        form = InvoiceForm()
        html = str(form['amount'])
        assert 'type="text"' in html and 'data-money' in html and 'type="number"' not in html
        widget = form.fields['amount'].widget
        assert widget.value_from_datadict({'amount': '1,250,000'}, {}, 'amount') == '1250000'
        assert form.fields['amount'].clean(widget.value_from_datadict({'amount': '1,250,000'}, {}, 'amount')) == D('1250000')

    def test_no_number_inputs_left_for_money(self):
        import pathlib
        offenders = [str(p) for p in pathlib.Path('apps').rglob('forms.py') if 'NumberInput' in p.read_text()]
        assert offenders == []


# ------------------------------------------------------------- bulk expenses
class TestBulkExpenses:
    def test_creates_drafts_skips_blank_rows_and_uses_default_date(self, client, owner, books):
        client.force_login(owner)
        m = books['materials'].pk
        resp = bulk_post(client, books['project'], [
            {'receipt_number': '11', 'description': 'اسمنت', 'account': m, 'amount': '1,500,000'},
            {},  # blank
            {'date': '2026-11-20', 'receipt_number': '12', 'description': 'رمل', 'account': books['labor'].pk,
             'amount': '250000'},
        ])
        assert resp.status_code == 302
        rows = list(Expense.objects.filter(project=books['project'], receipt_number__in=['11', '12'])
                    .order_by('receipt_number'))
        assert [(e.description, e.amount, e.date, e.status, e.created_by_id) for e in rows] == [
            ('اسمنت', D('1500000'), date(2026, 12, 1), 'draft', owner.pk),
            ('رمل', D('250000'), date(2026, 11, 20), 'draft', owner.pk),
        ]

    def test_incomplete_row_is_an_error_and_nothing_is_saved(self, client, owner, books):
        client.force_login(owner)
        before = Expense.objects.count()
        resp = bulk_post(client, books['project'], [
            {'description': 'اسمنت', 'account': books['materials'].pk, 'amount': '1000'},
            {'description': 'بدون مبلغ', 'account': books['materials'].pk},
        ])
        assert resp.status_code == 200 and 'أدخل المبلغ' in resp.content.decode()
        assert Expense.objects.count() == before

    def test_all_blank_is_an_error(self, client, owner, books):
        client.force_login(owner)
        resp = bulk_post(client, books['project'], [{}, {}])
        assert 'أدخل مصروفاً واحداً على الأقل' in resp.content.decode()

    def test_duplicates_need_confirmation(self, client, owner, books):
        client.force_login(owner)
        m = books['materials'].pk
        rows = [{'receipt_number': '77', 'description': 'حديد', 'account': m, 'amount': '5000'},
                {'receipt_number': '77', 'description': 'حديد', 'account': m, 'amount': '5000'}]
        before = Expense.objects.count()
        resp = bulk_post(client, books['project'], rows)
        assert resp.status_code == 200 and 'مكرر مع السطر 1' in resp.content.decode()
        assert Expense.objects.count() == before
        resp = bulk_post(client, books['project'], rows, confirm_duplicate='on')
        assert resp.status_code == 302 and Expense.objects.count() == before + 2

    def test_advance_total_cannot_exceed_remaining(self, client, owner, books):
        employee = Partner.objects.create(name='موظف', type='employee')
        adv = CashAdvance.objects.create(project=books['project'], recipient=employee, date=date(2026, 12, 1),
                                         purpose='x', amount=D('1000'))
        adv.post()
        client.force_login(owner)
        m = books['materials'].pk
        resp = bulk_post(client, books['project'], [
            {'description': 'a', 'account': m, 'amount': '600'},
            {'description': 'b', 'account': m, 'amount': '600'},
        ], paid_from='advance', advance=str(adv.pk))
        assert resp.status_code == 200 and 'أكبر من المتبقي في السلفة' in resp.content.decode()
        assert not Expense.objects.filter(advance=adv).exists()

    def test_page_opens_from_project_with_project_selected(self, client, owner, books):
        client.force_login(owner)
        html = client.get(reverse('expenses:bulk') + f'?project={books["project"].pk}').content.decode()
        assert f'<option value="{books["project"].pk}" selected>' in html
        assert 'rows-4-amount' in html  # five empty rows to start


# ------------------------------------------------------------ brand / logo
def png_bytes(w=300, h=120, colour=(200, 30, 30)):
    out = BytesIO()
    Image.new('RGB', (w, h), colour).save(out, 'PNG')
    return out.getvalue()


class TestCompanyLogo:
    def test_without_logo_falls_back_to_bundled_icons(self, client, books):
        resp = client.get(reverse('brand_icon', args=[32]))
        assert resp.status_code == 302 and 'pwa/favicon-32' in resp['Location']

    def test_logo_becomes_square_favicon_sidebar_and_manifest(self, client, owner, books):
        company = CompanySettings.get_settings()
        company.name = 'شركة البناء الحديث'
        company.logo = SimpleUploadedFile('logo.png', png_bytes(), content_type='image/png')
        company.save()
        clear_cache()

        resp = client.get(reverse('brand_icon', args=[192]) + '?v=x')  # public: no login needed
        assert resp.status_code == 200 and resp['Content-Type'] == 'image/png'
        assert Image.open(BytesIO(resp.content)).size == (192, 192)
        assert 'max-age' in resp['Cache-Control']

        client.force_login(owner)
        html = client.get(reverse('dashboard:home')).content.decode()
        assert reverse('brand_icon', args=[32]) in html          # favicon
        assert 'شركة البناء الحديث' in html                       # sidebar + title
        manifest = client.get(reverse('pwa_manifest')).json()
        assert all('/brand/icon-' in i['src'] for i in manifest['icons'])

    def test_login_page_shows_logo(self, client, books):
        company = CompanySettings.get_settings()
        company.logo = SimpleUploadedFile('logo.png', png_bytes(), content_type='image/png')
        company.save()
        clear_cache()
        html = client.get(reverse('accounts:login')).content.decode()
        assert reverse('brand_icon', args=[192]) in html

    def test_unknown_size_is_404(self, client, books):
        assert client.get('/brand/icon-77.png').status_code == 404


# ------------------------------------------------------ payment allocation
class TestAllocationRows:
    def test_picks_the_chosen_row_not_the_last(self, client, owner, books):
        from apps.invoicing.models import Invoice
        from apps.payments.models import Payment

        customer = Partner.objects.create(name='زبون', type='customer')
        inv1 = Invoice.objects.create(customer=customer, description='x', project=books['project'], date=date(2026, 12, 1),
                                      due_date=date(2026, 12, 30), amount=D('1000'))
        inv2 = Invoice.objects.create(customer=customer, description='x', project=books['project'], date=date(2026, 12, 1),
                                      due_date=date(2026, 12, 30), amount=D('2000'))
        inv1.post()
        inv2.post()
        pay = Payment.objects.create(direction='inbound', partner=customer, date=date(2026, 12, 2),
                                     account=Account.objects.get(code='1000'), amount=D('500'))
        pay.post()
        client.force_login(owner)
        client.post(reverse('payments:allocate', args=[pay.pk]), {
            'doc': f'invoice:{inv1.pk}', f'amount_invoice_{inv1.pk}': '300', f'amount_invoice_{inv2.pk}': '2,000',
        })
        alloc = pay.allocations.get()
        assert alloc.amount == D('300') and alloc.object_id == inv1.pk
