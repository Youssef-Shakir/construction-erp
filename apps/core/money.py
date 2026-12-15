"""
How money is shown: the number of decimals depends on the company currency.
Iraqi dinar amounts have no fils in practice, so IQD shows 1,500 - not 1,500.00.

The setting is read once and cached; saving CompanySettings clears the cache.
"""
from decimal import Decimal, InvalidOperation

ZERO_DECIMAL_CURRENCIES = {'IQD'}

# Per-process snapshot of CompanySettings (currency, name, logo). Saving the
# settings clears it in the process that saved; other gunicorn workers pick
# the change up within CACHE_SECONDS.
CACHE_SECONDS = 60
_cache = {}


def clear_cache():
    _cache.clear()


def company_snapshot():
    """{'currency', 'name', 'logo'} of the company, cached briefly."""
    import time
    now = time.monotonic()
    if _cache.get('expires', 0) < now:
        row = None
        try:
            from .models import CompanySettings
            row = CompanySettings.objects.filter(pk=1).values('currency', 'name', 'logo').first()
        except Exception:  # no table yet (migrations)
            pass
        _cache['snapshot'] = row or {'currency': '', 'name': '', 'logo': ''}
        _cache['expires'] = now + CACHE_SECONDS
    return _cache['snapshot']


def money_decimals():
    currency = company_snapshot().get('currency') or ''
    return 0 if currency.upper() in ZERO_DECIMAL_CURRENCIES else 2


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
