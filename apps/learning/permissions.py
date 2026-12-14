from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.views import APIView

from apps.accounts import guest_services
from apps.staff.access import granted_permissions

NOT_A_CONTENT_MANAGER = "You may not manage the media library."
NOT_A_LEARNER = "Sign in, or start the free trial, to use this."

GUEST_SESSION = "guest_session"


class CanManageMedia(BasePermission):
    """Lets through only staff who were granted the media library's add permission."""

    message = NOT_A_CONTENT_MANAGER
    required_permission = "learning.add_mediaasset"

    def has_permission(self, request: Request, view: APIView) -> bool:
        user = request.user
        if not user.is_authenticated or not user.is_active or not user.is_staff:
            return False
        return self.required_permission in granted_permissions(user)


class IsLearner(BasePermission):
    message = NOT_A_LEARNER

    def has_permission(self, request: Request, view: APIView) -> bool:
        user = request.user
        if user.is_authenticated and user.is_active:
            setattr(request, GUEST_SESSION, None)  # noqa: B010
            return True

        session = getattr(request, GUEST_SESSION, None) or guest_services.unclaimed_session_in(request)
        setattr(request, GUEST_SESSION, session)  # noqa: B010
        return session is not None


def learner_in(request: Request):
    guest = getattr(request, GUEST_SESSION, None)
    return guest if guest is not None else request.user
