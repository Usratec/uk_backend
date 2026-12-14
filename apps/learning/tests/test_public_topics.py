import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.entitlements import trial
from apps.learning.tests.conftest import PASSWORD, as_guest, expire, sign_in

pytestmark = pytest.mark.django_db

TOPICS_URL = reverse("learn-topics")


def account(email: str = "browsing@example.com") -> User:
    return User.objects.create_user(email=email, password=PASSWORD, first_name="Bo")


class TestWhoMayRead:
    def test_an_anonymous_request_succeeds(self, api, trial_world):
        response = api.get(TOPICS_URL)

        assert response.status_code == 200
        assert [topic["slug"] for topic in response.data["topics"]] == ["first-topic", "second-topic"]

    def test_it_needs_no_authentication_header_at_all(self, api, trial_world):
        api.credentials()

        assert api.get(TOPICS_URL).status_code == 200

    def test_a_guest_with_a_session_succeeds(self, api, guest, trial_world):
        _session, token = guest

        assert as_guest(api, token).get(TOPICS_URL).status_code == 200

    def test_a_registered_user_with_no_plan_succeeds(self, api, trial_world):
        assert sign_in(api, account()).get(TOPICS_URL).status_code == 200

    def test_a_user_whose_trial_has_expired_succeeds(self, api, guest, trial_world):
        _session, token = guest
        expire(trial.start(_session))

        assert as_guest(api, token).get(TOPICS_URL).status_code == 200

    def test_an_expired_subscriber_succeeds(self, api, student, trial_world):
        from datetime import timedelta

        from apps.entitlements.models import Subscription

        lapsed = student()
        Subscription.objects.filter(user=lapsed).update(package_expires_at=timezone.now() - timedelta(days=1))

        assert sign_in(api, lapsed).get(TOPICS_URL).status_code == 200

    def test_a_subscriber_still_reads_it_as_before(self, api, student, trial_world):
        assert sign_in(api, student()).get(TOPICS_URL).status_code == 200

    def test_an_unusable_token_is_ignored_rather_than_refused(self, api, trial_world):
        api.credentials(HTTP_AUTHORIZATION="Bearer not-a-real-token")

        assert api.get(TOPICS_URL).status_code == 200


class TestTheResponseIsUnchanged:
    def test_anonymous_and_signed_in_visitors_see_the_same_syllabus(self, api, trial_world):
        from rest_framework.test import APIClient

        anonymous = APIClient().get(TOPICS_URL).data
        signed_in = sign_in(APIClient(), account()).get(TOPICS_URL).data

        assert anonymous == signed_in

    def test_the_shape_is_the_one_the_frontend_already_implements(self, api, trial_world):
        topic = api.get(TOPICS_URL).data["topics"][0]

        assert set(topic) == {"slug", "title", "description", "icon", "mastery", "questions", "lessons"}
        assert set(topic["lessons"][0]) == {"slug", "title", "summary", "minutes", "done", "videoProgress"}

    def test_it_is_not_paginated(self, api, trial_world):
        assert set(api.get(TOPICS_URL).data) == {"topics"}

    def test_no_lesson_body_is_in_it(self, api, trial_world):
        topic = api.get(TOPICS_URL).data["topics"][0]

        assert "blocks" not in topic
        assert "blocks" not in topic["lessons"][0]

    def test_drafts_are_still_hidden_from_a_visitor(self, api, trial_world):
        from apps.core.models import PublishStatus
        from apps.learning.models import Chapter

        Chapter.objects.filter(pk=trial_world["other_chapter"].pk).update(status=PublishStatus.DRAFT)

        assert [topic["slug"] for topic in api.get(TOPICS_URL).data["topics"]] == ["first-topic"]

    def test_a_chapter_scheduled_for_later_is_still_hidden(self, api, trial_world):
        from datetime import timedelta

        from apps.learning.models import Chapter

        Chapter.objects.filter(pk=trial_world["other_chapter"].pk).update(
            publish_from=timezone.now() + timedelta(days=1)
        )

        assert [topic["slug"] for topic in api.get(TOPICS_URL).data["topics"]] == ["first-topic"]

    def test_a_package_s_own_chapter_is_still_hidden_from_other_buyers(self, api, student, trial_world, packages):
        trial_world["other_chapter"].only_for_packages.add(packages["premium"])

        response = sign_in(api, student("starter")).get(TOPICS_URL)

        assert [topic["slug"] for topic in response.data["topics"]] == ["first-topic"]


class TestProgressIsStillPerLearner:
    def test_a_visitor_sees_nothing_marked_done(self, api, trial_world):
        topic = api.get(TOPICS_URL).data["topics"][0]

        assert topic["lessons"][0]["done"] is False

    def test_a_guest_sees_their_own_progress(self, api, guest, trial_world):
        session, token = guest
        trial.start(session)
        client = as_guest(api, token)
        client.post(reverse("learn-lesson-complete", args=[trial_world["lesson"].slug]))

        topics = client.get(TOPICS_URL).data["topics"]

        assert topics[0]["lessons"][0]["done"] is True
        assert topics[1]["lessons"][0]["done"] is False

    def test_one_guest_never_sees_another_s_progress(self, api, guest, trial_world):
        from apps.accounts import guest_services

        session, token = guest
        trial.start(session)
        as_guest(api, token).post(reverse("learn-lesson-complete", args=[trial_world["lesson"].slug]))

        _other, other_token = guest_services.start()
        topics = as_guest(api, other_token).get(TOPICS_URL).data["topics"]

        assert topics[0]["lessons"][0]["done"] is False

    def test_a_guest_token_does_not_count_for_a_signed_in_student(self, api, guest, trial_world, student):
        session, token = guest
        trial.start(session)
        as_guest(api, token).post(reverse("learn-lesson-complete", args=[trial_world["lesson"].slug]))

        topics = as_guest(sign_in(api, student()), token).get(TOPICS_URL).data["topics"]

        assert topics[0]["lessons"][0]["done"] is False


class TestEverythingElseStaysProtected:
    def test_the_lessons_themselves_still_need_a_learner(self, api, trial_world):
        assert api.get(reverse("learn-lesson", args=[trial_world["lesson"].slug])).status_code == 401

    def test_practice_questions_still_need_a_learner(self, api, trial_world):
        assert api.get(reverse("learn-practice")).status_code == 401

    def test_the_road_signs_still_need_a_learner(self, api, trial_world):
        assert api.get(reverse("learn-signs")).status_code == 401

    def test_the_hazard_clips_still_need_a_learner(self, api, trial_world):
        assert api.get(reverse("learn-hazard-clips")).status_code == 401

    def test_the_exams_still_need_a_learner(self, api, trial_world):
        assert api.get(reverse("learn-exams")).status_code == 401

    def test_the_ebook_shelf_still_needs_a_learner(self, api, trial_world):
        assert api.get(reverse("learn-ebook")).status_code == 401

    def test_progress_still_needs_a_learner(self, api, trial_world):
        assert api.get(reverse("learn-progress")).status_code == 401

    def test_marking_a_lesson_done_still_needs_a_learner(self, api, trial_world):
        url = reverse("learn-lesson-complete", args=[trial_world["lesson"].slug])

        assert api.post(url).status_code == 401

    def test_answering_a_question_still_needs_a_learner(self, api, trial_world):
        assert api.post(reverse("learn-answer"), {}, format="json").status_code == 401

    def test_the_offline_pack_still_needs_a_bearer_token(self, api, trial_world):
        assert api.get(reverse("learn-offline-practice")).status_code == 401

    def test_a_no_plan_account_still_cannot_read_a_lesson(self, api, trial_world):
        url = reverse("learn-lesson", args=[trial_world["lesson"].slug])

        assert sign_in(api, account()).get(url).status_code == 402
