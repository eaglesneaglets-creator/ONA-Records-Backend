"""
ONA's review of a professional's profile (v0.2 slice 3), and the merge that
fixes a duplicate record.

Approval lives on the account (User.approved_at / approved_by, set here and
nowhere else); the record carries the "Not yet" note and the optional
"ID seen at studio" mark. Views in views.py turn ReviewError into a 4xx.
"""

from django.db import transaction
from django.utils import timezone

from apps.notifications.dispatch import notify_account
from apps.notifications.models import Kind
from apps.studio.models import StudioBooking
from core import storage
from core.models import AuditLog

from .models import Job, PortfolioItem, Professional

NOTE_MAX = 500


class ReviewError(Exception):
    def __init__(self, detail: str, code: int = 400):
        super().__init__(detail)
        self.detail, self.code = detail, code


def review_state(pro: Professional) -> str | None:
    """None: no login. Else draft | waiting | not_yet | approved, as staff see it."""
    if pro.user_id is None:
        return None
    if pro.user.approved_at:
        return 'approved'
    if pro.submitted_at:
        return 'waiting'
    return 'not_yet' if pro.review_note else 'draft'


def _waiting(pro: Professional) -> None:
    state = review_state(pro)
    if state is None:
        raise ReviewError('No one has signed in to this record yet.')
    if state == 'approved':
        raise ReviewError('Already approved.', 409)
    if state != 'waiting':
        raise ReviewError('They have not sent their profile for review.')


def approve(pro: Professional, by, request=None) -> None:
    _waiting(pro)
    user = pro.user
    with transaction.atomic():
        user.approved_at, user.approved_by = timezone.now(), by
        user.save(update_fields=['approved_at', 'approved_by'])
        pro.review_note = ''
        pro.save(update_fields=['review_note', 'updated_at'])
        AuditLog.record('professional.approved', actor=by, target=pro, request=request)
    notify_account(user, Kind.PRO_APPROVED)


def not_yet(pro: Professional, note: str, by, request=None) -> None:
    note = (note or '').strip()
    if not note:
        raise ReviewError('Say what they need to change. They see this note.')
    if len(note) > NOTE_MAX:
        raise ReviewError(f'Keep the note under {NOTE_MAX} characters.')
    _waiting(pro)
    with transaction.atomic():
        pro.submitted_at, pro.review_note = None, note
        pro.save(update_fields=['submitted_at', 'review_note', 'updated_at'])
        AuditLog.record('professional.not_yet', actor=by, target=pro, request=request, note=note)
    notify_account(pro.user, Kind.PRO_NOT_YET)


def set_id_seen(pro: Professional, seen: bool, by, request=None) -> None:
    if seen == (pro.id_seen_at is not None):
        return
    pro.id_seen_at, pro.id_seen_by = (timezone.now(), by) if seen else (None, None)
    pro.save(update_fields=['id_seen_at', 'id_seen_by', 'updated_at'])
    AuditLog.record('professional.id_seen' if seen else 'professional.id_seen_cleared',
                    actor=by, target=pro, request=request)


# Profile fields a professional writes. On merge each moves across only where
# the ONA record has none, so nothing staff entered is overwritten.
_PROFILE_FIELDS = ('stage_name', 'bio', 'languages', 'skills', 'photo_key', 'email', 'phone')


def merge(duplicate: Professional, into: Professional, by, request=None) -> None:
    """
    Move a professional's login, profile and history from the record they made
    themselves (`duplicate`) onto the one ONA made for them (`into`), then remove
    the duplicate. Staff notes and the staff name of `into` are kept.
    """
    if duplicate.pk == into.pk:
        raise ReviewError('Pick a different record.')
    if duplicate.user_id is None:
        raise ReviewError('This record has no login to move.')
    if into.user_id is not None:
        raise ReviewError('That record already has its own login.', 409)

    orphan_photo = ''
    with transaction.atomic():
        # Lock both, in a fixed order, so two staff merging at once cannot interleave.
        locked = {p.pk: p for p in Professional.objects.select_for_update()
                  .filter(pk__in=[duplicate.pk, into.pk]).order_by('pk')}
        duplicate, into = locked[duplicate.pk], locked[into.pk]
        if into.user_id is not None:
            raise ReviewError('That record already has its own login.', 409)
        user = duplicate.user

        moved = []
        for field in _PROFILE_FIELDS:
            if getattr(duplicate, field) and not getattr(into, field):
                setattr(into, field, getattr(duplicate, field))
                moved.append(field)
        if duplicate.photo_key and 'photo_key' not in moved:
            orphan_photo = duplicate.photo_key
        if into.rate_type == 'negotiable' and duplicate.rate_type != 'negotiable':
            into.rate_type, into.rate_pesewas = duplicate.rate_type, duplicate.rate_pesewas
            moved.append('rate')
        if duplicate.notes:
            into.notes = '\n\n'.join(filter(None, [into.notes, duplicate.notes]))
        into.submitted_at = into.submitted_at or duplicate.submitted_at
        into.review_note = into.review_note or duplicate.review_note
        if duplicate.id_seen_at and not into.id_seen_at:
            into.id_seen_at, into.id_seen_by_id = duplicate.id_seen_at, duplicate.id_seen_by_id

        portfolio = PortfolioItem.objects.filter(professional=duplicate).update(professional=into)
        jobs = Job.objects.filter(professional=duplicate).update(professional=into)
        # all_objects: a cancelled (soft-deleted) booking must follow them too.
        bookings = StudioBooking.all_objects.filter(assigned_professional=duplicate).update(
            assigned_professional=into)

        # One-to-one: free the login before giving it to the other record.
        duplicate.user = None
        duplicate.save(update_fields=['user', 'updated_at'])
        duplicate.soft_delete(by=by)
        into.user = user
        into.save()
        AuditLog.record('professional.merged', actor=by, target=into, request=request,
                        merged_from=str(duplicate.pk), email=user.email, moved=moved,
                        portfolio=portfolio, jobs=jobs, bookings=bookings)
    if orphan_photo:
        transaction.on_commit(lambda: storage.delete(orphan_photo))
