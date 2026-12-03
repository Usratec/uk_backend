import pytest
from django.db import IntegrityError, transaction
from django.urls import reverse

from apps.accounts import guest_services
from apps.accounts.models import GuestSession, User, hash_token
from apps.entitlements import trial
from apps.learning.models import GuestProgress, LessonProgress
from apps.learning.tests.conftest import PASSWORD, as_guest, sign_in

pytestmark = pytest.mark.django_db

START_URL = reverse("learn-trial-start")


def account(email: str = "sam@example.com") -> User:
    return User.objects.create_user(email=email, password=PASSWORD, first_name="Sam")


class TestTheToken:
    def test_only_its_hash_is_stored(self):
        session, token = guest_services.start()

        session.refresh_from_db()
        assert session.token_hash == hash_token(token)
        assert token not in session.token_hash

    def test_two_sessions_never_share_a_token(self):
        _first, first_token = guest_services.start()
        _second, second_token = guest_services.start()

        assert first_token != second_token

    def test_an_endpoint_will_not_hand_the_token_back_again(self, api, guest):
        _session, token = guest
        trial.start(_session)

        body = as_guest(api, token).get(reverse("learn-trial")).data

        assert "guestToken" not in body

    def test_the_token_is_long_enough_to_be_unguessable(self, guest):
        _session, token = guest

        assert len(token) >= 40


class TestClaiming:
    def test_claiming_is_recorded_once(self):
        session, _token = guest_services.start()
        user = account()

        first_claim = guest_services.claim(guest=session, user=user).claimed_at
        second_claim = guest_services.claim(guest=session, user=user).claimed_at

        assert first_claim is not None
        assert second_claim == first_claim

    def test_a_second_account_is_refused(self):
        session, _token = guest_services.start()
        guest_services.claim(guest=session, user=account("first@example.com"))

        with pytest.raises(guest_services.AlreadyClaimedError):
            guest_services.claim(guest=session, user=account("second@example.com"))

    def test_a_claimed_session_is_no_longer_a_guest_s(self, api):
        session, token = guest_services.start()
        guest_services.claim(guest=session, user=account())

        request = api.get("/").wsgi_request
        request.META["HTTP_X_GUEST_TOKEN"] = token

        assert guest_services.session_in(request) is not None
        assert guest_services.unclaimed_session_in(request) is None

    def test_the_claim_must_carry_a_date(self):
        session, _token = guest_services.start()

        with pytest.raises(IntegrityError), transaction.atomic():
            GuestSession.objects.filter(pk=session.pk).update(claimed_by=account())


class TestGuestProgressRows:
    def test_a_row_must_name_exactly_one_item(self, subchapter, make_ebook, make_section):
        session, _token = guest_services.start()
        book = make_ebook(slug="guide", title="Guide", file=None)

        with pytest.raises(IntegrityError), transaction.atomic():
            GuestProgress.objects.create(session=session, subchapter=subchapter, section=make_section(book))

    def test_a_row_must_name_something(self):
        session, _token = guest_services.start()

        with pytest.raises(IntegrityError), transaction.atomic():
            GuestProgress.objects.create(session=session)

    def test_two_guests_may_each_finish_the_same_lesson(self, subchapter):
        first, _ = guest_services.start()
        second, _ = guest_services.start()

        GuestProgress.objects.create(session=first, subchapter=subchapter)
        GuestProgress.objects.create(session=second, subchapter=subchapter)

        assert GuestProgress.objects.count() == 2

    def test_one_guest_cannot_finish_the_same_lesson_twice(self, subchapter):
        session, _token = guest_services.start()
        GuestProgress.objects.create(session=session, subchapter=subchapter)

        with pytest.raises(IntegrityError), transaction.atomic():
            GuestProgress.objects.create(session=session, subchapter=subchapter)

    def test_one_guest_cannot_sit_the_same_paper_twice(self, trial_world):
        session, _token = guest_services.start()
        GuestProgress.objects.create(session=session, exam=trial_world["exam"])

        with pytest.raises(IntegrityError), transaction.atomic():
            GuestProgress.objects.create(session=session, exam=trial_world["exam"])

    def test_a_clip_may_be_attempted_more_than_once(self, trial_world):
        session, _token = guest_services.start()

        GuestProgress.objects.create(session=session, clip=trial_world["clip"], result={"score": 1})
        GuestProgress.objects.create(session=session, clip=trial_world["clip"], result={"score": 4})

        assert GuestProgress.objects.filter(session=session).count() == 2

    def test_deleting_a_session_takes_its_progress_with_it(self, subchapter):
        session, _token = guest_services.start()
        GuestProgress.objects.create(session=session, subchapter=subchapter)

        session.delete()

        assert GuestProgress.objects.count() == 0

    def test_the_existing_progress_tables_are_left_alone(self, subchapter):
        """The point of a table of its own: an account's rows are untouched by any of this."""
        session, _token = guest_services.start()
        GuestProgress.objects.create(session=session, subchapter=subchapter)

        assert LessonProgress.objects.count() == 0


class TestPlayingTheTrialVideo:
    def test_a_guest_on_a_trial_can_play_the_trial_clip(self, api, guest, trial_world, bucket):
        session, token = guest
        trial.start(session)
        asset = trial_world["clip"].media

        response = as_guest(api, token).get(reverse("learn-media-playback", args=[asset.upload_token]))

        assert response.status_code in {200, 409}

    def test_a_guest_on_a_trial_cannot_play_a_locked_clip(self, api, guest, trial_world, bucket):
        session, token = guest
        trial.start(session)
        asset = trial_world["other_clip"].media

        response = as_guest(api, token).get(reverse("learn-media-playback", args=[asset.upload_token]))

        assert response.status_code == 402

    def test_a_guest_without_a_trial_cannot_play_anything(self, api, guest, trial_world, bucket):
        _session, token = guest
        asset = trial_world["clip"].media

        response = as_guest(api, token).get(reverse("learn-media-playback", args=[asset.upload_token]))

        assert response.status_code == 402

    def test_a_visitor_with_no_session_is_refused(self, api, trial_world, bucket):
        asset = trial_world["clip"].media

        assert api.get(reverse("learn-media-playback", args=[asset.upload_token])).status_code == 401

    def test_a_subscriber_still_plays_every_clip(self, api, student, trial_world, bucket):
        asset = trial_world["other_clip"].media

        response = sign_in(api, student()).get(reverse("learn-media-playback", args=[asset.upload_token]))

        assert response.status_code in {200, 409}


class TestTheSegmentKeyPass:
    def test_a_guest_pass_names_the_session_and_not_a_user(self, guest):
        from apps.learning import key_auth

        session, _token = guest
        pass_token = key_auth.issue(learner=session)

        holder = key_auth.holder_of(pass_token, max_age_seconds=300)
        assert holder == session

    def test_a_user_pass_still_names_the_user(self):
        from apps.learning import key_auth

        user = account()
        holder = key_auth.holder_of(key_auth.issue(learner=user), max_age_seconds=300)

        assert holder == user

    def test_a_claimed_session_s_pass_stops_working(self, guest):
        from apps.learning import key_auth

        session, _token = guest
        pass_token = key_auth.issue(learner=session)
        guest_services.claim(guest=session, user=account())

        assert key_auth.holder_of(pass_token, max_age_seconds=300) is None

    def test_the_cookie_alone_fetches_the_key_for_a_trial_clip(self, api, guest, trial_world):
        from apps.learning import key_auth
        from apps.learning.models import MediaAsset

        session, _token = guest
        trial.start(session)
        asset = trial_world["clip"].media
        MediaAsset.objects.filter(pk=asset.pk).update(hls_key=b"0123456789abcdef")

        api.cookies[key_auth.COOKIE_NAME] = key_auth.issue(learner=session)
        response = api.get(reverse("learn-media-key", args=[asset.upload_token]))

        assert response.status_code == 200

    def test_the_cookie_does_not_open_a_locked_clip(self, api, guest, trial_world):
        from apps.learning import key_auth
        from apps.learning.models import MediaAsset

        session, _token = guest
        trial.start(session)
        asset = trial_world["other_clip"].media
        MediaAsset.objects.filter(pk=asset.pk).update(hls_key=b"0123456789abcdef")

        api.cookies[key_auth.COOKIE_NAME] = key_auth.issue(learner=session)
        response = api.get(reverse("learn-media-key", args=[asset.upload_token]))

        assert response.status_code == 403

    def test_a_guest_pass_is_never_accepted_as_a_login(self, api, guest, trial_world):
        from apps.learning import key_auth

        session, _token = guest
        trial.start(session)
        api.cookies[key_auth.COOKIE_NAME] = key_auth.issue(learner=session)

        assert api.get(reverse("cabinet-profile")).status_code == 401
        assert api.get(reverse("learn-progress")).status_code == 401
