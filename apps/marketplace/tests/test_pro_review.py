"""v0.2 slice 3: ONA reviews a submitted profile, marks an ID seen, and merges a duplicate record."""

from unittest import mock

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.marketplace.models import Job, PortfolioItem, Professional
from apps.notifications import messages
from apps.notifications.models import Kind
from core.models import AuditLog

pytestmark = pytest.mark.django_db

ADMIN = '/api/v1/admin/professionals/'


def url(pro, action=''):
    return f'{ADMIN}{pro.pk}/{action + "/" if action else ""}'


def as_user(user):
    c = APIClient()
    c.force_authenticate(user)
    return c


@pytest.fixture
def boss(django_user_model):
    return django_user_model.objects.create_superuser(email='boss@x.test', password='p-Ass-1',
                                                      first_name='Ama', last_name='Boss')


@pytest.fixture
def staff(boss):
    return as_user(boss)


@pytest.fixture
def sent():
    with mock.patch('apps.marketplace.review.notify_account') as notify:
        yield notify


@pytest.fixture
def pro_user(django_user_model):
    return django_user_model.objects.create_user(
        email='kwesi@private.test', password='p-Ass-1', role='professional',
        first_name='Kwesi', last_name='Mensah', email_verified_at=timezone.now())


@pytest.fixture
def waiting(pro_user):
    """A self-made record, filled in and sent for review."""
    pro = Professional.objects.create(user=pro_user, name='Kwesi Mensah', email=pro_user.email,
                                      stage_name='KweSound', bio='Session guitar.', skills=['guitar'],
                                      photo_key='ona/pro/photos/1.webp', submitted_at=timezone.now())
    PortfolioItem.objects.create(professional=pro, kind='link', title='First Light',
                                 url='https://soundcloud.com/k/first-light')
    return pro


class TestQueue:
    def test_waiting_filter_lists_only_submitted_unapproved(self, staff, waiting, django_user_model):
        Professional.objects.create(name='No login yet')
        data = staff.get(ADMIN, {'review': 'waiting'}).json()
        rows = data['results'] if isinstance(data, dict) else data
        assert [r['id'] for r in rows] == [str(waiting.pk)]
        assert rows[0]['review'] == 'waiting'

    def test_staff_see_the_profile_as_built(self, staff, waiting):
        body = staff.get(url(waiting, 'profile')).json()
        assert body['preview']['display_name'] == 'KweSound'
        assert body['missing'] == []

    def test_professionals_cannot_review_themselves(self, waiting, pro_user):
        assert as_user(pro_user).post(url(waiting, 'approve')).status_code == 403
        pro_user.refresh_from_db()
        assert pro_user.approved_at is None


class TestApprove:
    def test_approve_records_who_and_when_and_emails(self, staff, boss, waiting, pro_user, sent):
        r = staff.post(url(waiting, 'approve'))
        assert r.status_code == 200 and r.json()['review'] == 'approved'
        pro_user.refresh_from_db()
        assert pro_user.approved_at and pro_user.approved_by == boss
        sent.assert_called_once_with(pro_user, Kind.PRO_APPROVED)
        assert AuditLog.objects.filter(action='professional.approved').exists()
        # The pro's own page now says approved.
        assert as_user(pro_user).get('/api/v1/pro/profile/').json()['approved'] is True

    def test_only_a_submitted_profile(self, staff, waiting, sent):
        waiting.submitted_at = None
        waiting.save()
        assert staff.post(url(waiting, 'approve')).status_code == 400
        assert staff.post(url(Professional.objects.create(name='Staff only'), 'approve')).status_code == 400
        sent.assert_not_called()

    def test_twice_is_a_conflict(self, staff, waiting, sent):
        staff.post(url(waiting, 'approve'))
        assert staff.post(url(waiting, 'approve')).status_code == 409


class TestNotYet:
    def test_needs_a_note(self, staff, waiting, sent):
        assert staff.post(url(waiting, 'not-yet'), {'note': '  '}, format='json').status_code == 400
        assert staff.post(url(waiting, 'not-yet'), {'note': 'x' * 501}, format='json').status_code == 400
        sent.assert_not_called()

    def test_sends_it_back_with_the_note(self, staff, waiting, pro_user, sent):
        r = staff.post(url(waiting, 'not-yet'), {'note': ' Use a clearer photo. '}, format='json')
        assert r.status_code == 200 and r.json()['review'] == 'not_yet'
        waiting.refresh_from_db()
        assert waiting.submitted_at is None and waiting.review_note == 'Use a clearer photo.'
        sent.assert_called_once_with(pro_user, Kind.PRO_NOT_YET)
        # They see the note, can send it again, and sending clears it.
        pro = as_user(pro_user)
        assert pro.get('/api/v1/pro/profile/').json()['review_note'] == 'Use a clearer photo.'
        assert pro.post('/api/v1/pro/profile/submit/').json()['review_note'] == ''

    def test_email_carries_the_note_escaped_in_html(self, pro_user):
        email = messages.pro_not_yet(pro_user, 'Photo <b>blurry</b>', 'https://x.test/pro/profile')
        assert 'Photo <b>blurry</b>' in email.text
        assert 'Photo &lt;b&gt;blurry&lt;/b&gt;' in email.html


class TestIdSeen:
    def test_tick_and_untick(self, staff, boss, waiting):
        body = staff.post(url(waiting, 'id-seen')).json()
        assert body['id_seen_at'] and body['id_seen_by'] == 'Ama Boss'
        body = staff.delete(url(waiting, 'id-seen')).json()
        assert body['id_seen_at'] is None and body['id_seen_by'] == ''
        assert AuditLog.objects.filter(action='professional.id_seen').count() == 1

    def test_not_needed_to_approve(self, staff, waiting, sent):
        assert staff.post(url(waiting, 'approve')).status_code == 200


class TestMerge:
    @pytest.fixture
    def ona_record(self):
        return Professional.objects.create(name='Kwesi Mensah (ONA)', phone='+233200000000',
                                           notes='Reliable. Plays Sundays.', stage_name='Kwesi M')

    def test_moves_login_profile_and_history(self, staff, waiting, ona_record, pro_user, django_user_model):
        customer = django_user_model.objects.create_user(email='c@x.test', password='p-Ass-1')
        Job.objects.create(customer=customer, professional=waiting, title='Mix')
        r = staff.post(url(waiting, 'merge'), {'into': str(ona_record.pk)}, format='json')
        assert r.status_code == 200, r.json()
        assert r.json()['id'] == str(ona_record.pk) and r.json()['account'] == 'active'

        ona_record.refresh_from_db()
        assert ona_record.user == pro_user
        assert ona_record.name == 'Kwesi Mensah (ONA)'            # staff name kept
        assert ona_record.stage_name == 'Kwesi M'                 # staff value not overwritten
        assert ona_record.notes == 'Reliable. Plays Sundays.'
        assert ona_record.bio == 'Session guitar.'                # filled from theirs
        assert ona_record.photo_key == 'ona/pro/photos/1.webp'
        assert ona_record.submitted_at is not None
        assert ona_record.portfolio.count() == 1
        assert Job.objects.get().professional == ona_record
        assert not Professional.objects.filter(pk=waiting.pk).exists()  # soft-deleted
        assert AuditLog.objects.filter(action='professional.merged').exists()
        # Their own page now reads from the ONA record.
        assert as_user(pro_user).get('/api/v1/pro/profile/').json()['stage_name'] == 'Kwesi M'

    def test_refuses_a_record_that_has_a_login(self, staff, waiting, django_user_model):
        other = Professional.objects.create(name='Other', user=django_user_model.objects.create_user(
            email='o@x.test', password='p-Ass-1', role='professional'))
        assert staff.post(url(waiting, 'merge'), {'into': str(other.pk)}, format='json').status_code == 409
        assert staff.post(url(waiting, 'merge'), {'into': 'nope'}, format='json').status_code == 400
        assert staff.post(url(waiting, 'merge'), {'into': str(waiting.pk)}, format='json').status_code == 400

    def test_unlinked_filter_lists_merge_targets(self, staff, waiting, ona_record):
        data = staff.get(ADMIN, {'unlinked': '1'}).json()
        rows = data['results'] if isinstance(data, dict) else data
        assert [r['id'] for r in rows] == [str(ona_record.pk)]
