from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.entitlements import trial
from apps.entitlements.models import Subscription
from apps.learning import services
from apps.learning.models import ExamSession, ExamSessionStatus, MockAttempt, PracticeExam
from apps.learning.tests.conftest import as_guest, sign_in
from apps.learning.tests.test_exam_attempts import submit

pytestmark = pytest.mark.django_db

SESSIONS_URL = reverse("learn-exam-sessions")


def exam_url(slug: str) -> str:
    return reverse("learn-exam", args=[slug])


def progress_url(session_id: int) -> str:
    return reverse("learn-exam-session-progress", args=[session_id])


def abandon_url(session_id: int) -> str:
    return reverse("learn-exam-session-abandon", args=[session_id])


def start(api, student, exam):
    return sign_in(api, student).get(exam_url(exam.slug))


class TestStartingASitting:
    def test_opening_an_exam_creates_the_attempt_at_once(self, api, student, live_exam):
        learner = student()

        response = start(api, learner, live_exam)

        assert response.status_code == 200
        session = ExamSession.objects.get(student=learner, exam=live_exam)
        assert session.status == ExamSessionStatus.IN_PROGRESS
        assert response.data["session"]["id"] == session.pk
        assert response.data["session"]["answers"] == {}
        assert response.data["session"]["revision"] == 0

    def test_nothing_is_marked_until_the_paper_is_submitted(self, api, student, live_exam):
        start(api, student(), live_exam)

        assert not MockAttempt.objects.exists()

    def test_opening_the_same_exam_twice_resumes_the_one_sitting(self, api, student, live_exam):
        learner = student()

        first = start(api, learner, live_exam).data["session"]["id"]
        second = start(api, learner, live_exam).data["session"]["id"]

        assert first == second
        assert ExamSession.objects.filter(student=learner, exam=live_exam).count() == 1

    def test_the_questions_still_come_back_as_they_did(self, api, student, live_exam):
        response = start(api, student(), live_exam)

        assert [question["key"] for question in response.data["questions"]] == ["first", "second"]
        assert response.data["exam"]["slug"] == "mock-1"

    def test_a_guest_gets_no_sitting_to_save_against(self, api, guest, trial_world):
        session, token = guest
        trial.start(session)

        response = as_guest(api, token).get(exam_url(trial_world["exam"].slug))

        assert response.status_code == 200
        assert response.data["session"] is None
        assert not ExamSession.objects.exists()


class TestSavingProgress:
    def test_an_answer_is_persisted_as_it_is_given(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]
        first = services.questions_in_exam(live_exam)[0]

        response = sign_in(api, learner).post(
            progress_url(session["id"]),
            {"answers": {str(first.pk): ["a"]}, "currentIndex": 1, "elapsedSeconds": 30, "revision": 0},
            format="json",
        )

        assert response.status_code == 200
        saved = ExamSession.objects.get(pk=session["id"])
        assert saved.answers == {str(first.pk): ["a"]}
        assert saved.current_index == 1
        assert saved.elapsed_seconds == 30
        assert saved.revision == 1

    def test_changing_an_answer_keeps_the_latest(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]
        first = services.questions_in_exam(live_exam)[0]
        client = sign_in(api, learner)

        client.post(progress_url(session["id"]), {"answers": {str(first.pk): ["a"]}, "revision": 0}, format="json")
        client.post(progress_url(session["id"]), {"answers": {str(first.pk): ["c"]}, "revision": 1}, format="json")

        assert ExamSession.objects.get(pk=session["id"]).answers == {str(first.pk): ["c"]}

    def test_navigating_without_answering_leaves_the_answers_alone(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]
        first = services.questions_in_exam(live_exam)[0]
        client = sign_in(api, learner)

        client.post(progress_url(session["id"]), {"answers": {str(first.pk): ["a"]}, "revision": 0}, format="json")
        client.post(progress_url(session["id"]), {"currentIndex": 1, "revision": 1}, format="json")

        saved = ExamSession.objects.get(pk=session["id"])
        assert saved.answers == {str(first.pk): ["a"]}
        assert saved.current_index == 1

    def test_hazard_clicks_are_persisted(self, api, student, mock_with_clips):
        learner = student("premium")
        session = start(api, learner, mock_with_clips).data["session"]

        sign_in(api, learner).post(
            progress_url(session["id"]), {"hazardClicks": {"country-lane": [4.2]}, "revision": 0}, format="json"
        )

        assert ExamSession.objects.get(pk=session["id"]).hazard_clicks == {"country-lane": [4.2]}

    def test_a_stale_save_is_refused_rather_than_overwriting_newer_progress(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]
        first = services.questions_in_exam(live_exam)[0]
        client = sign_in(api, learner)

        client.post(
            progress_url(session["id"]),
            {"answers": {str(first.pk): ["a"]}, "revision": 0},
            format="json",
        )
        stale = client.post(
            progress_url(session["id"]),
            {"answers": {}, "revision": 0},
            format="json",
        )

        assert stale.status_code == 409
        assert stale.data["session"]["answers"] == {str(first.pk): ["a"]}
        assert ExamSession.objects.get(pk=session["id"]).answers == {str(first.pk): ["a"]}

    def test_a_save_without_a_revision_is_refused(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]

        response = sign_in(api, learner).post(progress_url(session["id"]), {"currentIndex": 1}, format="json")

        assert response.status_code == 400
        assert "revision" in response.data
        saved = ExamSession.objects.get(pk=session["id"])
        assert saved.current_index == 0
        assert saved.revision == 0

    def test_another_students_sitting_cannot_be_saved_to(self, api, student, live_exam):
        owner = student()
        intruder = student("premium")
        session = start(api, owner, live_exam).data["session"]

        response = sign_in(api, intruder).post(progress_url(session["id"]), {"currentIndex": 5}, format="json")

        assert response.status_code == 404
        assert ExamSession.objects.get(pk=session["id"]).current_index == 0

    def test_too_many_answers_are_refused(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]

        response = sign_in(api, learner).post(
            progress_url(session["id"]),
            {"answers": {str(index): ["a"] for index in range(201)}},
            format="json",
        )

        assert response.status_code == 400
        assert ExamSession.objects.get(pk=session["id"]).answers == {}

    def test_a_wild_elapsed_time_is_cut_back_rather_than_stored(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]

        sign_in(api, learner).post(
            progress_url(session["id"]), {"elapsedSeconds": 10**9, "revision": 0}, format="json"
        )

        assert ExamSession.objects.get(pk=session["id"]).elapsed_seconds == live_exam.time_limit_seconds

    def test_a_negative_elapsed_time_is_refused(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]

        response = sign_in(api, learner).post(progress_url(session["id"]), {"elapsedSeconds": -1}, format="json")

        assert response.status_code == 400

    def test_saving_against_a_sitting_that_is_not_there_is_a_404(self, api, student):
        assert sign_in(api, student()).post(progress_url(999_999), {"currentIndex": 1}).status_code == 404

    def test_signing_in_is_required(self, api, student, live_exam):
        session = start(api, student(), live_exam).data["session"]
        api.force_authenticate(user=None)

        assert api.post(progress_url(session["id"]), {"currentIndex": 1}, format="json").status_code == 401


class TestResuming:
    def test_an_unfinished_sitting_is_listed_for_another_device_to_pick_up(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]
        first = services.questions_in_exam(live_exam)[0]
        sign_in(api, learner).post(
            progress_url(session["id"]),
            {"answers": {str(first.pk): ["a"]}, "currentIndex": 1, "elapsedSeconds": 90, "revision": 0},
            format="json",
        )

        listed = sign_in(api, learner).get(SESSIONS_URL).data["sessions"]

        assert len(listed) == 1
        assert listed[0]["examSlug"] == "mock-1"
        assert listed[0]["answers"] == {str(first.pk): ["a"]}
        assert listed[0]["currentIndex"] == 1
        assert listed[0]["elapsedSeconds"] == 90
        assert listed[0]["answeredCount"] == 1

    def test_reopening_the_exam_hands_back_the_saved_answers(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]
        first = services.questions_in_exam(live_exam)[0]
        sign_in(api, learner).post(
            progress_url(session["id"]),
            {"answers": {str(first.pk): ["a"]}, "currentIndex": 1, "revision": 0},
            format="json",
        )

        resumed = start(api, learner, live_exam).data["session"]

        assert resumed["id"] == session["id"]
        assert resumed["answers"] == {str(first.pk): ["a"]}
        assert resumed["currentIndex"] == 1

    def test_one_students_sittings_are_never_listed_for_another(self, api, student, live_exam):
        owner = student()
        start(api, owner, live_exam)

        listed = sign_in(api, student("premium")).get(SESSIONS_URL).data["sessions"]

        assert listed == []

    def test_a_sitting_can_be_given_up(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]

        response = sign_in(api, learner).post(abandon_url(session["id"]))

        assert response.status_code == 200
        assert response.data["session"]["status"] == ExamSessionStatus.ABANDONED
        assert sign_in(api, learner).get(SESSIONS_URL).data["sessions"] == []

    def test_a_sitting_given_up_cannot_be_saved_to_again(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]
        sign_in(api, learner).post(abandon_url(session["id"]))

        assert sign_in(api, learner).post(progress_url(session["id"]), {"currentIndex": 2}).status_code == 404


class TestSubmitting:
    def test_submitting_completes_the_sitting_rather_than_starting_another(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]

        result = submit(api, learner, live_exam, right=2)

        assert result.status_code == 200
        closed = ExamSession.objects.get(pk=session["id"])
        assert closed.status == ExamSessionStatus.COMPLETED
        assert closed.attempt_id == result.data["attemptId"]
        assert closed.finished_at is not None
        assert ExamSession.objects.filter(student=learner).count() == 1

    def test_a_completed_sitting_is_no_longer_offered_as_unfinished(self, api, student, live_exam):
        learner = student()
        start(api, learner, live_exam)

        submit(api, learner, live_exam, right=2)

        assert sign_in(api, learner).get(SESSIONS_URL).data["sessions"] == []

    def test_a_retake_opens_a_sitting_of_its_own(self, api, student, live_exam):
        learner = student("premium")
        first = start(api, learner, live_exam).data["session"]["id"]
        submit(api, learner, live_exam, right=1)

        second = start(api, learner, live_exam).data["session"]["id"]

        assert second != first
        assert ExamSession.objects.filter(student=learner, status=ExamSessionStatus.IN_PROGRESS).count() == 1
        assert ExamSession.objects.filter(student=learner).count() == 2

    def test_submitting_without_ever_opening_the_paper_still_works(self, api, student, live_exam):
        learner = student()

        response = submit(api, learner, live_exam, right=2)

        assert response.status_code == 200
        assert MockAttempt.objects.filter(student=learner).count() == 1
        assert not ExamSession.objects.exists()


class TestRacingDevices:
    def test_a_save_racing_a_submission_is_refused_rather_than_reopening_it(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]
        submit(api, learner, live_exam, right=2)

        late = sign_in(api, learner).post(
            progress_url(session["id"]), {"currentIndex": 1, "revision": 0}, format="json"
        )

        assert late.status_code == 404
        closed = ExamSession.objects.get(pk=session["id"])
        assert closed.status == ExamSessionStatus.COMPLETED
        assert closed.current_index == 0

    def test_a_save_that_slips_past_the_status_read_still_cannot_write_to_a_closed_sitting(
        self, api, student, live_exam
    ):
        learner = student()
        opened = start(api, learner, live_exam).data["session"]
        session = ExamSession.objects.select_related("exam").get(pk=opened["id"])
        submit(api, learner, live_exam, right=2)

        with pytest.raises(services.SessionClosedError):
            services.save_exam_session_progress(session=session, current_index=1, revision=0)

        closed = ExamSession.objects.get(pk=session.pk)
        assert closed.status == ExamSessionStatus.COMPLETED
        assert closed.current_index == 0
        assert closed.revision == 0

    def test_giving_up_never_lands_on_a_sitting_that_was_submitted_first(self, api, student, live_exam):
        learner = student()
        opened = start(api, learner, live_exam).data["session"]
        session = ExamSession.objects.get(pk=opened["id"])
        result = submit(api, learner, live_exam, right=2)

        services.abandon_exam_session(session)

        kept = ExamSession.objects.get(pk=session.pk)
        assert kept.status == ExamSessionStatus.COMPLETED
        assert kept.attempt_id == result.data["attemptId"]

    def test_a_closed_sitting_answers_409_with_its_final_state(self, api, student, live_exam):
        learner = student()
        opened = start(api, learner, live_exam).data["session"]
        session = ExamSession.objects.select_related("exam").get(pk=opened["id"])
        services.abandon_exam_session(session)
        session.status = ExamSessionStatus.IN_PROGRESS

        try:
            services.save_exam_session_progress(session=session, current_index=1, revision=0)
        except services.SessionClosedError:
            pass
        else:  # pragma: no cover - the save must not be accepted
            raise AssertionError("a closed sitting accepted a save")

        assert ExamSession.objects.get(pk=session.pk).status == ExamSessionStatus.ABANDONED


class TestTheClock:
    def test_the_elapsed_time_is_never_allowed_to_run_backwards(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]
        client = sign_in(api, learner)

        client.post(progress_url(session["id"]), {"elapsedSeconds": 600, "revision": 0}, format="json")
        back = client.post(progress_url(session["id"]), {"elapsedSeconds": 5, "revision": 1}, format="json")

        assert back.status_code == 200
        assert back.data["session"]["elapsedSeconds"] == 600
        assert ExamSession.objects.get(pk=session["id"]).elapsed_seconds == 600

    def test_the_elapsed_time_is_held_to_the_papers_own_limit(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]

        response = sign_in(api, learner).post(
            progress_url(session["id"]),
            {"elapsedSeconds": live_exam.time_limit_seconds + 5_000, "revision": 0},
            format="json",
        )

        assert response.data["session"]["elapsedSeconds"] == live_exam.time_limit_seconds

    def test_a_paper_without_a_limit_falls_back_to_a_day(self, api, student, live_exam):
        learner = student()
        PracticeExam.objects.filter(pk=live_exam.pk).update(time_limit_seconds=None)
        session = start(api, learner, live_exam).data["session"]

        response = sign_in(api, learner).post(
            progress_url(session["id"]), {"elapsedSeconds": 10**9, "revision": 0}, format="json"
        )

        assert response.data["session"]["elapsedSeconds"] == services.MAX_SESSION_ELAPSED_SECONDS


class TestExpiringOldSittings:
    def test_a_sitting_left_open_for_more_than_a_day_is_given_up_and_replaced(self, api, student, live_exam):
        learner = student()
        stale = start(api, learner, live_exam).data["session"]
        ExamSession.objects.filter(pk=stale["id"]).update(
            started_at=timezone.now() - timedelta(seconds=services.SESSION_EXPIRES_AFTER_SECONDS + 60)
        )

        fresh = start(api, learner, live_exam).data["session"]

        assert fresh["id"] != stale["id"]
        assert ExamSession.objects.get(pk=stale["id"]).status == ExamSessionStatus.ABANDONED
        assert ExamSession.objects.get(pk=stale["id"]).finished_at is not None
        assert ExamSession.objects.filter(student=learner, status=ExamSessionStatus.IN_PROGRESS).count() == 1

    def test_a_sitting_opened_today_is_resumed_rather_than_expired(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]
        ExamSession.objects.filter(pk=session["id"]).update(started_at=timezone.now() - timedelta(hours=23))

        assert start(api, learner, live_exam).data["session"]["id"] == session["id"]

    def test_expiring_leaves_other_papers_and_other_learners_alone(self, api, student, live_exam):
        learner = student()
        stranger = student("premium")
        other_paper = PracticeExam.objects.create(slug="mock-2", title="Practice exam 2")
        aged = timezone.now() - timedelta(seconds=services.SESSION_EXPIRES_AFTER_SECONDS + 60)
        elsewhere = ExamSession.objects.create(student=learner, exam=other_paper, started_at=aged)
        theirs = ExamSession.objects.create(student=stranger, exam=live_exam, started_at=aged)

        start(api, learner, live_exam)

        assert ExamSession.objects.get(pk=elsewhere.pk).status == ExamSessionStatus.IN_PROGRESS
        assert ExamSession.objects.get(pk=theirs.pk).status == ExamSessionStatus.IN_PROGRESS


class TestWhatMayBeSaved:
    def test_an_answer_to_a_question_this_exam_never_asked_is_refused(self, api, student, live_exam, make_question):
        learner = student()
        session = start(api, learner, live_exam).data["session"]
        elsewhere = make_question(key="not-in-this-paper")

        response = sign_in(api, learner).post(
            progress_url(session["id"]),
            {"answers": {str(elsewhere.pk): ["a"]}, "revision": 0},
            format="json",
        )

        assert response.status_code == 400
        assert "answers" in response.data
        assert ExamSession.objects.get(pk=session["id"]).answers == {}

    def test_a_question_unpublished_mid_sitting_does_not_block_the_rest_of_the_save(
        self, api, student, live_exam, publisher
    ):
        learner = student()
        session = start(api, learner, live_exam).data["session"]
        first, second = services.questions_in_exam(live_exam)
        services.unpublish(actor=publisher, instance=first)

        response = sign_in(api, learner).post(
            progress_url(session["id"]),
            {"answers": {str(first.pk): ["a"], str(second.pk): ["b"]}, "revision": 0},
            format="json",
        )

        assert response.status_code == 200
        assert ExamSession.objects.get(pk=session["id"]).answers == {str(first.pk): ["a"], str(second.pk): ["b"]}

    def test_clicks_on_a_clip_this_exam_never_sits_are_refused(self, api, student, mock_with_clips):
        learner = student("premium")
        session = start(api, learner, mock_with_clips).data["session"]

        response = sign_in(api, learner).post(
            progress_url(session["id"]),
            {"hazardClicks": {"some-other-clip": [1.0]}, "revision": 0},
            format="json",
        )

        assert response.status_code == 400
        assert ExamSession.objects.get(pk=session["id"]).hazard_clicks == {}

    def test_more_options_than_a_question_could_have_are_refused(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]
        first = services.questions_in_exam(live_exam)[0]

        response = sign_in(api, learner).post(
            progress_url(session["id"]),
            {"answers": {str(first.pk): ["a"] * 21}, "revision": 0},
            format="json",
        )

        assert response.status_code == 400
        assert ExamSession.objects.get(pk=session["id"]).answers == {}

    def test_an_option_id_longer_than_any_option_is_refused(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]
        first = services.questions_in_exam(live_exam)[0]

        response = sign_in(api, learner).post(
            progress_url(session["id"]),
            {"answers": {str(first.pk): ["a" * 5000]}, "revision": 0},
            format="json",
        )

        assert response.status_code == 400
        assert ExamSession.objects.get(pk=session["id"]).answers == {}

    def test_a_position_past_the_end_of_the_paper_is_refused(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]

        response = sign_in(api, learner).post(
            progress_url(session["id"]), {"currentIndex": 99, "revision": 0}, format="json"
        )

        assert response.status_code == 400
        assert ExamSession.objects.get(pk=session["id"]).current_index == 0

    def test_the_last_question_of_the_paper_is_still_a_position(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]

        response = sign_in(api, learner).post(
            progress_url(session["id"]), {"currentIndex": 1, "revision": 0}, format="json"
        )

        assert response.status_code == 200
        assert response.data["session"]["currentIndex"] == 1


class TestWhoMaySaveASitting:
    def test_a_learner_whose_plan_has_run_out_cannot_keep_writing(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]
        Subscription.objects.filter(user=learner).update(package_expires_at=timezone.now() - timedelta(days=1))

        saved = sign_in(api, learner).post(
            progress_url(session["id"]), {"currentIndex": 1, "revision": 0}, format="json"
        )

        assert saved.status_code == 402
        assert ExamSession.objects.get(pk=session["id"]).current_index == 0

    def test_a_learner_whose_plan_has_run_out_cannot_list_or_give_up_sittings(self, api, student, live_exam):
        learner = student()
        session = start(api, learner, live_exam).data["session"]
        Subscription.objects.filter(user=learner).update(package_expires_at=timezone.now() - timedelta(days=1))
        client = sign_in(api, learner)

        assert client.get(SESSIONS_URL).status_code == 402
        assert client.post(abandon_url(session["id"])).status_code == 402
        assert ExamSession.objects.get(pk=session["id"]).status == ExamSessionStatus.IN_PROGRESS
