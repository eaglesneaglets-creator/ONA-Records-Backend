"""
/api/v1/admin/professionals/ — staff CRUD for professional records.

ONA staff only (IsONAAdmin). Delete is a soft delete: a professional who was
assigned to past sessions must stay resolvable from those bookings.
Every change is written to AuditLog.
"""

from django.db import transaction
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import Role, User
from apps.notifications.dispatch import notify_account
from apps.notifications.models import Kind
from core.models import AuditLog
from core.permissions.roles import IsONAAdmin, IsProfessional

from .models import Job, Professional
from .serializers import JobSerializer, ProfessionalAdminSerializer


class ProfessionalAdminViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, IsONAAdmin]
    serializer_class = ProfessionalAdminSerializer
    search_fields = ('name', 'stage_name', 'email', 'phone')
    ordering_fields = ('name', 'created_at')
    filterset_fields = ('is_active', 'rate_type')

    def get_queryset(self):
        return Professional.objects.select_related('user')

    def perform_create(self, serializer):
        pro = serializer.save()
        AuditLog.record('professional.created', actor=self.request.user, target=pro,
                        request=self.request, name=pro.name)

    def perform_update(self, serializer):
        changed = sorted(serializer.validated_data)
        pro = serializer.save()
        AuditLog.record('professional.updated', actor=self.request.user, target=pro,
                        request=self.request, fields=changed)

    def perform_destroy(self, instance):
        instance.soft_delete(by=self.request.user)
        AuditLog.record('professional.removed', actor=self.request.user, target=instance,
                        request=self.request, name=instance.name)

    @action(detail=True, methods=['post'])
    def invite(self, request, pk=None):
        """
        Give this professional a login linked to their record (v0.2). Staff vouch
        for who the record is, so the account is linked at once and the person
        chooses a password from the email. Again on an invited record = resend.
        """
        pro = self.get_object()
        if pro.user_id:
            if pro.user.has_usable_password():
                return Response({'detail': 'They have already signed up.'},
                                status=status.HTTP_409_CONFLICT)
            notify_account(pro.user, Kind.PRO_INVITED)
            return Response({'detail': f'Invite sent again to {pro.user.email}.'})
        if not pro.email:
            return Response({'detail': 'Add their email address first.'},
                            status=status.HTTP_400_BAD_REQUEST)

        existing = User.objects.filter(email__iexact=pro.email).first()
        if existing:
            # They signed up themselves before staff added this record. A verified
            # address is proof enough; anything else is a decision for a person.
            linkable = (existing.role == Role.PROFESSIONAL and existing.is_email_verified
                        and not Professional.objects.filter(user=existing).exists())
            if existing.role == Role.PROFESSIONAL and not existing.is_email_verified:
                return Response({'detail': 'They have signed up but not confirmed their email '
                                           'yet. Their record links itself once they do.'},
                                status=status.HTTP_409_CONFLICT)
            if not linkable:
                return Response({'detail': 'This address already belongs to another ONA account.'},
                                status=status.HTTP_409_CONFLICT)
            pro.user = existing
            pro.save(update_fields=['user', 'updated_at'])
            AuditLog.record('professional.linked', actor=request.user, target=pro,
                            request=request, email=existing.email)
            return Response({'detail': f'Linked to the account {existing.email} already has.'})

        first, _, last = pro.name.strip().partition(' ')
        with transaction.atomic():
            # No password: they choose one from the invite email.
            user = User.objects.create_user(email=pro.email, password=None,
                                            role=Role.PROFESSIONAL, first_name=first,
                                            last_name=last)
            pro.user = user
            pro.save(update_fields=['user', 'updated_at'])
        AuditLog.record('professional.invited', actor=request.user, target=pro,
                        request=request, email=user.email)
        notify_account(user, Kind.PRO_INVITED)
        return Response({'detail': f'Invite sent to {user.email}.'},
                        status=status.HTTP_201_CREATED)


class JobAdminViewSet(viewsets.ModelViewSet):
    """
    /api/v1/admin/jobs/ — brokered work that is not a studio session (Task 15).

    Staff only. No delete: a job that falls through is cancelled, so the
    record of what was promised to whom survives. Every change is audited,
    with the fields that changed and the status before and after.
    """

    permission_classes = [IsAuthenticated, IsONAAdmin]
    serializer_class = JobSerializer
    http_method_names = ['get', 'post', 'patch', 'head', 'options']
    search_fields = ('reference', 'title', 'customer__email', 'customer__first_name',
                     'customer__last_name', 'professional__name', 'professional__stage_name')
    ordering_fields = ('created_at', 'due_on')
    filterset_fields = ('status', 'customer', 'professional')

    def get_queryset(self):
        qs = Job.objects.select_related('customer', 'professional', 'created_by')
        # ?open=1 — everything still in play, the console's default view.
        if self.action == 'list' and self.request.query_params.get('open') == '1':
            qs = qs.exclude(status__in=('completed', 'cancelled'))
        return qs

    def perform_create(self, serializer):
        job = serializer.save(created_by=self.request.user)
        AuditLog.record('job.created', actor=self.request.user, target=job, request=self.request,
                        reference=job.reference, customer=job.customer.email,
                        professional=str(job.professional_id) if job.professional_id else None,
                        fee_pesewas=job.fee_pesewas)

    def perform_update(self, serializer):
        before = serializer.instance.status
        changed = sorted(serializer.validated_data)
        job = serializer.save()
        AuditLog.record('job.updated', actor=self.request.user, target=job, request=self.request,
                        reference=job.reference, fields=changed, previous_status=before,
                        status=job.status, fee_pesewas=job.fee_pesewas)


class ProMeView(APIView):
    """
    /api/v1/pro/me/ — where a signed-in professional stands (v0.2).

    `has_record`: linked to an ONA record (by email match or staff invite).
    `approved`: ONA has approved them (accounts.User.approve). Nothing private
    about the record is returned that they did not give ONA themselves.
    """

    permission_classes = [IsAuthenticated, IsProfessional]

    def get(self, request):
        pro = Professional.objects.filter(user=request.user).first()
        return Response({
            'has_record': pro is not None,
            'stage_name': pro.stage_name if pro else '',
            'approved': request.user.is_approved,
        })
