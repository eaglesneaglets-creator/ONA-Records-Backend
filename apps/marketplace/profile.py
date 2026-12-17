"""
/api/v1/pro/profile/ — a professional builds their own profile (v0.2 slice 2).

They edit only what customers will one day see: stage name, bio, languages,
photo, skills, rate and portfolio. name, phone, email, notes and is_active
stay staff-only. Every response is the whole profile, including `preview`:
exactly what a customer will see once ONA approves them, built by
ProfilePublicSerializer, which never carries the real name or contact details
(PRODUCT.md constraint 1; a test asserts it).

Only a professional with a confirmed email gets a record here. Confirming the
email is what links them to a record ONA already holds (claim.py); creating a
fresh record before that would leave the old one unclaimable.
"""

from urllib.parse import urlparse

from django.core import signing
from django.http import FileResponse, Http404
from django.urls import reverse
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.content.media import process_upload
from core import storage
from core.models import AuditLog
from core.permissions.roles import IsProfessional

from .models import MAX_LANGUAGES, MAX_PORTFOLIO, PortfolioItem, Professional
from .serializers import SkillsAndRateMixin

# Where audio and video may be linked from: places the work already plays.
LINK_HOSTS = ('youtube.com', 'youtu.be', 'soundcloud.com', 'audiomack.com', 'instagram.com')

# Photos are not public in v0.2, and the site's CSP only lets images load from
# the API's origin, not the bucket. So the API streams them, behind a signed
# token that expires: a link to one photo, never a way to fetch other keys.
MEDIA_SALT = 'marketplace.pro-media'
MEDIA_MAX_AGE = 12 * 3600
MEDIA_CONTEXTS = ('profile_photo', 'portfolio_image')


def media_url(key: str) -> str:
    """API path of a professional's photo ('' with none). Built per response, never stored."""
    return reverse('pro-media', args=[signing.dumps(key, salt=MEDIA_SALT)]) if key else ''


def missing(pro: Professional) -> list[str]:
    """What still stands between this profile and "Submit for review", in the order of the page."""
    gaps = [
        (not pro.stage_name.strip(), 'a public name'),
        (not pro.photo_key, 'a photo'),
        (not pro.bio.strip(), 'a short bio'),
        (not pro.skills, 'at least one skill'),
        (not pro.portfolio.exists(), 'one portfolio item'),
    ]
    return [label for gap, label in gaps if gap]


class PortfolioItemSerializer(serializers.ModelSerializer):
    image_url = serializers.SerializerMethodField()

    class Meta:
        model = PortfolioItem
        fields = ('id', 'kind', 'title', 'url', 'image_url')

    def get_image_url(self, obj) -> str:
        return media_url(obj.image_key)


class ProfilePublicSerializer(serializers.ModelSerializer):
    """What a CUSTOMER will see. Nothing to identify or contact them by beyond their own choices."""

    display_name = serializers.CharField(source='public_name')
    photo_url = serializers.SerializerMethodField()
    rate_display = serializers.CharField()
    portfolio = PortfolioItemSerializer(many=True)

    class Meta:
        model = Professional
        fields = ('display_name', 'photo_url', 'bio', 'languages', 'skills', 'rate_display', 'portfolio')
        read_only_fields = fields

    def get_photo_url(self, obj) -> str:
        return media_url(obj.photo_key)


class ProfileSerializer(SkillsAndRateMixin, serializers.ModelSerializer):
    """The fields a professional may write. Anything else in the request is ignored."""

    class Meta:
        model = Professional
        fields = ('stage_name', 'bio', 'languages', 'skills', 'rate_type', 'rate_pesewas')

    def validate_languages(self, value):
        if not isinstance(value, list) or not all(isinstance(s, str) for s in value):
            raise serializers.ValidationError('Languages must be a list of words.')
        cleaned = [s.strip()[:40] for s in value if s.strip()]
        if len(cleaned) > MAX_LANGUAGES:
            raise serializers.ValidationError(f'At most {MAX_LANGUAGES} languages.')
        return cleaned


class PortfolioInputSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=PortfolioItem.Kind.choices)
    title = serializers.CharField(max_length=120)
    url = serializers.URLField(required=False, allow_blank=True)

    def validate(self, attrs):
        if attrs['kind'] == PortfolioItem.Kind.LINK:
            parsed = urlparse(attrs.get('url') or '')
            host = (parsed.hostname or '').lower()
            if parsed.scheme != 'https' or not any(host == h or host.endswith('.' + h) for h in LINK_HOSTS):
                raise serializers.ValidationError(
                    {'url': 'Paste a link from YouTube, SoundCloud, Audiomack or Instagram.'})
        else:
            attrs['url'] = ''
        return attrs


def own_record(user) -> Professional:
    """The signed-in professional's record, created on first visit once their email is confirmed."""
    pro = Professional.objects.filter(user=user).first()
    if pro is not None:
        return pro
    if not user.is_email_verified:
        raise PermissionDenied('Confirm your email address first. The link is in the email we sent you.')
    pro = Professional.objects.create(user=user, name=user.full_name or user.email, email=user.email)
    AuditLog.record('professional.self_created', actor=user, target=pro, email=user.email)
    return pro


def payload(pro: Professional, user) -> dict:
    return {
        **ProfileSerializer(pro).data,
        'photo_url': media_url(pro.photo_key),
        'portfolio': PortfolioItemSerializer(pro.portfolio.all(), many=True).data,
        'max_portfolio': MAX_PORTFOLIO,
        'missing': missing(pro),
        'submitted_at': pro.submitted_at,
        'review_note': pro.review_note,
        'approved': bool(user and user.is_approved),
        'preview': ProfilePublicSerializer(pro).data,
    }


class ProBase(APIView):
    permission_classes = [IsAuthenticated, IsProfessional]

    def done(self, request, pro, code=status.HTTP_200_OK):
        return Response(payload(pro, request.user), status=code)


class ProfileView(ProBase):
    """GET the profile; PATCH any of stage_name, bio, languages, skills, rate_type, rate_pesewas."""

    def get(self, request):
        return self.done(request, own_record(request.user))

    def patch(self, request):
        pro = own_record(request.user)
        serializer = ProfileSerializer(pro, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        AuditLog.record('professional.profile_updated', actor=request.user, target=pro,
                        request=request, fields=sorted(serializer.validated_data))
        return self.done(request, pro)


class ProfilePhotoView(ProBase):
    """POST a multipart `file` to set the photo (re-encoded to WebP, metadata stripped); DELETE removes it."""

    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        pro = own_record(request.user)
        stored = process_upload(request.FILES.get('file'), context='profile_photo')
        old, pro.photo_key = pro.photo_key, stored['key']
        pro.save(update_fields=['photo_key', 'updated_at'])
        if old:
            storage.delete(old)  # a failed delete leaves an orphan, not a broken profile
        AuditLog.record('professional.photo_updated', actor=request.user, target=pro, request=request)
        return self.done(request, pro)

    def delete(self, request):
        pro = own_record(request.user)
        if pro.photo_key:
            storage.delete(pro.photo_key)
            pro.photo_key = ''
            pro.save(update_fields=['photo_key', 'updated_at'])
        return self.done(request, pro)


class PortfolioView(ProBase):
    """POST {kind: 'link', title, url} as JSON, or {kind: 'image', title, file} as multipart."""

    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def post(self, request):
        pro = own_record(request.user)
        if pro.portfolio.count() >= MAX_PORTFOLIO:
            return Response({'detail': f'You can show up to {MAX_PORTFOLIO} pieces. Remove one first.'},
                            status=status.HTTP_400_BAD_REQUEST)
        data = PortfolioInputSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        item = PortfolioItem(professional=pro, **data.validated_data)
        if item.kind == PortfolioItem.Kind.IMAGE:
            item.image_key = process_upload(request.FILES.get('file'), context='portfolio_image')['key']
        item.save()
        AuditLog.record('professional.portfolio_added', actor=request.user, target=pro,
                        request=request, kind=item.kind)
        return self.done(request, pro, status.HTTP_201_CREATED)


class PortfolioItemView(ProBase):
    def delete(self, request, pk):
        pro = own_record(request.user)
        item = pro.portfolio.filter(pk=pk).first()
        if item is None:
            return Response({'detail': 'That piece is already gone.'}, status=status.HTTP_404_NOT_FOUND)
        key = item.image_key
        item.delete()
        if key:
            storage.delete(key)
        return self.done(request, pro)


class SubmitView(ProBase):
    """POST: send the profile to ONA for review. Needs everything `missing` lists."""

    def post(self, request):
        pro = own_record(request.user)
        if request.user.is_approved:
            return Response({'detail': 'ONA has already approved you. Your changes show straight away.'},
                            status=status.HTTP_409_CONFLICT)
        gaps = missing(pro)
        if gaps:
            return Response({'detail': 'Add ' + ', '.join(gaps) + ' first.'},
                            status=status.HTTP_400_BAD_REQUEST)
        if pro.submitted_at is None:
            pro.submitted_at, pro.review_note = timezone.now(), ''
            pro.save(update_fields=['submitted_at', 'review_note', 'updated_at'])
            AuditLog.record('professional.submitted', actor=request.user, target=pro, request=request)
        return self.done(request, pro)


class ProMediaView(APIView):
    """GET /api/v1/pro/media/<token>/: the bytes of one professional photo, while its token is fresh."""

    permission_classes = [AllowAny]
    authentication_classes = []  # an <img> sends no token; the signed path is the permission

    def get(self, request, token):
        try:
            key = signing.loads(token, salt=MEDIA_SALT, max_age=MEDIA_MAX_AGE)
        except signing.BadSignature:  # includes expired
            raise Http404 from None
        if not any(key.startswith(storage.folder_for(c) + '/') for c in MEDIA_CONTEXTS):
            raise Http404
        stream = storage.open_stream(key)
        if stream is None:
            raise Http404
        body, content_type, length = stream
        response = FileResponse(body, content_type=content_type)
        if length:
            response['Content-Length'] = str(length)
        response['Cache-Control'] = f'private, max-age={MEDIA_MAX_AGE}'
        response['Content-Disposition'] = 'inline'
        return response
