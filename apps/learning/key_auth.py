from dataclasses import dataclass
from datetime import UTC, datetime

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core import signing
from django.utils import timezone
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework.authentication import BaseAuthentication
from rest_framework.request import Request

from apps.accounts.models import GuestSession, User
from apps.learning.permissions import GUEST_SESSION

PASS_PARAM = "pass"  # noqa: S105 - the name of a query parameter, not a secret in itself

SALT = "apps.learning.key_auth"


@dataclass(frozen=True)
class MediaPass:
    media_id: str
    expires_at: datetime
    token: str


def issue(*, learner, asset, expires_at: datetime) -> str:
    owner = {"guest": str(learner.pk)} if isinstance(learner, GuestSession) else {"user": learner.pk}
    return signing.dumps(
        {**owner, "media": str(asset.upload_token), "exp": int(expires_at.timestamp())},
        salt=SALT,
        compress=True,
    )


def holder_of(token: str, *, max_age_seconds: int) -> tuple[User | GuestSession, MediaPass] | None:
    try:
        payload = signing.loads(token, salt=SALT, max_age=max_age_seconds)
    except signing.BadSignature:
        return None
    if not isinstance(payload, dict):
        return None

    media_id = str(payload.get("media") or "")
    deadline = payload.get("exp")
    if not media_id or not isinstance(deadline, int):
        return None

    expires_at = datetime.fromtimestamp(deadline, tz=UTC)
    if expires_at <= timezone.now():
        return None

    holder = _holder_in(payload)
    if holder is None:
        return None
    return holder, MediaPass(media_id=media_id, expires_at=expires_at, token=token)


def _holder_in(payload: dict) -> User | GuestSession | None:
    """The learner the pass was issued to: an account, or a guest session nobody has claimed."""
    guest = payload.get("guest")
    if guest:
        return GuestSession.objects.filter(pk=guest, claimed_by__isnull=True).first()

    holder = payload.get("user")
    if not isinstance(holder, int):
        return None
    return User.objects.filter(pk=holder, is_active=True).first()


def pass_of(auth) -> MediaPass | None:
    return auth if isinstance(auth, MediaPass) else None


def covers(auth, asset) -> bool:
    if not isinstance(auth, MediaPass):
        return True
    return auth.media_id == str(asset.upload_token)


class MediaPassAuthentication(BaseAuthentication):
    def authenticate(self, request: Request):
        token = request.query_params.get(PASS_PARAM)
        if not token:
            return None

        held = holder_of(token, max_age_seconds=settings.CLOUDFRONT_SIGNED_TTL_SECONDS)
        if held is None:
            return None

        holder, media_pass = held
        if isinstance(holder, GuestSession):
            # A guest never becomes ``request.user``: that would satisfy IsAuthenticated everywhere.
            # The pass is still returned, so the one video it was issued for is still the only one.
            setattr(request, GUEST_SESSION, holder)  # noqa: B010
            return (AnonymousUser(), media_pass)
        return held


class MediaPassScheme(OpenApiAuthenticationExtension):
    target_class = "apps.learning.key_auth.MediaPassAuthentication"
    name = "mediaPass"

    def get_security_definition(self, auto_schema) -> dict:
        return {
            "type": "apiKey",
            "in": "query",
            "name": PASS_PARAM,
            "description": (
                "Issued by the playback endpoint and written into the playlists it serves, for "
                "players that cannot set an Authorization header on the URLs they follow. "
                "Accepted for playlist and segment-key requests only, and only for the one video "
                "it was issued for."
            ),
        }
