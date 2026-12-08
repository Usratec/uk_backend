import json
import logging
import threading
import time
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.core.cache.backends.locmem import LocMemCache
from django.db import OperationalError, connection
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts import services
from apps.accounts.models import User

from .conftest import PASSWORD

pytestmark = pytest.mark.django_db

LOGIN_URL = reverse("auth-login")
REFRESH_URL = reverse("auth-token-refresh")
LOGOUT_URL = reverse("auth-logout")


def login(api, user, **extra):
    response = api.post(LOGIN_URL, {"email": user.email, "password": PASSWORD, **extra}, format="json")
    return response.data


def refresh(api, raw_refresh):
    return api.post(REFRESH_URL, {"refresh": raw_refresh}, format="json")


def jti_of(raw_refresh):
    return RefreshToken(raw_refresh, verify=False)["jti"]


def is_blacklisted(raw_refresh):
    return BlacklistedToken.objects.filter(token__jti=jti_of(raw_refresh)).exists()


def expire_grace(raw_refresh):
    cache.delete(services._replay_key(raw_refresh))


class TestRotation:
    def test_returns_a_new_pair_and_spends_the_old_token(self, api, user):
        original = login(api, user)["refresh"]

        response = refresh(api, original)

        assert response.status_code == 200
        assert response.data["refresh"] != original
        assert is_blacklisted(original)

    def test_the_new_refresh_token_works(self, api, user):
        original = login(api, user)["refresh"]

        issued = refresh(api, original).data["refresh"]

        assert refresh(api, issued).status_code == 200


class TestARetryInsideTheGracePeriod:
    def test_returns_the_very_same_pair(self, api, user):
        original = login(api, user)["refresh"]
        first = refresh(api, original)

        retry = refresh(api, original)

        assert retry.status_code == 200
        assert retry.data["access"] == first.data["access"]
        assert retry.data["refresh"] == first.data["refresh"]

    def test_does_not_rotate_again(self, api, user):
        original = login(api, user)["refresh"]
        refresh(api, original)
        outstanding = OutstandingToken.objects.filter(user=user).count()

        refresh(api, original)

        assert OutstandingToken.objects.filter(user=user).count() == outstanding
        assert BlacklistedToken.objects.filter(token__user=user).count() == 1

    def test_repeated_retries_all_get_the_same_pair(self, api, user):
        original = login(api, user)["refresh"]
        first = refresh(api, original)

        answers = {(refresh(api, original).data["refresh"]) for _ in range(5)}

        assert answers == {first.data["refresh"]}
        assert BlacklistedToken.objects.filter(token__user=user).count() == 1
        assert OutstandingToken.objects.filter(user=user).count() == 2

    def test_retrying_writes_nothing_so_the_grace_period_cannot_be_pushed_out(self, api, user, monkeypatch):
        original = login(api, user)["refresh"]
        first = refresh(api, original)

        def forbidden(*args, **kwargs):
            raise AssertionError("a retry must not write to the cache")

        monkeypatch.setattr(cache, "set", forbidden)
        monkeypatch.setattr(cache, "add", forbidden)
        monkeypatch.setattr(cache, "touch", forbidden)

        retry = refresh(api, original)

        assert retry.data["refresh"] == first.data["refresh"]

    def test_a_short_session_is_not_quietly_lengthened_by_a_retry(self, api, user):
        original = login(api, user, remember_me=False)["refresh"]
        first = refresh(api, original)

        retry = refresh(api, original)

        assert retry.data["refresh"] == first.data["refresh"]
        issued = RefreshToken(retry.data["refresh"], verify=False)
        assert timedelta(seconds=issued["exp"] - issued["iat"]) == services.SHORT_REFRESH_LIFETIME
        assert issued[services.REMEMBER_ME_CLAIM] is False

    def test_a_remembered_session_stays_remembered_through_a_retry(self, api, user):
        original = login(api, user, remember_me=True)["refresh"]
        first = refresh(api, original)

        retry = refresh(api, original)

        assert retry.data["refresh"] == first.data["refresh"]
        issued = RefreshToken(retry.data["refresh"], verify=False)
        assert timedelta(seconds=issued["exp"] - issued["iat"]) == timedelta(days=30)

    def test_a_replay_is_logged_without_naming_the_token(self, api, user, caplog):
        original = login(api, user)["refresh"]
        issued = refresh(api, original).data

        with caplog.at_level(logging.INFO, logger="apps.accounts.services"):
            refresh(api, original)

        assert f"user {user.pk}" in caplog.text
        assert original not in caplog.text
        assert issued["refresh"] not in caplog.text
        assert issued["access"] not in caplog.text

    def test_a_disabled_account_is_still_refused(self, api, user):
        original = login(api, user)["refresh"]
        refresh(api, original)
        user.is_active = False
        user.save(update_fields=["is_active"])

        assert refresh(api, original).status_code == 401


class TestARetryOutsideTheGracePeriod:
    def test_is_refused(self, api, user):
        original = login(api, user)["refresh"]
        refresh(api, original)
        expire_grace(original)

        response = refresh(api, original)

        assert response.status_code == 401
        assert response.data["detail"] == "Invalid or expired refresh token."

    def test_cannot_mint_another_pair(self, api, user):
        original = login(api, user)["refresh"]
        refresh(api, original)
        expire_grace(original)

        refresh(api, original)

        assert OutstandingToken.objects.filter(user=user).count() == 2

    @override_settings(REFRESH_REPLAY_GRACE_SECONDS=0)
    def test_a_zero_grace_period_keeps_the_old_behaviour(self, api, user):
        original = login(api, user)["refresh"]
        assert refresh(api, original).status_code == 200

        assert refresh(api, original).status_code == 401


class TestTokensDoNotCross:
    def test_one_account_cannot_collect_another_accounts_pair(self, api, user):
        other = User.objects.create_user(email="other@example.com", password=PASSWORD, first_name="Ola")
        mine = login(api, user)["refresh"]
        theirs = login(api, other)["refresh"]
        issued_to_me = refresh(api, mine).data

        issued_to_them = refresh(api, theirs).data

        assert issued_to_them["refresh"] != issued_to_me["refresh"]
        assert str(RefreshToken(issued_to_them["refresh"], verify=False)["user_id"]) == str(other.pk)

    def test_a_second_session_of_one_account_gets_its_own_pair(self, api, user):
        first_session = login(api, user)["refresh"]
        second_session = login(api, user)["refresh"]
        first_pair = refresh(api, first_session).data

        second_pair = refresh(api, second_session).data

        assert second_pair["refresh"] != first_pair["refresh"]


class TestTokensThatWereNeverValid:
    def test_nonsense_is_refused(self, api):
        response = refresh(api, "not-a-token")

        assert response.status_code == 401
        assert response.data["detail"] == "Invalid or expired refresh token."

    def test_a_tampered_token_is_refused(self, api, user):
        original = login(api, user)["refresh"]

        response = refresh(api, original[:-4] + "aaaa")

        assert response.status_code == 401

    def test_an_expired_token_is_refused_even_with_a_grace_entry_waiting(self, api, user):
        token = RefreshToken.for_user(user)
        token.set_exp(from_time=timezone.now() - timedelta(days=60), lifetime=timedelta(seconds=1))
        expired = str(token)
        cache.set(
            services._replay_key(expired),
            services._seal({"access": "planted-access", "refresh": "planted-refresh"}),
            30,
        )

        response = refresh(api, expired)

        assert response.status_code == 401

    def test_an_access_token_cannot_be_used_to_refresh(self, api, user):
        tokens = login(api, user)

        assert refresh(api, tokens["access"]).status_code == 401


class TestSigningOut:
    def test_a_signed_out_token_cannot_refresh(self, authenticated_api, user):
        raw = str(RefreshToken.for_user(user))
        authenticated_api.post(LOGOUT_URL, {"refresh": raw}, format="json")

        assert refresh(authenticated_api, raw).status_code == 401

    def test_signing_out_of_the_new_session_stops_the_old_token_replaying_it(self, api, authenticated_api, user):
        original = login(api, user)["refresh"]
        issued = refresh(api, original).data
        authenticated_api.post(LOGOUT_URL, {"refresh": issued["refresh"]}, format="json")

        retry = refresh(api, original)

        assert retry.status_code == 401
        assert retry.data["detail"] == "Invalid or expired refresh token."

    def test_the_cached_access_token_is_not_handed_out_after_signing_out(self, api, authenticated_api, user):
        original = login(api, user)["refresh"]
        issued = refresh(api, original).data
        authenticated_api.post(LOGOUT_URL, {"refresh": issued["refresh"]}, format="json")

        retry = refresh(api, original)

        assert "access" not in retry.data

    def test_a_password_reset_stops_the_old_token_replaying_the_session(self, api, user):
        original = login(api, user)["refresh"]
        refresh(api, original)

        services.set_password(user, "Hillside77")

        assert refresh(api, original).status_code == 401

    def test_a_password_reset_still_ends_every_session_once_the_grace_period_is_over(self, api, user):
        original = login(api, user)["refresh"]
        refresh(api, original)
        expire_grace(original)

        services.set_password(user, "Hillside77")

        assert refresh(api, original).status_code == 401


class TestWhenTheCacheFails:
    def test_rotation_still_happens_exactly_once(self, api, user, monkeypatch):
        original = login(api, user)["refresh"]

        def unavailable(*args, **kwargs):
            raise ConnectionError("redis is down")

        monkeypatch.setattr(cache, "get", unavailable)
        monkeypatch.setattr(cache, "add", unavailable)
        monkeypatch.setattr(cache, "set", unavailable)

        response = refresh(api, original)

        assert response.status_code == 200
        assert is_blacklisted(original)
        assert OutstandingToken.objects.filter(user=user).count() == 2

    def test_a_retry_falls_back_to_the_old_refusal(self, api, user, monkeypatch):
        original = login(api, user)["refresh"]

        def unavailable(*args, **kwargs):
            raise ConnectionError("redis is down")

        monkeypatch.setattr(cache, "get", unavailable)
        monkeypatch.setattr(cache, "add", unavailable)
        monkeypatch.setattr(cache, "set", unavailable)
        assert refresh(api, original).status_code == 200

        assert refresh(api, original).status_code == 401

    def test_an_unreadable_entry_is_not_treated_as_a_pair(self, api, user):
        original = login(api, user)["refresh"]
        refresh(api, original)
        cache.set(services._replay_key(original), "not-something-we-sealed", 30)

        assert refresh(api, original).status_code == 401

    def test_a_marker_left_by_a_killed_worker_is_refused_until_it_expires(self, api, user, monkeypatch):
        original = login(api, user)["refresh"]
        cache.set(services._replay_key(original), services.ROTATION_IN_PROGRESS, 30)
        monkeypatch.setattr(services, "ROTATION_WAIT_BUDGET", 0.05)

        assert refresh(api, original).status_code == 401

    def test_a_rotation_that_fails_releases_its_claim_so_the_retry_still_works(self, api, user, monkeypatch):
        original = login(api, user)["refresh"]
        real_get_or_create = BlacklistedToken.objects.get_or_create
        failed: list[bool] = []

        def fail_once(*args, **kwargs):
            if not failed:
                failed.append(True)
                raise OperationalError("connection lost")
            return real_get_or_create(*args, **kwargs)

        monkeypatch.setattr(BlacklistedToken.objects, "get_or_create", fail_once)
        monkeypatch.setattr(services, "ROTATION_WAIT_BUDGET", 0.05)
        with pytest.raises(OperationalError):
            refresh(api, original)

        retry = refresh(api, original)

        assert retry.status_code == 200
        assert is_blacklisted(original)
        assert OutstandingToken.objects.filter(user=user).count() == 2

    def test_waiting_past_the_budget_refuses_rather_than_rotating_a_second_time(self, api, user, monkeypatch):
        original = login(api, user)["refresh"]
        issued = OutstandingToken.objects.filter(user=user).count()
        cache.set(services._replay_key(original), services.ROTATION_IN_PROGRESS, 30)
        monkeypatch.setattr(services, "ROTATION_WAIT_BUDGET", 0.05)

        assert refresh(api, original).status_code == 401
        assert OutstandingToken.objects.filter(user=user).count() == issued
        assert not is_blacklisted(original)

    def test_a_claim_held_by_another_request_is_not_the_cache_being_down(self, api, user, monkeypatch):
        original = login(api, user)["refresh"]
        monkeypatch.setattr(cache, "add", lambda *args, **kwargs: False)

        response = refresh(api, original)

        assert response.status_code == 401
        assert not is_blacklisted(original)
        assert OutstandingToken.objects.filter(user=user).count() == 1

    def test_a_claim_held_by_another_request_yields_that_requests_pair(self, api, user, monkeypatch):
        original = login(api, user)["refresh"]
        winners_pair = {"access": "winner-access", "refresh": str(RefreshToken.for_user(user))}
        monkeypatch.setattr(cache, "add", lambda *args, **kwargs: False)
        cache.set(services._replay_key(original), services._seal(winners_pair), 30)

        response = refresh(api, original)

        assert response.status_code == 200
        assert response.data == winners_pair
        assert not is_blacklisted(original)

    def test_the_wait_budget_is_not_spent_twice(self, api, user, monkeypatch):
        original = login(api, user)["refresh"]
        cache.set(services._replay_key(original), services.ROTATION_IN_PROGRESS, 30)
        monkeypatch.setattr(cache, "add", lambda *args, **kwargs: False)
        monkeypatch.setattr(services, "ROTATION_WAIT_BUDGET", 0.2)

        started = time.monotonic()
        assert refresh(api, original).status_code == 401

        assert time.monotonic() - started < 0.4


class TestTheGraceWindowIsSealedShut:
    def test_a_pair_older_than_the_grace_period_is_refused_even_if_the_cache_kept_it(self, api, user):
        original = login(api, user)["refresh"]
        issued = refresh(api, original).data
        aged = services._cipher().encrypt_at_time(
            json.dumps(issued).encode(), int(time.time()) - 10 * services._grace_period()
        )
        cache.set(services._replay_key(original), aged.decode(), 300)

        assert refresh(api, original).status_code == 401

    def test_an_entry_resealed_under_a_different_secret_is_refused(self, api, user):
        original = login(api, user)["refresh"]
        refresh(api, original)
        with override_settings(SECRET_KEY="a-different-secret-0123456789-abcdefghijklmnop"):
            foreign = services._seal({"access": "foreign-access", "refresh": "foreign-refresh"})
        cache.set(services._replay_key(original), foreign, 30)

        assert refresh(api, original).status_code == 401


class TestClaimingInTheDatabase:
    def claim_for(self, user):
        raw = str(RefreshToken.for_user(user))
        return services._RotationCandidate(raw)  # type: ignore[arg-type]  # takes the encoded string

    def test_only_the_first_claim_succeeds(self, user):
        token = self.claim_for(user)

        assert services._claim_rotation_in_database(token) is True
        assert services._claim_rotation_in_database(token) is False

    def test_a_losing_claim_leaves_the_connection_usable(self, user):
        token = self.claim_for(user)
        services._claim_rotation_in_database(token)

        assert services._claim_rotation_in_database(token) is False
        assert User.objects.filter(pk=user.pk).exists()
        assert OutstandingToken.objects.filter(user=user).count() == 1

    def test_a_token_whose_record_was_purged_is_still_claimed_exactly_once(self, user):
        token = self.claim_for(user)
        OutstandingToken.objects.filter(jti=token["jti"]).delete()

        assert services._claim_rotation_in_database(token) is True
        assert services._claim_rotation_in_database(token) is False

    def test_a_database_failure_is_not_read_as_a_competing_claim(self, user, monkeypatch):
        token = self.claim_for(user)

        def connection_lost(*args, **kwargs):
            raise OperationalError("connection lost")

        monkeypatch.setattr(BlacklistedToken.objects, "create", connection_lost)

        with pytest.raises(OperationalError):
            services._claim_rotation_in_database(token)

    def test_every_issued_token_already_has_a_record_to_claim_against(self, api, user):
        for tokens in (login(api, user, remember_me=False), login(api, user, remember_me=True)):
            jti = RefreshToken(tokens["refresh"], verify=False)["jti"]
            assert OutstandingToken.objects.filter(jti=jti).exists()

        rotated = refresh(api, login(api, user)["refresh"]).data["refresh"]

        assert OutstandingToken.objects.filter(jti=RefreshToken(rotated, verify=False)["jti"]).exists()


class TestWhatIsStored:
    def test_neither_the_spent_nor_the_issued_token_is_readable_in_the_cache(self, api, user):
        original = login(api, user)["refresh"]
        issued = refresh(api, original).data

        key = services._replay_key(original)
        stored = cache.get(key)

        assert original not in key
        assert original not in stored
        assert issued["refresh"] not in stored
        assert issued["access"] not in stored
        assert services._unseal(stored) == issued


def race_two_refreshes(original):
    start = threading.Barrier(2)
    issue = services.issue_tokens

    def slow_issue(*args, **kwargs):
        time.sleep(0.2)
        return issue(*args, **kwargs)

    answers: list[tuple[int, str]] = []

    def rotate():
        try:
            start.wait()
            response = APIClient().post(REFRESH_URL, {"refresh": original}, format="json")
            answers.append((response.status_code, response.data.get("refresh", "")))
        finally:
            connection.close()

    services.issue_tokens = slow_issue
    try:
        racers = [threading.Thread(target=rotate) for _ in range(2)]
        for racer in racers:
            racer.start()
        for racer in racers:
            racer.join()
    finally:
        services.issue_tokens = issue
    return answers


@pytest.mark.django_db(transaction=True)
def test_two_requests_racing_with_one_token_rotate_it_once(django_user_model):
    user = django_user_model.objects.create_user(email="racer@example.com", password=PASSWORD, first_name="Ray")
    original = str(RefreshToken.for_user(user))

    answers = race_two_refreshes(original)

    assert [status for status, _ in answers] == [200, 200]
    assert len({token for _, token in answers}) == 1
    assert OutstandingToken.objects.filter(user=user).count() == 2
    assert BlacklistedToken.objects.filter(token__user=user).count() == 1


@pytest.mark.django_db(transaction=True)
def test_two_requests_racing_with_the_cache_down_still_rotate_once(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(email="racer2@example.com", password=PASSWORD, first_name="Rae")
    original = str(RefreshToken.for_user(user))

    def unavailable(*args, **kwargs):
        raise ConnectionError("redis is down")

    monkeypatch.setattr(LocMemCache, "get", unavailable)
    monkeypatch.setattr(LocMemCache, "add", unavailable)
    monkeypatch.setattr(LocMemCache, "set", unavailable)

    answers = race_two_refreshes(original)

    assert sorted(status for status, _ in answers) == [200, 401]
    assert len({token for _, token in answers if token}) == 1
    assert OutstandingToken.objects.filter(user=user).count() == 2
    assert BlacklistedToken.objects.filter(token__user=user).count() == 1
