"""
Contract side of a project: progress billing (مستخلصات) and what is owed to
each supplier / subcontractor on it.

Progress bill: the customer is billed for the work done so far. The user
enters the cumulative completion %, and the bill is
    contract value x % - everything already invoiced on the project
so a bill at 30% then one at 55% bills 25% the second time. Each one is an
ordinary DRAFT customer invoice (posting = rule "Customer invoice").
"""
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Sum

from apps.core.money import money_decimals

PROGRESS_PREFIX = 'مستخلص رقم'


def _quantize(value):
    return value.quantize(Decimal(1).scaleb(-money_decimals()), rounding=ROUND_HALF_UP)


def invoiced_total(project):
    """All non-cancelled customer invoices on the project (drafts included: they will be billed)."""
    from apps.invoicing.models import Invoice
    return (Invoice.objects.filter(project=project).exclude(status='cancelled')
            .aggregate(t=Sum('amount'))['t'] or Decimal('0'))


def billing_summary(project):
    """{'contract', 'invoiced', 'pct', 'remaining', 'count'} or None without a contract value."""
    from apps.invoicing.models import Invoice

    contract = project.contract_value
    if not contract or contract <= 0:
        return None
    invoiced = invoiced_total(project)
    count = (Invoice.objects.filter(project=project, description__startswith=PROGRESS_PREFIX)
             .exclude(status='cancelled').count())
    return {
        'contract': contract,
        'invoiced': invoiced,
        'pct': (invoiced / contract * 100).quantize(Decimal('0.1')),
        'remaining': contract - invoiced,
        'count': count,
    }


def progress_amount(project, cumulative_pct):
    """Amount of the next progress bill at this cumulative completion %."""
    due = project.contract_value * Decimal(cumulative_pct) / 100
    return _quantize(due - invoiced_total(project))


def create_progress_invoice(*, project, cumulative_pct, date, user, due_days=30, note=''):
    """A DRAFT invoice for the work done since the last bill. ValueError when nothing to bill."""
    from apps.invoicing.models import Invoice

    if not project.contract_value or project.contract_value <= 0:
        raise ValueError('أدخل قيمة العقد في بيانات المشروع أولاً')
    if project.customer_id is None:
        raise ValueError('حدد العميل في بيانات المشروع أولاً')
    pct = Decimal(cumulative_pct)
    if pct <= 0 or pct > 100:
        raise ValueError('نسبة الإنجاز يجب أن تكون بين 0 و 100')
    amount = progress_amount(project, pct)
    if amount <= 0:
        raise ValueError(
            f'لا يوجد مبلغ للفوترة: تمت فوترة {billing_summary(project)["pct"]}% من العقد حتى الآن، '
            f'ونسبة الإنجاز المدخلة {pct}%')
    number = billing_summary(project)['count'] + 1
    description = f'{PROGRESS_PREFIX} {number} - نسبة الإنجاز التراكمية {pct.normalize():f}%'
    if note:
        description += f' - {note}'
    return Invoice.objects.create(
        project=project, customer=project.customer, date=date, due_date=date + timedelta(days=due_days),
        description=description, amount=amount, amount_base=amount, created_by=user, updated_by=user,
    )


def supplier_balances(project):
    """
    Per supplier / subcontractor on the project's posted bills:
    [{'supplier', 'billed', 'paid', 'remaining', 'count'}], largest balance first.
    """
    from apps.invoicing.models import Bill

    rows = {}
    for bill in Bill.objects.filter(project=project, status='posted').select_related('supplier'):
        row = rows.setdefault(bill.supplier_id, {'supplier': bill.supplier, 'billed': Decimal('0'),
                                                 'paid': Decimal('0'), 'remaining': Decimal('0'), 'count': 0})
        paid = bill.amount_paid
        row['billed'] += bill.amount
        row['paid'] += paid
        row['remaining'] += bill.amount - paid
        row['count'] += 1
    return sorted(rows.values(), key=lambda r: r['remaining'], reverse=True)
