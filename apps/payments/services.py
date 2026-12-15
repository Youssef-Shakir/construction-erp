"""
Payment services - allocation of posted payments to invoices / bills.

All validation lives here (not in the view) so it is enforced no matter
which entry point creates an allocation.
"""
from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db import transaction

from apps.accounting.posting import PostingError
from apps.core.money import format_money
from .models import Payment, PaymentAllocation
from apps.core.money import format_money


def allocate_payment(payment: Payment, document, amount: Decimal) -> PaymentAllocation:
    """
    Allocate `amount` of a posted payment to a posted invoice or bill.

    Rules:
    - payment and document must both be posted
    - inbound payments settle customer invoices, outbound settle supplier bills
    - the document must belong to the same partner as the payment
    - amount > 0, <= payment's unallocated amount, <= document's remaining amount

    Both rows are locked so concurrent allocations can't over-allocate.
    """
    from apps.invoicing.models import Invoice, Bill

    if amount is None or amount <= 0:
        raise PostingError('المبلغ يجب أن يكون أكبر من صفر')

    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment.pk)
        doc_model = type(document)
        document = doc_model.objects.select_for_update().get(pk=document.pk)

        if payment.status != 'posted':
            raise PostingError('يجب ترحيل الدفعة أولاً')

        if payment.direction == 'inbound':
            if not isinstance(document, Invoice):
                raise PostingError('الدفعات الواردة تُخصص لفواتير العملاء فقط')
            doc_partner_id = document.customer_id
        else:
            if not isinstance(document, Bill):
                raise PostingError('الدفعات الصادرة تُخصص لفواتير الموردين فقط')
            doc_partner_id = document.supplier_id

        if document.status != 'posted':
            raise PostingError('لا يمكن التخصيص لمستند غير مرحّل')

        if doc_partner_id != payment.partner_id:
            raise PostingError('المستند يخص شريكاً مختلفاً عن شريك الدفعة')

        if amount > payment.unallocated_amount:
            raise PostingError(f'المبلغ يتجاوز غير المخصص من الدفعة ({format_money(payment.unallocated_amount)})')

        if amount > document.amount_remaining:
            raise PostingError(f'المبلغ يتجاوز المتبقي في المستند ({format_money(document.amount_remaining)})')

        return PaymentAllocation.objects.create(
            payment=payment,
            content_type=ContentType.objects.get_for_model(doc_model),
            object_id=document.pk,
            amount=amount,
        )


# --------------------------------------------------------------------------
# Cash box / bank balances
# --------------------------------------------------------------------------
CASH_ACCOUNT_NAMES = {'1000': 'الصندوق', '1010': 'البنك'}


def cash_balance(code):
    """Posted balance of the cash (1000) or bank (1010) account; 0 if missing."""
    from apps.accounting.models import Account
    from apps.accounting.posting import get_account_balance

    account = Account.objects.select_related('account_type').filter(code=code).first()
    return get_account_balance(account) if account else Decimal('0.00')


def cash_shortfall(code, amount):
    """
    If taking `amount` out of the cash/bank account `code` would leave it
    below zero, a dict describing it (for a warning); otherwise None.
    Warn only - posting is still allowed (the owner may top it up later).
    """
    if not code or amount is None:
        return None
    balance = cash_balance(code)
    after = balance - amount
    if after >= 0:
        return None
    return {
        'code': code,
        'name': CASH_ACCOUNT_NAMES.get(code, code),
        'balance': balance,
        'after': after,
        'missing': -after,
    }


def cash_outflow(document):
    """(cash/bank account code, amount) a draft document would pay out, or (None, None)."""
    from apps.advances.models import CashAdvance
    from apps.expenses.models import Expense

    if isinstance(document, Expense):
        return document.credits_cash_account, document.amount
    if isinstance(document, Payment) and document.direction == 'outbound':
        return document.account.code, document.amount
    if isinstance(document, CashAdvance):
        return '1000', document.amount
    return None, None


def shortfall_for(document):
    """Negative-cash warning for posting this draft (None when fine or not a draft)."""
    if getattr(document, 'status', None) != 'draft':
        return None
    code, amount = cash_outflow(document)
    return cash_shortfall(code, amount)


def negative_cash_accounts():
    """Cash/bank accounts whose posted balance is below zero."""
    rows = []
    for code, name in CASH_ACCOUNT_NAMES.items():
        balance = cash_balance(code)
        if balance < 0:
            rows.append({'code': code, 'name': name, 'balance': balance})
    return rows


def warn_negative_cash(request, code):
    """After posting: flash a warning if the cash box / bank is now below zero."""
    from django.contrib import messages
    from apps.core.money import format_money

    if not code:
        return
    balance = cash_balance(code)
    if balance < 0:
        messages.warning(
            request,
            f'رصيد {CASH_ACCOUNT_NAMES.get(code, code)} أصبح بالسالب ({format_money(balance)}). '
            'سجّل تمويلاً من المالك (المدفوعات ← تمويل من المالك).',
        )
