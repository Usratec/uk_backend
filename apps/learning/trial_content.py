from dataclasses import dataclass

from django.db.models import Q, QuerySet

from apps.catalog.models import Feature
from apps.entitlements import trial as entitlement_trial
from apps.learning import services, trial_progress
from apps.learning.models import (
    EDITION_FEATURES,
    Chapter,
    Ebook,
    EbookSection,
    ExamKind,
    HazardAttempt,
    HazardClip,
    LearningContent,
    PracticeExam,
    Question,
    Subchapter,
)

MOCK_TESTS = 1


@dataclass(frozen=True)
class TrialContent:
    chapter: Chapter | None
    clip: HazardClip | None
    exam: PracticeExam | None
    section: EbookSection | None

    @property
    def is_empty(self) -> bool:
        return not any((self.chapter, self.clip, self.exam, self.section))

    def chapters(self, queryset: QuerySet) -> QuerySet:
        return queryset.filter(pk=self.chapter.pk) if self.chapter else queryset.none()

    def subchapters(self, queryset: QuerySet) -> QuerySet:
        return queryset.filter(chapter_id=self.chapter.pk) if self.chapter else queryset.none()

    def content(self, queryset: QuerySet) -> QuerySet:
        return queryset.filter(subchapter__chapter_id=self.chapter.pk) if self.chapter else queryset.none()

    def clips(self, queryset: QuerySet) -> QuerySet:
        return queryset.filter(pk=self.clip.pk) if self.clip else queryset.none()

    def exams(self, queryset: QuerySet) -> QuerySet:
        return queryset.filter(pk=self.exam.pk) if self.exam else queryset.none()

    def sections(self, queryset: QuerySet) -> QuerySet:
        return queryset.filter(pk=self.section.pk) if self.section else queryset.none()

    def questions(self, queryset: QuerySet, feature: str | None = None) -> QuerySet:
        allowed = Q(pk__in=[])
        if self.chapter is not None:
            allowed |= Q(chapter_id=self.chapter.pk)
        if feature == Feature.EXAMS and self.exam is not None:
            allowed |= Q(exam_places__exam=self.exam)
        return queryset.filter(allowed).distinct()

    @property
    def features(self) -> frozenset[str]:
        unlocked: set[str] = set()
        if self.chapter is not None:
            unlocked |= {Feature.LESSONS, Feature.PRACTICE}
        if self.clip is not None:
            unlocked.add(Feature.HAZARD)
        if self.exam is not None:
            unlocked |= {Feature.EXAMS, Feature.PRACTICE}
        if self.section is not None:
            unlocked.add(EDITION_FEATURES[self.section.ebook.edition])
        return frozenset(unlocked)


def resolve(at=None) -> TrialContent:
    return TrialContent(
        chapter=services.live(Chapter.objects.all(), at).order_by("order", "title").first(),
        clip=services.live(HazardClip.objects.all(), at).order_by("order", "title").first(),
        exam=services.live(PracticeExam.objects.filter(kind=ExamKind.MOCK), at).order_by("order", "title").first(),
        section=_first_section(at),
    )


def _first_section(at=None):
    book = services.live_ebooks(at=at).first()
    if book is None:
        return None
    return (
        services.live(EbookSection.objects.filter(ebook=book).select_related("ebook"), at)
        .order_by("order", "title")
        .first()
    )


def covers_feature(feature: str, at=None) -> bool:
    return feature in resolve(at).features


def allows(content, at=None, feature: str | None = None) -> bool:
    trial = resolve(at)

    if isinstance(content, Chapter):
        return _is(trial.chapter, content)
    if isinstance(content, Subchapter):
        return _is(trial.chapter, content.chapter_id)
    if isinstance(content, LearningContent):
        return _is(trial.chapter, content.subchapter.chapter_id)
    if isinstance(content, Question):
        return _question_allowed(trial, content, feature)
    if isinstance(content, HazardClip):
        return _is(trial.clip, content)
    if isinstance(content, PracticeExam):
        return _is(trial.exam, content)
    if isinstance(content, EbookSection):
        return _is(trial.section, content)
    if isinstance(content, Ebook):
        return trial.section is not None and trial.section.ebook_id == content.pk

    return False


def _is(allowed, candidate) -> bool:
    if allowed is None:
        return False
    other = candidate.pk if hasattr(candidate, "pk") else candidate
    return allowed.pk == other


def _question_allowed(trial: TrialContent, question: Question, feature: str | None) -> bool:
    if _is(trial.chapter, question.chapter_id):
        return True
    if feature == Feature.EXAMS and trial.exam is not None:
        return trial.exam.exam_questions.filter(question=question).exists()
    return False


def narrow_chapters(queryset: QuerySet, at=None) -> QuerySet:
    return resolve(at).chapters(queryset)


def narrow_subchapters(queryset: QuerySet, at=None) -> QuerySet:
    return resolve(at).subchapters(queryset)


def narrow_content(queryset: QuerySet, at=None) -> QuerySet:
    return resolve(at).content(queryset)


def narrow_questions(queryset: QuerySet, at=None, feature: str | None = None) -> QuerySet:
    return resolve(at).questions(queryset, feature)


def narrow_clips(queryset: QuerySet, at=None) -> QuerySet:
    return resolve(at).clips(queryset)


def narrow_exams(queryset: QuerySet, at=None) -> QuerySet:
    return resolve(at).exams(queryset)


def narrow_sections(queryset: QuerySet, at=None) -> QuerySet:
    return resolve(at).sections(queryset)


def progress_of(learner, at=None) -> dict[str, bool | None]:
    trial = resolve(at)
    return {
        "chapter": _chapter_done(learner, trial, at),
        "hazardClip": _clip_done(learner, trial),
        "mockTest": _exam_done(learner, trial),
        "ebookSection": _section_done(learner, trial),
    }


def is_all_completed(learner, at=None) -> bool:
    trial = resolve(at)
    if trial.is_empty:
        return False

    done = progress_of(learner, at)
    return all(state for state in done.values() if state is not None)


def _chapter_done(learner, trial: TrialContent, at=None) -> bool | None:
    if trial.chapter is None:
        return None

    lessons = set(
        services.live_subchapters_of(trial.chapter, at)
        .filter(pk__in=services.live_subchapters(at=at))
        .values_list("pk", flat=True)
    )
    if not lessons:
        return None
    return lessons <= trial_progress.completed_lesson_ids(learner)


def _clip_done(learner, trial: TrialContent) -> bool | None:
    if trial.clip is None:
        return None

    guest = trial_progress.guest_of(learner)
    if guest is not None:
        return any(not row.result.get("voided") for row in guest.progress.filter(clip=trial.clip))
    if trial_progress.account_of(learner) is None:
        return False
    return HazardAttempt.objects.filter(student=learner, clip=trial.clip, voided=False).exists()


def _exam_done(learner, trial: TrialContent) -> bool | None:
    if trial.exam is None:
        return None
    return trial_progress.sittings_taken(learner, trial.exam) > 0


def _section_done(learner, trial: TrialContent) -> bool | None:
    if trial.section is None:
        return None
    return trial.section.pk in trial_progress.sections_read_by(learner)


def reconcile(learner, at=None) -> None:
    trial = entitlement_trial.active_trial(learner)
    if trial is None:
        return

    if is_all_completed(learner, at):
        entitlement_trial.complete(trial, at)
