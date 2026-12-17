"""v0.2 slice 2: a professional builds their own profile and submits it for review."""

import io
import json
from unittest import mock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient

from apps.marketplace.models import MAX_PORTFOLIO, PortfolioItem, Professional
from apps.marketplace.profile import media_url
from core import storage

pytestmark = pytest.mark.django_db

PROFILE = '/api/v1/pro/profile/'
PHOTO = '/api/v1/pro/profile/photo/'
SUBMIT = '/api/v1/pro/profile/submit/'
PORTFOLIO = '/api/v1/pro/portfolio/'
SONG = 'https://soundcloud.com/kwesound/first-light'


@pytest.fixture(autouse=True)
def bucket():
    """A fake bucket: uploads land in their context's real folder with numbered names."""
    keys = iter(range(1, 100))
    with mock.patch('apps.content.media.storage.upload',
                    side_effect=lambda f, context: {'key': f'{storage.folder_for(context)}/{next(keys)}.webp'}), \
            mock.patch('apps.marketplace.profile.storage.open_stream',
                       side_effect=lambda k: (io.BytesIO(b'RIFFwebp'), 'image/webp', 8)), \
            mock.patch('apps.marketplace.profile.storage.delete', return_value=True) as delete:
        yield {'delete': delete}


def photo() -> SimpleUploadedFile:
    out = io.BytesIO()
    Image.new('RGB', (40, 40), (200, 30, 30)).save(out, 'JPEG')
    return SimpleUploadedFile('me.jpg', out.getvalue(), content_type='image/jpeg')


def client_for(user):
    c = APIClient()
    c.force_authenticate(user)
    return c


@pytest.fixture
def pro_user(django_user_model):
    return django_user_model.objects.create_user(
        email='kwesi@private.test', password='p-Ass-1', role='professional',
        first_name='Kwesi', last_name='Mensah', email_verified_at=timezone.now())


@pytest.fixture
def kwesi(pro_user):
    return client_for(pro_user)


def complete(c):
    c.patch(PROFILE, {'stage_name': 'KweSound', 'bio': 'Session guitar, Accra.', 'skills': ['guitar']},
            format='json')
    c.post(PHOTO, {'file': photo()}, format='multipart')
    c.post(PORTFOLIO, {'kind': 'link', 'title': 'First Light', 'url': SONG}, format='json')


class TestAccess:
    def test_professionals_with_a_confirmed_email_only(self, django_user_model):
        unconfirmed = django_user_model.objects.create_user(email='u@x.test', password='p-Ass-1',
                                                            role='professional')
        assert client_for(unconfirmed).get(PROFILE).status_code == 403
        assert not Professional.objects.exists()  # no record before the claim can run
        customer = django_user_model.objects.create_user(email='c@x.test', password='p-Ass-1',
                                                         email_verified_at=timezone.now())
        assert client_for(customer).get(PROFILE).status_code == 403
        assert APIClient().get(PROFILE).status_code == 401

    def test_first_visit_starts_a_private_record(self, kwesi, pro_user):
        r = kwesi.get(PROFILE)
        assert r.status_code == 200
        pro = Professional.objects.get(user=pro_user)
        assert (pro.name, pro.email) == ('Kwesi Mensah', 'kwesi@private.test')
        assert r.data['missing'] == ['a public name', 'a photo', 'a short bio', 'at least one skill',
                                     'one portfolio item']

    def test_reuses_the_record_they_are_linked_to(self, kwesi, pro_user):
        Professional.objects.create(name='Kwesi M', stage_name='KweSound', user=pro_user)
        assert kwesi.get(PROFILE).data['stage_name'] == 'KweSound'
        assert Professional.objects.count() == 1


class TestEditing:
    def test_saves_their_fields_and_ignores_staff_only_ones(self, kwesi, pro_user):
        r = kwesi.patch(PROFILE, {
            'stage_name': 'KweSound', 'bio': 'Session guitar.', 'languages': ['English', ' Twi ', ''],
            'skills': ['guitar', 'mixing'], 'rate_type': 'hourly', 'rate_pesewas': 15000,
            'name': 'Someone Else', 'email': 'x@x.test', 'phone': '0200000000', 'notes': 'hi',
            'is_active': False,
        }, format='json')
        assert r.status_code == 200
        pro = Professional.objects.get(user=pro_user)
        assert pro.languages == ['English', 'Twi']
        assert (pro.rate_type, pro.rate_pesewas) == ('hourly', 15000)
        assert (pro.name, pro.email, pro.phone, pro.notes, pro.is_active) == (
            'Kwesi Mensah', 'kwesi@private.test', '', '', True)

    def test_rules(self, kwesi):
        assert 'rate_pesewas' in kwesi.patch(PROFILE, {'rate_type': 'hourly'}, format='json').data['error']['detail']
        assert kwesi.patch(PROFILE, {'languages': [f'L{n}' for n in range(11)]}, format='json').status_code == 400
        assert kwesi.patch(PROFILE, {'bio': 'x' * 601}, format='json').status_code == 400

    def test_new_photo_replaces_and_deletes_the_old_one(self, kwesi, bucket, pro_user):
        first = kwesi.post(PHOTO, {'file': photo()}, format='multipart')
        assert first.status_code == 200
        assert first.data['photo_url'].startswith('/api/v1/pro/media/')
        old_key = Professional.objects.get(user=pro_user).photo_key
        assert old_key.startswith(storage.folder_for('profile_photo') + '/')
        second = kwesi.post(PHOTO, {'file': photo()}, format='multipart')
        bucket['delete'].assert_called_once_with(old_key)
        assert second.data['photo_url'] != first.data['photo_url']
        not_image = SimpleUploadedFile('x.jpg', b'not a jpeg', content_type='image/jpeg')
        assert kwesi.post(PHOTO, {'file': not_image}, format='multipart').status_code == 400


class TestPortfolio:
    def test_links_from_where_music_plays_only(self, kwesi):
        assert kwesi.post(PORTFOLIO, {'kind': 'link', 'title': 'Song', 'url': SONG}, format='json').status_code == 201
        for url in ('https://evil.test/x', 'http://soundcloud.com/x', 'https://soundcloud.com.evil.test/x'):
            assert kwesi.post(PORTFOLIO, {'kind': 'link', 'title': 'x', 'url': url}, format='json').status_code == 400
        assert kwesi.post(PORTFOLIO, {'kind': 'link', 'title': 'Clip', 'url': 'https://www.youtube.com/watch?v=1'},
                          format='json').status_code == 201

    def test_photos_upload_and_twelve_at_most(self, kwesi):
        r = kwesi.post(PORTFOLIO, {'kind': 'image', 'title': 'Live at +233', 'file': photo()}, format='multipart')
        assert r.status_code == 201
        assert r.data['portfolio'][0]['image_url'].startswith('/api/v1/pro/media/')
        for n in range(MAX_PORTFOLIO - 1):
            kwesi.post(PORTFOLIO, {'kind': 'link', 'title': f'S{n}', 'url': SONG}, format='json')
        r = kwesi.post(PORTFOLIO, {'kind': 'link', 'title': 'one more', 'url': SONG}, format='json')
        assert r.status_code == 400
        assert PortfolioItem.objects.count() == MAX_PORTFOLIO

    def test_remove_own_pieces_only(self, kwesi, bucket, django_user_model):
        r = kwesi.post(PORTFOLIO, {'kind': 'image', 'title': 'Live', 'file': photo()}, format='multipart')
        item_id = r.data['portfolio'][0]['id']
        other = django_user_model.objects.create_user(email='o@x.test', password='p-Ass-1', role='professional',
                                                      email_verified_at=timezone.now())
        assert client_for(other).delete(f'{PORTFOLIO}{item_id}/').status_code == 404
        assert kwesi.delete(f'{PORTFOLIO}{item_id}/').data['portfolio'] == []
        bucket['delete'].assert_called_once()


class TestSubmit:
    def test_needs_everything_then_records_once(self, kwesi, pro_user):
        r = kwesi.post(SUBMIT)
        assert r.status_code == 400
        assert 'a photo' in r.data['detail']
        complete(kwesi)
        first = kwesi.post(SUBMIT)
        assert first.status_code == 200 and first.data['submitted_at']
        assert kwesi.post(SUBMIT).data['submitted_at'] == first.data['submitted_at']
        assert kwesi.get('/api/v1/pro/me/').data['submitted'] is True

    def test_already_approved(self, kwesi, pro_user, django_user_model):
        complete(kwesi)
        pro_user.approve(by=django_user_model.objects.create_superuser(email='b@x.test', password='p-Ass-1'))
        assert kwesi.post(SUBMIT).status_code == 409


class TestPreview:
    def test_never_shows_the_real_name_or_contact_details(self, kwesi, pro_user):
        complete(kwesi)
        pro = Professional.objects.get(user=pro_user)
        pro.phone, pro.notes = '0244123456', 'Owes us a call back'
        pro.save()
        preview = kwesi.get(PROFILE).data['preview']
        assert set(preview) == {'display_name', 'photo_url', 'bio', 'languages', 'skills', 'rate_display',
                                'portfolio'}
        text = json.dumps(preview)
        for private in ('Kwesi Mensah', 'kwesi@private.test', '0244123456', 'Owes us a call back'):
            assert private not in text
        assert preview['display_name'] == 'KweSound'


class TestMedia:
    def test_streams_a_signed_photo_and_nothing_else(self, kwesi):
        url = kwesi.post(PHOTO, {'file': photo()}, format='multipart').data['photo_url']
        r = APIClient().get(url)  # an <img> carries no login
        assert r.status_code == 200 and r['Content-Type'] == 'image/webp'
        assert APIClient().get(url[:-3] + 'xx/').status_code == 404  # tampered
        kyc = media_url(storage.folder_for('misc') + '/passport.jpg')  # signed, but not a pro photo
        assert APIClient().get(kyc).status_code == 404
        with mock.patch('django.core.signing.time.time', return_value=10**10):
            assert APIClient().get(url).status_code == 404  # expired
