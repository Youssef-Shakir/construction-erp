"""
Views for payments app.
"""
from apps.core.navigation import project_from_query, redirect_next
from decimal import Decimal
from urllib.parse import urlencode
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db.models import Q, Sum
from django.core.paginator import Paginator
from django.utils import timezone
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.contrib.contenttypes.models import ContentType

from apps.accounts.permissions import NOT_YOUR_DRAFT, can_edit_document, can_post_document, posting_permission_required
from apps.accounting.posting import PostingError
from apps.core.models import Attachment
from apps.core.attachments import attach_from_request
from apps.invoicing.models import Invoice, Bill
from apps.core.money import format_money, parse_money

from .services import allocate_payment, warn_negative_cash
from apps.dashboard.review import resolve_rejections
from apps.accounting.models import Account
from .models import CashCount, OwnerFunding, Payment, PaymentAllocation
from .forms import CashboxFilterForm, CashCountForm, OwnerFundingForm, PaymentForm


def _save_attachments(request, model_class, object_id):
    """Validate and store files posted in the form's 'attachments' input."""
    attach_from_request(request, model_class.objects.get(pk=object_id))



@login_required
def payment_list(request):
    """List all payments."""
    query = request.GET.get('q', '')
    direction = request.GET.get('direction', '')
    status = request.GET.get('status', '')

    payments = Payment.objects.select_related(
        'partner', 'account', 'created_by'
    ).order_by('-date', '-payment_number')

    if query:
        payments = payments.filter(
            Q(payment_number__icontains=query) |
            Q(partner__name__icontains=query) |
            Q(reference__icontains=query)
        )

    if direction:
        payments = payments.filter(direction=direction)

    if status:
        payments = payments.filter(status=status)

    paginator = Paginator(payments, 25)
    page = request.GET.get('page', 1)
    payments = paginator.get_page(page)

    return render(request, 'payments/payment_list.html', {
        'payments': payments,
        'page_obj': payments,
        'query': query,
        'direction': direction,
        'status': status,
    })


@login_required
def payment_create(request, direction='inbound'):
    """Create a new payment."""
    if request.method == 'POST':
        form = PaymentForm(request.POST, direction=direction)
        if form.is_valid():
            payment = form.save(commit=False)
            payment.amount_base = payment.amount
            payment.created_by = request.user
            payment.updated_by = request.user
            payment.save()

            # Handle file attachments
            _save_attachments(request, Payment, payment.pk)

            messages.success(request, f'تم إنشاء الدفعة {payment.payment_number}')
            return redirect_next(request, 'payments:detail', pk=payment.pk)
    else:
        initial = {'date': timezone.localdate(), 'direction': direction}
        project = project_from_query(request)
        if project and direction == 'inbound':
            initial['partner'] = project.customer   # payment from the project's customer
            initial['memo'] = f'دفعة عن مشروع {project.code} - {project.name}'
        form = PaymentForm(initial=initial, direction=direction)

    title = 'استلام دفعة' if direction == 'inbound' else 'صرف دفعة'

    return render(request, 'payments/payment_form.html', {
        'form': form,
        'title': title,
        'direction': direction,
    })


@login_required
def payment_edit(request, pk):
    """Edit a draft payment."""
    payment = get_object_or_404(Payment, pk=pk)

    if payment.status != 'draft':
        messages.error(request, 'لا يمكن تعديل دفعة مرحّلة')
        return redirect('payments:detail', pk=pk)
    if not can_edit_document(request.user, payment):
        messages.error(request, NOT_YOUR_DRAFT)
        return redirect('payments:detail', pk=pk)

    if request.method == 'POST':
        form = PaymentForm(request.POST, instance=payment, direction=payment.direction)
        if form.is_valid():
            payment = form.save(commit=False)
            payment.amount_base = payment.amount
            payment.updated_by = request.user
            payment.save()
            resolve_rejections(payment)
            messages.success(request, f'تم تحديث الدفعة {payment.payment_number}')
            return redirect('payments:detail', pk=payment.pk)
    else:
        form = PaymentForm(instance=payment, direction=payment.direction)

    title = 'تعديل استلام دفعة' if payment.direction == 'inbound' else 'تعديل صرف دفعة'

    return render(request, 'payments/payment_form.html', {
        'form': form,
        'title': title,
        'payment': payment,
        'direction': payment.direction,
    })


@login_required
def payment_detail(request, pk):
    """View payment details with allocations."""
    from apps.core.models import Attachment

    payment = get_object_or_404(
        Payment.objects.select_related('partner', 'account', 'journal_entry'),
        pk=pk
    )

    allocations = payment.allocations.all()

    # Get available documents for allocation
    available_docs = []
    if payment.status == 'posted' and payment.unallocated_amount > 0:
        if payment.direction == 'inbound':
            # Get unpaid invoices from this customer
            docs = Invoice.objects.filter(
                customer=payment.partner,
                status='posted'
            )
            for doc in docs:
                if doc.amount_remaining > 0:
                    available_docs.append({
                        'type': 'invoice',
                        'doc': doc,
                        'remaining': doc.amount_remaining,
                    })
        else:
            # Get unpaid bills to this supplier
            docs = Bill.objects.filter(
                supplier=payment.partner,
                status='posted'
            )
            for doc in docs:
                if doc.amount_remaining > 0:
                    available_docs.append({
                        'type': 'bill',
                        'doc': doc,
                        'remaining': doc.amount_remaining,
                    })

    # Get attachments
    content_type = ContentType.objects.get_for_model(Payment)
    attachments = Attachment.objects.filter(
        content_type=content_type,
        object_id=payment.pk
    ).select_related('uploaded_by')

    # Get history records
    history_records = payment.history.all()[:50]

    return render(request, 'payments/payment_detail.html', {
        'payment': payment,
        'allocations': allocations,
        'available_docs': available_docs,
        'can_post': can_post_document(request.user),
        'content_type_id': content_type.pk,
        'object_id': payment.pk,
        'attachments': attachments,
        'history_records': history_records,
    })


@login_required
@posting_permission_required
def payment_post(request, pk):
    """Post a draft payment."""
    payment = get_object_or_404(Payment, pk=pk)

    if request.method == 'POST':
        try:
            payment.post(user=request.user)
            resolve_rejections(payment)
            messages.success(request, f'تم ترحيل الدفعة {payment.payment_number}')
            if payment.direction == 'outbound':
                warn_negative_cash(request, payment.account.code)
        except PostingError as e:
            messages.error(request, str(e))

    return redirect('payments:detail', pk=pk)


@login_required
@posting_permission_required
def payment_cancel(request, pk):
    """Cancel a posted payment."""
    payment = get_object_or_404(Payment, pk=pk)

    if request.method == 'POST':
        try:
            payment.cancel(user=request.user)
            messages.success(request, f'تم إلغاء الدفعة {payment.payment_number}')
        except PostingError as e:
            messages.error(request, str(e))

    return redirect('payments:detail', pk=pk)


@login_required
@posting_permission_required
def payment_allocate(request, pk):
    """Allocate payment to an invoice or bill."""
    payment = get_object_or_404(Payment, pk=pk)

    if payment.status != 'posted':
        messages.error(request, 'يجب ترحيل الدفعة أولاً')
        return redirect('payments:detail', pk=pk)

    if request.method == 'POST':
        # One radio "invoice:12" per row; each row has its own amount box.
        # (Shared field names used to send the LAST row's type and amount.)
        doc_type, _, doc_id = (request.POST.get('doc') or '').partition(':')
        if not doc_id:  # older form / API callers
            doc_type, doc_id = request.POST.get('doc_type'), request.POST.get('doc_id')
        amount = request.POST.get(f'amount_{doc_type}_{doc_id}', request.POST.get('amount'))

        try:
            amount = Decimal(parse_money(amount))
        except (ValueError, TypeError, ArithmeticError):
            messages.error(request, 'المبلغ غير صالح')
            return redirect('payments:detail', pk=pk)

        if doc_type == 'invoice':
            doc = get_object_or_404(Invoice, pk=doc_id)
        elif doc_type == 'bill':
            doc = get_object_or_404(Bill, pk=doc_id)
        else:
            messages.error(request, 'نوع المستند غير صالح')
            return redirect('payments:detail', pk=pk)

        try:
            allocate_payment(payment, doc, amount)
        except PostingError as e:
            messages.error(request, str(e))
            return redirect('payments:detail', pk=pk)

        messages.success(request, 'تم تخصيص الدفعة بنجاح')

    return redirect('payments:detail', pk=pk)


@login_required
@posting_permission_required
def payment_deallocate(request, pk, allocation_pk):
    """Remove a payment allocation."""
    payment = get_object_or_404(Payment, pk=pk)
    allocation = get_object_or_404(PaymentAllocation, pk=allocation_pk, payment=payment)

    if request.method == 'POST':
        allocation.delete()
        messages.success(request, 'تم إلغاء التخصيص')

    return redirect('payments:detail', pk=pk)


@login_required
def payment_pdf(request, pk):
    """Receipt voucher (سند قبض) or payment voucher (سند صرف) as PDF."""
    from apps.core.pdf import render_pdf
    payment = get_object_or_404(Payment.objects.select_related('partner', 'account'), pk=pk)
    allocations = []
    for alloc in payment.allocations.select_related('content_type'):
        doc = alloc.document
        number = getattr(doc, 'invoice_number', None) or getattr(doc, 'bill_number', '') if doc else ''
        allocations.append({'number': number, 'amount': alloc.amount})
    return render_pdf(request, 'payments/payment_pdf.html',
                      {'payment': payment, 'allocations': allocations},
                      f'{payment.payment_number}.pdf')


# ---------------------------------------------------------------------------
# Owner funding (تمويل من المالك): Dr Cash/Bank, Cr 3200 جاري المالك
# ---------------------------------------------------------------------------
def _funding_access(view):
    """Owner money: accountants and managers only (not data entry)."""
    from functools import wraps

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not can_post_document(request.user):
            messages.error(request, 'ليس لديك صلاحية للوصول لهذه الصفحة')
            return redirect('dashboard:home')
        return view(request, *args, **kwargs)
    return wrapper


def _balances():
    from .services import CASH_ACCOUNT_NAMES, cash_balance
    return [{'code': c, 'name': n, 'balance': cash_balance(c)} for c, n in CASH_ACCOUNT_NAMES.items()]


@login_required
@_funding_access
def funding_list(request):
    fundings = OwnerFunding.objects.select_related('account', 'created_by').order_by('-date', '-funding_number')
    status = request.GET.get('status', '')
    if status:
        fundings = fundings.filter(status=status)
    total = fundings.filter(status='posted').aggregate(t=Sum('amount'))['t'] or Decimal('0.00')
    page = Paginator(fundings, 25).get_page(request.GET.get('page', 1))
    return render(request, 'payments/funding_list.html', {
        'fundings': page, 'page_obj': page, 'status': status,
        'balances': _balances(), 'total_posted': total,
    })


@login_required
@_funding_access
def funding_create(request):
    if request.method == 'POST':
        form = OwnerFundingForm(request.POST)
        if form.is_valid():
            funding = form.save(commit=False)
            funding.amount_base = funding.amount
            funding.created_by = request.user
            funding.updated_by = request.user
            funding.save()
            _save_attachments(request, OwnerFunding, funding.pk)
            messages.success(request, f'تم تسجيل التمويل {funding.funding_number} (مسودة)')
            return redirect('payments:funding_detail', pk=funding.pk)
    else:
        initial = {'date': timezone.localdate()}
        if request.GET.get('account') in ('1000', '1010'):
            initial['account'] = Account.objects.filter(code=request.GET['account']).first()
        amount = request.GET.get('amount', '')
        if amount:
            initial['amount'] = amount
        form = OwnerFundingForm(initial=initial)
    return render(request, 'payments/funding_form.html', {
        'form': form, 'title': 'تمويل من المالك', 'balances': _balances(),
    })


@login_required
@_funding_access
def funding_edit(request, pk):
    funding = get_object_or_404(OwnerFunding, pk=pk)
    if funding.status != 'draft':
        messages.error(request, 'لا يمكن تعديل مستند مرحّل')
        return redirect('payments:funding_detail', pk=pk)
    if not can_edit_document(request.user, funding):
        messages.error(request, NOT_YOUR_DRAFT)
        return redirect('payments:funding_detail', pk=pk)
    if request.method == 'POST':
        form = OwnerFundingForm(request.POST, instance=funding)
        if form.is_valid():
            funding = form.save(commit=False)
            funding.amount_base = funding.amount
            funding.updated_by = request.user
            funding.save()
            resolve_rejections(funding)
            _save_attachments(request, OwnerFunding, funding.pk)
            messages.success(request, f'تم تحديث التمويل {funding.funding_number}')
            return redirect('payments:funding_detail', pk=funding.pk)
    else:
        form = OwnerFundingForm(instance=funding)
    return render(request, 'payments/funding_form.html', {
        'form': form, 'title': f'تعديل التمويل: {funding.funding_number}', 'funding': funding,
        'balances': _balances(),
    })


@login_required
@_funding_access
def funding_detail(request, pk):
    funding = get_object_or_404(
        OwnerFunding.objects.select_related('account', 'journal_entry', 'created_by', 'journal_entry__posted_by'),
        pk=pk)
    content_type = ContentType.objects.get_for_model(OwnerFunding)
    return render(request, 'payments/funding_detail.html', {
        'funding': funding,
        'can_post': can_post_document(request.user),
        'content_type_id': content_type.pk,
        'object_id': funding.pk,
        'attachments': Attachment.objects.filter(content_type=content_type, object_id=funding.pk)
        .select_related('uploaded_by'),
        'history_records': funding.history.all()[:50],
        'balances': _balances(),
    })


@login_required
@posting_permission_required
def funding_post(request, pk):
    funding = get_object_or_404(OwnerFunding, pk=pk)
    if request.method == 'POST':
        try:
            funding.post(user=request.user)
            resolve_rejections(funding)
            messages.success(request, f'تم ترحيل التمويل {funding.funding_number}')
        except PostingError as e:
            messages.error(request, str(e))
    return redirect('payments:funding_detail', pk=pk)


@login_required
@posting_permission_required
def funding_cancel(request, pk):
    funding = get_object_or_404(OwnerFunding, pk=pk)
    if request.method == 'POST':
        try:
            funding.cancel(user=request.user)
            messages.success(request, f'تم إلغاء التمويل {funding.funding_number}')
            warn_negative_cash(request, funding.account.code)
        except PostingError as e:
            messages.error(request, str(e))
    return redirect('payments:funding_detail', pk=pk)


# ---------------------------------------------------------------------------
# Cash box tracker: every movement in/out of the cash box (or bank) with a
# running balance - what the cashier counts against at the end of the day.
# ---------------------------------------------------------------------------
@login_required
def cashbox(request):
    from apps.accounts.permissions import can_view_ledger
    from apps.accounting.models import JournalLine
    from apps.accounting.posting import get_account_balance

    if not can_view_ledger(request.user):
        messages.error(request, 'ليس لديك صلاحية للوصول لهذه الصفحة')
        return redirect('dashboard:home')

    today = timezone.localdate()
    form = CashboxFilterForm(request.GET or None)
    code, date_from, date_to = '1000', today.replace(day=1), today
    if form.is_valid():
        code = form.cleaned_data['account']
        date_from = form.cleaned_data.get('date_from') or date_from
        date_to = form.cleaned_data.get('date_to') or date_to
    else:
        form = CashboxFilterForm(initial={'account': code, 'date_from': date_from, 'date_to': date_to})

    account = Account.objects.select_related('account_type').filter(code=code).first()
    rows, opening = [], Decimal('0.00')
    total_in = total_out = Decimal('0.00')
    if account:
        opening = get_account_balance(account, before_date=date_from)
        balance = opening
        lines = (JournalLine.objects.filter(account=account, entry__is_posted=True,
                                            entry__date__gte=date_from, entry__date__lte=date_to)
                 .select_related('entry', 'entry__posted_by', 'partner', 'project')
                 .order_by('entry__date', 'entry__entry_number', 'line_number'))
        for line in lines:
            balance += line.debit - line.credit
            total_in += line.debit
            total_out += line.credit
            rows.append({'line': line, 'balance': balance, 'negative': balance < 0})
    closing = opening + total_in - total_out
    counts = list(CashCount.objects.filter(account=account).select_related('created_by')[:10]) if account else []
    count_form = CashCountForm(initial={'account': account, 'date': today}) if can_post_document(request.user) else None
    return render(request, 'payments/cashbox.html', {
        'counts': counts, 'count_form': count_form,
        'form': form, 'account': account, 'rows': rows,
        'opening': opening, 'closing': closing, 'total_in': total_in, 'total_out': total_out,
        'date_from': date_from, 'date_to': date_to,
        'balances': _balances(),
        'can_fund': can_post_document(request.user),
    })


@login_required
@posting_permission_required
@require_POST
def cash_count_create(request):
    """Record a cash count / bank statement balance and show the difference."""
    form = CashCountForm(request.POST)
    if form.is_valid():
        count = form.save(commit=False)
        count.created_by = count.updated_by = request.user
        count.save()
        diff = count.difference
        if diff == 0:
            messages.success(request, f'مطابق: رصيد {count.account.name} في الدفاتر يساوي الرصيد الفعلي')
        else:
            word = 'زيادة' if diff > 0 else 'نقص'
            messages.warning(
                request,
                f'{word} {format_money(abs(diff))} في {count.account.name}: الفعلي {format_money(count.counted_amount)} '
                f'والدفاتر {format_money(count.book_balance)} بتاريخ {count.date:%Y-%m-%d}. '
                'ابحث عن مستند لم يُسجّل أو لم يُرحّل، أو سجّل قيد تسوية.')
    else:
        messages.error(request, 'تعذّر حفظ المطابقة: ' + '; '.join(
            f'{form.fields[f].label if f in form.fields else ""} {", ".join(e)}' for f, e in form.errors.items()))
    account = Account.objects.filter(pk=request.POST.get('account')).first()
    return redirect(reverse('payments:cashbox') + '?' + urlencode({'account': account.code if account else '1000'}))
