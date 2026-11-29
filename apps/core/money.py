"""
How money is shown: the number of decimals depends on the company currency.
Iraqi dinar amounts have no fils in practice, so IQD shows 1,500 - not 1,500.00.

The setting is read once and cached; saving CompanySettings clears the cache.
"""
from decimal import Decimal, InvalidOperation

ZERO_DECIMAL_CURRENCIES = {'IQD'}

_cache = {}


def clear_cache():
    _cache.clear()


def money_decimals():
    if 'decimals' not in _cache:
        try:
            from .models import CompanySettings
            currency = CompanySettings.objects.filter(pk=1).values_list('currency', flat=True).first()
        except Exception:  # no table yet (migrations) - fall back to 2
            currency = None
        _cache['decimals'] = 0 if (currency or '').upper() in ZERO_DECIMAL_CURRENCIES else 2
    return _cache['decimals']


def format_money(value, decimals=None):
    """1234.5 -> '1,234.50' (or '1,235' for zero-decimal currencies). '' for empty."""
    if value is None or value == '':
        return ''
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return str(value)
    decimals = money_decimals() if decimals is None else decimals
    return format(amount, f',.{decimals}f')


def parse_money(text):
    """'1,500' / '1٬500' / ' 1500.00 ' -> '1500.00'-style plain text for DecimalField."""
    if text is None:
        return text
    text = str(text).strip()
    # Arabic-Indic digits and separators typed on Arabic keyboards
    text = text.translate(str.maketrans('٠١٢٣٤٥٦٧٨٩٫', '0123456789.'))
    return text.replace(',', '').replace('٬', '').replace('،', '').replace(' ', '')
