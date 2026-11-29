"""
Dashboard views.
"""
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from apps.accounts.permissions import business_manager_required, is_data_entry_only

from . import review
from .services import build_dashboard, data_entry_home


@login_required
def dashboard(request):
    """Work queue + financial position. Data entry staff get their own page (no money figures)."""
    if is_data_entry_only(request.user):
        return render(request, 'dashboard/data_entry_home.html', data_entry_home(request.user))
    return render(request, 'dashboard/dashboard.html', build_dashboard(request.user))


@login_required
@business_manager_required
def review_queue(request):
    """Drafts waiting to be posted: tick several and post (or send back) in one go."""
    kind = request.GET.get('kind', '')
    show = request.GET.get('show', 'pending')
    if show not in ('pending', 'rejected', 'all'):
        show = 'pending'
    user_id = request.GET.get('user', '')
    created_by = None
    if user_id.isdigit():
        created_by = get_user_model().objects.filter(pk=user_id).first()

    rows = review.queue_rows(kind=kind if kind in review.SOURCES_BY_KEY else '', created_by=created_by, show=show)
    users = get_user_model().objects.filter(is_active=True).order_by('first_name', 'last_name')
    return render(request, 'dashboard/review.html', {
        'rows': rows,
        'sources': review.SOURCES,
        'kind': kind,
        'show': show,
        'user_id': user_id,
        'users': users,
        'total': sum((r['amount'] for r in rows), 0),
    })


@login_required
@business_manager_required
@require_POST
def review_action(request):
    keys = request.POST.getlist('selected')
    action = request.POST.get('action')
    if not keys:
        messages.warning(request, 'لم تختر أي مستند')
    elif action == 'post':
        posted, failed = review.post_many(keys, request.user)
        if posted:
            messages.success(request, f'تم ترحيل {len(posted)} مستند: ' + '، '.join(posted))
        for number, error in failed:
            messages.error(request, f'{number}: {error}')
        from apps.payments.services import negative_cash_accounts
        for acc in negative_cash_accounts():
            messages.warning(request, f'رصيد {acc["name"]} أصبح بالسالب - سجّل تمويلاً من المالك.')
    elif action == 'reject':
        reason = request.POST.get('reason', '').strip()
        if not reason:
            messages.error(request, 'اكتب سبب الرفض ليعرف مدخل البيانات ما يجب تصحيحه')
        else:
            rejected, failed = review.reject_many(keys, request.user, reason)
            if rejected:
                messages.success(request, f'أُعيد {len(rejected)} مستند لمدخل البيانات: ' + '، '.join(rejected))
            for number, error in failed:
                messages.error(request, f'{number}: {error}')
    else:
        messages.error(request, 'إجراء غير معروف')
    from apps.core.navigation import safe_next
    return redirect(safe_next(request) or 'dashboard:review')
