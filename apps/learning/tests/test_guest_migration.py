import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts import guest_services
from apps.accounts.models import GuestSession, User
from apps.entitlements import trial
from apps.entitlements.models import TRIAL_DURATION, Trial, TrialStatus
from apps.learning import migration_services
from apps.learning.models import (
    EbookSectionProgress,
    GuestProgress,
    HazardAttempt,
    LessonProgress,
    MockAttempt,
    QuestionAttempt,
)
from apps.learning.tests.conftest import PASSWORD, as_guest, expire, sign_in

pytestmark = pytest.mark.django_db

CLAIM_URL = reverse("learn-guest-claim")
START_URL = reverse("learn-trial-start")
STATUS_URL = reverse("learn-trial")


def account(email: str = "sam@example.com") -> User:
    return User.objects.create_user(email=email, password=PASSWORD, first_name="Sam")


@pytest.fixture
def studied(api, guest, trial_world):
    session, token = guest
    trial.start(session)
    client = as_guest(api, token)

    client.post(reverse("learn-lesson-complete", args=[trial_world["lesson"].slug]))
    client.post(reverse("learn-ebook-section-read", args=[trial_world["section"].slug]))
    client.post(reverse("learn-hazard-attempt", args=[trial_world["clip"].slug]), {"clicks": [11.0]}, format="json")
    client.post(
        reverse("learn-exam-submit", args=[trial_world["exam"].slug]),
        {"answers": {str(trial_world["question"].pk): ["a"]}},
        format="json",
    )
    return session, token, trial_world


@pytest.fixture
def part_way_through(api, guest, trial_world):
    session, token = guest
    trial.start(session)
    client = as_guest(api, token)
    client.post(reverse("learn-lesson-complete", args=[trial_world["lesson"].slug]))
    return session, token, trial_world


class TestSigningUp:
    def test_a_guest_can_move_their_progress_onto_a_new_account(self, api, studied):
        _session, token, _world = studied
        user = account()

        response = as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert response.status_code == 200
        assert response.data["claimed"] is True
        assert LessonProgress.objects.filter(student=user).count() == 1
        assert EbookSectionProgress.objects.filter(student=user).count() == 1
        assert MockAttempt.objects.filter(student=user).count() == 1
        assert HazardAttempt.objects.filter(student=user).exists()

    def test_the_guest_s_own_rows_are_cleared_once_replayed(self, api, studied):
        session, token, _world = studied
        user = account()

        as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert not GuestProgress.objects.filter(session=session).exists()

    def test_the_session_is_recorded_as_claimed(self, api, studied):
        session, token, _world = studied
        user = account()

        as_guest(sign_in(api, user), token).post(CLAIM_URL)

        session.refresh_from_db()
        assert session.claimed_by == user
        assert session.claimed_at is not None

    def test_the_mock_test_result_is_replayed_in_full(self, api, studied):
        session, token, _world = studied
        marked = GuestProgress.objects.get(session=session, exam__isnull=False).result
        user = account()

        as_guest(sign_in(api, user), token).post(CLAIM_URL)

        sitting = MockAttempt.objects.get(student=user)
        assert sitting.score == marked["score"]
        assert sitting.total == marked["total"]
        assert sitting.passed == marked["passed"]

    def test_the_sitting_s_answers_are_replayed_as_the_account_s_own(self, api, studied):
        """Through ``record_sitting``, so a mock answer turns up under "mistakes" as it should."""
        _session, token, _world = studied
        user = account()

        as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert QuestionAttempt.objects.filter(student=user).exists()

    def test_the_clip_score_survives(self, api, studied):
        session, token, _world = studied
        scored = GuestProgress.objects.get(session=session, clip__isnull=False).result
        user = account()

        as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert scored["score"] in [attempt.score for attempt in HazardAttempt.objects.filter(student=user)]

    def test_the_dates_are_the_ones_the_guest_earned(self, api, studied):
        session, token, _world = studied
        earned = GuestProgress.objects.get(session=session, subchapter__isnull=False).recorded_at
        user = account()

        as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert LessonProgress.objects.get(student=user).completed_at == earned

    def test_the_progress_shows_up_in_the_account_s_own_summary(self, api, studied):
        _session, token, _world = studied
        user = account()
        client = as_guest(sign_in(api, user), token)
        client.post(CLAIM_URL)

        summary = client.get(reverse("learn-progress")).data

        assert summary["lessonsCompleted"] == 1
        assert summary["sectionsRead"] == 1
        assert summary["mockAttempts"] == 1


class TestTrialHistoryFollowsThem:
    def test_the_account_inherits_the_guest_s_trial(self, api, studied):
        _session, token, _world = studied
        user = account()

        response = as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert response.data["trial"]["status"] in {TrialStatus.ACTIVE, TrialStatus.COMPLETED}
        assert response.data["trial"]["eligible"] is False

    def test_registering_does_not_hand_out_a_fresh_48_hours(self, api, studied):
        _session, token, _world = studied
        user = account()
        client = as_guest(sign_in(api, user), token)
        client.post(CLAIM_URL)

        assert client.post(START_URL).status_code == 200
        assert Trial.objects.count() == 1

    def test_an_inherited_trial_keeps_its_original_deadline(self, api, studied):
        _session, token, _world = studied
        deadline = Trial.objects.get().expires_at
        user = account()

        as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert Trial.objects.get().expires_at == deadline

    def test_an_account_that_already_spent_its_trial_keeps_that_too(self, api, studied):
        _session, token, _world = studied
        user = account()
        now = timezone.now()
        theirs = Trial.objects.create(user=user, started_at=now, expires_at=now + TRIAL_DURATION)

        response = as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert response.status_code == 200
        assert Trial.objects.count() == 2
        assert Trial.objects.filter(pk=theirs.pk).exists()
        assert trial.is_eligible(user) is False

    def test_claiming_a_running_guest_trial_cannot_revive_a_spent_one(self, api, part_way_through):
        _session, token, _world = part_way_through
        user = account()
        expire(Trial.objects.create(user=user, started_at=timezone.now(), expires_at=timezone.now() + TRIAL_DURATION))

        response = as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert response.status_code == 200
        assert trial.active_trial(user) is None
        assert response.data["trial"]["status"] == TrialStatus.EXPIRED

    def test_the_claimed_guest_trial_stops_unlocking_anything(self, api, part_way_through):
        _session, token, world = part_way_through
        user = account()
        expire(Trial.objects.create(user=user, started_at=timezone.now(), expires_at=timezone.now() + TRIAL_DURATION))
        client = as_guest(sign_in(api, user), token)
        client.post(CLAIM_URL)

        assert client.get(reverse("learn-lesson", args=[world["lesson"].slug])).status_code == 402

    def test_an_account_with_no_trial_of_its_own_keeps_the_guest_s_remaining_hours(self, api, part_way_through):
        _session, token, world = part_way_through
        user = account()
        client = as_guest(sign_in(api, user), token)

        client.post(CLAIM_URL)

        assert trial.active_trial(user) is not None
        assert client.get(reverse("learn-lesson", args=[world["lesson"].slug])).status_code == 200

    def test_a_guest_who_finished_everything_arrives_with_a_completed_trial(self, api, studied):
        """The claim is the moment the account is first asked whether the trial is finished."""
        session, token, _world = studied
        Trial.objects.filter(guest=session).update(completed_at=None)
        user = account()

        response = as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert response.data["trial"]["status"] == TrialStatus.COMPLETED


class TestNothingIsOverwritten:
    def test_the_account_s_own_lesson_row_wins(self, api, studied):
        _session, token, world = studied
        user = account()
        theirs = LessonProgress.objects.create(student=user, subchapter=world["lesson"])
        marked_at = theirs.completed_at

        as_guest(sign_in(api, user), token).post(CLAIM_URL)

        rows = LessonProgress.objects.filter(student=user)
        assert [row.pk for row in rows] == [theirs.pk]
        assert rows.get().completed_at == marked_at

    def test_it_reports_what_it_left_alone(self, api, studied):
        _session, token, world = studied
        user = account()
        LessonProgress.objects.create(student=user, subchapter=world["lesson"])

        response = as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert response.data["kept"]["lessons"] == 1
        assert response.data["moved"]["lessons"] == 0

    def test_the_account_s_own_ebook_row_wins(self, api, studied):
        _session, token, world = studied
        user = account()
        theirs = EbookSectionProgress.objects.create(student=user, section=world["section"])

        as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert [row.pk for row in EbookSectionProgress.objects.filter(student=user)] == [theirs.pk]

    def test_both_sittings_are_kept_because_both_happened(self, api, studied):
        _session, token, world = studied
        user = account()
        MockAttempt.objects.create(student=user, exam=world["exam"], score=0, total=1, passed=False, result={})

        as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert MockAttempt.objects.filter(student=user).count() == 2

    def test_both_clip_attempts_are_kept(self, api, studied):
        _session, token, world = studied
        user = account()
        clip = world["clip"]
        HazardAttempt.objects.create(student=user, clip=clip, score=1, top_score=clip.top_score)
        before = HazardAttempt.objects.filter(student=user).count()

        as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert HazardAttempt.objects.filter(student=user).count() > before


class TestRunningItAgain:
    def test_claiming_twice_changes_nothing(self, api, studied):
        _session, token, _world = studied
        user = account()
        client = as_guest(sign_in(api, user), token)

        first = client.post(CLAIM_URL)
        second = client.post(CLAIM_URL)

        assert first.status_code == 200
        assert second.status_code == 200
        assert LessonProgress.objects.filter(student=user).count() == 1
        assert MockAttempt.objects.filter(student=user).count() == 1

    def test_the_second_run_finds_nothing_left_to_move(self, api, studied):
        _session, token, _world = studied
        user = account()
        client = as_guest(sign_in(api, user), token)
        client.post(CLAIM_URL)

        again = client.post(CLAIM_URL)

        assert again.data["moved"]["lessons"] == 0
        assert again.data["moved"]["mockAttempts"] == 0

    def test_the_second_run_still_reports_every_count(self, api, studied):
        _session, token, _world = studied
        user = account()
        client = as_guest(sign_in(api, user), token)
        client.post(CLAIM_URL)

        again = client.post(CLAIM_URL)

        assert set(again.data["moved"]) == set(migration_services.COUNTS)
        assert set(again.data["kept"]) == set(migration_services.COUNTS)


class TestARetryCannotEndTheTrial:
    def test_a_second_claim_leaves_the_trial_running_to_its_original_deadline(self, api, part_way_through):
        _session, token, _world = part_way_through
        user = account()
        client = as_guest(sign_in(api, user), token)
        first = client.post(CLAIM_URL)

        again = client.post(CLAIM_URL)

        assert again.status_code == 200
        assert again.data["claimed"] is True
        assert again.data["trial"]["status"] == TrialStatus.ACTIVE
        assert again.data["trial"]["expiresAt"] == first.data["trial"]["expiresAt"]
        assert Trial.objects.get().expires_at == first.data["trial"]["expiresAt"]

    def test_the_trial_the_learner_asks_about_afterwards_is_still_running(self, api, part_way_through):
        _session, token, _world = part_way_through
        user = account()
        client = as_guest(sign_in(api, user), token)
        first = client.post(CLAIM_URL)

        client.post(CLAIM_URL)

        state = client.get(STATUS_URL).data
        assert state["status"] == TrialStatus.ACTIVE
        assert state["expiresAt"] == first.data["trial"]["expiresAt"]
        assert trial.active_trial(user) is not None

    def test_the_trial_lesson_still_opens_after_a_retry(self, api, part_way_through):
        _session, token, world = part_way_through
        user = account()
        client = as_guest(sign_in(api, user), token)
        client.post(CLAIM_URL)

        client.post(CLAIM_URL)

        assert client.get(reverse("learn-lesson", args=[world["lesson"].slug])).status_code == 200

    def test_claiming_over_and_over_changes_nothing(self, api, part_way_through):
        _session, token, _world = part_way_through
        user = account()
        client = as_guest(sign_in(api, user), token)
        client.post(CLAIM_URL)
        deadline = Trial.objects.get().expires_at

        for _ in range(4):
            assert client.post(CLAIM_URL).status_code == 200

        assert Trial.objects.count() == 1
        assert Trial.objects.get().expires_at == deadline
        assert trial.active_trial(user) is not None
        assert LessonProgress.objects.filter(student=user).count() == 1

    def test_a_retry_does_not_reopen_a_trial_the_claim_closed(self, api, part_way_through):
        _session, token, _world = part_way_through
        user = account()
        theirs = expire(
            Trial.objects.create(user=user, started_at=timezone.now(), expires_at=timezone.now() + TRIAL_DURATION)
        )
        client = as_guest(sign_in(api, user), token)
        client.post(CLAIM_URL)
        closed_at = Trial.objects.exclude(pk=theirs.pk).get().expires_at

        again = client.post(CLAIM_URL)

        assert again.data["trial"]["status"] == TrialStatus.EXPIRED
        assert Trial.objects.exclude(pk=theirs.pk).get().expires_at == closed_at
        assert trial.active_trial(user) is None

    def test_a_retry_leaves_an_account_s_own_running_trial_alone(self, api, part_way_through):
        _session, token, _world = part_way_through
        user = account()
        now = timezone.now()
        theirs = Trial.objects.create(user=user, started_at=now, expires_at=now + TRIAL_DURATION)
        client = as_guest(sign_in(api, user), token)
        client.post(CLAIM_URL)

        client.post(CLAIM_URL)

        theirs.refresh_from_db()
        assert theirs.expires_at == now + TRIAL_DURATION
        assert theirs.is_active

    def test_a_guest_who_never_started_a_trial_is_given_none_by_retrying(self, api, guest):
        session, token = guest
        user = account()
        client = as_guest(sign_in(api, user), token)

        client.post(CLAIM_URL)
        client.post(CLAIM_URL)

        assert Trial.objects.count() == 0
        session.refresh_from_db()
        assert session.claimed_by == user

    def test_a_retry_by_another_account_is_still_refused(self, api, part_way_through):
        _session, token, _world = part_way_through
        first = account("first@example.com")
        second = account("second@example.com")
        as_guest(sign_in(api, first), token).post(CLAIM_URL)
        deadline = Trial.objects.get().expires_at

        api.force_authenticate(user=second)
        response = as_guest(api, token).post(CLAIM_URL)

        assert response.status_code == 409
        assert Trial.objects.get().expires_at == deadline
        assert trial.active_trial(first) is not None
        assert trial.active_trial(second) is None


class TestOneSessionOneAccount:
    def test_another_account_cannot_take_a_claimed_session(self, api, studied):
        _session, token, _world = studied
        first = account("first@example.com")
        second = account("second@example.com")
        as_guest(sign_in(api, first), token).post(CLAIM_URL)

        api.force_authenticate(user=second)
        response = as_guest(api, token).post(CLAIM_URL)

        assert response.status_code == 409
        assert LessonProgress.objects.filter(student=second).count() == 0
        assert LessonProgress.objects.filter(student=first).count() == 1

    def test_the_service_refuses_it_too(self, studied):
        session, _token, _world = studied
        first = account("first@example.com")
        second = account("second@example.com")
        migration_services.migrate(guest=session, user=first)

        with pytest.raises(guest_services.AlreadyClaimedError):
            migration_services.migrate(guest=session, user=second)

    def test_a_refused_claim_leaves_the_first_account_s_progress_alone(self, studied):
        session, _token, _world = studied
        first = account("first@example.com")
        second = account("second@example.com")
        migration_services.migrate(guest=session, user=first)
        before = list(LessonProgress.objects.filter(student=first).values_list("pk", flat=True))

        with pytest.raises(guest_services.AlreadyClaimedError):
            migration_services.migrate(guest=session, user=second)

        assert list(LessonProgress.objects.filter(student=first).values_list("pk", flat=True)) == before


class TestWhenItGoesWrong:
    def test_nothing_moves_if_the_claim_cannot_be_taken(self, studied):
        session, _token, _world = studied
        first = account("first@example.com")
        second = account("second@example.com")
        guest_services.claim(guest=session, user=first)
        before = GuestProgress.objects.filter(session=session).count()

        with pytest.raises(guest_services.AlreadyClaimedError):
            migration_services.migrate(guest=session, user=second)

        assert GuestProgress.objects.filter(session=session).count() == before

    def test_a_failure_part_way_through_leaves_the_guest_s_work_where_it_was(self, studied, monkeypatch):
        session, _token, _world = studied
        user = account()
        before = GuestProgress.objects.filter(session=session).count()

        def explode(*args, **kwargs):
            raise RuntimeError("the database went away")

        monkeypatch.setattr(migration_services, "_replay", explode)

        with pytest.raises(RuntimeError):
            migration_services.migrate(guest=session, user=user)

        session.refresh_from_db()
        assert session.claimed_by is None
        assert GuestProgress.objects.filter(session=session).count() == before
        assert LessonProgress.objects.filter(student=user).count() == 0

    def test_claiming_without_a_token_says_so(self, api):
        response = sign_in(api, account()).post(CLAIM_URL)

        assert response.status_code == 400

    def test_claiming_without_signing_in_is_refused(self, api, studied):
        _session, token, _world = studied

        assert as_guest(api, token).post(CLAIM_URL).status_code == 401

    def test_an_unknown_token_says_so_rather_than_claiming_something(self, api):
        response = as_guest(sign_in(api, account()), "made-up").post(CLAIM_URL)

        assert response.status_code == 400
        assert GuestSession.objects.filter(claimed_by__isnull=False).count() == 0
