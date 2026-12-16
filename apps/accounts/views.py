"""
Authentication endpoints.

Tokens are issued by simplejwt. Email verification and password reset use
Django's built-in token generator rather than a bespoke one — it is already
tied to the user's password hash and last_login, so a token stops working the
moment the password changes.
"""

import contextlib
import logging

from django.conf import settings
from django.contrib.auth import get_user_model

from apps.marketplace.claim import claim_record
from apps.notifications.dispatch import notify_account
from apps.notifications.models import Kind

from .cookies import clear_refresh_cookie, set_refresh_cookie, verify_cookie_origin
from .tokens import email_verification_token
from django.utils.encoding import force_str
from django.utils.http import urlsafe_base64_decode
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, ScopedRateThrottle
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenRefreshView

from core import lockout
from core.models import AuditLog

from .serializers import (
    ChangePasswordSerializer,
    EmptySerializer,
    LoginSerializer,
    LogoutSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    RegisterSerializer,
    UserSerializer,
    VerifyEmailSerializer,
)

logger = logging.getLogger(__name__)
User = get_user_model()


def _tokens_for(user) -> dict:
    """
    Issue a token pair carrying the claims the frontend routes on.

    Without `role` in the token the frontend has to call /me before it knows
    which portal to render, on every page load — a round-trip that shows the
    user a flash of the wrong shell first.

    These claims are a routing hint, not an authorisation decision. They are
    a snapshot from issue time: a professional approved thirty seconds after
    signing in still carries `is_approved: false` until the token refreshes.
    The server therefore never trusts them — permission classes read the
    database. Anything that must be current must not be read from here.
    """
    refresh = RefreshToken.for_user(user)
    refresh['role'] = user.role
    refresh['is_email_verified'] = user.is_email_verified
    refresh['is_approved'] = user.is_approved

    access = refresh.access_token
    access['role'] = user.role
    access['is_email_verified'] = user.is_email_verified
    access['is_approved'] = user.is_approved

    return {'refresh': str(refresh), 'access': str(access)}


def _send_verification_email(user) -> None:
    """
    Queue the verification email (apps/notifications).

    Never fails registration: the account exists, and the user can request
    a new link. The link is built in the worker from the user id, so the
    token never sits in the broker.
    """
    notify_account(user, Kind.VERIFY_EMAIL)


class RegisterView(GenericAPIView):
    serializer_class = RegisterSerializer
    permission_classes = [AllowAny]
    throttle_classes = [AnonRateThrottle]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()

        _send_verification_email(user)

        # Tokens are issued immediately. The account works before the email
        # is confirmed — verification gates the things that matter (booking,
        # payouts), not the ability to look around. Blocking everything until
        # an email arrives is how people abandon a signup.
        tokens = _tokens_for(user)
        body_tokens = {'access': tokens['access']} if request.headers.get('X-Requested-With') == 'fetch' else tokens
        response = Response(
            {'user': UserSerializer(user, context={'request': request}).data,
             'tokens': body_tokens},
            status=status.HTTP_201_CREATED,
        )
        set_refresh_cookie(response, tokens['refresh'])
        return response


class LoginView(GenericAPIView):
    serializer_class = LoginSerializer
    permission_classes = [AllowAny]
    throttle_classes = [AnonRateThrottle]

    def post(self, request):
        # Per-account lockout (core/lockout.py): the anon throttle limits one
        # IP; this stops a password being guessed from many.
        email = str(request.data.get('email', ''))
        if lockout.is_locked(email):
            return Response({'detail': lockout.LOCKED_MESSAGE},
                            status=status.HTTP_429_TOO_MANY_REQUESTS)
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            if 'email' not in serializer.errors and 'password' not in serializer.errors:
                lockout.record_failure(email, request=request)  # wrong credentials, not a typo'd form
            serializer.is_valid(raise_exception=True)
        user = serializer.validated_data['user']
        lockout.clear(email)

        user.last_login = timezone.now()
        user.save(update_fields=['last_login'])

        tokens = _tokens_for(user)
        body_tokens = {'access': tokens['access']} if request.headers.get('X-Requested-With') == 'fetch' else tokens
        response = Response({
            'user': UserSerializer(user, context={'request': request}).data,
            'tokens': body_tokens,
        })
        set_refresh_cookie(response, tokens['refresh'])
        return response


class RefreshView(TokenRefreshView):
    """
    Exchange a refresh token (from JSON body or httpOnly cookie) for a fresh
    access token and rotate the refresh token.
    """

    def post(self, request, *args, **kwargs):
        body_refresh = request.data.get('refresh') if isinstance(request.data, dict) else None
        cookie_refresh = request.COOKIES.get(settings.REFRESH_COOKIE_NAME)
        from_cookie = not body_refresh and bool(cookie_refresh)
        if from_cookie:
            verify_cookie_origin(request)
            data_in = {'refresh': cookie_refresh}
        else:
            data_in = request.data

        serializer = self.get_serializer(data=data_in)
        try:
            serializer.is_valid(raise_exception=True)
        except TokenError as exc:
            raise InvalidToken(exc.args[0]) from exc

        data = dict(serializer.validated_data)
        new_refresh = data.get('refresh')
        if from_cookie or request.headers.get('X-Requested-With') == 'fetch':
            data.pop('refresh', None)

        response = Response(data, status=status.HTTP_200_OK)
        if new_refresh:
            set_refresh_cookie(response, new_refresh)
        return response


class LogoutView(GenericAPIView):
    serializer_class = LogoutSerializer
    permission_classes = [IsAuthenticated]

    def post(self, request):
        """
        Blacklist the refresh token and clear the httpOnly refresh cookie.

        The access token stays valid until it expires (30 minutes) — that is
        inherent to stateless JWT.
        """
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        body_token = serializer.validated_data.get('refresh') or ''
        cookie_token = request.COOKIES.get(settings.REFRESH_COOKIE_NAME) or ''
        token = body_token or cookie_token
        if not body_token and cookie_token:
            verify_cookie_origin(request)
        if token:
            from .refresh_grace import forget
            forget(token)  # the D8 reuse grace ends with the session
            # An invalid or already-blacklisted token is not an error worth
            # surfacing: the caller wanted to be logged out, and they are.
            with contextlib.suppress(Exception):
                RefreshToken(token).blacklist()
        response = Response(status=status.HTTP_205_RESET_CONTENT)
        clear_refresh_cookie(response)
        return response


class MeView(GenericAPIView):
    serializer_class = UserSerializer
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(self.get_serializer(request.user).data)

    def patch(self, request):
        serializer = self.get_serializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class ChangePasswordView(GenericAPIView):
    """
    POST /api/v1/auth/password/ — change the password while signed in.

    Tokens carry a hash of the password (SIMPLE_JWT CHECK_REVOKE_TOKEN), so
    the change itself ends every existing session, on every device. This one
    carries on with the fresh pair returned here.
    """

    serializer_class = ChangePasswordSerializer
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'account'

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = request.user
        user.set_password(serializer.validated_data['new_password'])
        user.save(update_fields=['password'])
        lockout.clear(user.email)
        AuditLog.record(AuditLog.Action.PASSWORD_CHANGED, actor=user, target=user, request=request)
        return Response({'detail': 'Password changed. Other devices have been signed out.',
                         'tokens': _tokens_for(user)})


class VerifyEmailView(GenericAPIView):
    serializer_class = VerifyEmailSerializer
    permission_classes = [AllowAny]
    throttle_classes = [AnonRateThrottle]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        uid = serializer.validated_data['uid']
        token = serializer.validated_data['token']

        try:
            pk = force_str(urlsafe_base64_decode(uid))
            user = User.objects.get(pk=pk)
        except Exception:
            return Response({'detail': 'This verification link is not valid.'},
                            status=status.HTTP_400_BAD_REQUEST)

        if not email_verification_token.check_token(user, token):
            return Response(
                {'detail': 'This verification link has expired or has already been used. '
                           'Request a new one.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not user.is_email_verified:
            user.email_verified_at = timezone.now()
            user.save(update_fields=['email_verified_at'])
        claim_record(user, request)

        return Response({'detail': 'Email address confirmed.'})


class ResendVerificationView(GenericAPIView):
    serializer_class = EmptySerializer
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if request.user.is_email_verified:
            return Response({'detail': 'This email address is already confirmed.'})
        _send_verification_email(request.user)
        return Response({'detail': 'A new confirmation email is on its way.'})


class PasswordResetRequestView(GenericAPIView):
    serializer_class = PasswordResetRequestSerializer
    permission_classes = [AllowAny]
    throttle_classes = [AnonRateThrottle]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data['email'].lower().strip()

        user = User.objects.filter(email__iexact=email, is_active=True).first()
        if user:
            # Off the request thread: answering only after an SMTP round trip
            # for real accounts made response time reveal which addresses
            # are registered.
            notify_account(user, Kind.PASSWORD_RESET)

        # Identical response whether or not the account exists. Otherwise this
        # endpoint becomes a way to check which addresses are registered.
        return Response({
            'detail': 'If an account exists for that address, a reset link has been sent.'
        })


class PasswordResetConfirmView(GenericAPIView):
    serializer_class = PasswordResetConfirmSerializer
    permission_classes = [AllowAny]
    throttle_classes = [AnonRateThrottle]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        user = data['user']
        user.set_password(data['password'])
        fields = ['password']
        # The link arrived by email, so using it proves the address — this
        # is how a customer ONA set up at the desk confirms theirs (Task 15).
        if not user.is_email_verified:
            user.email_verified_at = timezone.now()
            fields.append('email_verified_at')
        user.save(update_fields=fields)
        claim_record(user, request)
        # The lock message says "or reset your password" — so a reset must
        # actually let them in (QA F4).
        lockout.clear(user.email)

        # Changing the password invalidates the token that was just used,
        # because Django's generator hashes the password into it. That is why
        # a reset link is single-use without any extra bookkeeping.
        return Response({'detail': 'Password updated. You can sign in now.'})


class JourneyView(GenericAPIView):
    """
    GET  /auth/journey/   the customer's "Get started" guide
    POST /auth/journey/   {hidden?, intent?, welcomed?, tour_seen?} — what the
                          guide, the welcome flow or a tour reports back
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .journey import customer_journey
        return Response(customer_journey(request.user))

    def post(self, request):
        from .journey import customer_journey, update
        data = {k: request.data[k] for k in ('hidden', 'intent', 'welcomed', 'tour_seen')
                if k in request.data}
        if 'hidden' in data:
            # Parsed like any DRF boolean: true/false, "true"/"false", 1/0.
            # bool("false") is True, which would hide the guide when asked to show it.
            try:
                data['hidden'] = serializers.BooleanField().to_internal_value(data['hidden'])
            except serializers.ValidationError:
                return Response({'hidden': ['Must be true or false.']}, status=status.HTTP_400_BAD_REQUEST)
        update(request.user, data)
        return Response(customer_journey(request.user))
