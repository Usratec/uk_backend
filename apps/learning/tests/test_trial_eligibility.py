import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts import guest_services
from apps.accounts.models import User
from apps.entitlements import trial
from apps.entitlements.models import TRIAL_DURATION, Trial, TrialStatus
from apps.learning.tests.conftest import PASSWORD, as_guest, sign_in, verified

pytestmark = pytest.mark.django_db

STATUS_URL = reverse("learn-trial")
START_URL = reverse("learn-trial-start")
CLAIM_URL = reverse("learn-guest-claim")


def account(email: str = "sam@example.com") -> User:
    return User.objects.create_user(email=email, password=PASSWORD, first_name="Sam")


class TestStartingOne:
    def test_a_visitor_who_has_confirmed_an_address_gets_a_trial(self, api, guest):
        _session, token = guest

        response = as_guest(api, token).post(START_URL)

        assert response.status_code == 201
        assert response.data["status"] == TrialStatus.ACTIVE
        assert Trial.objects.count() == 1

    def test_a_visitor_with_no_session_is_sent_to_confirm_an_address_instead(self, api):
        from apps.accounts.models import GuestSession

        response = api.post(START_URL)

        assert response.status_code == 403
        assert "confirm your email" in response.data["detail"].lower()
        assert GuestSession.objects.count() == 0
        assert Trial.objects.count() == 0

    def test_the_token_it_was_given_identifies_the_same_trial_later(self, api, guest):
        _session, token = guest
        as_guest(api, token).post(START_URL)

        status = as_guest(api, token).get(STATUS_URL)

        assert status.data["status"] == TrialStatus.ACTIVE
        assert status.data["eligible"] is False

    def test_an_eligible_registered_user_can_start_one(self, api):
        response = sign_in(api, account()).post(START_URL)

        assert response.status_code == 201
        assert response.data["guestToken"] is None
        assert Trial.objects.get().user is not None

    def test_a_trial_runs_for_exactly_48_hours(self, api, guest):
        _session, token = guest
        before = timezone.now()

        as_guest(api, token).post(START_URL)

        started = Trial.objects.get()
        assert started.expires_at - started.started_at == TRIAL_DURATION
        assert started.started_at >= before

    def test_a_subscriber_is_told_there_is_nothing_to_trial(self, api, student):
        response = sign_in(api, student()).post(START_URL)

        assert response.status_code == 409
        assert Trial.objects.count() == 0

    def test_a_visitor_with_an_unknown_token_is_sent_to_confirm_an_address(self, api):
        response = as_guest(api, "not-a-real-token").post(START_URL)

        assert response.status_code == 403
        assert Trial.objects.count() == 0


class TestNoSecondTrial:
    def test_asking_again_returns_the_same_trial_rather_than_a_second(self, api, guest):
        session, token = guest
        trial.start(session)

        response = as_guest(api, token).post(START_URL)

        assert response.status_code == 200
        assert Trial.objects.count() == 1

    def test_a_new_guest_session_does_not_reset_a_registered_user_s_trial(self, api, guest):
        user = account()
        trial.start(user)
        _, token = guest

        response = as_guest(sign_in(api, user), token).post(START_URL)

        assert response.status_code == 200
        assert Trial.objects.count() == 1

    def test_registering_after_a_guest_trial_does_not_reset_eligibility(self, api, guest):
        session, token = guest
        trial.start(session)
        user = account()
        guest_services.claim(guest=session, user=user)

        assert trial.is_eligible(user) is False
        assert sign_in(api, user).post(START_URL).status_code == 200
        assert Trial.objects.count() == 1

    def test_logging_in_with_a_guest_token_does_not_create_another_trial(self, api, guest):
        session, token = guest
        user = account()
        trial.start(user)
        guest_services.claim(guest=session, user=user)

        response = as_guest(sign_in(api, user), token).post(START_URL)

        assert response.status_code == 200
        assert Trial.objects.count() == 1

    def test_an_account_that_claimed_two_guest_trials_still_has_only_one_eligibility(self, api):
        user = account()
        for index in range(2):
            session, _token = guest_services.start()
            trial.start(verified(session, f"guest{index}@example.com"))
            guest_services.claim(guest=session, user=user)

        assert trial.is_eligible(user) is False
        assert sign_in(api, user).post(START_URL).status_code == 200
        assert Trial.objects.filter(user=user).count() == 0
        assert Trial.objects.count() == 2

    def test_an_expired_trial_is_still_a_trial_that_was_used(self, api, guest):
        from apps.learning.tests.conftest import expire

        session, token = guest
        expire(trial.start(session))

        response = as_guest(api, token).post(START_URL)

        assert response.status_code == 200
        assert response.data["status"] == TrialStatus.EXPIRED
        assert Trial.objects.count() == 1

    def test_a_completed_trial_is_still_a_trial_that_was_used(self, api, guest):
        session, token = guest
        trial.complete(trial.start(session))

        response = as_guest(api, token).post(START_URL)

        assert response.status_code == 200
        assert response.data["status"] == TrialStatus.COMPLETED


class TestConcurrency:
    def test_two_starts_for_one_guest_cannot_create_two_trials(self, guest):
        session, _token = guest

        first = trial.start(session)
        second = trial.start(session)

        assert first.pk == second.pk
        assert Trial.objects.count() == 1

    def test_an_integrity_error_is_turned_back_into_the_existing_trial(self, guest, monkeypatch):
        session, _token = guest
        existing = trial.start(session)
        monkeypatch.setattr(trial, "refusal_for", lambda subject: None)

        again = trial.start(session)

        assert again.pk == existing.pk
        assert Trial.objects.count() == 1

    def test_the_database_refuses_a_second_row_for_the_same_guest(self, guest):
        from django.db import IntegrityError

        session, _token = guest
        trial.start(session)
        now = timezone.now()

        with pytest.raises(IntegrityError):
            Trial.objects.create(guest=session, started_at=now, expires_at=now + TRIAL_DURATION)

    def test_the_database_refuses_a_second_row_for_the_same_account(self):
        from django.db import IntegrityError

        user = account()
        trial.start(user)
        now = timezone.now()

        with pytest.raises(IntegrityError):
            Trial.objects.create(user=user, started_at=now, expires_at=now + TRIAL_DURATION)

    def test_a_trial_must_belong_to_somebody(self):
        from django.db import IntegrityError

        now = timezone.now()

        with pytest.raises(IntegrityError):
            Trial.objects.create(started_at=now, expires_at=now + TRIAL_DURATION)


class TestStatus:
    def test_a_visitor_with_no_session_is_told_they_have_not_started_one(self, api):
        response = api.get(STATUS_URL)

        assert response.status_code == 200
        assert response.data["status"] == "not_started"
        assert response.data["eligible"] is True

    def test_it_does_not_create_a_session_just_by_being_read(self, api):
        from apps.accounts.models import GuestSession

        api.get(STATUS_URL)

        assert GuestSession.objects.count() == 0

    def test_a_visitor_with_no_session_is_still_told_about_each_piece_of_content(self, api, trial_world):
        response = api.get(STATUS_URL)

        assert set(response.data["progress"]) == {"chapter", "hazardClip", "mockTest", "ebookSection"}
        assert not any(response.data["progress"].values())

    def test_the_progress_a_visitor_is_sent_matches_the_schema(self, api, trial_world):
        from apps.learning.serializers import TrialProgressSerializer

        response = api.get(STATUS_URL)

        assert TrialProgressSerializer(response.data["progress"]).data == response.data["progress"]

    def test_a_subscriber_is_not_eligible_and_is_told_why(self, api, student):
        response = sign_in(api, student()).get(STATUS_URL)

        assert response.data["eligible"] is False
        assert response.data["hasSubscription"] is True

    def test_the_seconds_remaining_come_from_the_server(self, api, guest):
        session, token = guest
        trial.start(session)

        remaining = as_guest(api, token).get(STATUS_URL).data["secondsRemaining"]

        assert 0 < remaining <= TRIAL_DURATION.total_seconds()
