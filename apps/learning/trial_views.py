from typing import cast

from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts import emails as accounts_emails
from apps.accounts import guest_services
from apps.accounts.models import GuestSession, User
from apps.accounts.serializers import DetailSerializer
from apps.core.authentication import OptionalJWTAuthentication
from apps.entitlements import services as entitlements
from apps.entitlements import trial
from apps.entitlements.models import NOT_STARTED, TRIAL_DURATION
from apps.learning import migration_services, trial_content
from apps.learning.serializers import (
    GuestClaimResponseSerializer,
    TrialEmailRequestSerializer,
    TrialEmailResponseSerializer,
    TrialStartResponseSerializer,
    TrialStatusResponseSerializer,
)
from apps.learning.throttling import TrialEmailThrottle, TrialStartThrottle

ALREADY_TAKEN = "You have already used your free trial."
ALREADY_SUBSCRIBED = "You already have an active plan, so there is nothing to trial."
NO_GUEST_SESSION = f"Send the guest session's token in the {guest_services.HEADER} header."
CLAIMED_BY_SOMEBODY_ELSE = "This guest session already belongs to another account."
NEEDS_VERIFIED_EMAIL = (
    "Confirm your email address before starting the free trial. "
    "Send it to /api/learn/trial/email/ and follow the link we email you."
)
VERIFICATION_SENT = "Check your inbox for the link that confirms your address."
COULD_NOT_SEND = "Failed to send email. Please try again later."
BAD_VERIFICATION_LINK = "Invalid or expired verification link."

REFUSALS = {
    trial.ALREADY_TAKEN: (ALREADY_TAKEN, status.HTTP_409_CONFLICT),
    trial.ALREADY_SUBSCRIBED: (ALREADY_SUBSCRIBED, status.HTTP_409_CONFLICT),
    trial.NO_SUBJECT: (NO_GUEST_SESSION, status.HTTP_400_BAD_REQUEST),
    trial.NEEDS_VERIFIED_EMAIL: (NEEDS_VERIFIED_EMAIL, status.HTTP_403_FORBIDDEN),
}


def _state_of(subject) -> dict:
    existing = trial.trial_of(subject)
    content = trial_content.resolve()
    refusal = trial.refusal_for(subject) if subject is not None else None

    state: dict = {
        "status": existing.status if existing is not None else NOT_STARTED,
        "eligible": refusal is None,
        "startedAt": existing.started_at if existing is not None else None,
        "expiresAt": existing.expires_at if existing is not None else None,
        "completedAt": existing.completed_at if existing is not None else None,
        "secondsRemaining": existing.seconds_remaining if existing is not None else 0,
        "durationHours": int(TRIAL_DURATION.total_seconds() // 3600),
        "content": {
            "topicSlug": content.chapter.slug if content.chapter else None,
            "hazardClipSlug": content.clip.slug if content.clip else None,
            "mockTestSlug": content.exam.slug if content.exam else None,
            "ebookSectionSlug": content.section.slug if content.section else None,
        },
        "progress": trial_content.progress_of(subject, trial=content),
        "hasSubscription": entitlements.has_access(subject) if isinstance(subject, User) else False,
        "emailVerificationRequired": refusal == trial.NEEDS_VERIFIED_EMAIL if subject is not None else True,
    }
    return state


class TrialStatusView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = [OptionalJWTAuthentication]

    @extend_schema(
        operation_id="getTrialStatus",
        summary="Your free trial's status",
        responses={200: TrialStatusResponseSerializer},
    )
    def get(self, request: Request) -> Response:
        return Response(_state_of(_subject(request)))


class TrialStartView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = [OptionalJWTAuthentication]
    throttle_classes = [TrialStartThrottle]

    @extend_schema(
        operation_id="startTrial",
        summary="Start the 48-hour free trial",
        request=None,
        responses={
            201: TrialStartResponseSerializer,
            200: TrialStartResponseSerializer,
            403: DetailSerializer,
            409: DetailSerializer,
        },
    )
    def post(self, request: Request) -> Response:
        subject = _subject(request)

        if subject is None:
            return Response({"detail": NEEDS_VERIFIED_EMAIL}, status=status.HTTP_403_FORBIDDEN)

        existing = trial.trial_of(subject)

        try:
            started = trial.start(subject)
        except trial.NotEligibleError as refused:
            detail, code = REFUSALS[refused.reason]
            return Response({"detail": detail}, status=code)

        created = existing is None or existing.pk != started.pk
        body = {**_state_of(subject), "guestToken": None}
        return Response(body, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class TrialEmailView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = [OptionalJWTAuthentication]
    throttle_classes = [TrialEmailThrottle]

    @extend_schema(
        operation_id="requestTrialEmailVerification",
        summary="Send a guest the link that confirms their email",
        request=TrialEmailRequestSerializer,
        responses={
            200: TrialEmailResponseSerializer,
            400: DetailSerializer,
            500: DetailSerializer,
        },
    )
    def post(self, request: Request) -> Response:
        payload = TrialEmailRequestSerializer(data=request.data)
        payload.is_valid(raise_exception=True)

        _session, guest_token, raw_token = guest_services.request_email_verification(
            email=payload.validated_data["email"], request=request
        )
        sent = accounts_emails.send_quietly(accounts_emails.queue_security_link, raw_token, "guest_email_verification")
        if not sent:
            return Response({"detail": COULD_NOT_SEND}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response({"detail": VERIFICATION_SENT, "guestToken": guest_token or None})


class TrialEmailVerifyView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = [OptionalJWTAuthentication]

    @extend_schema(
        operation_id="confirmTrialEmail",
        parameters=[OpenApiParameter("token", str, OpenApiParameter.QUERY, required=True)],
        responses={200: DetailSerializer, 400: DetailSerializer},
        summary="Confirm a guest's email from the emailed link",
    )
    def get(self, request: Request) -> Response:
        raw_token = request.query_params.get("token")
        if not raw_token:
            return Response({"detail": "Token required."}, status=status.HTTP_400_BAD_REQUEST)

        if guest_services.verify_email(raw_token) is None:
            return Response({"detail": BAD_VERIFICATION_LINK}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"detail": "Email confirmed successfully."})


class GuestClaimView(APIView):
    @extend_schema(
        operation_id="claimGuestProgress",
        summary="Move a guest session's progress onto your account",
        request=None,
        responses={200: GuestClaimResponseSerializer, 400: DetailSerializer, 409: DetailSerializer},
    )
    def post(self, request: Request) -> Response:
        user = cast(User, request.user)

        guest = guest_services.session_in(request)
        if guest is None:
            return Response({"detail": NO_GUEST_SESSION}, status=status.HTTP_400_BAD_REQUEST)

        try:
            moved = migration_services.migrate(guest=guest, user=user)
        except guest_services.AlreadyClaimedError:
            return Response({"detail": CLAIMED_BY_SOMEBODY_ELSE}, status=status.HTTP_409_CONFLICT)

        trial_content.reconcile(user)

        return Response(
            {
                "claimed": True,
                "moved": moved.moved,
                "kept": moved.kept,
                "trial": _state_of(user),
            }
        )


def _subject(request: Request) -> User | GuestSession | None:
    if request.user.is_authenticated and request.user.is_active:
        return request.user
    return guest_services.session_in(request)
