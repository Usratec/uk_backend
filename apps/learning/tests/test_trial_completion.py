import pytest
from django.urls import reverse

from apps.entitlements import trial
from apps.entitlements.models import TrialStatus
from apps.learning import trial_content
from apps.learning.models import GuestProgress, HazardVoidReason
from apps.learning.tests.conftest import as_guest

pytestmark = pytest.mark.django_db


def lesson_done_url(slug: str) -> str:
    return reverse("learn-lesson-complete", args=[slug])


def clip_attempt_url(slug: str) -> str:
    return reverse("learn-hazard-attempt", args=[slug])


def section_read_url(slug: str) -> str:
    return reverse("learn-ebook-section-read", args=[slug])


def exam_submit_url(slug: str) -> str:
    return reverse("learn-exam-submit", args=[slug])


@pytest.fixture
def on_trial(api, guest, trial_world):
    session, token = guest
    started = trial.start(session)
    return as_guest(api, token), session, started, trial_world


def finish_lesson(client, world):
    return client.post(lesson_done_url(world["lesson"].slug))


def finish_clip(client, world):
    return client.post(clip_attempt_url(world["clip"].slug), {"clicks": [11.0]}, format="json")


def finish_section(client, world):
    return client.post(section_read_url(world["section"].slug))


def finish_exam(client, world):
    return client.post(
        exam_submit_url(world["exam"].slug),
        {"answers": {str(world["question"].pk): ["a"]}},
        format="json",
    )


class TestPartialProgress:
    def test_finishing_one_item_does_not_end_the_trial(self, on_trial):
        client, _session, started, world = on_trial

        finish_lesson(client, world)

        started.refresh_from_db()
        assert started.status == TrialStatus.ACTIVE

    def test_finishing_three_items_does_not_end_the_trial(self, on_trial):
        client, _session, started, world = on_trial

        finish_lesson(client, world)
        finish_clip(client, world)
        finish_section(client, world)

        started.refresh_from_db()
        assert started.status == TrialStatus.ACTIVE

    def test_the_trial_is_still_open_for_the_items_left(self, on_trial):
        client, _session, _started, world = on_trial

        finish_lesson(client, world)

        assert client.get(reverse("learn-hazard-clip", args=[world["clip"].slug])).status_code == 200

    def test_progress_is_reported_item_by_item(self, on_trial):
        client, _session, _started, world = on_trial

        finish_lesson(client, world)

        progress = client.get(reverse("learn-trial")).data["progress"]
        assert progress["chapter"] is True
        assert progress["hazardClip"] is False
        assert progress["mockTest"] is False
        assert progress["ebookSection"] is False


class TestEarlyCompletion:
    def test_finishing_all_four_ends_the_trial(self, on_trial):
        client, _session, started, world = on_trial

        finish_lesson(client, world)
        finish_clip(client, world)
        finish_section(client, world)
        finish_exam(client, world)

        started.refresh_from_db()
        assert started.status == TrialStatus.COMPLETED
        assert started.completed_at is not None

    def test_completion_revokes_the_trial_s_access(self, on_trial):
        client, _session, _started, world = on_trial

        finish_lesson(client, world)
        finish_clip(client, world)
        finish_section(client, world)
        finish_exam(client, world)

        assert client.get(reverse("learn-lesson", args=[world["lesson"].slug])).status_code == 402

    def test_the_results_already_earned_are_kept(self, on_trial):
        client, session, _started, world = on_trial

        finish_lesson(client, world)
        finish_clip(client, world)
        finish_section(client, world)
        finish_exam(client, world)

        rows = GuestProgress.objects.filter(session=session)
        assert rows.filter(subchapter__isnull=False).exists()
        assert rows.filter(section__isnull=False).exists()
        assert rows.filter(clip__isnull=False).exists()
        assert rows.filter(exam__isnull=False).exists()

    def test_repeating_a_completion_leaves_the_state_alone(self, on_trial):
        client, session, started, world = on_trial

        finish_lesson(client, world)
        finish_clip(client, world)
        finish_section(client, world)
        finish_exam(client, world)
        started.refresh_from_db()
        first_time = started.completed_at

        for _ in range(3):
            client.post(lesson_done_url(world["lesson"].slug))
            trial_content.reconcile(session)

        started.refresh_from_db()
        assert started.completed_at == first_time

    def test_completing_an_already_expired_trial_leaves_it_expired(self, on_trial):
        from apps.learning.tests.conftest import expire

        _client, _session, started, _world = on_trial
        expire(started)

        trial.complete(started)

        started.refresh_from_db()
        assert started.status == TrialStatus.EXPIRED
        assert started.completed_at is None


class TestWhatCountsAsDone:
    def test_a_voided_clip_attempt_does_not_count(self, on_trial):
        client, session, _started, world = on_trial
        clip = world["clip"]
        GuestProgress.objects.create(
            session=session,
            clip=clip,
            result={"score": 0, "topScore": clip.top_score, "voided": True, "voidReason": HazardVoidReason.BURST},
        )

        assert trial_content.progress_of(session)["hazardClip"] is False

    def test_opening_a_lesson_is_not_finishing_it(self, on_trial):
        client, session, _started, world = on_trial

        client.get(reverse("learn-lesson", args=[world["lesson"].slug]))

        assert trial_content.progress_of(session)["chapter"] is False

    def test_opening_a_mock_test_is_not_sitting_it(self, on_trial):
        client, session, _started, world = on_trial

        client.get(reverse("learn-exam", args=[world["exam"].slug]))

        assert trial_content.progress_of(session)["mockTest"] is False

    def test_an_abandoned_sitting_was_never_recorded(self, on_trial):
        client, session, _started, world = on_trial

        client.get(reverse("learn-exam", args=[world["exam"].slug]))

        assert not GuestProgress.objects.filter(session=session, exam__isnull=False).exists()
        assert trial_content.progress_of(session)["mockTest"] is False

    def test_a_second_chapter_being_finished_is_nothing_to_do_with_the_trial(self, on_trial):
        client, session, started, world = on_trial

        GuestProgress.objects.create(session=session, subchapter=world["other_lesson"])
        finish_clip(client, world)
        finish_section(client, world)
        finish_exam(client, world)

        started.refresh_from_db()
        assert started.status == TrialStatus.ACTIVE


class TestAnEmptyTrial:
    def test_a_trial_with_no_content_is_never_complete(self, guest):
        session, _token = guest

        trial.start(session)

        assert trial_content.is_all_completed(session) is False

    def test_a_trial_with_no_content_grants_nothing(self, api, guest):
        from apps.catalog.models import Feature

        session, _token = guest
        trial.start(session)

        assert trial.grants(session, Feature.LESSONS) is False

    def test_an_item_that_is_not_published_is_not_waited_for(self, on_trial):
        from apps.core.models import PublishStatus
        from apps.learning.models import HazardClip

        client, session, started, world = on_trial
        HazardClip.objects.filter(pk__in=[world["clip"].pk, world["other_clip"].pk]).update(status=PublishStatus.DRAFT)

        finish_lesson(client, world)
        finish_section(client, world)
        finish_exam(client, world)

        started.refresh_from_db()
        assert started.status == TrialStatus.COMPLETED


class TestALessonWithNothingLiveInIt:
    def test_it_is_not_waited_for(self, on_trial):
        from apps.core.models import PublishStatus
        from apps.learning.models import Subchapter

        client, _session, started, world = on_trial
        Subchapter.objects.create(
            chapter=world["chapter"],
            slug="empty-lesson",
            title="Empty lesson",
            minutes=5,
            order=2,
            status=PublishStatus.PUBLISHED,
        )

        finish_lesson(client, world)
        finish_clip(client, world)
        finish_section(client, world)
        finish_exam(client, world)

        started.refresh_from_db()
        assert started.status == TrialStatus.COMPLETED

    def test_opening_it_is_still_a_404(self, on_trial):
        from apps.core.models import PublishStatus
        from apps.learning.models import Subchapter

        client, _session, _started, world = on_trial
        Subchapter.objects.create(
            chapter=world["chapter"],
            slug="empty-lesson",
            title="Empty lesson",
            minutes=5,
            order=2,
            status=PublishStatus.PUBLISHED,
        )

        assert client.get(reverse("learn-lesson", args=["empty-lesson"])).status_code == 404
