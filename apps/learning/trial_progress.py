from apps.accounts.models import GuestSession, User
from apps.learning import services
from apps.learning.models import GuestProgress, HazardClip, PracticeExam


def account_of(learner) -> User | None:
    return learner if isinstance(learner, User) and learner.pk is not None else None


def guest_of(learner) -> GuestSession | None:
    return learner if isinstance(learner, GuestSession) and learner.pk is not None else None


def _rows(guest: GuestSession, **which):
    return GuestProgress.objects.filter(session=guest, **which)


def mark_lesson_done(learner, subchapter) -> None:
    guest = guest_of(learner)
    if guest is None:
        services.mark_lesson_done(learner, subchapter)
        return
    GuestProgress.objects.get_or_create(session=guest, subchapter=subchapter)


def mark_section_read(learner, section) -> None:
    guest = guest_of(learner)
    if guest is None:
        services.mark_section_read(learner, section)
        return
    GuestProgress.objects.get_or_create(session=guest, section=section)


def record_hazard_attempt(learner, clip: HazardClip, result: dict) -> None:
    guest = guest_of(learner)
    if guest is None:
        services.record_hazard_attempt(learner, clip, result)
        return
    GuestProgress.objects.create(session=guest, clip=clip, result=result)


def record_sitting(learner, exam: PracticeExam, result: dict, time_taken_seconds=None, subscription=None):
    taken = services.time_taken_for(exam, time_taken_seconds)

    guest = guest_of(learner)
    if guest is None:
        attempt = services.record_sitting(learner, exam, result, time_taken_seconds, subscription=subscription)
        return attempt.pk, attempt.time_taken_seconds

    GuestProgress.objects.create(session=guest, exam=exam, result={**result, "timeTakenSeconds": taken})
    return None, taken


def open_exam_session(learner, exam: PracticeExam):
    user = account_of(learner)
    if user is None:
        return None
    return services.open_exam_session(user, exam)


def record_answer(learner, question, correct: bool) -> None:
    user = account_of(learner)
    if user is None:
        return
    services.record_answer(user, question, correct)


def completed_lesson_ids(learner) -> set[int]:
    if account_of(learner) is not None:
        return services.completed_lesson_ids(learner)
    guest = guest_of(learner)
    if guest is None:
        return set()
    return set(_rows(guest, subchapter__isnull=False).values_list("subchapter_id", flat=True))


def sections_read_by(learner) -> set[int]:
    if account_of(learner) is not None:
        return services.sections_read_by(learner)
    guest = guest_of(learner)
    if guest is None:
        return set()
    return set(_rows(guest, section__isnull=False).values_list("section_id", flat=True))


def hazard_stats_for(learner, clips) -> dict[int, dict]:
    if account_of(learner) is not None:
        return services.hazard_stats_for(learner, clips)

    stats = {clip.pk: dict(services.NO_ATTEMPTS_YET) for clip in clips}
    guest = guest_of(learner)
    if guest is None or not stats:
        return stats

    for row in _rows(guest, clip__in=list(stats)):
        seen = stats[row.clip_id]
        attempts = seen["attempts"] or 0
        best = seen["bestScore"] or 0
        stats[row.clip_id] = {
            "attempts": attempts + 1,
            "bestScore": max(best, row.result.get("score") or 0),
        }
    return stats


def history_for(learner, exams) -> dict[int, dict]:
    if account_of(learner) is not None:
        return services.history_for(learner, exams)

    guest = guest_of(learner)
    if guest is None or not exams:
        return {}

    history: dict[int, dict] = {}
    for row in _rows(guest, exam__in=[exam.pk for exam in exams]):
        marked = row.result
        history[row.exam_id] = {
            "attempts": 1,
            "bestPercent": services.percent_of(marked.get("score") or 0, marked.get("total") or 0),
            "lastAttemptId": None,
        }
    return history


def sittings_taken(learner, exam: PracticeExam) -> int:
    if account_of(learner) is not None:
        return services.attempts_of(learner, exam).count()
    guest = guest_of(learner)
    return 0 if guest is None else _rows(guest, exam=exam).count()


def video_positions_for(learner, contents) -> dict[int, dict]:
    if account_of(learner) is None:
        return {}
    return services.video_positions_for(learner, contents)


def resumable_videos_by_lesson(learner, subchapters) -> dict[int, dict]:
    if account_of(learner) is None:
        return {}
    return services.resumable_videos_by_lesson(learner, subchapters)


def mastery_by_chapter(learner, chapters) -> dict[int, dict]:
    return services.mastery_by_chapter(account_of(learner), chapters)


def progress_summary(learner) -> dict:
    if account_of(learner) is not None:
        return services.progress_summary(learner)

    guest = guest_of(learner)
    rows = _rows(guest) if guest is not None else GuestProgress.objects.none()
    clips = [row for row in rows if row.clip_id]
    sittings = [row for row in rows if row.exam_id]
    passed = [row for row in sittings if row.result.get("passed")]

    return {
        "streak": 0,
        "longestStreak": 0,
        "badges": [],
        "studyDays": len({row.recorded_at.date() for row in rows}),
        "lastStudiedOn": max((row.recorded_at.date() for row in rows), default=None),
        "questionsAnswered": 0,
        "questionsLearnt": 0,
        "mastery": 0,
        "lessonsCompleted": len([row for row in rows if row.subchapter_id]),
        "sectionsRead": len([row for row in rows if row.section_id]),
        "mockAttempts": len(sittings),
        "mocksPassed": len(passed),
        "bestMockScore": max((row.result.get("score") or 0 for row in sittings), default=None),
        "practiceAttempts": 0,
        "practiceExamsPassed": 0,
        "bestPracticeScore": None,
        "bestPracticeCorrect": None,
        "bestPracticeTotal": None,
        "hazardAttempts": len(clips),
        "bestHazardScore": max((row.result.get("score") or 0 for row in clips), default=None),
    }
