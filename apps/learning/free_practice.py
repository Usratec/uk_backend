import logging

from django.db import IntegrityError, transaction
from django.db.models import F, QuerySet
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import Feature
from apps.entitlements import services as entitlements
from apps.learning.models import FREE_PRACTICE_QUESTIONS_A_DAY, FreePracticeDay, Question, QuestionAttempt

logger = logging.getLogger(__name__)

A_DAY = FREE_PRACTICE_QUESTIONS_A_DAY

ALLOWANCE_SPENT = f"That is today's {A_DAY} free questions. Come back tomorrow, or buy a plan to carry on now."

ANSWERING_FEATURES = (Feature.PRACTICE, Feature.LESSONS)


def account_of(learner) -> User | None:
    return learner if isinstance(learner, User) and learner.pk is not None and learner.is_active else None


def has_paid_access(learner) -> bool:
    return any(entitlements.grants_feature(learner, feature) for feature in ANSWERING_FEATURES)


def applies_to(learner) -> bool:
    if account_of(learner) is None:
        return False
    if entitlements.has_access(learner):
        return False
    return not has_paid_access(learner)


def used_today(student: User, day=None) -> int:
    day = day or timezone.localdate()
    row = FreePracticeDay.objects.filter(student=student, day=day).first()
    return row.used if row is not None else 0


def remaining(learner, day=None) -> int | None:
    if not applies_to(learner):
        return None
    return max(0, A_DAY - used_today(learner, day))


def claim(student: User, day=None) -> bool:
    day = day or timezone.localdate()

    if _spend(student, day):
        return True

    if FreePracticeDay.objects.filter(student=student, day=day).exists():
        return False

    try:
        with transaction.atomic():
            FreePracticeDay.objects.create(student=student, day=day, used=1)
    except IntegrityError:
        logger.info("A concurrent answer had already opened today's free practice row")
        return _spend(student, day)

    return True


def _spend(student: User, day) -> bool:
    claimed = FreePracticeDay.objects.filter(student=student, day=day, used__lt=A_DAY).update(
        used=F("used") + 1, updated_at=timezone.now()
    )
    return bool(claimed)


def questions(queryset: QuerySet[Question] | None = None) -> QuerySet[Question]:
    bank = Question.objects.all() if queryset is None else queryset
    return bank.filter(chapter__only_for_packages__isnull=True)


WALK_ORDER = ("chapter__order", "chapter__title", "chapter_id", "key")


def how_many_to_serve(learner, asked_for: int, day=None) -> int:
    left = remaining(learner, day)
    return asked_for if left is None else max(0, min(asked_for, left))


def next_in_the_walk(student: User, queryset: QuerySet[Question], limit: int) -> list[Question]:
    if limit <= 0:
        return []

    answered = QuestionAttempt.objects.filter(student=student).values("question_id")
    return list(queryset.exclude(pk__in=answered).order_by(*WALK_ORDER)[:limit])


def allows(question: Question) -> bool:
    chapter = question.chapter
    return chapter is not None and not chapter.only_for_packages.exists()
