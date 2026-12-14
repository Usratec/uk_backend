import logging
import secrets
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework.request import Request

from apps.accounts.models import GuestSession, User, hash_token
from apps.core.http import client_ip

logger = logging.getLogger(__name__)

HEADER = "X-Guest-Token"
_META_KEY = "HTTP_X_GUEST_TOKEN"

TOKEN_BYTES = 32

SEEN_EVERY = timedelta(hours=1)


class AlreadyClaimedError(Exception):
    """This guest session's progress has already been moved onto a different account."""


def start(request: Request | None = None) -> tuple[GuestSession, str]:
    raw_token = secrets.token_urlsafe(TOKEN_BYTES)
    session = GuestSession.objects.create(
        token_hash=hash_token(raw_token),
        created_ip=client_ip(request) if request is not None else "",
    )
    logger.info("Started guest session %s", session.pk)
    return session, raw_token


def token_in(request: Request) -> str:
    return (request.META.get(_META_KEY) or "").strip()


def session_in(request: Request) -> GuestSession | None:
    raw_token = token_in(request)
    if not raw_token:
        return None

    session = GuestSession.objects.filter(token_hash=hash_token(raw_token)).select_related("claimed_by").first()
    if session is not None:
        _touch(session)
    return session


def unclaimed_session_in(request: Request) -> GuestSession | None:
    session = session_in(request)
    return session if session is not None and not session.is_claimed else None


def _touch(session: GuestSession) -> None:
    now = timezone.now()
    if session.last_seen_at is not None and now - session.last_seen_at < SEEN_EVERY:
        return
    GuestSession.objects.filter(pk=session.pk).update(last_seen_at=now)
    session.last_seen_at = now


@transaction.atomic
def claim(*, guest: GuestSession, user: User) -> tuple[GuestSession, bool]:
    locked = GuestSession.objects.select_for_update().get(pk=guest.pk)

    if locked.claimed_by_id == user.pk:
        return locked, False
    if locked.claimed_by_id is not None:
        raise AlreadyClaimedError

    locked.claimed_by = user
    locked.claimed_at = timezone.now()
    locked.save(update_fields=["claimed_by", "claimed_at", "updated_at"])
    logger.info("Guest session %s was claimed by user %s", locked.pk, user.pk)
    return locked, True
