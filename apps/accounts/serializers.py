"""
Account serializers.

Registration is the one place a user picks their role, and it is deliberately
restricted: you may sign up as a customer or a professional, never as an
admin. ONA staff are created through the admin, not through a public endpoint.
"""

from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.encoding import force_str
from django.utils.http import urlsafe_base64_decode
from django.db import IntegrityError, transaction
from rest_framework import serializers
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.utils import get_md5_hash_password

from core.serializers import MaskedUserSerializer
from core.validators import clean_phone

User = get_user_model()

# Roles a person may choose for themselves. 'admin' is absent on purpose.
SELF_SERVICE_ROLES = ('customer', 'professional')


class RegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, style={'input_type': 'password'})
    password_confirm = serializers.CharField(write_only=True, style={'input_type': 'password'})
    role = serializers.ChoiceField(choices=SELF_SERVICE_ROLES, default='customer')

    class Meta:
        model = User
        fields = ('email', 'password', 'password_confirm', 'first_name', 'last_name', 'phone', 'role')

    def validate_email(self, value):
        value = value.lower().strip()
        if User.objects.filter(email__iexact=value).exists():
            # Deliberately explicit. Hiding this to prevent account
            # enumeration would push the problem to the login screen, where
            # the person cannot tell "wrong password" from "no account" and
            # gives up. The trade-off favours the honest majority.
            raise serializers.ValidationError('An account with this email already exists.')
        return value

    def validate(self, attrs):
        if attrs['password'] != attrs.pop('password_confirm'):
            raise serializers.ValidationError({'password_confirm': 'The two passwords do not match.'})

        # Attribute-similarity validation only works when Django receives a
        # user-shaped object. Passing the password alone silently disables
        # checks against the email and names supplied during registration.
        candidate = User(
            email=attrs.get('email', ''),
            first_name=attrs.get('first_name', ''),
            last_name=attrs.get('last_name', ''),
        )
        try:
            validate_password(attrs['password'], user=candidate)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({'password': list(exc.messages)}) from exc

        return attrs

    def create(self, validated_data):
        password = validated_data.pop('password')
        user = User(**validated_data)
        user.set_password(password)
        user.is_active = True

        # Assign the next public reference for this role. Professionals and
        # customers number independently, so both start at #001.
        #
        # This is a read-then-write race under concurrency. It is acceptable
        # here because public_ref is a display label, not a key — a duplicate
        # is cosmetic, not corrupting. If registration volume ever makes that
        # visible, move it to a sequence.
        last = (
            User.objects.filter(role=user.role, public_ref__isnull=False)
            .order_by('-public_ref')
            .values_list('public_ref', flat=True)
            .first()
        )
        user.public_ref = (last or 0) + 1

        # The duplicate-email check in validate() is read-then-write; two
        # simultaneous submits both pass it and the unique index refuses the
        # second. Answer that the same way validation would, not with a 500.
        try:
            with transaction.atomic():
                user.save()
        except IntegrityError:
            raise serializers.ValidationError(
                {'email': 'An account with this email already exists.'}) from None
        return user


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, style={'input_type': 'password'})

    def validate(self, attrs):
        user = authenticate(
            request=self.context.get('request'),
            username=attrs['email'].lower().strip(),
            password=attrs['password'],
        )

        if user is None:
            # One message for both wrong-email and wrong-password. Here the
            # trade-off flips: at login, distinguishing them would let anyone
            # test whether an address has an account.
            raise serializers.ValidationError('Email or password is incorrect.')

        if not user.is_active:
            raise serializers.ValidationError(
                'This account has been deactivated. Contact ONA if you think that is wrong.'
            )

        attrs['user'] = user
        return attrs


class LogoutSerializer(serializers.Serializer):
    refresh = serializers.CharField(required=False, allow_blank=True)


class RoleAwareTokenRefreshSerializer(TokenRefreshSerializer):
    """
    Keep the routing claims across a refresh.

    simplejwt's stock refresh mints a bare access token from the refresh
    token, dropping any custom claims. The frontend would then lose `role`
    thirty minutes into a session and misroute the user.

    The claims are re-read from the database rather than copied across, so a
    professional approved mid-session gets the updated value on their next
    refresh instead of waiting for a full sign-in.
    """

    def validate(self, attrs):
        from . import refresh_grace

        # Read the user id BEFORE super().validate(). With
        # ROTATE_REFRESH_TOKENS and BLACKLIST_AFTER_ROTATION both on, the
        # parent blacklists the incoming token — so constructing a
        # RefreshToken from it afterwards raises "token is blacklisted" and
        # every refresh 401s. Decoding first avoids touching it twice.
        try:
            incoming = RefreshToken(attrs['refresh'])
        except TokenError:
            # Blacklisted moments ago by a rotation whose answer never reached
            # the browser (a reload mid-refresh, D8): hand back that answer.
            again = refresh_grace.replay(attrs['refresh'])
            if again is None:
                raise
            remembered, payload = again
            self._check_user(payload)
            return remembered

        self._check_user(incoming)
        data = super().validate(attrs)
        user = User.objects.get(pk=incoming.get('user_id'))

        access = AccessToken(data['access'])
        access['role'] = user.role
        access['is_email_verified'] = user.is_email_verified
        access['is_approved'] = user.is_approved
        data['access'] = str(access)

        refresh_grace.remember(incoming['jti'], data)
        return data

    @staticmethod
    def _check_user(token) -> None:
        # A password change must end every session. simplejwt's
        # CHECK_REVOKE_TOKEN only checks ACCESS tokens at authentication, so
        # a refresh token minted before the change would otherwise keep
        # producing valid access tokens — each stamped with the NEW hash.
        # Checked before rotating so a dead token is not rotated — and on the
        # D8 replay path too, so a grace replay never outlives a password change.
        user = User.objects.filter(pk=token.get('user_id')).first()
        if user is None or not user.is_active:
            raise InvalidToken('This session is no longer valid.')
        claim = api_settings.REVOKE_TOKEN_CLAIM
        if api_settings.CHECK_REVOKE_TOKEN and token.get(claim) != get_md5_hash_password(
                user.password):
            raise InvalidToken('Your password was changed. Please sign in again.')


class UserSerializer(MaskedUserSerializer):
    """
    The authenticated user's own record.

    Inherits the masking base, but adds the private fields — which is safe
    because this serializer is only ever used for `request.user`. The base
    class recognises self-access and unmasks automatically.
    """

    # True when this customer may not book until they confirm their email
    # (settings.BOOKING_REQUIRES_VERIFIED_EMAIL) — the booking page shows a
    # resend banner only when it is.
    must_verify_email = serializers.SerializerMethodField()
    # True when this customer may not book until they send an identity check
    # (settings.BOOKING_REQUIRES_IDENTITY_CHECK) — the booking page then
    # points them to /customer/verify.
    must_verify_identity = serializers.SerializerMethodField()

    class Meta(MaskedUserSerializer.Meta):
        model = User
        fields = MaskedUserSerializer.Meta.fields + (
            'email', 'first_name', 'last_name', 'phone',
            'public_ref', 'is_email_verified', 'date_joined', 'must_verify_email',
            'must_verify_identity',
        )
        read_only_fields = ('id', 'display_name', 'role', 'email',
                            'public_ref', 'is_email_verified', 'date_joined')

    def validate_first_name(self, value: str) -> str:
        return value.strip()

    def validate_last_name(self, value: str) -> str:
        return value.strip()

    def validate_phone(self, value: str) -> str:
        return clean_phone(value)

    def get_must_verify_email(self, obj) -> bool:
        return obj.must_verify_email_to_book and not obj.is_email_verified

    def get_must_verify_identity(self, obj) -> bool:
        from apps.kyc.models import has_sent_check
        return obj.must_send_identity_to_book and not has_sent_check(obj)


class PublicUserSerializer(MaskedUserSerializer):
    """
    Another party's record. Masked unless the view says otherwise.

    Adds no private fields at all — that is the point. If a view needs to
    show a real name it passes unmasked=True, and display_name resolves to
    the real one without exposing email or phone.
    """

    class Meta(MaskedUserSerializer.Meta):
        model = User


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()

    # No validation that the address exists. The view responds identically
    # either way, so this endpoint cannot be used to discover accounts.


class VerifyEmailSerializer(serializers.Serializer):
    uid = serializers.CharField()
    token = serializers.CharField()


class EmptySerializer(serializers.Serializer):
    """Documents endpoints that intentionally accept no request body."""


class ChangePasswordSerializer(serializers.Serializer):
    """A signed-in person changes their password; the current one proves it is them."""

    current_password = serializers.CharField(write_only=True, style={'input_type': 'password'})
    new_password = serializers.CharField(write_only=True, style={'input_type': 'password'})

    def validate(self, attrs):
        user = self.context['request'].user
        if not user.check_password(attrs['current_password']):
            raise serializers.ValidationError({'current_password': 'That is not your current password.'})
        if attrs['new_password'] == attrs['current_password']:
            raise serializers.ValidationError(
                {'new_password': 'Choose a password different from your current one.'})
        try:
            validate_password(attrs['new_password'], user=user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({'new_password': list(exc.messages)}) from exc
        return attrs


class PasswordResetConfirmSerializer(serializers.Serializer):
    uid = serializers.CharField()
    token = serializers.CharField()
    password = serializers.CharField(write_only=True, style={'input_type': 'password'})
    password_confirm = serializers.CharField(write_only=True, style={'input_type': 'password'})

    def validate(self, attrs):
        if attrs['password'] != attrs.pop('password_confirm'):
            raise serializers.ValidationError({'password_confirm': 'The two passwords do not match.'})

        try:
            pk = force_str(urlsafe_base64_decode(attrs['uid']))
            user = User.objects.get(pk=pk)
        except (DjangoValidationError, ValueError, TypeError, OverflowError, User.DoesNotExist):
            raise serializers.ValidationError({'token': 'This reset link is not valid.'}) from None

        if not default_token_generator.check_token(user, attrs['token']):
            raise serializers.ValidationError({
                'token': 'This reset link has expired or has already been used. Request a new one.'
            })

        try:
            validate_password(attrs['password'], user=user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({'password': list(exc.messages)}) from exc

        attrs['user'] = user
        return attrs
