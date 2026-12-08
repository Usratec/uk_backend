import logging

from django.db import IntegrityError, transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from apps.accounts.models import GuestSession, User
from apps.entitlements.models import TRIAL_DURATION, Trial, TrialStatus

logger = logging.getLogger(__name__)


class NotEligibleError(Exception):
    """This person may not start a trial. ``reason`` says which rule stopped them."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


ALREADY_TAKEN = "already_taken"
ALREADY_SUBSCRIBED = "already_subscribed"
NO_SUBJECT = "no_subject"


def _is_user(subject) -> bool:
    return isinstance(subject, User)


def trials_of(subject) -> QuerySet[Trial]:
    if _is_user(subject):
        return Trial.objects.filter(Q(user=subject) | Q(guest__claimed_by=subject)).order_by("-started_at")

    if isinstance(subject, GuestSession):
        mine = Q(guest=subject)
        if subject.claimed_by_id is not None:
            mine |= Q(user_id=subject.claimed_by_id) | Q(guest__claimed_by_id=subject.claimed_by_id)
        return Trial.objects.filter(mine).order_by("-started_at")

    return Trial.objects.none()


def trial_of(subject) -> Trial | None:
    trials = list(trials_of(subject).select_related("user", "guest"))
    return next((trial for trial in trials if trial.is_active), None) or next(iter(trials), None)


def active_trial(subject) -> Trial | None:
    trial = trial_of(subject)
    return trial if trial is not None and trial.is_active else None


def has_consumed(subject) -> bool:
    return trials_of(subject).exists()


def refusal_for(subject) -> str | None:
    if subject is None or not (_is_user(subject) or isinstance(subject, GuestSession)):
        return NO_SUBJECT

    if has_consumed(subject):
        return ALREADY_TAKEN

    from apps.entitlements import services

    if _is_user(subject) and services.has_access(subject):
        return ALREADY_SUBSCRIBED

    return None


def is_eligible(subject) -> bool:
    return refusal_for(subject) is None


def start(subject, at=None) -> Trial:
    refusal = refusal_for(subject)
    if refusal is not None:
        if refusal == ALREADY_TAKEN:
            existing = trial_of(subject)
            if existing is not None:
                return existing
        raise NotEligibleError(refusal)

    at = at or timezone.now()
    owner = {"user": subject} if _is_user(subject) else {"guest": subject}

    try:
        with transaction.atomic():
            trial = Trial.objects.create(**owner, started_at=at, expires_at=at + TRIAL_DURATION)
    except IntegrityError:
        logger.info("A concurrent request had already started this trial")
        existing = trial_of(subject)
        if existing is None:
            raise
        return existing

    logger.info("Started a free trial ending %s", trial.expires_at)
    return trial


def grants(subject, feature: str, at=None) -> bool:
    if at is not None and at > timezone.now():
        return False

    if active_trial(subject) is None:
        return False

    from apps.learning import trial_content

    return trial_content.covers_feature(feature)


def close(guest: GuestSession, at=None) -> int:
    at = at or timezone.now()
    closed = Trial.objects.filter(guest=guest, started_at__lt=at, expires_at__gt=at).update(
        expires_at=at, updated_at=at
    )
    if closed:
        logger.info("Ended guest %s's trial at %s, because the account claiming it had one already", guest.pk, at)
    return closed


def complete(trial: Trial, at=None) -> Trial:
    with transaction.atomic():
        locked = Trial.objects.select_for_update().get(pk=trial.pk)
        if locked.status != TrialStatus.ACTIVE:
            return locked

        locked.completed_at = at or timezone.now()
        locked.save(update_fields=["completed_at", "updated_at"])

    logger.info("A free trial was completed early at %s", locked.completed_at)
    return locked
