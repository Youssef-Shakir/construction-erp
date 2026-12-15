"""Template context shared by every page."""


def money(request):
    from apps.core.money import money_decimals
    return {'money_decimals': money_decimals()}


def brand(request):
    """Company name and logo for the sidebar, login page and favicon."""
    from apps.core.branding import brand as company_brand
    return {'brand': company_brand()}


def nav(request):
    """Which sidebar entries the current user may see."""
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        return {}
    from apps.accounts import permissions as p
    return {
        'nav': {
            'can_post': p.can_post_document(user),
            'can_review': p.can_review_drafts(user),
            'can_view_ledger': p.can_view_ledger(user),
            'data_entry_only': p.is_data_entry_only(user),
        }
    }
