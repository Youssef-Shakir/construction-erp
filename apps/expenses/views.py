"""
Views for expenses app.
"""
from urllib.parse import urlencode

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.core.paginator import Paginator
from django.http import HttpResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date

from apps.accounts.permissions import can_post_document, posting_permission_required
from apps.accounting.posting import PostingError
from apps.advances.models import CashAdvance
from apps.core.models import Attachment
from apps.core.attachments import attach_from_request
from apps.core.money import format_money
from apps.core.navigation import project_from_query, redirect_next, safe_next
from apps.dashboard.review import open_rejection, resolve_rejections
from apps.payments.services import shortfall_for, warn_negative_cash
from .models import Expense, ExpenseBatch, PaperReceipt
from .forms import ExpenseForm, ExpenseImportForm, ExpenseSplitForm, ExpenseTransferForm, PaperReceiptForm
from .services import (
    IMPORT_COLUMNS, duplicate_ids, export_expenses, find_duplicates, import_expenses,
    import_template, split_cost, totals as expense_totals,
)


def _save_attachments(request, model_class, object_id):
    """Validate and store files posted in the form's 'attachments' input."""
    attach_from_request(request, model_class.objects.get(pk=object_id))



def _filtered_expenses(request):
    """The expense list's queryset and filter values, shared by the page and the Excel export."""
    f = {
        'query': request.GET.get('q', '').strip(),
        'status': request.GET.get('status', ''),
        'expense_type': request.GET.get('type', ''),
        'project_id': request.GET.get('project', ''),
        'date_from': request.GET.get('date_from', ''),
        'date_to': request.GET.get('date_to', ''),
        'mine': request.GET.get('mine', ''),
    }
    expenses = Expense.objects.select_related(
        'project', 'advance', 'account', 'partner', 'created_by',
        'journal_entry__posted_by', 'batch__journal_entry__posted_by',
    ).order_by('-date', '-expense_number')

    if f['query']:
        expenses = expenses.filter(
            Q(expense_number__icontains=f['query']) |
            Q(description__icontains=f['query']) |
            Q(receipt_number__icontains=f['query']) |
            Q(split_ref__iexact=f['query'])
        )
    if f['status']:
        expenses = expenses.filter(status=f['status'])
    if f['expense_type'] == 'advance':
        expenses = expenses.filter(advance__isnull=False)
    elif f['expense_type'] == 'project':
        expenses = expenses.filter(advance__isnull=True, project__isnull=False)
    elif f['expense_type'] == 'company':
        expenses = expenses.filter(advance__isnull=True, project__isnull=True)
    if f['project_id'] == 'none':
        expenses = expenses.filter(project__isnull=True)
    elif f['project_id'].isdigit():
        expenses = expenses.filter(project_id=f['project_id'])
    date_from, date_to = parse_date(f['date_from'] or ''), parse_date(f['date_to'] or '')
    if date_from:
        expenses = expenses.filter(date__gte=date_from)
    if date_to:
        expenses = expenses.filter(date__lte=date_to)
    if f['mine']:
        expenses = expenses.filter(created_by=request.user)
    return expenses, f


@login_required
def expense_list(request):
    """List expenses: filters, total of the filtered rows, Excel export."""
    from apps.projects.models import Project

    expenses, filters = _filtered_expenses(request)

    if request.GET.get('export') == 'xlsx':
        response = HttpResponse(
            export_expenses(expenses),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = f'attachment; filename="expenses_{timezone.localdate():%Y%m%d}.xlsx"'
        return response

    summary = expense_totals(expenses)
    paginator = Paginator(expenses, 50)
    page = paginator.get_page(request.GET.get('page', 1))

    query = request.GET.copy()
    query.pop('page', None)
    query.pop('export', None)

    return render(request, 'expenses/expense_list.html', {
        'expenses': page,
        'page_obj': page,
        'summary': summary,
        'duplicates': duplicate_ids(list(page)),
        'projects': Project.objects.exclude(status='cancelled').order_by('code'),
        'export_query': query.urlencode(),
        **filters,
    })


def _initial_from_query(request):
    """
    Prefill for a new expense from the query string: ?advance=, ?project=,
    and what "save and add another" carries over (date, receipt number).
    """
    initial = {'date': parse_date(request.GET.get('date', '') or '') or timezone.localdate()}
    advance_pk = request.GET.get('advance', '')
    if advance_pk.isdigit():
        advance = get_object_or_404(CashAdvance, pk=advance_pk)
        initial['advance'] = advance
        initial['project'] = advance.project
        initial['paid_from'] = Expense.PAID_FROM_ADVANCE
    elif request.GET.get('paid_from') in dict(Expense.PAID_FROM_CHOICES):
        initial['paid_from'] = request.GET['paid_from']
    project = project_from_query(request)
    if project:
        initial['project'] = project
    if request.GET.get('receipt_number'):
        initial['receipt_number'] = request.GET['receipt_number'][:50]
    return initial


def _add_another_url(request, expense):
    """New-expense URL that keeps project, date and receipt number (and where to go back)."""
    params = {'date': expense.date.isoformat(), 'paid_from': expense.paid_from}
    if expense.project_id:
        params['project'] = expense.project_id
    if expense.receipt_number:
        params['receipt_number'] = expense.receipt_number
    if expense.advance_id:
        params['advance'] = expense.advance_id
    nxt = safe_next(request)
    if nxt:
        params['next'] = nxt
    return reverse('expenses:create') + '?' + urlencode(params)


def _cash_warning(request, expense):
    """Flash a warning when this expense would take the cash box / bank below zero."""
    shortfall = shortfall_for(expense)
    if shortfall:
        messages.warning(
            request,
            f'تنبيه: رصيد {shortfall["name"]} الحالي {format_money(shortfall["balance"])} '
            f'وسيصبح {format_money(shortfall["after"])} بعد ترحيل هذا المصروف.',
        )


@login_required
def expense_create(request):
    """Create a new (draft) expense. "حفظ وإضافة آخر" opens a fresh form with the same project/date/receipt."""
    if request.method == 'POST':
        form = ExpenseForm(request.POST, user=request.user)
        if form.is_valid():
            expense = form.save(commit=False)
            expense.amount_base = expense.amount
            # Inherit project from advance if not specified
            if expense.advance and not expense.project:
                expense.project = expense.advance.project
            expense.created_by = request.user
            expense.updated_by = request.user
            expense.save()

            # Handle file attachments
            _save_attachments(request, Expense, expense.pk)

            messages.success(request, f'تم إنشاء المصروف {expense.expense_number}')
            _cash_warning(request, expense)
            if 'save_add' in request.POST:
                return redirect(_add_another_url(request, expense))
            return redirect_next(request, 'expenses:detail', pk=expense.pk)
    else:
        form = ExpenseForm(initial=_initial_from_query(request), user=request.user)

    return render(request, 'expenses/expense_form.html', {
        'form': form,
        'title': 'مصروف جديد',
        'cancel_url': safe_next(request),
    })


@login_required
def expense_edit(request, pk):
    """Edit a draft expense. Posted/cancelled ones are locked for everyone."""
    expense = get_object_or_404(Expense, pk=pk)

    if expense.status != 'draft':
        messages.error(request, 'لا يمكن تعديل مصروف مرحّل')
        return redirect('expenses:detail', pk=pk)

    if request.method == 'POST':
        form = ExpenseForm(request.POST, instance=expense, user=request.user)
        if form.is_valid():
            with transaction.atomic():
                locked = Expense.objects.select_for_update().get(pk=pk)
                if locked.status != 'draft':   # posted by someone else meanwhile
                    messages.error(request, 'لا يمكن تعديل مصروف مرحّل')
                    return redirect('expenses:detail', pk=pk)
                expense = form.save(commit=False)
                expense.amount_base = expense.amount
                if expense.advance and not expense.project:
                    expense.project = expense.advance.project
                expense.updated_by = request.user
                expense.save()
                resolve_rejections(expense)
                if expense.batch_id:
                    resolve_rejections(expense.batch)
            _save_attachments(request, Expense, expense.pk)
            messages.success(request, f'تم تحديث المصروف {expense.expense_number}')
            _cash_warning(request, expense)
            return redirect('expenses:detail', pk=expense.pk)
    else:
        form = ExpenseForm(instance=expense, user=request.user)

    return render(request, 'expenses/expense_form.html', {
        'form': form,
        'title': f'تعديل المصروف: {expense.expense_number}',
        'expense': expense,
    })


@login_required
def expense_detail(request, pk):
    """View expense details."""
    expense = get_object_or_404(
        Expense.objects.select_related(
            'project', 'advance', 'account', 'partner', 'journal_entry', 'created_by',
            'journal_entry__posted_by', 'batch__journal_entry__posted_by',
        ),
        pk=pk
    )

    # Get attachments
    content_type = ContentType.objects.get_for_model(Expense)
    attachments = Attachment.objects.filter(
        content_type=content_type,
        object_id=expense.pk
    ).select_related('uploaded_by')

    # Get history records
    history_records = expense.history.all()[:50]

    return render(request, 'expenses/expense_detail.html', {
        'expense': expense,
        'can_post': can_post_document(request.user),
        'content_type_id': content_type.pk,
        'object_id': expense.pk,
        'attachments': attachments,
        'history_records': history_records,
        'duplicates': find_duplicates(expense.receipt_number, expense.amount, expense.date, exclude_pk=expense.pk)
        if expense.status != 'cancelled' else [],
        'shortfall': shortfall_for(expense),
        'rejection': open_rejection(expense) if expense.status == 'draft' else None,
        'transfers': expense.transfers.select_related('from_project', 'to_project', 'transferred_by',
                                                      'old_entry', 'new_entry'),
        'transfer_form': ExpenseTransferForm(expense=expense)
        if expense.status == 'posted' and not expense.batch_id and can_post_document(request.user) else None,
        'split_siblings': Expense.objects.filter(split_ref=expense.split_ref).exclude(pk=expense.pk)
        .select_related('project') if expense.split_ref else [],
    })


@login_required
def expense_import(request):
    """Excel sheet (رقم الوصل، تاريخ الوصل، نوع المصاريف، المبلغ) -> draft expenses for one project."""
    if request.GET.get('template'):
        response = HttpResponse(
            import_template(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = 'attachment; filename="expenses_template.xlsx"'
        return response

    result = None
    if request.method == 'POST':
        form = ExpenseImportForm(request.POST, request.FILES)
        if form.is_valid():
            data = form.cleaned_data
            result = import_expenses(
                data['file'],
                project=data['project'],
                user=request.user,
                default_account=data.get('default_account'),
                default_date=data.get('default_date'),
                paid_from=data['paid_from'],
                advance=data.get('advance'),
                skip_duplicates=data.get('skip_duplicates', False),
            )
            if result.created:
                msg = f'تم إنشاء {len(result.created)} مصروف كمسودات لمشروع {data["project"].code}'
                if result.skipped:
                    msg += f' - تم تخطي {len(result.skipped)} صف مكرر'
                messages.success(request, msg)
                if not result.duplicates:
                    url = reverse('expenses:list') + '?' + urlencode(
                        {'project': data['project'].pk, 'status': 'draft', 'mine': '1'})
                    return redirect(url)
            elif result.ok and result.skipped:
                messages.warning(request, 'كل الصفوف مكررة - لم يُنشأ أي مصروف')
    else:
        initial = {'default_date': timezone.localdate()}
        project = project_from_query(request)
        if project:
            initial['project'] = project
        form = ExpenseImportForm(initial=initial)

    return render(request, 'expenses/expense_import.html', {
        'form': form,
        'result': result,
        'columns': IMPORT_COLUMNS.values(),
    })


@login_required
@posting_permission_required
def expense_post(request, pk):
    """Post a draft expense."""
    expense = get_object_or_404(Expense, pk=pk)

    if request.method == 'POST':
        try:
            expense.post(user=request.user)
            resolve_rejections(expense)
            messages.success(request, f'تم ترحيل المصروف {expense.expense_number}')
            warn_negative_cash(request, expense.credits_cash_account)
        except PostingError as e:
            messages.error(request, str(e))

    return redirect('expenses:detail', pk=pk)


@login_required
@posting_permission_required
def expense_cancel(request, pk):
    """Cancel a posted expense."""
    expense = get_object_or_404(Expense, pk=pk)

    if request.method == 'POST':
        try:
            expense.cancel(user=request.user)
            messages.success(request, f'تم إلغاء المصروف {expense.expense_number}')
        except PostingError as e:
            messages.error(request, str(e))

    return redirect('expenses:detail', pk=pk)


# Expense Batch views ("مستند مصاريف" - bulk expense lines against an advance)
@login_required
def batch_detail(request, pk):
    """View an expense-lines document: its lines, shared journal entry, attachments."""
    batch = get_object_or_404(
        ExpenseBatch.objects.select_related('advance', 'advance__recipient', 'advance__project', 'journal_entry'),
        pk=pk
    )
    lines = batch.lines.select_related('project', 'account').order_by('id')

    content_type = ContentType.objects.get_for_model(ExpenseBatch)
    attachments = Attachment.objects.filter(
        content_type=content_type,
        object_id=batch.pk
    ).select_related('uploaded_by')

    history_records = batch.history.all()[:50]

    return render(request, 'expenses/batch_detail.html', {
        'batch': batch,
        'lines': lines,
        'can_post': can_post_document(request.user),
        'content_type_id': content_type.pk,
        'object_id': batch.pk,
        'attachments': attachments,
        'history_records': history_records,
    })


@login_required
@posting_permission_required
def batch_post(request, pk):
    """Post an expense-lines document - creates ONE journal entry for all its lines."""
    batch = get_object_or_404(ExpenseBatch, pk=pk)

    if request.method == 'POST':
        try:
            batch.post(user=request.user)
            resolve_rejections(batch)
            messages.success(request, f'تم ترحيل مستند المصاريف {batch.batch_number} بقيد واحد')
        except PostingError as e:
            messages.error(request, str(e))

    return redirect('expenses:batch_detail', pk=pk)


@login_required
@posting_permission_required
def batch_cancel(request, pk):
    """Cancel a posted expense-lines document by reversing its single entry."""
    batch = get_object_or_404(ExpenseBatch, pk=pk)

    if request.method == 'POST':
        try:
            batch.cancel(user=request.user)
            messages.success(request, f'تم إلغاء مستند المصاريف {batch.batch_number}')
        except PostingError as e:
            messages.error(request, str(e))

    return redirect('expenses:batch_detail', pk=pk)


# Paper Receipt views
@login_required
def receipt_list(request):
    """List all paper receipts."""
    query = request.GET.get('q', '')
    matched = request.GET.get('matched', '')

    receipts = PaperReceipt.objects.select_related(
        'expense', 'received_from'
    ).order_by('-date')

    if query:
        receipts = receipts.filter(
            Q(receipt_number__icontains=query) |
            Q(vendor_name__icontains=query)
        )

    if matched == 'yes':
        receipts = receipts.filter(matched=True)
    elif matched == 'no':
        receipts = receipts.filter(matched=False)

    paginator = Paginator(receipts, 25)
    page = request.GET.get('page', 1)
    receipts = paginator.get_page(page)

    return render(request, 'expenses/receipt_list.html', {
        'receipts': receipts,
        'page_obj': receipts,
        'query': query,
        'matched': matched,
    })


@login_required
def receipt_create(request):
    """Create a new paper receipt."""
    if request.method == 'POST':
        form = PaperReceiptForm(request.POST)
        if form.is_valid():
            receipt = form.save()
            messages.success(request, f'تم تسجيل الإيصال {receipt.receipt_number}')
            return redirect('expenses:receipts')
    else:
        form = PaperReceiptForm(initial={'date': timezone.localdate()})

    return render(request, 'expenses/receipt_form.html', {
        'form': form,
        'title': 'تسجيل إيصال ورقي',
    })


@login_required
def expense_split(request):
    """One shared cost (rent, salaries, generator) -> a draft expense per project."""
    if request.method == 'POST':
        form = ExpenseSplitForm(request.POST, user=request.user)
        if form.is_valid():
            d = form.cleaned_data
            try:
                ref, created = split_cost(
                    user=request.user, date=d['date'], account=d['account'], description=d['description'],
                    total=d['total'], shares=form.shares, paid_from=d['paid_from'], advance=d.get('advance'),
                    receipt_number=d.get('receipt_number', ''),
                )
            except (ValueError, ValidationError) as exc:
                msg = ' '.join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
                form.add_error(None, msg)
            else:
                _save_attachments(request, Expense, created[0].pk)
                messages.success(request, f'تم توزيع المبلغ على {len(created)} مشروع ({ref}) كمسودات')
                return redirect(reverse('expenses:list') + '?' + urlencode({'q': ref}))
    else:
        form = ExpenseSplitForm(initial={'date': timezone.localdate()}, user=request.user)
    return render(request, 'expenses/expense_split.html', {'form': form})


@login_required
@posting_permission_required
def expense_transfer(request, pk):
    """Move a posted expense to another project: reversal + new entry + audit row."""
    expense = get_object_or_404(Expense, pk=pk)
    if request.method == 'POST':
        form = ExpenseTransferForm(request.POST, expense=expense)
        if form.is_valid():
            try:
                expense.transfer_to(form.cleaned_data['project'], user=request.user,
                                    reason=form.cleaned_data['reason'])
                target = form.cleaned_data['project']
                messages.success(request, f'تم نقل {expense.expense_number} إلى '
                                          f'{target.code if target else "الشركة"} (قيد عكسي + قيد جديد)')
            except PostingError as e:
                messages.error(request, str(e))
        else:
            messages.error(request, 'اختر المشروع واكتب سبب النقل')
    return redirect('expenses:detail', pk=pk)
