from datetime import timedelta

import pytest
from django.core import mail
from django.core.cache import cache
from django.urls import reverse

from apps.accounts import guest_services
from apps.accounts.models import GuestSession, SecurityToken, TokenPurpose, User
from apps.entitlements import trial
from apps.entitlements.models import Trial
from apps.learning.tests.conftest import PASSWORD, as_guest, sign_in, verified

pytestmark = pytest.mark.django_db

START_URL = reverse("learn-trial-start")
STATUS_URL = reverse("learn-trial")
EMAIL_URL = reverse("learn-trial-email")
VERIFY_URL = reverse("learn-trial-email-verify")
CLAIM_URL = reverse("learn-guest-claim")


@pytest.fixture(autouse=True)
def clear_throttle_counters():
    cache.clear()
    yield
    cache.clear()


def account(email: str = "sam@example.com") -> User:
    return User.objects.create_user(email=email, password=PASSWORD, first_name="Sam")


def link_token() -> str:
    body = mail.outbox[-1].body
    return body.split("token=")[1].split()[0].strip()


def confirmed_guest(api, email: str = "learner@example.com") -> str:
    guest_token = api.post(EMAIL_URL, {"email": email}).data["guestToken"]
    api.get(VERIFY_URL, {"token": link_token()})
    return guest_token


class TestConfirmingAnAddress:
    def test_asking_for_a_link_starts_a_session_and_emails_the_address(self, api):
        response = api.post(EMAIL_URL, {"email": "learner@example.com"})

        assert response.status_code == 200
        assert response.data["guestToken"]
        assert len(mail.outbox) == 1
        assert mail.outbox[0].to == ["learner@example.com"]
        session = GuestSession.objects.get()
        assert session.email == "learner@example.com"
        assert session.email_verified_at is None

    def test_following_the_link_confirms_the_address(self, api):
        api.post(EMAIL_URL, {"email": "learner@example.com"})

        response = api.get(VERIFY_URL, {"token": link_token()})

        assert response.status_code == 200
        assert GuestSession.objects.get().has_verified_email is True

    def test_the_address_is_stored_lowercased(self, api):
        api.post(EMAIL_URL, {"email": "Learner@Example.COM"})

        assert GuestSession.objects.get().email == "learner@example.com"

    def test_a_second_request_reuses_the_session_the_token_names(self, api):
        token = api.post(EMAIL_URL, {"email": "first@example.com"}).data["guestToken"]

        again = as_guest(api, token).post(EMAIL_URL, {"email": "second@example.com"})

        assert again.data["guestToken"] is None
        assert GuestSession.objects.count() == 1
        assert GuestSession.objects.get().email == "second@example.com"

    def test_a_link_cannot_confirm_an_address_the_session_has_left_behind(self, api):
        token = api.post(EMAIL_URL, {"email": "first@example.com"}).data["guestToken"]
        stale = link_token()
        as_guest(api, token).post(EMAIL_URL, {"email": "second@example.com"})

        response = api.get(VERIFY_URL, {"token": stale})

        assert response.status_code == 400
        assert GuestSession.objects.get().email_verified_at is None

    def test_a_link_cannot_be_followed_twice(self, api):
        api.post(EMAIL_URL, {"email": "learner@example.com"})
        token = link_token()
        api.get(VERIFY_URL, {"token": token})

        assert api.get(VERIFY_URL, {"token": token}).status_code == 400

    def test_an_expired_link_is_refused(self, api, unverified_guest):
        session, _token = unverified_guest
        session.email = "learner@example.com"
        session.save(update_fields=["email"])
        expired = SecurityToken.objects.issue_for_guest(
            TokenPurpose.GUEST_EMAIL_VERIFICATION,
            session,
            timedelta(hours=-1),
            payload={"email": "learner@example.com"},
        )

        assert api.get(VERIFY_URL, {"token": expired}).status_code == 400
        session.refresh_from_db()
        assert session.email_verified_at is None

    def test_an_account_s_own_verification_link_cannot_confirm_a_guest(self, api, unverified_guest):
        from apps.accounts import services as account_services

        user = account()
        account_services.send_email_verification(user)

        assert api.get(VERIFY_URL, {"token": link_token()}).status_code == 400

    def test_an_unknown_token_is_refused(self, api):
        assert api.get(VERIFY_URL, {"token": "made-up"}).status_code == 400

    def test_a_missing_token_is_refused(self, api):
        assert api.get(VERIFY_URL).status_code == 400

    def test_an_address_that_is_not_one_is_refused(self, api):
        response = api.post(EMAIL_URL, {"email": "not-an-address"})

        assert response.status_code == 400
        assert GuestSession.objects.count() == 0
        assert mail.outbox == []

    def test_no_address_at_all_is_refused(self, api):
        assert api.post(EMAIL_URL, {}).status_code == 400
        assert GuestSession.objects.count() == 0

    def test_a_failed_send_is_reported_rather_than_claiming_the_inbox_has_a_link(self, api, monkeypatch):
        from apps.accounts import emails as accounts_emails

        def unavailable(*args, **kwargs):
            raise OSError("mail provider unavailable")

        monkeypatch.setattr(accounts_emails, "queue_security_link", unavailable)

        response = api.post(EMAIL_URL, {"email": "learner@example.com"})

        assert response.status_code == 500
        assert response.data["detail"] == "Failed to send email. Please try again later."

    def test_asking_again_after_a_failed_send_still_gets_them_a_working_link(self, api, monkeypatch):
        from apps.accounts import emails as accounts_emails

        def unavailable(*args, **kwargs):
            raise OSError("mail provider unavailable")

        with monkeypatch.context() as failing:
            failing.setattr(accounts_emails, "queue_security_link", unavailable)
            assert api.post(EMAIL_URL, {"email": "learner@example.com"}).status_code == 500

        again = api.post(EMAIL_URL, {"email": "learner@example.com"})

        assert again.status_code == 200
        assert len(mail.outbox) == 1
        assert api.get(VERIFY_URL, {"token": link_token()}).status_code == 200
        assert as_guest(api, again.data["guestToken"]).post(START_URL).status_code == 201
        assert Trial.objects.count() == 1


class TestGuestTrialProtection:
    def test_a_confirmed_address_earns_a_trial(self, api):
        token = confirmed_guest(api)

        response = as_guest(api, token).post(START_URL)

        assert response.status_code == 201
        assert Trial.objects.count() == 1
        assert Trial.objects.get().email == "learner@example.com"

    def test_asking_again_on_the_same_session_returns_the_same_trial(self, api):
        token = confirmed_guest(api)
        as_guest(api, token).post(START_URL)

        response = as_guest(api, token).post(START_URL)

        assert response.status_code == 200
        assert Trial.objects.count() == 1

    def test_losing_the_token_does_not_earn_a_second_trial(self, api):
        as_guest(api, confirmed_guest(api)).post(START_URL)
        api.credentials()
        cache.clear()

        second = confirmed_guest(api)
        response = as_guest(api, second).post(START_URL)

        assert response.status_code == 409
        assert Trial.objects.count() == 1

    def test_a_freshly_generated_token_with_the_same_address_earns_nothing(self, api):
        as_guest(api, confirmed_guest(api)).post(START_URL)
        api.credentials()
        cache.clear()
        session, token = guest_services.start()
        verified(session, "learner@example.com")

        response = as_guest(api, token).post(START_URL)

        assert response.status_code == 409
        assert Trial.objects.count() == 1

    def test_a_different_confirmed_address_is_still_eligible(self, api):
        as_guest(api, confirmed_guest(api, "first@example.com")).post(START_URL)
        api.credentials()
        cache.clear()

        other = confirmed_guest(api, "second@example.com")
        response = as_guest(api, other).post(START_URL)

        assert response.status_code == 201
        assert Trial.objects.count() == 2

    def test_case_and_spacing_do_not_buy_a_second_trial(self, api):
        as_guest(api, confirmed_guest(api, "learner@example.com")).post(START_URL)
        api.credentials()
        cache.clear()

        again = confirmed_guest(api, "  LEARNER@example.com  ")
        response = as_guest(api, again).post(START_URL)

        assert response.status_code == 409
        assert Trial.objects.count() == 1

    def test_a_guest_with_no_address_is_refused(self, api, unverified_guest):
        _session, token = unverified_guest

        response = as_guest(api, token).post(START_URL)

        assert response.status_code == 403
        assert "confirm your email" in response.data["detail"].lower()
        assert Trial.objects.count() == 0

    def test_a_guest_whose_address_is_unconfirmed_is_refused(self, api):
        token = api.post(EMAIL_URL, {"email": "learner@example.com"}).data["guestToken"]

        response = as_guest(api, token).post(START_URL)

        assert response.status_code == 403
        assert Trial.objects.count() == 0

    def test_the_status_endpoint_says_a_confirmation_is_what_is_missing(self, api, unverified_guest):
        _session, token = unverified_guest

        response = as_guest(api, token).get(STATUS_URL)

        assert response.data["eligible"] is False
        assert response.data["emailVerificationRequired"] is True


class TestSpoofing:
    def test_an_address_in_the_start_request_body_is_ignored(self, api, unverified_guest):
        _session, token = unverified_guest

        response = as_guest(api, token).post(START_URL, {"email": "learner@example.com"})

        assert response.status_code == 403
        assert Trial.objects.count() == 0

    def test_a_verified_flag_in_the_body_is_ignored(self, api):
        token = api.post(
            EMAIL_URL, {"email": "learner@example.com", "email_verified": True, "is_verified": True}
        ).data["guestToken"]

        assert GuestSession.objects.get().email_verified_at is None
        assert as_guest(api, token).post(START_URL).status_code == 403

    def test_a_verified_flag_on_the_start_request_is_ignored(self, api):
        token = api.post(EMAIL_URL, {"email": "learner@example.com"}).data["guestToken"]

        response = as_guest(api, token).post(START_URL, {"emailVerified": True, "verified": True})

        assert response.status_code == 403
        assert Trial.objects.count() == 0


class TestRegisteredAccounts:
    def test_a_registered_user_still_gets_their_trial(self, api):
        response = sign_in(api, account()).post(START_URL)

        assert response.status_code == 201
        assert Trial.objects.get().user is not None

    def test_a_registered_user_asking_twice_gets_no_second_trial(self, api):
        user = account()
        sign_in(api, user).post(START_URL)

        response = sign_in(api, user).post(START_URL)

        assert response.status_code == 200
        assert Trial.objects.count() == 1

    def test_registering_with_an_address_a_guest_spent_earns_nothing(self, api):
        as_guest(api, confirmed_guest(api, "learner@example.com")).post(START_URL)
        api.credentials()
        cache.clear()

        response = sign_in(api, account("learner@example.com")).post(START_URL)

        assert response.status_code == 409
        assert Trial.objects.count() == 1

    def test_the_address_is_matched_whatever_its_case(self, api):
        as_guest(api, confirmed_guest(api, "learner@example.com")).post(START_URL)
        api.credentials()
        cache.clear()

        response = sign_in(api, account("LEARNER@example.com")).post(START_URL)

        assert response.status_code == 409

    def test_an_account_s_trial_records_its_address(self, api):
        user = account("sam@example.com")
        user.email_verified = True
        user.save(update_fields=["email_verified"])

        sign_in(api, user).post(START_URL)

        assert Trial.objects.get().email == "sam@example.com"

    def test_an_account_that_spent_a_trial_cannot_claim_another(self, api):
        user = account()
        trial.start(user)
        session, token = guest_services.start()
        trial.start(verified(session, "guest@example.com"))

        response = as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert response.status_code == 200
        assert Trial.objects.filter(user=user).count() == 1
        assert trial.is_eligible(user) is False


class TestClaiming:
    def test_a_claimed_guest_trial_follows_the_account(self, api):
        token = confirmed_guest(api)
        as_guest(api, token).post(START_URL)
        user = account()

        response = as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert response.status_code == 200
        assert response.data["claimed"] is True
        assert Trial.objects.count() == 1
        assert trial.trial_of(user) is not None

    def test_claiming_creates_no_second_trial(self, api):
        token = confirmed_guest(api)
        as_guest(api, token).post(START_URL)
        user = account()
        as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert sign_in(api, user).post(START_URL).status_code == 200
        assert Trial.objects.count() == 1

    def test_a_claimed_guest_blocks_registering_again_with_that_address(self, api):
        token = confirmed_guest(api, "learner@example.com")
        as_guest(api, token).post(START_URL)
        user = account("learner@example.com")
        as_guest(sign_in(api, user), token).post(CLAIM_URL)

        assert trial.is_eligible(user) is False
        assert Trial.objects.count() == 1


class TestDataIntegrity:
    def test_two_starts_for_one_address_create_only_one_trial(self, api):
        first, _ = guest_services.start()
        second, _ = guest_services.start()
        verified(first, "learner@example.com")
        verified(second, "learner@example.com")

        trial.start(first)
        with pytest.raises(trial.NotEligibleError) as refused:
            trial.start(second)

        assert refused.value.reason == trial.ALREADY_TAKEN
        assert Trial.objects.count() == 1

    def test_a_check_that_passes_still_cannot_insert_a_second_row(self, monkeypatch):
        first, _ = guest_services.start()
        second, _ = guest_services.start()
        verified(first, "learner@example.com")
        verified(second, "learner@example.com")
        trial.start(first)
        monkeypatch.setattr(trial, "refusal_for", lambda subject: None)

        with pytest.raises(trial.NotEligibleError):
            trial.start(second)

        assert Trial.objects.count() == 1

    def test_the_database_refuses_two_trials_for_one_address(self):
        from django.db import IntegrityError
        from django.utils import timezone

        from apps.entitlements.models import TRIAL_DURATION

        session, _ = guest_services.start()
        trial.start(verified(session, "learner@example.com"))
        other, _ = guest_services.start()
        now = timezone.now()

        with pytest.raises(IntegrityError):
            Trial.objects.create(
                guest=other, email="LEARNER@example.com", started_at=now, expires_at=now + TRIAL_DURATION
            )

    def test_blank_addresses_do_not_collide_with_each_other(self):
        first, _ = guest_services.start()
        second, _ = guest_services.start()

        trial.start(verified(first, "a@example.com"))
        Trial.objects.filter(guest=first).update(email="")
        trial.start(verified(second, "b@example.com"))
        Trial.objects.filter(guest=second).update(email="")

        assert Trial.objects.filter(email="").count() == 2

    def test_a_guest_session_cannot_verify_a_blank_address(self):
        from django.db import IntegrityError
        from django.utils import timezone

        session, _ = guest_services.start()

        with pytest.raises(IntegrityError):
            GuestSession.objects.filter(pk=session.pk).update(email="", email_verified_at=timezone.now())
