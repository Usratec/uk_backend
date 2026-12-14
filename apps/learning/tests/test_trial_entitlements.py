from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.entitlements import trial
from apps.entitlements.models import TrialStatus
from apps.learning.api import PLAN_NEEDED
from apps.learning.models import GuestProgress, MockAttempt
from apps.learning.tests.conftest import PASSWORD, as_guest, expire, sign_in

pytestmark = pytest.mark.django_db

EXAMS_URL = reverse("learn-exams")
EBOOK_URL = reverse("learn-ebook")
HAZARD_URL = reverse("learn-hazard-clips")
PRACTICE_URL = reverse("learn-practice")
PROGRESS_URL = reverse("learn-progress")


def lesson_url(slug: str) -> str:
    return reverse("learn-lesson", args=[slug])


def clip_url(slug: str) -> str:
    return reverse("learn-hazard-clip", args=[slug])


def exam_url(slug: str) -> str:
    return reverse("learn-exam", args=[slug])


def ebook_url(slug: str) -> str:
    return reverse("learn-ebook-detail", args=[slug])


@pytest.fixture
def on_trial(api, guest, trial_world):
    session, token = guest
    trial.start(session)
    return as_guest(api, token), session, trial_world


class TestWhatIsUnlocked:
    def test_the_first_chapter_s_lesson_is_readable(self, on_trial):
        client, _session, world = on_trial

        response = client.get(lesson_url(world["lesson"].slug))

        assert response.status_code == 200
        assert response.data["lesson"]["blocks"]

    def test_the_first_hazard_clip_is_watchable(self, on_trial):
        client, _session, world = on_trial

        assert client.get(clip_url(world["clip"].slug)).status_code == 200

    def test_the_first_mock_test_can_be_started(self, on_trial):
        client, _session, world = on_trial

        response = client.get(exam_url(world["exam"].slug))

        assert response.status_code == 200
        assert response.data["questions"]

    def test_the_first_ebook_chapter_is_readable(self, on_trial):
        client, _session, world = on_trial

        response = client.get(ebook_url(world["ebook"].slug))

        assert response.status_code == 200
        assert [section["slug"] for section in response.data["sections"]] == [world["section"].slug]


class TestWhatStaysLocked:
    def test_a_second_chapter_s_lesson_is_refused(self, on_trial):
        client, _session, world = on_trial

        assert client.get(lesson_url(world["other_lesson"].slug)).status_code == 402

    def test_only_the_trial_clip_is_listed(self, on_trial):
        client, _session, world = on_trial

        listed = client.get(HAZARD_URL).data["clips"]

        assert [clip["slug"] for clip in listed] == [world["clip"].slug]

    def test_a_second_hazard_clip_asks_for_a_plan(self, on_trial):
        client, _session, world = on_trial

        response = client.get(clip_url(world["other_clip"].slug))

        assert response.status_code == 402
        assert response.data == {"detail": PLAN_NEEDED}

    def test_a_second_clip_cannot_be_attempted_either(self, on_trial):
        client, _session, world = on_trial
        url = reverse("learn-hazard-attempt", args=[world["other_clip"].slug])

        response = client.post(url, {"clicks": [10.5]}, format="json")

        assert response.status_code == 402
        assert response.data == {"detail": PLAN_NEEDED}

    def test_only_the_trial_mock_test_is_listed(self, on_trial):
        client, _session, world = on_trial

        listed = client.get(EXAMS_URL).data["exams"]

        assert [exam["slug"] for exam in listed] == [world["exam"].slug]

    def test_a_second_mock_test_asks_for_a_plan(self, on_trial):
        client, _session, world = on_trial

        response = client.get(exam_url(world["other_exam"].slug))

        assert response.status_code == 402
        assert response.data == {"detail": PLAN_NEEDED}

    def test_a_second_mock_test_cannot_be_submitted(self, on_trial):
        client, _session, world = on_trial
        url = reverse("learn-exam-submit", args=[world["other_exam"].slug])

        response = client.post(url, {"answers": {}}, format="json")

        assert response.status_code == 402
        assert response.data == {"detail": PLAN_NEEDED}

    def test_only_the_trial_ebook_chapter_comes_back(self, on_trial):
        client, _session, world = on_trial

        sections = client.get(ebook_url(world["ebook"].slug)).data["sections"]

        assert [section["slug"] for section in sections] == [world["section"].slug]

    def test_a_second_ebook_chapter_cannot_be_marked_read(self, on_trial):
        client, _session, world = on_trial
        url = reverse("learn-ebook-section-read", args=[world["other_section"].slug])

        assert client.post(url).status_code == 402

    def test_the_practice_endpoint_is_not_part_of_the_trial(self, on_trial):
        """The four items are a chapter, a clip, a paper and an e-book chapter. Practice is not."""
        client, _session, _world = on_trial

        assert client.get(PRACTICE_URL, {"count": 50}).status_code == 401

    def test_the_road_signs_are_not_part_of_the_trial_either(self, on_trial):
        client, _session, _world = on_trial

        assert client.get(reverse("learn-signs")).status_code == 401

    def test_the_offline_pack_stays_closed_to_a_guest(self, on_trial):
        client, _session, _world = on_trial

        assert client.get(reverse("learn-offline-practice")).status_code == 401


class TestOnlyOneSitting:
    def test_the_trial_allows_one_sitting_of_its_paper(self, on_trial):
        client, session, world = on_trial
        url = reverse("learn-exam-submit", args=[world["exam"].slug])

        first = client.post(url, {"answers": {str(world["question"].pk): ["a"]}}, format="json")

        assert first.status_code == 200
        assert GuestProgress.objects.filter(session=session, exam__isnull=False).count() == 1
        # No MockAttempt yet: the account's history is written when they save their progress.
        assert MockAttempt.objects.count() == 0

    def test_a_second_sitting_is_refused(self, on_trial):
        client, session, world = on_trial
        url = reverse("learn-exam-submit", args=[world["exam"].slug])
        answers = {"answers": {str(world["question"].pk): ["b"]}}

        client.post(url, answers, format="json")
        second = client.post(url, answers, format="json")

        assert second.status_code == 402
        assert GuestProgress.objects.filter(session=session, exam__isnull=False).count() == 1

    def test_a_trial_sitting_has_no_attempt_to_reopen_yet(self, on_trial):
        client, _session, world = on_trial
        url = reverse("learn-exam-submit", args=[world["exam"].slug])

        response = client.post(url, {"answers": {str(world["question"].pk): ["a"]}}, format="json")

        assert response.data["attemptId"] is None

    def test_the_listing_reports_one_sitting_remaining(self, on_trial):
        client, _session, _world = on_trial

        assert client.get(EXAMS_URL).data["sittingsRemaining"] == 1


class TestExpiry:
    def test_everything_locks_the_moment_the_48_hours_are_up(self, api, guest, trial_world):
        session, token = guest
        expire(trial.start(session))
        client = as_guest(api, token)

        assert client.get(lesson_url(trial_world["lesson"].slug)).status_code == 402
        assert client.get(clip_url(trial_world["clip"].slug)).status_code == 402
        assert client.get(exam_url(trial_world["exam"].slug)).status_code == 402
        assert client.get(ebook_url(trial_world["ebook"].slug)).status_code == 402

    def test_a_trial_is_still_active_one_minute_before_it_ends(self, api, guest, trial_world):
        from apps.entitlements.models import Trial

        session, token = guest
        started = trial.start(session)
        Trial.objects.filter(pk=started.pk).update(expires_at=timezone.now() + timedelta(minutes=1))

        assert as_guest(api, token).get(lesson_url(trial_world["lesson"].slug)).status_code == 200

    def test_it_is_expired_exactly_at_the_boundary(self, guest):
        from apps.entitlements.models import Trial

        session, _token = guest
        started = trial.start(session)
        Trial.objects.filter(pk=started.pk).update(expires_at=timezone.now())
        started.refresh_from_db()

        assert started.status == TrialStatus.EXPIRED
        assert started.seconds_remaining == 0

    def test_it_stays_expired_however_many_times_it_is_asked(self, api, guest, trial_world):
        session, token = guest
        expire(trial.start(session))
        client = as_guest(api, token)

        for _ in range(3):
            assert client.get(lesson_url(trial_world["lesson"].slug)).status_code == 402

    def test_a_client_clock_cannot_extend_it(self, api, guest, trial_world):
        session, token = guest
        expire(trial.start(session))

        client = as_guest(api, token)
        client.credentials(HTTP_X_GUEST_TOKEN=token, HTTP_DATE="Mon, 01 Jan 2001 00:00:00 GMT")

        assert client.get(lesson_url(trial_world["lesson"].slug)).status_code == 402

    def test_the_duration_is_48_hours_whatever_the_server_timezone(self, settings, guest):
        session, _token = guest
        started = trial.start(session)
        length = started.expires_at - started.started_at

        settings.TIME_ZONE = "Pacific/Kiritimati"
        started.refresh_from_db()

        assert started.expires_at - started.started_at == length
        assert length == timedelta(hours=48)


class TestCompletedTrials:
    def test_a_completed_trial_opens_nothing(self, api, guest, trial_world):
        session, token = guest
        trial.complete(trial.start(session))

        assert as_guest(api, token).get(lesson_url(trial_world["lesson"].slug)).status_code == 402

    def test_the_progress_already_recorded_is_not_deleted(self, api, guest, trial_world):
        from apps.learning.models import GuestProgress

        session, token = guest
        started = trial.start(session)
        client = as_guest(api, token)
        client.post(reverse("learn-lesson-complete", args=[trial_world["lesson"].slug]))

        trial.complete(started)

        assert GuestProgress.objects.filter(session=session, subchapter__isnull=False).count() == 1


class TestExistingCustomersAreUnaffected:
    def test_a_subscriber_still_sees_every_chapter(self, api, student, trial_world):
        response = sign_in(api, student("premium")).get(reverse("learn-topics"))

        slugs = [topic["slug"] for topic in response.data["topics"]]
        assert slugs == [trial_world["chapter"].slug, trial_world["other_chapter"].slug]

    def test_a_subscriber_still_sees_every_hazard_clip(self, api, student, trial_world):
        listed = sign_in(api, student()).get(HAZARD_URL).data["clips"]

        assert len(listed) == 2

    def test_a_subscriber_still_sees_every_mock_test(self, api, student, trial_world):
        listed = sign_in(api, student()).get(EXAMS_URL).data["exams"]

        assert len(listed) == 2

    def test_a_subscriber_still_reads_the_whole_ebook(self, api, student, trial_world):
        response = sign_in(api, student()).get(ebook_url(trial_world["ebook"].slug))

        assert len(response.data["sections"]) == 2

    def test_a_subscriber_who_also_has_a_trial_keeps_their_purchase_s_access(self, api, student, trial_world):
        from apps.entitlements.models import TRIAL_DURATION, Trial

        buyer = student("premium")
        now = timezone.now()
        Trial.objects.create(user=buyer, started_at=now, expires_at=now + TRIAL_DURATION)

        response = sign_in(api, buyer).get(ebook_url(trial_world["ebook"].slug))

        assert len(response.data["sections"]) == 2

    def test_a_lapsed_subscriber_is_still_refused(self, api, student, trial_world):
        from datetime import timedelta

        from apps.entitlements.models import Subscription

        lapsed = student()
        Subscription.objects.filter(user=lapsed).update(package_expires_at=timezone.now() - timedelta(days=1))

        assert sign_in(api, lapsed).get(lesson_url(trial_world["lesson"].slug)).status_code == 402


class TestNobodyAtAll:
    def test_a_visitor_with_no_trial_reaches_no_material(self, api, trial_world):
        assert api.get(lesson_url(trial_world["lesson"].slug)).status_code == 401
        assert api.get(clip_url(trial_world["clip"].slug)).status_code == 401
        assert api.get(exam_url(trial_world["exam"].slug)).status_code == 401
        assert api.get(ebook_url(trial_world["ebook"].slug)).status_code == 401
        assert api.get(PROGRESS_URL).status_code == 401

    def test_an_unknown_guest_token_reaches_no_material(self, api, trial_world):
        assert as_guest(api, "made-up").get(lesson_url(trial_world["lesson"].slug)).status_code == 401

    def test_a_guest_session_without_a_trial_reaches_no_material(self, api, guest, trial_world):
        _session, token = guest

        assert as_guest(api, token).get(lesson_url(trial_world["lesson"].slug)).status_code == 402

    def test_a_claimed_guest_token_stops_opening_material(self, api, guest, trial_world):
        from apps.accounts.models import User

        session, token = guest
        trial.start(session)
        user = User.objects.create_user(email="claimer@example.com", password=PASSWORD, first_name="Cal")
        from apps.accounts import guest_services

        guest_services.claim(guest=session, user=user)

        assert as_guest(api, token).get(lesson_url(trial_world["lesson"].slug)).status_code == 401


class TestCheckingAnAnswer:
    def test_a_guest_may_check_an_answer_in_the_trial_chapter(self, on_trial):
        client, _session, world = on_trial

        response = client.post(
            reverse("learn-answer"),
            {"questionId": world["question"].pk, "selected": ["a"]},
            format="json",
        )

        assert response.status_code == 200
        assert response.data["correct"] is True

    def test_checking_an_answer_records_nothing_against_a_guest(self, on_trial):
        from apps.learning.models import QuestionAttempt

        client, _session, world = on_trial

        client.post(
            reverse("learn-answer"),
            {"questionId": world["question"].pk, "selected": ["a"]},
            format="json",
        )

        assert QuestionAttempt.objects.count() == 0

    def test_a_question_outside_the_trial_chapter_is_not_found(self, on_trial):
        client, _session, world = on_trial

        response = client.post(
            reverse("learn-answer"),
            {"questionId": world["other_question"].pk, "selected": ["a"]},
            format="json",
        )

        assert response.status_code == 404


class TestTheTrialMockTestSClips:
    def test_every_clip_in_the_trial_mock_test_plays(self, on_trial):
        from apps.learning import media_processing

        _client, session, world = on_trial
        world["exam"].exam_clips.create(clip=world["other_clip"], order=2)

        assert media_processing.may_watch(student=session, asset=world["other_clip"].media) is True

    def test_a_clip_in_no_trial_content_still_does_not_play(self, on_trial):
        from apps.learning import media_processing

        _client, session, world = on_trial

        assert media_processing.may_watch(student=session, asset=world["other_clip"].media) is False


class TestTheShelfFollowsTheTrial:
    def test_a_compact_e_book_is_on_the_shelf_when_the_trial_opens_it(self, on_trial):
        from apps.learning.models import Ebook, EbookEdition

        client, _session, world = on_trial
        Ebook.objects.filter(pk=world["ebook"].pk).update(edition=EbookEdition.COMPACT)

        response = client.get(EBOOK_URL)

        assert response.status_code == 200
        assert [book["slug"] for book in response.data["ebooks"]] == [world["ebook"].slug]

    def test_somebody_with_neither_a_plan_nor_a_trial_still_sees_the_full_edition_only(self, api, trial_world):
        from apps.accounts.models import User
        from apps.learning.models import Ebook, EbookEdition

        Ebook.objects.filter(pk=trial_world["ebook"].pk).update(edition=EbookEdition.COMPACT)
        browsing = User.objects.create_user(email="browsing@example.com", password=PASSWORD, first_name="Bo")

        response = sign_in(api, browsing).get(EBOOK_URL)

        assert response.data["ebooks"] == []
