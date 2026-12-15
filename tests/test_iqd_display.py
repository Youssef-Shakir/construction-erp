"""IQD has no fils: amounts are shown and edited without decimals everywhere."""
from decimal import Decimal

import pytest
from django.urls import reverse

from apps.core.models import CompanySettings
from apps.core.money import clear_cache
from apps.invoicing.forms import InvoiceForm
from apps.payments.forms import PaymentAllocationForm
from tests.test_invoice_status import (  # noqa: F401  (fixtures)
    account_types, accounts, journals, customer, project, posted_invoice,
)


@pytest.fixture(autouse=True)
def iqd(db):
    clear_cache()
    s = CompanySettings.get_settings()
    s.currency, s.currency_symbol = 'IQD', 'د.ع'
    s.save()
    clear_cache()
    yield
    clear_cache()


def test_invoice_pages_show_no_decimals(client_logged_in, posted_invoice):
    for url in (reverse('invoicing:detail', args=[posted_invoice.pk]),
                reverse('invoicing:list'),
                reverse('accounting:receivables')):
        html = client_logged_in.get(url).content.decode()
        assert '50,000' in html, url
        assert '50000.00' not in html and '50,000.00' not in html, url


def test_edit_form_shows_amount_without_decimals(posted_invoice):
    html = str(InvoiceForm(instance=posted_invoice)['amount'])
    assert 'value="50,000"' in html


def test_money_fields_accept_thousand_separators():
    assert InvoiceForm().fields['amount'].clean('1,500,000') == Decimal('1500000')
    assert PaymentAllocationForm().fields['amount'].clean('1٬500') == Decimal('1500')
