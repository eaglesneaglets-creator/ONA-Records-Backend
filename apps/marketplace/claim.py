"""
Linking a professional's account to the record ONA already keeps on them (ADR-016, v0.2).

A professional proves who they are by proving the email address ONA holds on
their record: opening the verification link (or an invite / reset link, which
arrives by email too) is that proof. So when a professional's email becomes
verified, the one unlinked record with that address becomes theirs.

Never a guess: no match, or more than one, links nothing, and staff decide.
"""

from __future__ import annotations

from apps.accounts.models import Role
from core.models import AuditLog

from .models import Professional


def claim_record(user, request=None) -> Professional | None:
    """Link `user` to their record if exactly one unlinked record has their email. Idempotent."""
    if user.role != Role.PROFESSIONAL or not user.is_email_verified:
        return None
    if Professional.objects.filter(user=user).exists():
        return None
    matches = list(Professional.objects.filter(user__isnull=True, email__iexact=user.email)[:2])
    if len(matches) != 1:
        return None
    pro = matches[0]
    pro.user = user
    pro.save(update_fields=['user', 'updated_at'])
    AuditLog.record('professional.claimed', actor=user, target=pro, request=request,
                    email=user.email)
    return pro
