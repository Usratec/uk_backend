import logging
from dataclasses import dataclass, field

from django.db import transaction

from apps.accounts import guest_services
from apps.accounts.models import GuestSession, User
from apps.entitlements import trial
from apps.learning import services
from apps.learning.models import GuestProgress, LessonProgress, MockAttempt

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Moved:
    moved: dict[str, int] = field(default_factory=dict)
    kept: dict[str, int] = field(default_factory=dict)

    @property
    def total_moved(self) -> int:
        return sum(self.moved.values())

    @property
    def total_kept(self) -> int:
        return sum(self.kept.values())


def _nothing_to_do() -> Moved:
    return Moved(moved=dict.fromkeys(COUNTS, 0), kept=dict.fromkeys(COUNTS, 0))


def migrate(*, guest: GuestSession, user: User) -> Moved:
    with transaction.atomic():
        spent = trial.has_consumed(user)
        _session, claimed_now = guest_services.claim(guest=guest, user=user)
        if not claimed_now:
            logger.info("Guest %s had already been claimed by user %s, so this claim moved nothing", guest.pk, user.pk)
            return _nothing_to_do()

        if spent:
            trial.close(guest)

        moved = dict.fromkeys(COUNTS, 0)
        kept = dict.fromkeys(COUNTS, 0)

        for row in GuestProgress.objects.filter(session=guest).select_related("subchapter", "section", "clip", "exam"):
            name, was_moved = _replay(row, user)
            if was_moved:
                moved[name] += 1
            else:
                kept[name] += 1

        GuestProgress.objects.filter(session=guest).delete()

    result = Moved(moved=moved, kept=kept)
    logger.info(
        "Replayed %d trial actions from guest %s onto user %s, skipping %d the account already had",
        result.total_moved,
        guest.pk,
        user.pk,
        result.total_kept,
    )
    return result


COUNTS = ("lessons", "ebookSections", "hazardAttempts", "mockAttempts")


def _replay(row: GuestProgress, user: User) -> tuple[str, bool]:
    lesson = row.subchapter
    if lesson is not None:
        if LessonProgress.objects.filter(student=user, subchapter=lesson).exists():
            return "lessons", False
        services.mark_lesson_done(user, lesson)
        _redate(LessonProgress, row, user, "subchapter", lesson, "completed_at")
        return "lessons", True

    section = row.section
    if section is not None:
        from apps.learning.models import EbookSectionProgress

        if EbookSectionProgress.objects.filter(student=user, section=section).exists():
            return "ebookSections", False
        services.mark_section_read(user, section)
        _redate(EbookSectionProgress, row, user, "section", section, "read_at")
        return "ebookSections", True

    clip = row.clip
    if clip is not None:
        services.record_hazard_attempt(user, clip, row.result)
        return "hazardAttempts", True

    exam = row.exam
    assert exam is not None  # noqa: S101  # the check constraint leaves no fourth possibility
    sitting = services.record_sitting(user, exam, row.result, row.result.get("timeTakenSeconds"))
    MockAttempt.objects.filter(pk=sitting.pk).update(created_at=row.recorded_at)
    return "mockAttempts", True


def _redate(model, row: GuestProgress, user: User, column: str, item, field_name: str) -> None:
    model.objects.filter(student=user, **{column: item}).update(**{field_name: row.recorded_at})
