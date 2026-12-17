import json
from importlib import import_module

import pytest
from django.apps import apps as app_registry
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.core.models import PublishStatus
from apps.learning import media_processing, services, trial_content
from apps.learning.models import HazardClip, HazardClipUsage, PracticeExam
from apps.learning.tests.conftest import NO_TRANSLATIONS, sign_in

pytestmark = pytest.mark.django_db

CLIPS_URL = reverse("learn-hazard-clips")
ADD_URL = reverse("admin:learning_hazardclip_add")
AUTOCOMPLETE_URL = reverse("admin:autocomplete")

ALL_USAGES = [HazardClipUsage.PRACTICE, HazardClipUsage.MOCK, HazardClipUsage.BOTH]


def backfill() -> None:
    migration = import_module("apps.learning.migrations.0045_hazard_clip_usage")
    migration.keep_existing_clips_in_practice_and_tests(app_registry, None)


def clip_url(slug: str) -> str:
    return reverse("learn-hazard-clip", args=[slug])


def attempt_url(slug: str) -> str:
    return reverse("learn-hazard-attempt", args=[slug])


def change_url(clip: HazardClip) -> str:
    return reverse("admin:learning_hazardclip_change", args=[clip.pk])


def exam_change_url(exam: PracticeExam) -> str:
    return reverse("admin:learning_practiceexam_change", args=[exam.pk])


def clip_form(clip: HazardClip, **overrides) -> dict:
    windows = list(clip.windows.all())
    data: dict = {
        "title": clip.title,
        "slug": clip.slug,
        "description": clip.description,
        "explanation": clip.explanation,
        "media": clip.media_id,
        "max_clicks": clip.max_clicks,
        "duration_seconds": "",
        "order": clip.order,
        "usage": clip.usage,
        "publish_from": "",
        "windows-TOTAL_FORMS": str(len(windows)),
        "windows-INITIAL_FORMS": str(len(windows)),
        "windows-MIN_NUM_FORMS": "0",
        "windows-MAX_NUM_FORMS": "1000",
        **NO_TRANSLATIONS,
    }
    for index, window in enumerate(windows):
        data |= {
            f"windows-{index}-id": window.pk,
            f"windows-{index}-clip": clip.pk,
            f"windows-{index}-label": window.label,
            f"windows-{index}-starts_at": window.starts_at,
            f"windows-{index}-ends_at": window.ends_at,
            f"windows-{index}-order": window.order,
        }
    return data | overrides


def new_clip_form(media_id: int, usage: str, slug: str = "new-lane") -> dict:
    return {
        "title": slug.replace("-", " ").title(),
        "slug": slug,
        "description": "",
        "explanation": "",
        "media": media_id,
        "max_clicks": 15,
        "duration_seconds": "",
        "order": 0,
        "usage": usage,
        "publish_from": "",
        "windows-TOTAL_FORMS": "1",
        "windows-INITIAL_FORMS": "0",
        "windows-MIN_NUM_FORMS": "0",
        "windows-MAX_NUM_FORMS": "1000",
        "windows-0-label": "A cyclist pulls out",
        "windows-0-starts_at": "10.00",
        "windows-0-ends_at": "15.00",
        "windows-0-order": "1",
        **NO_TRANSLATIONS,
    }


def exam_form(exam: PracticeExam, places: list[tuple], **overrides) -> dict:
    questions = list(exam.exam_questions.all())
    data: dict = {
        "title": exam.title,
        "slug": exam.slug,
        "description": exam.description,
        "kind": exam.kind,
        "order": exam.order,
        "pass_mark": "" if exam.pass_mark is None else exam.pass_mark,
        "time_limit_seconds": "" if exam.time_limit_seconds is None else exam.time_limit_seconds,
        "hazard_pass_mark": "" if exam.hazard_pass_mark is None else exam.hazard_pass_mark,
        "publish_from": "",
        "exam_questions-TOTAL_FORMS": str(len(questions)),
        "exam_questions-INITIAL_FORMS": str(len(questions)),
        "exam_questions-MIN_NUM_FORMS": "0",
        "exam_questions-MAX_NUM_FORMS": "1000",
        "exam_clips-TOTAL_FORMS": str(len(places)),
        "exam_clips-INITIAL_FORMS": str(sum(1 for place_id, _ in places if place_id)),
        "exam_clips-MIN_NUM_FORMS": "0",
        "exam_clips-MAX_NUM_FORMS": "1000",
    }
    for index, asked in enumerate(questions):
        data |= {
            f"exam_questions-{index}-id": asked.pk,
            f"exam_questions-{index}-exam": exam.pk,
            f"exam_questions-{index}-question": asked.question_id,
            f"exam_questions-{index}-order": asked.order,
        }
    for index, (place_id, clip_id) in enumerate(places):
        data |= {f"exam_clips-{index}-clip": clip_id, f"exam_clips-{index}-order": index + 1}
        if place_id:
            data |= {f"exam_clips-{index}-id": place_id, f"exam_clips-{index}-exam": exam.pk}
    return data | overrides


def live(clip: HazardClip, publisher) -> HazardClip:
    services.publish(actor=publisher, instance=clip)
    clip.refresh_from_db()
    return clip


def as_practice_only(exam: PracticeExam) -> HazardClip:
    clip = exam.hazard_clips.order_by("exam_places__order")[0]
    clip.usage = HazardClipUsage.PRACTICE
    clip.save(update_fields=["usage"])
    return clip


class TestTheModel:
    def test_a_new_clip_is_kept_for_mock_tests_until_someone_chooses_otherwise(self, make_clip):
        clip = HazardClip.objects.create(slug="fresh", title="Fresh", media=make_clip(slug="source").media)

        assert clip.usage == HazardClipUsage.MOCK
        assert (clip.in_practice, clip.in_mock_tests) == (False, True)

    @pytest.mark.parametrize(
        ("usage", "practice", "mock"),
        [
            (HazardClipUsage.PRACTICE, True, False),
            (HazardClipUsage.MOCK, False, True),
            (HazardClipUsage.BOTH, True, True),
        ],
    )
    def test_each_usage_says_where_the_clip_belongs(self, make_clip, usage, practice, mock):
        clip = make_clip(usage=usage)

        assert (clip.in_practice, clip.in_mock_tests) == (practice, mock)

    def test_the_database_refuses_a_usage_that_is_not_one_of_the_three(self, make_clip):
        clip = make_clip()

        with transaction.atomic(), pytest.raises(IntegrityError):
            HazardClip.objects.filter(pk=clip.pk).update(usage="everywhere")


class TestTheMigration:
    def test_clips_already_in_the_database_are_given_both_uses(self, make_clip):
        make_clip(slug="one", usage=HazardClipUsage.MOCK)
        make_clip(slug="two", usage=HazardClipUsage.PRACTICE)

        backfill()

        assert set(HazardClip.objects.values_list("usage", flat=True)) == {HazardClipUsage.BOTH}

    def test_a_clip_that_was_already_published_still_appears_in_practice(self, api, student, make_clip, publisher):
        clip = live(make_clip(slug="legacy", usage=HazardClipUsage.MOCK), publisher)

        backfill()
        clip.refresh_from_db()
        listed = sign_in(api, student()).get(CLIPS_URL).data["clips"]

        assert clip.usage == HazardClipUsage.BOTH
        assert [item["slug"] for item in listed] == ["legacy"]


class TestTheAdmin:
    @pytest.mark.parametrize("usage", ALL_USAGES)
    def test_an_editor_can_create_a_clip_with_any_usage(self, editor_client, make_clip, usage):
        media = make_clip(slug="source").media

        editor_client.post(ADD_URL, new_clip_form(media.pk, usage), follow=True)

        assert HazardClip.objects.get(slug="new-lane").usage == usage

    @pytest.mark.parametrize("usage", ALL_USAGES)
    def test_an_editor_can_change_the_usage_of_a_clip_that_already_exists(self, editor_client, make_clip, usage):
        clip = make_clip(usage=HazardClipUsage.MOCK)

        editor_client.post(change_url(clip), clip_form(clip, usage=usage), follow=True)

        clip.refresh_from_db()
        assert clip.usage == usage

    def test_the_chosen_usage_is_the_one_shown_when_the_clip_is_opened_again(self, editor_client, make_clip):
        clip = make_clip(usage=HazardClipUsage.PRACTICE)

        page = editor_client.get(change_url(clip)).content.decode()

        assert '<option value="practice" selected>Practice</option>' in page
        assert all(f'<option value="{usage}"' in page for usage in ALL_USAGES)

    @pytest.mark.parametrize("sent", ["", "everywhere"])
    def test_a_usage_that_is_not_one_of_the_three_is_refused(self, editor_client, make_clip, sent):
        clip = make_clip(usage=HazardClipUsage.BOTH)

        editor_client.post(change_url(clip), clip_form(clip, usage=sent), follow=True)

        clip.refresh_from_db()
        assert clip.usage == HazardClipUsage.BOTH


class TestPublishing:
    @pytest.mark.parametrize(
        ("usage", "listed"),
        [(HazardClipUsage.PRACTICE, ["clip"]), (HazardClipUsage.MOCK, []), (HazardClipUsage.BOTH, ["clip"])],
    )
    def test_publishing_puts_a_clip_in_practice_only_when_its_usage_says_so(
        self, api, student, make_clip, publisher, usage, listed
    ):
        clip = live(make_clip(slug="clip", usage=usage), publisher)

        shown = sign_in(api, student()).get(CLIPS_URL).data["clips"]

        assert clip.status == PublishStatus.PUBLISHED
        assert [item["slug"] for item in shown] == listed

    @pytest.mark.parametrize("usage", ALL_USAGES)
    def test_publishing_and_unpublishing_leave_the_usage_alone(self, make_clip, publisher, usage):
        clip = live(make_clip(usage=usage), publisher)
        assert clip.usage == usage

        services.unpublish(actor=publisher, instance=clip)
        clip.refresh_from_db()

        assert clip.usage == usage

    def test_a_clip_kept_for_mock_tests_is_still_checked_before_it_is_published(self, make_clip, publisher):
        clip = make_clip(hazards=0, usage=HazardClipUsage.MOCK)

        with pytest.raises(services.NotReadyToPublishError, match="no hazards marked"):
            services.publish(actor=publisher, instance=clip)

    def test_an_unpublished_clip_is_out_of_reach_whatever_its_usage(self, api, student, make_clip):
        make_clip(slug="practice-only", usage=HazardClipUsage.PRACTICE)
        learner = sign_in(api, student())

        assert learner.get(CLIPS_URL).data["clips"] == []
        assert learner.get(clip_url("practice-only")).status_code == 404
        assert learner.post(attempt_url("practice-only"), {"clicks": [10.5]}, format="json").status_code == 404


class TestPractice:
    def test_only_the_eligible_clips_are_listed_when_they_are_mixed(self, api, student, make_clip, publisher):
        for order, (slug, usage) in enumerate(
            (
                ("a-practice", HazardClipUsage.PRACTICE),
                ("b-mock", HazardClipUsage.MOCK),
                ("c-both", HazardClipUsage.BOTH),
            ),
            start=1,
        ):
            live(make_clip(slug=slug, title=slug, usage=usage, order=order), publisher)

        listed = sign_in(api, student()).get(CLIPS_URL).data["clips"]

        assert [item["slug"] for item in listed] == ["a-practice", "c-both"]

    def test_a_clip_kept_for_mock_tests_can_be_neither_watched_nor_attempted(self, api, student, make_clip, publisher):
        live(make_clip(slug="mock-only", usage=HazardClipUsage.MOCK), publisher)
        learner = sign_in(api, student())

        assert learner.get(clip_url("mock-only")).status_code == 404
        assert learner.post(attempt_url("mock-only"), {"clicks": [10.5]}, format="json").status_code == 404

    @pytest.mark.parametrize("usage", [HazardClipUsage.PRACTICE, HazardClipUsage.BOTH])
    def test_an_eligible_clip_can_still_be_watched_and_attempted(self, api, student, make_clip, publisher, usage):
        live(make_clip(slug="clip", usage=usage), publisher)
        learner = sign_in(api, student())

        assert learner.get(clip_url("clip")).status_code == 200
        assert learner.post(attempt_url("clip"), {"clicks": [10.5]}, format="json").status_code == 200

    def test_taking_a_clip_out_of_practice_hides_it_without_touching_its_attempts(
        self, api, student, make_clip, publisher
    ):
        clip = live(make_clip(slug="either", usage=HazardClipUsage.BOTH), publisher)
        learner = sign_in(api, student())
        learner.post(attempt_url("either"), {"clicks": [10.5]}, format="json")

        clip.usage = HazardClipUsage.MOCK
        clip.save(update_fields=["usage"])

        assert learner.get(CLIPS_URL).data["clips"] == []
        assert clip.attempts.count() == 1

    def test_the_listing_takes_the_same_queries_however_many_clips_there_are(self, api, student, make_clip, publisher):
        live(make_clip(slug="one", title="One", usage=HazardClipUsage.BOTH), publisher)
        learner = sign_in(api, student())
        learner.get(CLIPS_URL)

        with CaptureQueriesContext(connection) as one_clip:
            assert len(learner.get(CLIPS_URL).data["clips"]) == 1

        for slug in ("two", "three"):
            live(make_clip(slug=slug, title=slug.title(), usage=HazardClipUsage.BOTH), publisher)

        with CaptureQueriesContext(connection) as three_clips:
            assert len(learner.get(CLIPS_URL).data["clips"]) == 3

        assert len(three_clips) == len(one_clip)


class TestTheFreeTrial:
    def test_the_trial_clip_is_a_practice_clip(self, make_clip, publisher):
        live(make_clip(slug="mock-only", title="Mock only", usage=HazardClipUsage.MOCK, order=1), publisher)
        chosen = live(
            make_clip(slug="practice-only", title="Practice", usage=HazardClipUsage.PRACTICE, order=2), publisher
        )

        assert trial_content.resolve().clip == chosen

    def test_there_is_no_trial_clip_when_every_clip_is_kept_for_mock_tests(self, make_clip, publisher):
        live(make_clip(slug="mock-only", usage=HazardClipUsage.MOCK), publisher)

        assert trial_content.resolve().clip is None


class TestMockTests:
    @pytest.mark.parametrize("usage", [HazardClipUsage.MOCK, HazardClipUsage.BOTH])
    def test_an_eligible_clip_can_be_put_in_a_test(self, editor_client, live_exam, make_clip, publisher, usage):
        clip = live(make_clip(slug="clip", usage=usage), publisher)

        editor_client.post(exam_change_url(live_exam), exam_form(live_exam, [(None, clip.pk)]), follow=True)

        assert [place.clip_id for place in live_exam.exam_clips.all()] == [clip.pk]

    def test_a_practice_only_clip_cannot_be_put_in_a_test(self, editor_client, live_exam, make_clip, publisher):
        clip = live(make_clip(slug="practice-only", usage=HazardClipUsage.PRACTICE), publisher)

        response = editor_client.post(exam_change_url(live_exam), exam_form(live_exam, [(None, clip.pk)]), follow=True)

        assert live_exam.exam_clips.count() == 0
        assert "is set to practice only" in response.content.decode()

    def test_a_practice_only_clip_is_not_offered_in_the_autocomplete(self, editor_client, make_clip, publisher):
        for slug, title, usage in (
            ("practice-only", "Practice only", HazardClipUsage.PRACTICE),
            ("mock-only", "Mock only", HazardClipUsage.MOCK),
            ("either", "Either", HazardClipUsage.BOTH),
        ):
            live(make_clip(slug=slug, title=title, usage=usage), publisher)

        response = editor_client.get(
            AUTOCOMPLETE_URL,
            {"app_label": "learning", "model_name": "examhazardclip", "field_name": "clip", "term": ""},
        )

        assert {item["text"] for item in json.loads(response.content)["results"]} == {"Mock only", "Either"}

    def test_the_lesson_block_autocomplete_still_offers_every_clip(self, editor_client, make_clip, publisher):
        live(make_clip(slug="practice-only", title="Practice only", usage=HazardClipUsage.PRACTICE), publisher)
        live(make_clip(slug="mock-only", title="Mock only", usage=HazardClipUsage.MOCK), publisher)

        response = editor_client.get(
            AUTOCOMPLETE_URL,
            {"app_label": "learning", "model_name": "learningcontent", "field_name": "hazard_clip", "term": ""},
        )

        assert {item["text"] for item in json.loads(response.content)["results"]} == {"Practice only", "Mock only"}

    def test_a_clip_already_in_a_test_survives_being_set_to_practice_only(self, editor_client, mock_with_clips):
        as_practice_only(mock_with_clips)
        before = list(mock_with_clips.exam_clips.values_list("clip_id", "order"))
        places = [(place.pk, place.clip_id) for place in mock_with_clips.exam_clips.all()]

        editor_client.post(exam_change_url(mock_with_clips), exam_form(mock_with_clips, places), follow=True)

        assert list(mock_with_clips.exam_clips.values_list("clip_id", "order")) == before

    def test_a_practice_only_clip_in_a_test_is_still_served_and_scored(self, mock_with_clips):
        clip = as_practice_only(mock_with_clips)

        served = [item.slug for item in services.clips_in_exam(mock_with_clips)]
        marked = services.mark_exam(mock_with_clips, {}, {item: [10.5] for item in served})

        assert clip.slug in served
        assert marked["hazardTotalScore"] == 10
        assert marked["hazardMaxScore"] == 10

    def test_an_exam_with_a_practice_only_clip_can_still_be_published(self, mock_with_clips, publisher):
        as_practice_only(mock_with_clips)
        services.unpublish(actor=publisher, instance=mock_with_clips)

        assert services.problems_with(mock_with_clips) == []

        services.publish(actor=publisher, instance=mock_with_clips)
        mock_with_clips.refresh_from_db()

        assert mock_with_clips.is_published

    def test_a_practice_only_clip_in_a_test_is_warned_about_rather_than_refused(self, mock_with_clips):
        clip = as_practice_only(mock_with_clips)

        warnings = services.warnings_about(mock_with_clips)

        assert any("set to practice only" in warning and clip.title in warning for warning in warnings)

    def test_a_test_of_eligible_clips_is_not_warned_about(self, mock_with_clips):
        assert not any("practice only" in warning for warning in services.warnings_about(mock_with_clips))

    def test_a_clip_only_exam_without_a_hazard_pass_mark_is_still_warned_about(self, mock_with_clips):
        as_practice_only(mock_with_clips)
        mock_with_clips.exam_questions.all().delete()

        warnings = services.warnings_about(mock_with_clips)

        assert "every student will pass it" in warnings[0]


class TestWatchingTheVideo:
    @pytest.mark.parametrize(
        ("usage", "allowed"),
        [(HazardClipUsage.PRACTICE, True), (HazardClipUsage.MOCK, False), (HazardClipUsage.BOTH, True)],
    )
    def test_the_clip_library_plays_only_what_practice_may_serve(self, student, make_clip, publisher, usage, allowed):
        clip = live(make_clip(slug="clip", usage=usage), publisher)

        assert media_processing.may_watch(student=student(), asset=clip.media) is allowed

    def test_a_clip_in_a_published_test_plays_however_it_is_used(self, student, mock_with_clips):
        clip = mock_with_clips.hazard_clips.first()
        clip.usage = HazardClipUsage.MOCK
        clip.save(update_fields=["usage"])

        assert media_processing.may_watch(student=student(), asset=clip.media) is True
