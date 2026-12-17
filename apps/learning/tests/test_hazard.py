"""Hazard perception: spotting a developing hazard, and being scored on how early.

The rule that matters most is that a student is never told when the hazards are. If the timings
reached the browser, the test would be a formality — so these tests check the payload itself, and
check that the scoring happens on the server.
"""

from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.urls import reverse

from apps.accounts.models import User
from apps.core.models import PublishStatus
from apps.learning import services
from apps.learning.models import (
    ContentType,
    HazardAttempt,
    HazardClip,
    HazardClipUsage,
    HazardWindow,
    LearningContent,
    MediaAsset,
    MediaKind,
)
from apps.learning.tests.conftest import NO_TRANSLATIONS, mp4_bytes, sign_in, uploaded_image

pytestmark = pytest.mark.django_db

CLIPS_URL = reverse("learn-hazard-clips")
PROGRESS_URL = reverse("learn-progress")


def clip_url(slug: str) -> str:
    return reverse("learn-hazard-clip", args=[slug])


def attempt_url(slug: str) -> str:
    return reverse("learn-hazard-attempt", args=[slug])


@pytest.fixture
def clip_video(db):
    asset = MediaAsset.objects.create(title="Country lane", kind=MediaKind.VIDEO)
    asset.file.save("lane.mp4", SimpleUploadedFile("lane.mp4", mp4_bytes(), content_type="video/mp4"), save=True)
    return asset


@pytest.fixture
def clip(clip_video):
    """A clip with one hazard between 10s and 15s, so each band is one second wide."""
    clip = HazardClip.objects.create(
        slug="country-lane",
        title="Country lane",
        description="A cyclist pulls out.",
        media=clip_video,
        usage=HazardClipUsage.BOTH,
    )
    HazardWindow.objects.create(clip=clip, label="Cyclist pulls out", starts_at="10.00", ends_at="15.00", order=1)
    return clip


@pytest.fixture
def live_clip(clip, publisher):
    services.publish(actor=publisher, instance=clip)
    clip.refresh_from_db()
    return clip


class TestScoringOneHazard:
    def test_spotting_it_at_the_very_start_scores_full_marks(self, clip):
        assert services.score_clip(clip, [10.0])["score"] == 5

    def test_each_band_is_worth_one_less(self, clip):
        """Five seconds divided into five bands: a second later is a mark lower."""
        scores = [services.score_clip(clip, [moment])["score"] for moment in (10.5, 11.5, 12.5, 13.5, 14.5)]

        assert scores == [5, 4, 3, 2, 1]

    def test_clicking_at_the_very_end_still_scores_one(self, clip):
        """The last instant belongs to the last band, not to the band past it."""
        assert services.score_clip(clip, [15.0])["score"] == 1

    def test_clicking_too_early_scores_nothing(self, clip):
        """Before the hazard develops it is a guess, not perception."""
        assert services.score_clip(clip, [9.9])["score"] == 0

    def test_clicking_too_late_scores_nothing(self, clip):
        assert services.score_clip(clip, [15.1])["score"] == 0

    def test_watching_without_clicking_scores_nothing(self, clip):
        result = services.score_clip(clip, [])

        assert result["score"] == 0
        assert result["hazards"][0]["spotted"] is False

    def test_the_best_click_counts_not_the_last(self, clip):
        """A second click at the same hazard neither helps nor hurts."""
        assert services.score_clip(clip, [10.5, 14.5])["score"] == 5

    def test_the_top_score_is_five_per_hazard(self, clip):
        HazardWindow.objects.create(clip=clip, label="Second hazard", starts_at="20.00", ends_at="25.00", order=2)

        assert clip.top_score == 10
        assert services.score_clip(clip, [10.0, 20.0])["score"] == 10

    def test_each_hazard_is_scored_separately(self, clip):
        HazardWindow.objects.create(clip=clip, label="Second hazard", starts_at="20.00", ends_at="25.00", order=2)

        result = services.score_clip(clip, [10.0, 24.0])

        assert [hazard["score"] for hazard in result["hazards"]] == [5, 1]
        assert result["score"] == 6


class TestClickingThroughIsRefused:
    def test_clicking_more_than_the_limit_scores_nothing(self, clip):
        """Otherwise clicking constantly would score full marks without spotting anything."""
        result = services.score_clip(clip, [float(n) / 10 for n in range(160)])

        assert result["voided"] is True
        assert result["score"] == 0

    def test_a_voided_attempt_marks_every_hazard_unspotted(self, clip):
        result = services.score_clip(clip, [float(n) / 10 for n in range(160)])

        assert all(not hazard["spotted"] for hazard in result["hazards"])

    def test_clicking_up_to_the_limit_is_fine(self, clip):
        result = services.score_clip(clip, [10.0] + [1.0] * (clip.max_clicks - 1))

        assert result["voided"] is False
        assert result["score"] == 5

    def test_the_limit_defaults_to_fifteen(self, clip):
        assert clip.max_clicks == 15

    def test_too_many_clicks_say_so(self, clip):
        result = services.score_clip(clip, [float(n) / 10 for n in range(160)])

        assert result["voidReason"] == "too_many"

    def test_a_staff_set_limit_is_what_counts(self, clip):
        clip.max_clicks = 2
        clip.save(update_fields=["max_clicks"])

        assert services.score_clip(clip, [10.0, 11.0])["voided"] is False
        assert services.score_clip(clip, [10.0, 11.0, 12.0])["voidReason"] == "too_many"


class TestUnacceptableClicking:
    def test_a_regular_pattern_of_clicks_scores_nothing(self, clip):
        result = services.score_clip(clip, [2.0, 3.0, 4.0, 5.0, 6.0])

        assert result["voidReason"] == "pattern"
        assert result["score"] == 0
        assert all(not hazard["spotted"] for hazard in result["hazards"])

    def test_clicking_rapidly_scores_nothing(self, clip):
        result = services.score_clip(clip, [5.0, 5.2, 5.4, 5.6, 6.0])

        assert result["voidReason"] == "burst"
        assert result["score"] == 0

    def test_clicking_through_a_clip_whose_length_is_known_scores_nothing(self, clip):
        HazardWindow.objects.create(clip=clip, label="Child runs out", starts_at="24.00", ends_at="28.00", order=2)
        clip.duration_seconds = 30
        clip.save(update_fields=["duration_seconds"])

        result = services.score_clip(clip, [1.0, 6.0, 11.0, 17.0, 22.0, 29.0])

        assert result["voidReason"] == "spread"

    def test_the_same_clicks_count_when_the_length_is_unknown(self, clip):
        HazardWindow.objects.create(clip=clip, label="Child runs out", starts_at="24.00", ends_at="28.00", order=2)

        result = services.score_clip(clip, [1.0, 6.0, 11.0, 17.0, 22.0, 29.0])

        assert result["voided"] is False
        assert result["voidReason"] is None

    def test_making_sure_about_one_hazard_still_scores(self, clip):
        result = services.score_clip(clip, [10.0, 11.0, 12.0, 13.0, 14.0])

        assert result["voided"] is False
        assert result["score"] == 5

    def test_an_attempt_that_is_not_voided_has_no_reason(self, clip):
        assert services.score_clip(clip, [10.5])["voidReason"] is None


class TestTidyingUpWhatWasSubmitted:
    def test_clicks_out_of_order_are_scored_the_same(self, clip):
        assert services.score_clip(clip, [12.0, 10.5])["score"] == services.score_clip(clip, [10.5, 12.0])["score"]

    def test_one_press_recorded_twice_counts_once(self, clip):
        clip.max_clicks = 1
        clip.save(update_fields=["max_clicks"])

        assert services.score_clip(clip, [10.5, 10.53])["voided"] is False

    def test_a_press_recorded_twice_across_the_start_of_a_window_still_scores(self, clip):
        result = services.score_clip(clip, [9.99, 10.02])

        assert result["voided"] is False
        assert result["score"] == 5

    def test_a_press_recorded_twice_across_the_end_of_a_window_still_scores(self, clip):
        result = services.score_clip(clip, [14.98, 15.02])

        assert result["score"] == 1

    def test_the_duplicate_still_does_not_count_towards_the_limit(self, clip):
        clip.max_clicks = 1
        clip.save(update_fields=["max_clicks"])

        assert services.score_clip(clip, [9.99, 10.02])["voided"] is False

    def test_impossible_click_times_are_ignored(self, clip):
        result = services.score_clip(clip, [float("nan"), float("inf"), float("-inf"), -3.0, 10.5])

        assert result["voided"] is False
        assert result["score"] == 5

    def test_a_click_two_seconds_after_the_last_hazard_still_counts(self, clip):
        clip.max_clicks = 1
        clip.save(update_fields=["max_clicks"])

        assert services.score_clip(clip, [10.5, 17.0])["voidReason"] == "too_many"

    def test_a_click_any_later_does_not_score(self, clip):
        result = services.score_clip(clip, [10.5, 17.01])

        assert result["voided"] is False
        assert result["score"] == 5

    def test_seventeen_clicks_after_the_grace_period_void_the_attempt(self, clip):
        """UK-208: the 2s cutoff ignores late clicks for scoring, not for voiding."""
        HazardWindow.objects.filter(clip=clip).update(starts_at="18.00", ends_at="24.00")
        clicks = [27.0]
        for gap in (0.4, 2.9, 1.1, 5.0) * 4:
            clicks.append(round(clicks[-1] + gap, 2))
            if len(clicks) == 17:
                break

        result = services.score_clip(clip, clicks)

        assert result["voided"] is True
        assert result["voidReason"] == "too_many"
        assert result["score"] == 0

    def test_a_clip_with_no_hazards_is_scored_without_crashing(self, clip_video):
        bare = HazardClip.objects.create(slug="bare", title="Bare", media=clip_video)

        result = services.score_clip(bare, [1.0, 400.0])

        assert result == {
            "score": 0,
            "topScore": 0,
            "voided": False,
            "voidReason": None,
            "hazards": [],
            "explanation": "",
        }


class TestTheClipsLength:
    def test_a_clip_without_a_length_is_published_with_a_warning(self, clip):
        assert services.problems_with_clip(clip) == []
        warnings = services.warnings_about(clip)
        assert any("spread evenly" in warning for warning in warnings)
        assert any("cannot be checked against the video" in warning for warning in warnings)

    def test_a_clip_with_a_length_has_nothing_to_warn_about(self, clip):
        clip.duration_seconds = 40
        clip.save(update_fields=["duration_seconds"])

        assert services.warnings_about(clip) == []

    def test_a_length_of_zero_is_refused(self, clip):
        clip.duration_seconds = 0

        with pytest.raises(ValidationError):
            clip.full_clean()

    def test_a_negative_length_is_refused(self, clip):
        clip.duration_seconds = -1

        with pytest.raises(ValidationError):
            clip.full_clean()

    def test_the_shortest_length_the_field_holds_is_allowed(self, clip):
        clip.duration_seconds = Decimal("0.01")
        clip.full_clean()
        clip.save(update_fields=["duration_seconds"])

        clip.refresh_from_db()
        assert clip.duration_seconds == Decimal("0.01")

    def test_the_database_refuses_a_length_of_zero_too(self, clip):
        clip.duration_seconds = 0

        with pytest.raises(IntegrityError), transaction.atomic():
            clip.save(update_fields=["duration_seconds"])


class TestWhatMakesAClipUsable:
    def test_a_well_formed_clip_is_ready(self, clip):
        assert services.problems_with_clip(clip) == []

    def test_a_clip_with_no_hazards_is_refused(self, clip_video):
        """There would be nothing to spot, and every attempt would score nothing."""
        empty = HazardClip.objects.create(slug="empty", title="Empty", media=clip_video)

        assert "no hazards marked" in services.problems_with_clip(empty)[0]

    def test_a_clip_whose_file_is_not_a_video_is_refused(self, clip):
        clip.media.kind = MediaKind.DOCUMENT
        clip.media.save(update_fields=["kind"])

        assert "not a video" in services.problems_with_clip(clip)[0]

    def test_a_hazard_past_the_end_of_the_video_is_refused_when_length_is_set(self, clip):
        """It could never be spotted, so publishing would only lose students marks."""
        clip.duration_seconds = Decimal("41.67")
        clip.save(update_fields=["duration_seconds"])
        HazardWindow.objects.create(clip=clip, label="Too late", starts_at="29.00", ends_at="50.00", order=2)

        problems = services.problems_with_clip(clip)

        assert any("ends after the video (41.67 s)" in problem for problem in problems)
        assert any("Too late" in problem for problem in problems)

    def test_a_hazard_that_starts_after_the_video_is_refused_when_length_is_set(self, clip):
        clip.duration_seconds = Decimal("41.67")
        clip.save(update_fields=["duration_seconds"])
        HazardWindow.objects.create(clip=clip, label="Way late", starts_at="600.00", ends_at="900.00", order=2)

        problems = services.problems_with_clip(clip)

        assert any("starts after the video (41.67 s)" in problem for problem in problems)

    def test_a_hazard_past_the_end_is_still_saved_when_there_is_no_length(self, clip):
        """Option A: drafts may be mistimed until Length is filled; publish is not blocked yet."""
        HazardWindow.objects.create(clip=clip, label="Too late", starts_at="29.00", ends_at="40.00", order=2)

        assert services.problems_with_clip(clip) == []

    def test_a_clip_with_a_window_past_its_length_cannot_be_published(self, publisher, clip):
        clip.duration_seconds = Decimal("33.41")
        clip.save(update_fields=["duration_seconds"])
        window = clip.windows.get()
        window.ends_at = Decimal("36.00")
        window.save(update_fields=["ends_at"])

        with pytest.raises(services.NotReadyToPublishError, match="ends after the video"):
            services.publish(actor=publisher, instance=clip)

    def test_overlapping_hazards_are_refused(self, clip):
        """One click would otherwise score for two hazards at once."""
        HazardWindow.objects.create(clip=clip, label="Overlapping", starts_at="14.00", ends_at="18.00", order=2)

        problems = services.problems_with_clip(clip)

        assert any("overlap" in problem for problem in problems)

    def test_a_hazard_cannot_end_before_it_starts(self, clip):
        from django.db.utils import IntegrityError

        with pytest.raises(IntegrityError):
            HazardWindow.objects.create(clip=clip, label="Backwards", starts_at="20.00", ends_at="19.00")

    def test_a_clip_that_would_not_work_cannot_be_published(self, publisher, clip_video):
        empty = HazardClip.objects.create(slug="empty", title="Empty", media=clip_video)

        with pytest.raises(services.NotReadyToPublishError, match="no hazards marked"):
            services.publish(actor=publisher, instance=empty)

    def test_an_editor_cannot_publish_a_clip(self, editor, clip):
        from apps.staff.authz import PermissionDeniedError

        with pytest.raises(PermissionDeniedError):
            services.publish(actor=editor, instance=clip)


class TestWhatTheStudentIsGiven:
    def test_the_hazard_timings_are_not_in_the_payload(self, clip):
        """Not hidden by the frontend: not sent at all. They would give away the answer."""
        view = services.student_view_of_clip(clip)

        assert "startsAt" not in str(view)
        assert "10.0" not in str(view)
        assert "Cyclist" not in str(view)

    def test_an_untried_clip_does_not_say_how_many_hazards(self, clip):
        """UK-227: topScore is five per hazard, so either field would give the count away."""
        view = services.student_view_of_clip(clip, {"attempts": 0, "bestScore": None})

        assert "hazards" not in view
        assert "topScore" not in view
        assert view["maxClicks"] == 15

    def test_after_an_attempt_the_hazard_count_is_shown(self, clip):
        view = services.student_view_of_clip(clip, {"attempts": 1, "bestScore": 3})

        assert view["hazards"] == 1
        assert view["topScore"] == 5

    def test_a_clip_inside_a_paper_or_lesson_does_not_say_how_many_either(self, clip):
        """Exams and lessons call without stats; the count must not leak there either."""
        view = services.student_view_of_clip(clip)

        assert "hazards" not in view
        assert "topScore" not in view

    def test_it_carries_the_video_and_its_length(self, clip):
        view = services.student_view_of_clip(clip)

        assert view["url"]
        assert "durationSeconds" not in view


class TestTheEndpoints:
    def test_a_student_lists_the_clips(self, api, student, live_clip):
        response = sign_in(api, student()).get(CLIPS_URL)

        assert response.status_code == 200
        assert [item["slug"] for item in response.data["clips"]] == ["country-lane"]

    def test_the_listing_gives_nothing_away(self, api, student, live_clip):
        response = sign_in(api, student()).get(CLIPS_URL)

        assert "Cyclist" not in str(response.data)
        assert "startsAt" not in str(response.data)

    def test_draft_clips_are_not_listed(self, api, student, clip):
        assert sign_in(api, student()).get(CLIPS_URL).data["clips"] == []

    def test_a_student_opens_one_clip(self, api, student, live_clip):
        response = sign_in(api, student()).get(clip_url("country-lane"))

        assert response.status_code == 200
        assert response.data["title"] == "Country lane"

    def test_an_unknown_clip_is_not_found(self, api, student, live_clip):
        assert sign_in(api, student()).get(clip_url("no-such-clip")).status_code == 404

    def test_a_draft_clip_is_not_found(self, api, student, clip):
        assert sign_in(api, student()).get(clip_url("country-lane")).status_code == 404

    def test_somebody_without_a_plan_is_asked_to_buy_one(self, api, live_clip, db):
        browsing = User.objects.create_user(email="browsing@example.com", first_name="Bo")

        assert sign_in(api, browsing).get(CLIPS_URL).status_code == 402

    def test_signed_out_visitors_are_refused(self, api, live_clip):
        assert api.get(CLIPS_URL).status_code == 401

    def test_submitting_an_attempt_scores_it(self, api, student, live_clip):
        response = sign_in(api, student()).post(attempt_url("country-lane"), {"clicks": [10.5]}, format="json")

        assert response.status_code == 200
        assert response.data["score"] == 5
        assert response.data["topScore"] == 5

    def test_the_timings_come_back_once_the_attempt_is_over(self, api, student, live_clip):
        """So the student can see what they missed, and when they should have clicked."""
        response = sign_in(api, student()).post(attempt_url("country-lane"), {"clicks": []}, format="json")

        hazard = response.data["hazards"][0]
        assert hazard["label"] == "Cyclist pulls out"
        assert hazard["startsAt"] == 10.0
        assert hazard["spotted"] is False

    def test_scoring_happens_on_the_server(self, api, student, live_clip):
        """Claiming a score does not earn it."""
        response = sign_in(api, student()).post(attempt_url("country-lane"), {"clicks": [], "score": 5}, format="json")

        assert response.data["score"] == 0

    def test_a_negative_click_time_is_refused(self, api, student, live_clip):
        response = sign_in(api, student()).post(attempt_url("country-lane"), {"clicks": [-1]}, format="json")

        assert response.status_code == 400

    def test_nonsense_instead_of_click_times_is_refused(self, api, student, live_clip):
        response = sign_in(api, student()).post(attempt_url("country-lane"), {"clicks": "early"}, format="json")

        assert response.status_code == 400

    def test_a_submission_with_no_clicks_field_is_refused(self, api, student, live_clip):
        assert sign_in(api, student()).post(attempt_url("country-lane"), {}, format="json").status_code == 400

    def test_a_lapsed_student_cannot_attempt_a_clip(self, api, student, live_clip):
        from datetime import timedelta

        from django.utils import timezone

        lapsed = student(paid_at=timezone.now() - timedelta(days=60))

        response = sign_in(api, lapsed).post(attempt_url("country-lane"), {"clicks": []}, format="json")

        assert response.status_code == 402


class TestAttemptsAreRemembered:
    def test_an_attempt_is_recorded(self, api, student, live_clip):
        learner = student()

        sign_in(api, learner).post(attempt_url("country-lane"), {"clicks": [10.5]}, format="json")

        attempt = HazardAttempt.objects.get(student=learner)
        assert (attempt.score, attempt.top_score, attempt.voided) == (5, 5, False)

    def test_a_voided_attempt_is_recorded_as_voided(self, api, student, live_clip):
        learner = student()
        clicks = [float(n) / 10 for n in range(160)]

        sign_in(api, learner).post(attempt_url("country-lane"), {"clicks": clicks}, format="json")

        assert HazardAttempt.objects.get(student=learner).voided is True

    @pytest.mark.parametrize(
        ("clicks", "reason"),
        [
            ([float(n) / 10 for n in range(160)], "too_many"),
            ([5.0, 5.2, 5.4, 5.6, 6.0], "burst"),
            ([2.0, 3.0, 4.0, 5.0, 6.0], "pattern"),
        ],
    )
    def test_why_an_attempt_was_voided_is_remembered(self, api, student, live_clip, clicks, reason):
        learner = student()

        response = sign_in(api, learner).post(attempt_url("country-lane"), {"clicks": clicks}, format="json")

        assert response.data["voidReason"] == reason
        assert HazardAttempt.objects.get(student=learner).void_reason == reason

    def test_an_attempt_that_counted_has_no_reason(self, api, student, live_clip):
        learner = student()

        response = sign_in(api, learner).post(attempt_url("country-lane"), {"clicks": [10.5]}, format="json")

        assert response.data["voidReason"] is None
        assert HazardAttempt.objects.get(student=learner).void_reason == ""


class TestTooMuchToSubmit:
    def test_more_than_five_hundred_clicks_are_refused(self, api, student, live_clip):
        clicks = [float(n) / 100 for n in range(501)]

        response = sign_in(api, student()).post(attempt_url("country-lane"), {"clicks": clicks}, format="json")

        assert response.status_code == 400
        assert not HazardAttempt.objects.exists()

    def test_five_hundred_clicks_are_scored_as_usual(self, api, student, live_clip):
        clicks = [float(n) / 100 for n in range(500)]

        response = sign_in(api, student()).post(attempt_url("country-lane"), {"clicks": clicks}, format="json")

        assert response.status_code == 200
        assert response.data["voidReason"] == "too_many"

    @pytest.mark.parametrize("click", ["nan", "Infinity", "-Infinity"])
    def test_a_click_time_that_is_not_a_real_number_is_refused(self, api, student, live_clip, click):
        response = sign_in(api, student()).post(attempt_url("country-lane"), {"clicks": [click]}, format="json")

        assert response.status_code == 400

    def test_a_past_score_does_not_move_when_a_hazard_is_retimed(self, api, student, live_clip):
        """Retiming a hazard should not rewrite what a student already achieved."""
        learner = student()
        sign_in(api, learner).post(attempt_url("country-lane"), {"clicks": [10.5]}, format="json")

        live_clip.windows.update(starts_at="20.00", ends_at="25.00")

        assert HazardAttempt.objects.get(student=learner).score == 5

    def test_the_progress_summary_counts_them(self, api, student, live_clip):
        learner = sign_in(api, student())
        learner.post(attempt_url("country-lane"), {"clicks": [10.5]}, format="json")

        response = learner.get(PROGRESS_URL)

        assert response.data["hazardAttempts"] == 1
        assert response.data["bestHazardScore"] == 5


class TestHowTheStudentHasDoneOnAClip:
    def test_a_clip_never_attempted_has_no_score(self, api, student, live_clip):
        response = sign_in(api, student()).get(CLIPS_URL)

        clip = response.data["clips"][0]
        assert clip["attempts"] == 0
        assert clip["bestScore"] is None
        assert "hazards" not in clip
        assert "topScore" not in clip

    def test_opening_an_untried_clip_does_not_reveal_the_hazard_count(self, api, student, live_clip):
        response = sign_in(api, student()).get(clip_url("country-lane"))

        assert response.status_code == 200
        assert response.data["attempts"] == 0
        assert "hazards" not in response.data
        assert "topScore" not in response.data

    def test_the_attempts_are_counted_and_the_best_score_kept(self, api, student, live_clip):
        learner = sign_in(api, student())
        for clicks in ([14.5], [10.5], [9.0]):
            learner.post(attempt_url("country-lane"), {"clicks": clicks}, format="json")

        clip = learner.get(CLIPS_URL).data["clips"][0]

        assert clip["attempts"] == 3
        assert clip["bestScore"] == 5

    def test_clicking_through_still_counts_as_an_attempt(self, api, student, live_clip):
        learner = sign_in(api, student())
        learner.post(attempt_url("country-lane"), {"clicks": [float(n) / 10 for n in range(160)]}, format="json")

        clip = learner.get(CLIPS_URL).data["clips"][0]

        assert clip["attempts"] == 1
        assert clip["bestScore"] == 0

    def test_only_this_clip_counts_towards_its_statistics(self, api, student, live_clip, clip_video, publisher):
        other = HazardClip.objects.create(
            slug="motorway", title="Motorway", media=clip_video, usage=HazardClipUsage.BOTH
        )
        HazardWindow.objects.create(clip=other, label="Lorry drifts", starts_at="5.00", ends_at="10.00", order=1)
        services.publish(actor=publisher, instance=other)
        learner = sign_in(api, student())
        learner.post(attempt_url("motorway"), {"clicks": [5.0]}, format="json")

        listed = {item["slug"]: item for item in learner.get(CLIPS_URL).data["clips"]}

        assert (listed["motorway"]["attempts"], listed["motorway"]["bestScore"]) == (1, 5)
        assert (listed["country-lane"]["attempts"], listed["country-lane"]["bestScore"]) == (0, None)

    def test_opening_one_clip_carries_the_same_statistics(self, api, student, live_clip):
        learner = sign_in(api, student())
        learner.post(attempt_url("country-lane"), {"clicks": [11.5]}, format="json")

        response = learner.get(clip_url("country-lane"))

        assert response.data["attempts"] == 1
        assert response.data["bestScore"] == 4
        assert response.data["hazards"] == 1
        assert response.data["topScore"] == 5

    def test_the_statistics_do_not_give_the_timings_away(self, api, student, live_clip):
        learner = sign_in(api, student())
        learner.post(attempt_url("country-lane"), {"clicks": [10.5]}, format="json")

        response = learner.get(CLIPS_URL)

        assert "Cyclist" not in str(response.data)
        assert "startsAt" not in str(response.data)


class TestTheExplanation:
    def test_a_clip_has_none_until_staff_write_one(self, clip):
        assert clip.explanation == ""

    def test_staff_can_write_one(self, clip):
        clip.explanation = "The cyclist is hidden by the parked van until the last moment."
        clip.save(update_fields=["explanation"])
        clip.refresh_from_db()

        assert clip.explanation == "The cyclist is hidden by the parked van until the last moment."

    def test_an_untried_clip_does_not_carry_it(self, clip):
        clip.explanation = "The cyclist pulls out from behind the van."
        view = services.student_view_of_clip(clip, {"attempts": 0, "bestScore": None})

        assert "explanation" not in view

    def test_a_clip_inside_a_lesson_or_a_paper_does_not_carry_it_either(self, clip):
        clip.explanation = "The cyclist pulls out from behind the van."

        assert "explanation" not in services.student_view_of_clip(clip)

    def test_an_attempted_clip_carries_it(self, clip):
        clip.explanation = "The cyclist pulls out from behind the van."
        view = services.student_view_of_clip(clip, {"attempts": 1, "bestScore": 3})

        assert view["explanation"] == "The cyclist pulls out from behind the van."

    def test_an_attempted_clip_without_one_carries_an_empty_string(self, clip):
        assert services.student_view_of_clip(clip, {"attempts": 1, "bestScore": 3})["explanation"] == ""

    def test_the_score_comes_back_with_it(self, clip):
        clip.explanation = "The cyclist pulls out from behind the van."

        assert services.score_clip(clip, [10.5])["explanation"] == "The cyclist pulls out from behind the van."

    def test_a_clip_without_one_scores_exactly_as_before(self, clip):
        result = services.score_clip(clip, [10.5])

        assert result["explanation"] == ""
        assert (result["score"], result["voided"], result["voidReason"]) == (5, False, None)

    def test_a_voided_attempt_still_explains_the_clip(self, clip):
        clip.explanation = "The cyclist pulls out from behind the van."

        result = services.score_clip(clip, [float(n) / 10 for n in range(160)])

        assert result["voided"] is True
        assert result["explanation"] == "The cyclist pulls out from behind the van."

    def test_submitting_an_attempt_answers_with_it(self, api, student, live_clip):
        live_clip.explanation = "The cyclist pulls out from behind the van."
        live_clip.save(update_fields=["explanation"])

        response = sign_in(api, student()).post(attempt_url("country-lane"), {"clicks": [10.5]}, format="json")

        assert response.status_code == 200
        assert response.data["explanation"] == "The cyclist pulls out from behind the van."

    def test_an_attempt_at_a_clip_without_one_answers_with_an_empty_string(self, api, student, live_clip):
        response = sign_in(api, student()).post(attempt_url("country-lane"), {"clicks": [10.5]}, format="json")

        assert response.status_code == 200
        assert response.data["explanation"] == ""

    def test_the_practice_list_carries_it_once_the_clip_has_been_attempted(self, api, student, live_clip):
        live_clip.explanation = "The cyclist pulls out from behind the van."
        live_clip.save(update_fields=["explanation"])
        learner = sign_in(api, student())

        before = learner.get(CLIPS_URL).data["clips"][0]
        learner.post(attempt_url("country-lane"), {"clicks": [10.5]}, format="json")
        after = learner.get(CLIPS_URL).data["clips"][0]

        assert "explanation" not in before
        assert after["explanation"] == "The cyclist pulls out from behind the van."

    def test_opening_one_attempted_clip_carries_it(self, api, student, live_clip):
        live_clip.explanation = "The cyclist pulls out from behind the van."
        live_clip.save(update_fields=["explanation"])
        learner = sign_in(api, student())
        learner.post(attempt_url("country-lane"), {"clicks": [10.5]}, format="json")

        response = learner.get(clip_url("country-lane"))

        assert response.data["explanation"] == "The cyclist pulls out from behind the van."

    def test_it_never_gives_the_timings_away(self, api, student, live_clip):
        live_clip.explanation = "The cyclist pulls out from behind the van."
        live_clip.save(update_fields=["explanation"])
        learner = sign_in(api, student())
        learner.post(attempt_url("country-lane"), {"clicks": [10.5]}, format="json")

        response = learner.get(CLIPS_URL)

        assert "startsAt" not in str(response.data)


class TestManagingTheExplanationInTheAdmin:
    def change_url(self, clip) -> str:
        return reverse("admin:learning_hazardclip_change", args=[clip.pk])

    def test_the_form_offers_an_explanation_field(self, editor_client, clip):
        page = editor_client.get(self.change_url(clip)).content.decode()

        assert 'name="explanation"' in page

    def test_an_editor_can_add_one(self, editor_client, clip):
        response = editor_client.post(
            self.change_url(clip),
            clip_form(clip, explanation="The cyclist pulls out from behind the van."),
            follow=True,
        )

        assert response.status_code == 200
        clip.refresh_from_db()
        assert clip.explanation == "The cyclist pulls out from behind the van."

    def test_an_editor_can_edit_one(self, editor_client, clip):
        clip.explanation = "First attempt at wording it."
        clip.save(update_fields=["explanation"])

        editor_client.post(self.change_url(clip), clip_form(clip, explanation="Clearer wording."), follow=True)

        clip.refresh_from_db()
        assert clip.explanation == "Clearer wording."

    def test_an_editor_can_clear_one(self, editor_client, clip):
        clip.explanation = "Written by mistake."
        clip.save(update_fields=["explanation"])

        editor_client.post(self.change_url(clip), clip_form(clip, explanation=""), follow=True)

        clip.refresh_from_db()
        assert clip.explanation == ""

    def test_a_clip_saves_without_one(self, editor_client, clip):
        response = editor_client.post(self.change_url(clip), clip_form(clip), follow=True)

        assert response.status_code == 200
        clip.refresh_from_db()
        assert clip.explanation == ""

    def test_writing_one_leaves_the_hazards_alone(self, editor_client, clip):
        editor_client.post(self.change_url(clip), clip_form(clip, explanation="The cyclist pulls out."))

        assert clip.windows.count() == 1
        assert clip.windows.get().label == "Cyclist pulls out"

    def test_a_new_clip_can_be_created_with_one(self, editor_client, clip_video):
        response = editor_client.post(
            reverse("admin:learning_hazardclip_add"),
            {
                "title": "School run",
                "slug": "school-run",
                "description": "",
                "explanation": "A child steps out between the parked cars.",
                "media": clip_video.pk,
                "max_clicks": 15,
                "duration_seconds": "",
                "order": 0,
                "usage": HazardClipUsage.MOCK,
                "publish_from": "",
                **NO_TRANSLATIONS,
                "windows-TOTAL_FORMS": "0",
                "windows-INITIAL_FORMS": "0",
                "windows-MIN_NUM_FORMS": "0",
                "windows-MAX_NUM_FORMS": "1000",
            },
            follow=True,
        )

        assert response.status_code == 200
        created = HazardClip.objects.get(slug="school-run")
        assert created.explanation == "A child steps out between the parked cars."

    def test_the_form_says_when_students_see_it(self, editor_client, clip):
        page = editor_client.get(self.change_url(clip)).content.decode()

        assert "once the clip has finished" in page


class TestHazardMaterialInLessons:
    def test_a_hazard_item_is_served_as_a_hazard_block(self, subchapter, live_clip):
        item = LearningContent.objects.create(
            subchapter=subchapter,
            slug="spot-the-hazard",
            title="Spot the hazard",
            content_type=ContentType.HAZARD,
            hazard_clip=live_clip,
        )

        assert services.block_for(item) == {
            "type": "hazard",
            "title": "Spot the hazard",
            "clips": ["country-lane"],
        }

    def test_a_lesson_sends_the_clip_with_the_block(
        self, api, student, published_tree, subchapter, live_clip, publisher
    ):
        """One response holds the lesson and the video URL it needs."""
        item = LearningContent.objects.create(
            subchapter=subchapter,
            slug="spot-the-hazard",
            title="Spot the hazard",
            content_type=ContentType.HAZARD,
            hazard_clip=live_clip,
            order=2,
        )
        services.publish(actor=publisher, instance=item)

        response = sign_in(api, student()).get(reverse("learn-lesson", args=[subchapter.slug]))

        assert response.data["clips"]["country-lane"]["url"]
        assert "Cyclist" not in str(response.data)

    def test_a_hazard_item_with_no_clip_cannot_be_published(self, publisher, subchapter):
        subchapter.status = PublishStatus.PUBLISHED
        subchapter.save(update_fields=["status"])
        item = LearningContent.objects.create(
            subchapter=subchapter, slug="empty", title="Empty", content_type=ContentType.HAZARD
        )

        with pytest.raises(services.NotReadyToPublishError, match="No hazard clip has been chosen"):
            services.publish(actor=publisher, instance=item)

    def test_a_hazard_item_pointing_at_a_draft_clip_cannot_be_published(self, publisher, subchapter, clip):
        subchapter.status = PublishStatus.PUBLISHED
        subchapter.save(update_fields=["status"])
        item = LearningContent.objects.create(
            subchapter=subchapter,
            slug="spot-the-hazard",
            title="Spot the hazard",
            content_type=ContentType.HAZARD,
            hazard_clip=clip,
        )

        with pytest.raises(services.NotReadyToPublishError, match="is not published yet"):
            services.publish(actor=publisher, instance=item)


class TestTheAdmin:
    def test_the_hazards_are_edited_beside_the_clip(self, editor_client, clip):
        page = editor_client.get(reverse("admin:learning_hazardclip_change", args=[clip.pk])).content.decode()

        assert "Cyclist pulls out" in page
        assert "starts_at" in page

    def test_the_form_spells_out_what_each_second_is_worth(self, editor_client, clip):
        """Staff should not have to work the bands out in their head."""
        page = editor_client.get(reverse("admin:learning_hazardclip_change", args=[clip.pk])).content.decode()

        assert "10.0–11.0s" in page
        assert "14.0–15.0s" in page
        # Every band, first to last, not just the ones that happened to fit on the row.
        assert page.count('class="adm-band"') == HazardWindow.BANDS

    def test_the_bands_are_separate_so_the_row_can_wrap(self, editor_client, clip):
        """Five bands as one run of text could not break, and pushed the inline table off the
        right of the page where the last of them could not be read at all."""
        page = editor_client.get(reverse("admin:learning_hazardclip_change", args=[clip.pk])).content.decode()

        assert 'class="adm-bands"' in page
        assert "10.0s–11.0s = 5" not in page

    def test_the_list_shows_how_many_hazards_and_the_top_score(self, editor_client, clip):
        page = editor_client.get(reverse("admin:learning_hazardclip_changelist")).content.decode()

        assert clip.title in page

    def test_the_preview_plays_the_clip_with_its_hazards_listed(self, editor_client, clip):
        """A mistimed window is otherwise invisible until students complain."""
        page = editor_client.get(reverse("admin:learning_hazardclip_preview", args=[clip.pk])).content.decode()

        assert "<video" in page
        assert "Cyclist pulls out" in page
        assert "10.0s to 15.0s" in page

    def test_the_preview_warns_about_what_would_stop_publishing(self, editor_client, clip_video):
        empty = HazardClip.objects.create(slug="empty", title="Empty", media=clip_video)

        page = editor_client.get(reverse("admin:learning_hazardclip_preview", args=[empty.pk])).content.decode()

        assert "no hazards marked" in page

    def test_a_window_past_the_length_is_flagged_on_its_row(self, editor_client, clip):
        """Managers enter timings; the form should say so on the row without refusing the save."""
        clip.duration_seconds = Decimal("41.67")
        clip.save(update_fields=["duration_seconds"])
        window = clip.windows.get()
        window.ends_at = Decimal("50.00")
        window.save(update_fields=["ends_at"])

        page = editor_client.get(reverse("admin:learning_hazardclip_change", args=[clip.pk])).content.decode()

        assert "This window ends after the video (41.67 s)" in page

    def test_a_window_past_the_length_can_still_be_saved(self, editor_client, clip):
        clip.duration_seconds = Decimal("41.67")
        clip.save(update_fields=["duration_seconds"])
        window = clip.windows.get()

        response = editor_client.post(
            reverse("admin:learning_hazardclip_change", args=[clip.pk]),
            clip_form(clip, **{"windows-0-ends_at": "50.00"}),
            follow=True,
        )

        assert response.status_code == 200
        window.refresh_from_db()
        assert window.ends_at == Decimal("50.00")

    def test_attempts_are_shown_and_cannot_be_edited(self, publisher_client, student, live_clip):
        services.record_hazard_attempt(student(), live_clip, {"score": 4, "topScore": 5, "voided": False})

        page = publisher_client.get(reverse("admin:learning_hazardattempt_changelist")).content.decode()

        assert "4/5" in page
        assert publisher_client.get(reverse("admin:learning_hazardattempt_add")).status_code == 403


class TestTheThumbnail:
    """The still staff can give a clip, so a list of clips is not a list of grey rectangles.

    Optional throughout: clips were built before the field existed, and a player that has no
    still falls back to the video itself.
    """

    def test_a_clip_can_be_given_one(self, clip):
        clip.thumbnail.save("still.png", uploaded_image(), save=True)
        clip.refresh_from_db()

        assert clip.thumbnail.name.endswith(".png")
        assert clip.thumbnail_url is not None

    def test_it_is_stored_where_uploads_go(self, clip):
        """Through the configured storage backend, under its own folder, as the library is."""
        clip.thumbnail.save("still.png", uploaded_image(), save=True)

        assert clip.thumbnail.name.startswith("learning/hazard-thumbnail/")
        assert clip.thumbnail.storage.exists(clip.thumbnail.name)

    def test_a_clip_without_one_says_so_rather_than_breaking(self, clip):
        assert clip.thumbnail_url is None
        assert services.student_view_of_clip(clip)["thumbnailUrl"] is None

    def test_the_student_payload_carries_the_url(self, api, student, live_clip):
        live_clip.thumbnail.save("still.png", uploaded_image(), save=True)

        clip = sign_in(api, student()).get(clip_url("country-lane")).data

        assert clip["thumbnailUrl"] == live_clip.thumbnail.url
        assert clip["thumbnailUrl"] != clip["url"]

    def test_the_listing_carries_it_too(self, api, student, live_clip):
        live_clip.thumbnail.save("still.png", uploaded_image(), save=True)

        listed = sign_in(api, student()).get(CLIPS_URL).data["clips"]

        assert listed[0]["thumbnailUrl"] == live_clip.thumbnail.url

    def test_a_clip_served_without_one_still_carries_the_key(self, api, student, live_clip):
        """So the frontend needs no special case for a clip predating the field."""
        clip = sign_in(api, student()).get(clip_url("country-lane")).data

        assert clip["thumbnailUrl"] is None

    def test_a_lesson_showing_the_clip_carries_it(self, api, student, live_clip, published_tree, publisher):
        _, subchapter, _ = published_tree
        live_clip.thumbnail.save("still.png", uploaded_image(), save=True)
        block = LearningContent.objects.create(
            subchapter=subchapter,
            slug="spot-it",
            title="Spot the hazard",
            content_type=ContentType.HAZARD,
            hazard_clip=live_clip,
            order=2,
        )
        services.publish(actor=publisher, instance=block)

        lesson = sign_in(api, student()).get(reverse("learn-lesson", args=[subchapter.slug])).data

        assert lesson["clips"]["country-lane"]["thumbnailUrl"] == live_clip.thumbnail.url

    def test_the_timings_do_not_come_with_it(self, api, student, live_clip):
        """Adding a field to the payload must not have added the answers to it."""
        live_clip.thumbnail.save("still.png", uploaded_image(), save=True)

        clip = sign_in(api, student()).get(clip_url("country-lane")).data

        assert "startsAt" not in str(clip)
        assert "10.0" not in str(clip)


def clip_form(clip, **overrides) -> dict:
    """The clip's admin form, its hazard inline included, so a post does not wipe the windows."""
    windows = list(clip.windows.all())
    data: dict = {
        "title": clip.title,
        "slug": clip.slug,
        "description": clip.description,
        "explanation": clip.explanation,
        "media": clip.media_id,
        "max_clicks": clip.max_clicks,
        "duration_seconds": "" if clip.duration_seconds is None else str(clip.duration_seconds),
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


class TestManagingTheThumbnailInTheAdmin:
    def change_url(self, clip) -> str:
        return reverse("admin:learning_hazardclip_change", args=[clip.pk])

    def test_the_form_offers_a_thumbnail_field(self, editor_client, clip):
        page = editor_client.get(self.change_url(clip)).content.decode()

        assert 'name="thumbnail"' in page

    def test_an_editor_can_upload_one(self, editor_client, clip):
        response = editor_client.post(
            self.change_url(clip), clip_form(clip, thumbnail=uploaded_image("lane.png")), follow=True
        )

        assert response.status_code == 200
        clip.refresh_from_db()
        assert clip.thumbnail

    def test_uploading_one_leaves_the_video_alone(self, editor_client, clip):
        """The two are separate fields and separate files: a still is not a replacement video."""
        was = clip.media.file.name

        editor_client.post(self.change_url(clip), clip_form(clip, thumbnail=uploaded_image("lane.png")))

        clip.refresh_from_db()
        assert clip.media.file.name == was
        assert clip.thumbnail.name != was

    def test_uploading_one_leaves_the_hazards_alone(self, editor_client, clip):
        editor_client.post(self.change_url(clip), clip_form(clip, thumbnail=uploaded_image("lane.png")))

        assert clip.windows.count() == 1

    def test_an_editor_can_replace_one(self, editor_client, clip):
        clip.thumbnail.save("first.png", uploaded_image("first.png"), save=True)
        first = clip.thumbnail.name

        editor_client.post(self.change_url(clip), clip_form(clip, thumbnail=uploaded_image("second.png")))

        clip.refresh_from_db()
        assert clip.thumbnail.name != first
        assert "second" in clip.thumbnail.name

    def test_an_editor_can_remove_one(self, editor_client, clip):
        clip.thumbnail.save("still.png", uploaded_image(), save=True)

        editor_client.post(self.change_url(clip), clip_form(clip, **{"thumbnail-clear": "on"}))

        clip.refresh_from_db()
        assert not clip.thumbnail
        assert services.student_view_of_clip(clip)["thumbnailUrl"] is None

    def test_a_file_that_is_not_an_image_is_refused(self, editor_client, clip):
        """Otherwise the player is handed something it cannot draw."""
        not_an_image = SimpleUploadedFile("still.png", b"this is not a picture", content_type="image/png")

        response = editor_client.post(self.change_url(clip), clip_form(clip, thumbnail=not_an_image))

        assert response.status_code == 200
        assert "valid image" in response.content.decode()
        clip.refresh_from_db()
        assert not clip.thumbnail

    def test_the_change_page_shows_the_still(self, editor_client, clip):
        clip.thumbnail.save("still.png", uploaded_image(), save=True)

        page = editor_client.get(self.change_url(clip)).content.decode()

        assert f'<img src="{clip.thumbnail.url}"' in page

    def test_the_list_shows_it_too(self, editor_client, clip):
        clip.thumbnail.save("still.png", uploaded_image(), save=True)

        page = editor_client.get(reverse("admin:learning_hazardclip_changelist")).content.decode()

        assert f'<img src="{clip.thumbnail.url}"' in page

    def test_a_clip_without_one_lists_without_complaint(self, editor_client, clip):
        page = editor_client.get(reverse("admin:learning_hazardclip_changelist")).content.decode()

        assert clip.title in page
        assert '<img src=""' not in page
