import pytest
from django.urls import reverse

from apps.entitlements import trial
from apps.learning.api import PLAN_NEEDED
from apps.learning.tests.conftest import as_guest, expire, sign_in

pytestmark = pytest.mark.django_db


def clip_url(slug: str) -> str:
    return reverse("learn-hazard-clip", args=[slug])


def attempt_url(slug: str) -> str:
    return reverse("learn-hazard-attempt", args=[slug])


def exam_url(slug: str) -> str:
    return reverse("learn-exam", args=[slug])


def submit_url(slug: str) -> str:
    return reverse("learn-exam-submit", args=[slug])


def assert_plan_needed(response) -> None:
    assert response.status_code == 402
    assert response.data == {"detail": PLAN_NEEDED}


@pytest.fixture
def on_trial(api, guest, trial_world):
    session, token = guest
    trial.start(session)
    return as_guest(api, token), trial_world


@pytest.fixture
def after_the_trial(api, guest, trial_world):
    session, token = guest
    expire(trial.start(session))
    return as_guest(api, token), trial_world


class TestAnExpiredTrial:
    def test_an_existing_hazard_clip_asks_for_a_plan(self, after_the_trial):
        client, world = after_the_trial

        assert_plan_needed(client.get(clip_url(world["clip"].slug)))

    def test_attempting_an_existing_hazard_clip_asks_for_a_plan(self, after_the_trial):
        client, world = after_the_trial

        assert_plan_needed(client.post(attempt_url(world["clip"].slug), {"clicks": [10.5]}, format="json"))

    def test_an_existing_mock_test_asks_for_a_plan(self, after_the_trial):
        client, world = after_the_trial

        assert_plan_needed(client.get(exam_url(world["exam"].slug)))

    def test_an_existing_lesson_still_asks_for_a_plan(self, after_the_trial):
        client, world = after_the_trial
        url = reverse("learn-lesson", args=[world["lesson"].slug])

        assert_plan_needed(client.get(url))


class TestAnActiveTrial:
    def test_a_clip_outside_the_trial_asks_for_a_plan(self, on_trial):
        client, world = on_trial

        assert_plan_needed(client.get(clip_url(world["other_clip"].slug)))

    def test_a_mock_test_outside_the_trial_asks_for_a_plan(self, on_trial):
        client, world = on_trial

        assert_plan_needed(client.get(exam_url(world["other_exam"].slug)))

    def test_submitting_a_mock_test_outside_the_trial_asks_for_a_plan(self, on_trial):
        client, world = on_trial

        assert_plan_needed(client.post(submit_url(world["other_exam"].slug), {"answers": {}}, format="json"))

    def test_the_included_clip_still_plays(self, on_trial):
        client, world = on_trial

        response = client.get(clip_url(world["clip"].slug))

        assert response.status_code == 200
        assert response.data["slug"] == world["clip"].slug

    def test_the_included_mock_test_still_starts(self, on_trial):
        client, world = on_trial

        response = client.get(exam_url(world["exam"].slug))

        assert response.status_code == 200
        assert response.data["exam"]["slug"] == world["exam"].slug


class TestAPaidStudent:
    def test_an_entitled_clip_plays(self, api, student, trial_world):
        response = sign_in(api, student()).get(clip_url(trial_world["other_clip"].slug))

        assert response.status_code == 200
        assert response.data["slug"] == trial_world["other_clip"].slug

    def test_an_entitled_mock_test_starts(self, api, student, trial_world):
        response = sign_in(api, student()).get(exam_url(trial_world["other_exam"].slug))

        assert response.status_code == 200
        assert response.data["exam"]["slug"] == trial_world["other_exam"].slug


class TestWhatIsGenuinelyMissing:
    def test_an_unknown_clip_is_still_not_found(self, api, student, trial_world):
        assert sign_in(api, student()).get(clip_url("no-such-clip")).status_code == 404

    def test_attempting_an_unknown_clip_is_still_not_found(self, api, student, trial_world):
        response = sign_in(api, student()).post(attempt_url("no-such-clip"), {"clicks": []}, format="json")

        assert response.status_code == 404

    def test_an_unknown_mock_test_is_still_not_found(self, api, student, trial_world):
        assert sign_in(api, student()).get(exam_url("no-such-exam")).status_code == 404

    def test_a_clip_that_is_not_published_is_still_not_found(self, api, student, trial_world, publisher):
        from apps.learning import services

        services.unpublish(actor=publisher, instance=trial_world["other_clip"])

        assert sign_in(api, student()).get(clip_url(trial_world["other_clip"].slug)).status_code == 404

    def test_a_mock_test_that_is_not_published_is_still_not_found(self, api, student, trial_world, publisher):
        from apps.learning import services

        services.unpublish(actor=publisher, instance=trial_world["other_exam"])

        assert sign_in(api, student()).get(exam_url(trial_world["other_exam"].slug)).status_code == 404

    def test_a_clip_outside_the_trial_is_not_found_when_it_does_not_exist(self, on_trial):
        client, _world = on_trial

        assert client.get(clip_url("no-such-clip")).status_code == 404
