"""v0.2 slice 1: a professional's account gets linked to their ONA record (claim + staff invite)."""

from unittest import mock

import pytest
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient

from apps.accounts.tokens import email_verification_token
from apps.marketplace.claim import claim_record
from apps.marketplace.models import Professional
from core.models import AuditLog

pytestmark = pytest.mark.django_db

ME = '/api/v1/pro/me/'


def invite_url(pro):
    return f'/api/v1/admin/professionals/{pro.pk}/invite/'


def as_user(user=None):
    c = APIClient()
    if user is not None:
        c.force_authenticate(user)
    return c


@pytest.fixture
def boss(django_user_model):
    return django_user_model.objects.create_superuser(email='boss@x.test', password='p-Ass-1')


@pytest.fixture
def kwesi():
    return Professional.objects.create(name='Kwesi Mensah', stage_name='KweSound',
                                       email='Kwesi@Private.test')


@pytest.fixture
def sent():
    with mock.patch('apps.marketplace.views.notify_account') as notify:
        yield notify


def signup(django_user_model, email='kwesi@private.test', role='professional', verified=False):
    return django_user_model.objects.create_user(
        email=email, password='p-Ass-1', role=role,
        email_verified_at=timezone.now() if verified else None)


class TestClaim:
    def test_verifying_the_email_on_the_record_links_it(self, django_user_model, kwesi):
        user = signup(django_user_model)
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        r = APIClient().post('/api/v1/auth/verify-email/',
                             {'uid': uid, 'token': email_verification_token.make_token(user)},
                             format='json')
        assert r.status_code == 200
        kwesi.refresh_from_db()
        assert kwesi.user == user  # matched case-insensitively
        assert AuditLog.objects.filter(action='professional.claimed').count() == 1

    def test_never_links_unverified_customers_or_ambiguous_matches(self, django_user_model, kwesi):
        assert claim_record(signup(django_user_model)) is None  # not verified
        customer = signup(django_user_model, email='c@x.test', role='customer', verified=True)
        Professional.objects.create(name='Same Email', email='c@x.test')
        assert claim_record(customer) is None  # customers are never linked
        Professional.objects.create(name='Twin', email='twin@x.test')
        Professional.objects.create(name='Twin Two', email='twin@x.test')
        assert claim_record(signup(django_user_model, email='twin@x.test', verified=True)) is None
        assert not Professional.objects.filter(user__isnull=False).exists()


class TestInvite:
    def test_invite_creates_a_linked_account_and_emails_them(self, boss, kwesi, sent):
        r = as_user(boss).post(invite_url(kwesi))
        assert r.status_code == 201
        kwesi.refresh_from_db()
        assert kwesi.user.role == 'professional'
        assert not kwesi.user.has_usable_password()
        assert (kwesi.user.first_name, kwesi.user.last_name) == ('Kwesi', 'Mensah')
        sent.assert_called_once_with(kwesi.user, 'pro_invited')
        assert as_user(boss).get(f'/api/v1/admin/professionals/{kwesi.pk}/').data['account'] == 'invited'

    def test_inviting_again_resends_until_they_sign_up(self, boss, kwesi, sent):
        as_user(boss).post(invite_url(kwesi))
        assert as_user(boss).post(invite_url(kwesi)).status_code == 200
        assert sent.call_count == 2
        kwesi.refresh_from_db()
        kwesi.user.set_password('p-Ass-2')
        kwesi.user.save()
        assert as_user(boss).post(invite_url(kwesi)).status_code == 409

    def test_needs_an_email(self, boss, sent):
        pro = Professional.objects.create(name='No Email')
        assert as_user(boss).post(invite_url(pro)).status_code == 400
        sent.assert_not_called()

    def test_links_a_verified_professional_who_signed_up_first(self, boss, kwesi, sent, django_user_model):
        user = signup(django_user_model, verified=True)
        assert as_user(boss).post(invite_url(kwesi)).status_code == 200
        kwesi.refresh_from_db()
        assert kwesi.user == user
        sent.assert_not_called()

    def test_refuses_an_address_that_is_someone_elses_account(self, boss, kwesi, sent, django_user_model):
        signup(django_user_model, role='customer', verified=True)
        assert as_user(boss).post(invite_url(kwesi)).status_code == 409
        signup(django_user_model, email='unverified@x.test')
        pro = Professional.objects.create(name='Unverified', email='unverified@x.test')
        assert as_user(boss).post(invite_url(pro)).status_code == 409
        assert not Professional.objects.filter(user__isnull=False).exists()

    def test_staff_only(self, kwesi, django_user_model, sent):
        pro_user = signup(django_user_model, email='p@x.test', verified=True)
        assert as_user(pro_user).post(invite_url(kwesi)).status_code == 403


class TestMe:
    def test_reports_link_and_approval(self, boss, kwesi, django_user_model):
        user = signup(django_user_model, email='new@x.test', verified=True)
        assert as_user(user).get(ME).data == {'has_record': False, 'stage_name': '', 'submitted': False,
                                              'approved': False}
        kwesi.user = user
        kwesi.save()
        user.approve(by=boss)
        assert as_user(user).get(ME).data == {'has_record': True, 'stage_name': 'KweSound', 'submitted': False,
                                              'approved': True}

    def test_professionals_only(self, django_user_model):
        assert as_user(signup(django_user_model, role='customer')).get(ME).status_code == 403
        assert as_user().get(ME).status_code == 401
