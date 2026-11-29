"""
Review queue: drafts entered by data-entry staff, waiting for the owner
(BusinessManager / admin) to post them in bulk - or send them back.

A rejected draft stays a draft with an open DocumentRejection; editing it
resolves the rejection and it re-enters the queue.
"""
from dataclasses import dataclass

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from apps.accounting.posting import PostingError
from apps.core.models import DocumentRejection


@dataclass(frozen=True)
class Source:
    key: str
    label: str
    url_name: str
    number_field: str

    @property
    def model(self):
        return _models()[self.key]

    def queryset(self):
        qs = self.model.objects.filter(status='draft').select_related('created_by')
        related = {
            'expense': ('project', 'account', 'advance'),
            'invoice': ('project', 'customer'),
            'advance': ('project', 'recipient'),
            'bill': ('project', 'supplier'),
            'payment': ('partner', 'account'),
            'return': ('advance', 'advance__project'),
            'batch': ('advance', 'advance__project'),
            'funding': ('account',),
        }.get(self.key, ())
        if self.key == 'expense':
            qs = qs.filter(batch__isnull=True)
        return qs.select_related(*related)


SOURCES = [
    Source('expense', 'مصروف', 'expenses:detail', 'expense_number'),
    Source('batch', 'مستند مصاريف', 'expenses:batch_detail', 'batch_number'),
    Source('bill', 'فاتورة مورد', 'bills:detail', 'bill_number'),
    Source('invoice', 'فاتورة', 'invoicing:detail', 'invoice_number'),
    Source('payment', 'دفعة', 'payments:detail', 'payment_number'),
    Source('advance', 'سلفة', 'advances:detail', 'advance_number'),
    Source('return', 'مردود سلفة', 'advances:detail', 'return_number'),   # shown on its advance
    Source('funding', 'تمويل من المالك', 'payments:funding_detail', 'funding_number'),
]
SOURCES_BY_KEY = {s.key: s for s in SOURCES}


def _models():
    from apps.advances.models import AdvanceReturn, CashAdvance
    from apps.expenses.models import Expense, ExpenseBatch
    from apps.invoicing.models import Bill, Invoice
    from apps.payments.models import OwnerFunding, Payment
    return {
        'expense': Expense, 'batch': ExpenseBatch, 'bill': Bill, 'invoice': Invoice,
        'payment': Payment, 'advance': CashAdvance, 'return': AdvanceReturn, 'funding': OwnerFunding,
    }


# --------------------------------------------------------------------------
# Rejections
# --------------------------------------------------------------------------
def open_rejections(model):
    """{object_id: DocumentRejection} of unresolved rejections for one model."""
    ct = ContentType.objects.get_for_model(model)
    rows = (DocumentRejection.objects.filter(content_type=ct, resolved_at__isnull=True)
            .select_related('rejected_by').order_by('rejected_at'))
    return {r.object_id: r for r in rows}      # latest wins


def open_rejection(document):
    ct = ContentType.objects.get_for_model(type(document))
    return (DocumentRejection.objects.filter(content_type=ct, object_id=document.pk, resolved_at__isnull=True)
            .select_related('rejected_by').order_by('-rejected_at').first())


def reject(document, user, reason):
    if document.status != 'draft':
        raise PostingError('يمكن رفض المسودات فقط')
    reason = (reason or '').strip()
    if not reason:
        raise PostingError('اكتب سبب الرفض')
    return DocumentRejection.objects.create(
        content_type=ContentType.objects.get_for_model(type(document)),
        object_id=document.pk, reason=reason[:500], rejected_by=user,
    )


def resolve_rejections(document):
    """Called when a draft is edited (or posted): its rejection is answered."""
    if document is None or not document.pk:
        return 0
    ct = ContentType.objects.get_for_model(type(document))
    return DocumentRejection.objects.filter(
        content_type=ct, object_id=document.pk, resolved_at__isnull=True,
    ).update(resolved_at=timezone.now())


# --------------------------------------------------------------------------
# Queue rows
# --------------------------------------------------------------------------
def _describe(key, doc):
    if key == 'expense':
        return doc.description, doc.project
    if key == 'batch':
        return doc.memo or f'مصاريف سلفة {doc.advance.advance_number}', doc.advance.project
    if key == 'bill':
        return f'{doc.supplier.name} - {doc.description}', doc.project
    if key == 'invoice':
        return f'{doc.customer.name} - {doc.description}', doc.project
    if key == 'payment':
        verb = 'استلام من' if doc.direction == 'inbound' else 'دفع إلى'
        return f'{verb} {doc.partner.name}', None
    if key == 'advance':
        return f'{doc.recipient.name} - {doc.purpose}', doc.project
    if key == 'return':
        return f'مردود سلفة {doc.advance.advance_number}', doc.advance.project
    if key == 'funding':
        return doc.memo or f'تمويل من المالك إلى {doc.account.name}', None
    return '', None


def _amount(key, doc):
    return doc.total_amount if key == 'batch' else doc.amount


def pending_count():
    """Drafts waiting to be posted (ones sent back and not yet fixed excluded)."""
    total = 0
    for source in SOURCES:
        qs = source.model.objects.filter(status='draft')
        if source.key == 'expense':
            qs = qs.filter(batch__isnull=True)
        rejected = open_rejections(source.model)
        if rejected:
            qs = qs.exclude(pk__in=list(rejected))
        total += qs.count()
    return total


def queue_rows(*, kind='', created_by=None, show='pending'):
    """
    Drafts as uniform rows for the review table.
    show: 'pending' (default), 'rejected' (sent back, not yet fixed) or 'all'.
    """
    from apps.expenses.services import duplicate_ids
    from apps.payments.services import shortfall_for

    rows = []
    for source in SOURCES:
        if kind and source.key != kind:
            continue
        qs = source.queryset()
        if created_by is not None:
            qs = qs.filter(created_by=created_by)
        docs = list(qs.order_by('date', 'pk'))
        rejected = open_rejections(source.model)
        dupes = duplicate_ids(docs) if source.key == 'expense' else set()
        for doc in docs:
            rejection = rejected.get(doc.pk)
            if show == 'pending' and rejection:
                continue
            if show == 'rejected' and not rejection:
                continue
            text, project = _describe(source.key, doc)
            rows.append({
                'key': f'{source.key}:{doc.pk}',
                'kind': source.key,
                'label': source.label,
                'number': getattr(doc, source.number_field),
                'date': doc.date,
                'text': text,
                'project': project,
                'amount': _amount(source.key, doc),
                'created_by': doc.created_by,
                'created_at': doc.created_at,
                'url': reverse(source.url_name, args=[doc.advance_id if source.key == 'return' else doc.pk]),
                'rejection': rejection,
                'duplicate': doc.pk in dupes,
                'shortfall': shortfall_for(doc),
            })
    rows.sort(key=lambda r: (r['date'], r['created_at']))
    return rows


def resolve_keys(keys):
    """['expense:12', ...] -> [(Source, document)], ignoring unknown/missing ones."""
    wanted = {}
    for key in keys:
        kind, _, pk = str(key).partition(':')
        if kind in SOURCES_BY_KEY and pk.isdigit():
            wanted.setdefault(kind, []).append(int(pk))
    out = []
    for source in SOURCES:
        pks = wanted.get(source.key)
        if not pks:
            continue
        docs = {d.pk: d for d in source.model.objects.filter(pk__in=pks)}
        out += [(source, docs[pk]) for pk in dict.fromkeys(pks) if pk in docs]
    return out


def post_many(keys, user):
    """
    Post each selected draft on its own (one failure doesn't undo the
    others). Returns (posted numbers, [(number, error)]).
    """
    from django.core.exceptions import ValidationError

    posted, failed = [], []
    for source, doc in resolve_keys(keys):
        number = getattr(doc, source.number_field)
        try:
            with transaction.atomic():
                doc.post(user=user)
                resolve_rejections(doc)
            posted.append(number)
        except (PostingError, ValidationError) as exc:
            msg = ' '.join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            failed.append((number, msg))
    return posted, failed


def reject_many(keys, user, reason):
    rejected, failed = [], []
    for source, doc in resolve_keys(keys):
        number = getattr(doc, source.number_field)
        try:
            reject(doc, user, reason)
            rejected.append(number)
        except PostingError as exc:
            failed.append((number, str(exc)))
    return rejected, failed
