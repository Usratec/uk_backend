from typing import cast

from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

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
    TrialStartResponseSerializer,
    TrialStatusResponseSerializer,
)
from apps.learning.throttling import TrialStartThrottle

ALREADY_TAKEN = "You have already used your free trial."
ALREADY_SUBSCRIBED = "You already have an active plan, so there is nothing to trial."
NO_GUEST_SESSION = f"Send the guest session's token in the {guest_services.HEADER} header."
CLAIMED_BY_SOMEBODY_ELSE = "This guest session already belongs to another account."

REFUSALS = {
    trial.ALREADY_TAKEN: (ALREADY_TAKEN, status.HTTP_409_CONFLICT),
    trial.ALREADY_SUBSCRIBED: (ALREADY_SUBSCRIBED, status.HTTP_409_CONFLICT),
    trial.NO_SUBJECT: (NO_GUEST_SESSION, status.HTTP_400_BAD_REQUEST),
}


def _state_of(subject) -> dict:
    existing = trial.trial_of(subject)
    content = trial_content.resolve()

    state: dict = {
        "status": existing.status if existing is not None else NOT_STARTED,
        "eligible": trial.is_eligible(subject) if subject is not None else True,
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
        "progress": trial_content.progress_of(subject) if subject is not None else {},
        "hasSubscription": entitlements.has_access(subject) if isinstance(subject, User) else False,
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
            409: DetailSerializer,
        },
    )
    def post(self, request: Request) -> Response:
        subject = _subject(request)
        guest_token = ""

        if subject is None:
            session, guest_token = guest_services.start(request)
            subject = session

        existing = trial.trial_of(subject)

        try:
            started = trial.start(subject)
        except trial.NotEligibleError as refused:
            detail, code = REFUSALS[refused.reason]
            return Response({"detail": detail}, status=code)

        created = existing is None or existing.pk != started.pk
        body = {**_state_of(subject), "guestToken": guest_token or None}
        return Response(body, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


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
