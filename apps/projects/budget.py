"""
Budget against actual spending per project.

"Spent" is the project's posted cost in the ledger: debits minus credits on
expense accounts tagged with the project (expenses, supplier bills, advance
spending - reversals included). Drafts are not spending yet.
"""
from decimal import Decimal

from django.db.models import Sum

WARN_PCT = 80   # yellow from here
OVER_PCT = 100  # red above this


def project_costs(project_ids):
    """{project_id: posted cost} in one query."""
    from apps.accounting.models import JournalLine

    ids = [getattr(p, 'pk', p) for p in project_ids]
    if not ids:
        return {}
    rows = (JournalLine.objects
            .filter(project__in=ids, entry__is_posted=True, account__account_type__code='expense')
            .values('project').annotate(total=Sum('debit') - Sum('credit'))
            .values_list('project', 'total'))
    return {pk: total or Decimal('0') for pk, total in rows}


def budget_state(budget, spent):
    """
    {'budget', 'spent', 'remaining', 'pct', 'bar', 'level'} or None without a
    budget. level: ok / warning (>= 80%) / over (> 100%).
    """
    if not budget or budget <= 0:
        return None
    spent = spent or Decimal('0')
    pct = (spent / budget * 100).quantize(Decimal('1'))
    level = 'over' if pct > OVER_PCT else 'warning' if pct >= WARN_PCT else 'ok'
    return {
        'budget': budget, 'spent': spent, 'remaining': budget - spent,
        'pct': pct, 'bar': max(0, min(int(pct), 100)), 'level': level,
    }


def project_budget(project):
    return budget_state(project.budget, project_costs([project]).get(project.pk))


def projects_over_warning():
    """Active projects with a budget that reached the warning line, highest first."""
    from .models import Project

    projects = list(Project.objects.filter(status='active', budget__gt=0))
    costs = project_costs(projects)
    rows = []
    for p in projects:
        state = budget_state(p.budget, costs.get(p.pk))
        if state and state['level'] != 'ok':
            rows.append((p, state))
    rows.sort(key=lambda r: r[1]['pct'], reverse=True)
    return rows


def budget_warning(project, extra=Decimal('0')):
    """
    Message for saving `extra` more cost on the project, when that would reach
    the warning line or go over the budget; otherwise ''.
    """
    if project is None or not project.budget:
        return ''
    spent = project_costs([project]).get(project.pk, Decimal('0')) + (extra or Decimal('0'))
    state = budget_state(project.budget, spent)
    if not state or state['level'] == 'ok':
        return ''
    from apps.core.money import format_money
    if state['level'] == 'over':
        return (f'تنبيه: مصاريف المشروع {project.code} ستتجاوز الميزانية - '
                f'{format_money(state["spent"])} من {format_money(state["budget"])} ({state["pct"]}%) بعد الترحيل.')
    return (f'تنبيه: مصاريف المشروع {project.code} ستصل {state["pct"]}% من الميزانية '
            f'({format_money(state["spent"])} من {format_money(state["budget"])}) بعد الترحيل.')
