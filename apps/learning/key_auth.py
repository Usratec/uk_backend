from django.conf import settings
from django.core import signing
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework.authentication import BaseAuthentication
from rest_framework.request import Request

from apps.accounts.models import GuestSession, User
from apps.learning.permissions import GUEST_SESSION

COOKIE_NAME = "media_key_pass"

SALT = "apps.learning.key_auth"


def issue(*, learner) -> str:
    if isinstance(learner, GuestSession):
        return signing.dumps({"guest": str(learner.pk)}, salt=SALT, compress=True)
    return signing.dumps({"user": learner.pk}, salt=SALT, compress=True)


def holder_of(token: str, *, max_age_seconds: int) -> User | GuestSession | None:
    try:
        payload = signing.loads(token, salt=SALT, max_age=max_age_seconds)
    except signing.BadSignature:
        return None

    if "guest" in payload:
        return GuestSession.objects.filter(pk=payload["guest"], claimed_by__isnull=True).first()
    return User.objects.filter(pk=payload.get("user"), is_active=True).first()


class MediaKeyCookieAuthentication(BaseAuthentication):
    def authenticate(self, request: Request):
        token = request.COOKIES.get(COOKIE_NAME)
        if not token:
            return None

        holder = holder_of(token, max_age_seconds=settings.CLOUDFRONT_SIGNED_TTL_SECONDS)
        if isinstance(holder, GuestSession):
            setattr(request, GUEST_SESSION, holder)  # noqa: B010
            return None
        if holder is None:
            return None
        return (holder, None)


class MediaKeyCookieScheme(OpenApiAuthenticationExtension):
    target_class = "apps.learning.key_auth.MediaKeyCookieAuthentication"
    name = "mediaKeyPass"

    def get_security_definition(self, auto_schema) -> dict:
        return {
            "type": "apiKey",
            "in": "cookie",
            "name": COOKIE_NAME,
            "description": (
                "Set by the playback endpoint and sent by players that cannot set an "
                "Authorization header. Accepted for segment-key requests only."
            ),
        }
