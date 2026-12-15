"""
Views for projects app.
"""
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from decimal import Decimal

from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.core.paginator import Paginator
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.dateparse import parse_date

from .models import Project
from .forms import ProjectForm


@login_required
def project_list(request):
    """List all projects."""
    query = request.GET.get('q', '')
    status = request.GET.get('status', '')

    projects = Project.objects.select_related('customer').all()

    if query:
        projects = projects.filter(
            Q(code__icontains=query) |
            Q(name__icontains=query) |
            Q(customer__name__icontains=query)
        )

    if status:
        projects = projects.filter(status=status)

    sort = request.GET.get('sort', '')
    projects = projects.order_by(*PROJECT_SORTS.get(sort, PROJECT_SORTS['']))

    paginator = Paginator(projects, 25)
    page = paginator.get_page(request.GET.get('page', 1))

    # Posted costs of the projects on this page: one aggregate query.
    from .budget import budget_state, project_costs
    costs = project_costs(page)
    for project in page:
        project.costs = costs.get(project.pk) or Decimal('0')
        project.budget_info = budget_state(project.budget, project.costs)

    return render(request, 'projects/project_list.html', {
        'projects': page,
        'page_obj': page,
        'query': query,
        'status': status,
        'sort': sort,
        'sorts': [(k, label) for k, (label, *_f) in PROJECT_SORT_LABELS.items()],
        'total_count': paginator.count,
    })


PROJECT_SORT_LABELS = {
    '': ('الأحدث', '-created_at'),
    'code': ('الرمز', 'code'),
    'name': ('الاسم', 'name'),
    'start': ('تاريخ البدء', '-start_date', '-created_at'),
}
PROJECT_SORTS = {k: fields for k, (_label, *fields) in PROJECT_SORT_LABELS.items()}


@login_required
def project_create(request):
    """Create a new project."""
    if request.method == 'POST':
        form = ProjectForm(request.POST)
        if form.is_valid():
            project = form.save(commit=False)
            project.created_by = request.user
            project.updated_by = request.user
            project.save()
            messages.success(request, f'تم إنشاء المشروع {project.name} بنجاح')
            return redirect('projects:detail', pk=project.pk)
    else:
        form = ProjectForm()

    return render(request, 'projects/project_form.html', {
        'form': form,
        'title': 'إضافة مشروع جديد',
    })


@login_required
def project_edit(request, pk):
    """Edit an existing project."""
    project = get_object_or_404(Project, pk=pk)

    if request.method == 'POST':
        form = ProjectForm(request.POST, instance=project)
        if form.is_valid():
            project = form.save(commit=False)
            project.updated_by = request.user
            project.save()
            messages.success(request, f'تم تحديث المشروع {project.name} بنجاح')
            return redirect('projects:detail', pk=project.pk)
    else:
        form = ProjectForm(instance=project)

    return render(request, 'projects/project_form.html', {
        'form': form,
        'title': f'تعديل المشروع: {project.name}',
        'project': project,
    })


@login_required
def project_detail(request, pk):
    """View project details with financial summary."""
    from .billing import billing_summary, supplier_balances
    from .budget import project_budget
    from django.contrib.contenttypes.models import ContentType
    from apps.core.models import Attachment
    from apps.invoicing.models import Invoice, Bill
    from apps.expenses.models import Expense
    from apps.advances.models import CashAdvance

    project = get_object_or_404(Project.objects.select_related('customer'), pk=pk)

    # Get related documents
    invoices = Invoice.objects.filter(project=project).select_related('customer', 'created_by').order_by('-date')
    bills = Bill.objects.filter(project=project).select_related('supplier', 'account', 'created_by').order_by('-date')
    expenses = (Expense.objects.filter(project=project)
                .select_related('account', 'advance', 'created_by')
                .order_by('-date', '-expense_number'))
    advances = CashAdvance.objects.filter(project=project).select_related('recipient', 'created_by').order_by('-date')

    # Expenses per account: posted vs still-draft (cancelled ignored)
    breakdown = list(
        expenses.exclude(status='cancelled').order_by()
        .values('account__code', 'account__name')
        .annotate(
            posted=Coalesce(Sum('amount', filter=Q(status='posted')), Decimal('0')),
            draft=Coalesce(Sum('amount', filter=Q(status='draft')), Decimal('0')),
            n=Count('pk'),
        )
        .order_by('account__code')
    )
    breakdown_total = {
        'posted': sum((r['posted'] for r in breakdown), Decimal('0')),
        'draft': sum((r['draft'] for r in breakdown), Decimal('0')),
        'n': sum(r['n'] for r in breakdown),
    }
    grand = breakdown_total['total'] = breakdown_total['posted'] + breakdown_total['draft']
    for r in breakdown:
        r['total'] = r['posted'] + r['draft']
        r['pct'] = int(r['total'] * 100 / grand) if grand else 0

    # Get attachments
    content_type = ContentType.objects.get_for_model(Project)
    attachments = Attachment.objects.filter(
        content_type=content_type,
        object_id=project.pk
    ).select_related('uploaded_by')

    # Get history
    history_records = project.history.all()[:50]

    from urllib.parse import urlencode
    from apps.accounts.permissions import can_view_ledger

    context = {
        'project': project,
        # appended to "add expense/invoice/..." links: prefill + come back here after saving
        'add_query': '?' + urlencode({'project': project.pk, 'next': request.path}),
        'can_view_statements': can_view_ledger(request.user),
        'invoices': invoices,
        'bills': bills,
        'expenses': expenses,
        'advances': advances,
        'counts': {
            'invoices': invoices.count(), 'bills': bills.count(), 'expenses': expenses.count(),
            'advances': advances.count(), 'attachments': attachments.count(),
        },
        'breakdown': breakdown,
        'breakdown_total': breakdown_total,
        'has_details': bool(project.start_date or project.end_date or project.budget or project.description),
        'budget': project_budget(project),
        'billing': billing_summary(project),
        'supplier_rows': supplier_balances(project),
        'active_tab': request.GET.get('tab') or 'expenses',
        'content_type_id': content_type.pk,
        'object_id': project.pk,
        'attachments': attachments,
        'history_records': history_records,
    }

    return render(request, 'projects/project_detail.html', context)


@login_required
def project_report_pdf(request, pk):
    """
    Per-project financial report (PDF): project summary strip plus a
    project-scoped income statement (revenue/expense accounts, net income).
    Linked from the project page and from the P&L report.
    """
    from apps.accounting.posting import get_income_statement
    from apps.core.pdf import render_pdf

    project = get_object_or_404(Project.objects.select_related('customer'), pk=pk)
    as_of_date = parse_date(request.GET.get('as_of_date', '')) or timezone.localdate()
    statement = get_income_statement(as_of_date, project=project)
    return render_pdf(request, 'projects/project_report_pdf.html',
                      {'project': project, **statement},
                      f'project_{project.code}_report.pdf')


@login_required
def progress_bill(request, pk):
    """New progress bill (مستخلص) for the project: a draft customer invoice."""
    from django.contrib import messages
    from django.utils import timezone

    from .billing import billing_summary, create_progress_invoice
    from .forms import ProgressBillForm

    project = get_object_or_404(Project.objects.select_related('customer'), pk=pk)
    summary = billing_summary(project)
    if request.method == 'POST':
        form = ProgressBillForm(request.POST)
        if form.is_valid():
            d = form.cleaned_data
            try:
                invoice = create_progress_invoice(
                    project=project, cumulative_pct=d['cumulative_pct'], date=d['date'], user=request.user,
                    due_days=d['due_days'], note=d.get('note', ''))
            except ValueError as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, f'تم إنشاء {invoice.description.split(" - ")[0]} '
                                          f'({invoice.invoice_number}) كمسودة')
                return redirect('invoicing:detail', pk=invoice.pk)
    else:
        form = ProgressBillForm(initial={'date': timezone.localdate(), 'due_days': 30,
                                         'cumulative_pct': summary['pct'] if summary else None})
    return render(request, 'projects/progress_bill.html', {
        'project': project, 'summary': summary, 'form': form,
    })
