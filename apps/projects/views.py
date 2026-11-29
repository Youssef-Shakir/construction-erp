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

    projects = projects.order_by('-created_at')

    # Pagination
    paginator = Paginator(projects, 25)
    page = request.GET.get('page', 1)
    projects = paginator.get_page(page)

    return render(request, 'projects/project_list.html', {
        'projects': projects,
        'page_obj': projects,
        'query': query,
        'status': status,
    })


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
