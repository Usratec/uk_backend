from datetime import timedelta

import pytest
from django.db.models import ProtectedError
from django.urls import reverse
from django.utils import timezone

from apps.learning import services
from apps.learning.models import Badge, EarnedBadge, QuestionAttempt, StudyStreak
from apps.learning.tests.conftest import sign_in

pytestmark = pytest.mark.django_db

PROGRESS_URL = reverse("learn-progress")
ANSWER_URL = reverse("learn-answer")


@pytest.fixture
def live_question(make_question, chapter, publisher, published_tree):
    chapter.refresh_from_db()
    question = make_question()
    services.publish(actor=publisher, instance=question)
    question.refresh_from_db()
    return question


def studied_on(learner, question, *days_ago: int) -> None:
    now = timezone.now()
    for days in days_ago:
        QuestionAttempt.objects.create(
            student=learner, question=question, was_correct=True, answered_at=now - timedelta(days=days)
        )


def recount(learner) -> StudyStreak:
    return services.record_study_streak(learner, force=True)


@pytest.fixture(autouse=True)
def badges(db):
    return {
        "on_a_roll": Badge.objects.create(key="on_a_roll", label="On a Roll", streak_days=3, order=1),
        "week_strong": Badge.objects.create(key="week_strong", label="Week Strong", streak_days=7, order=2),
    }


class TestKeepingTheStreak:
    def test_a_first_days_study_starts_the_streak(self, db, student, live_question):
        learner = student()
        studied_on(learner, live_question, 0)

        record = recount(learner)

        assert record.current_days == 1
        assert record.longest_days == 1
        assert record.last_study_date == timezone.localdate()

    def test_studying_twice_in_one_day_counts_once(self, db, student, live_question):
        learner = student()
        studied_on(learner, live_question, 0, 0, 0)

        assert recount(learner).current_days == 1

    def test_the_streak_grows_day_by_day(self, db, student, live_question):
        learner = student()
        studied_on(learner, live_question, 2, 1, 0)

        assert recount(learner).current_days == 3

    def test_a_missed_day_resets_the_current_streak(self, db, student, live_question):
        learner = student()
        studied_on(learner, live_question, 9, 8, 7, 6, 5, 0)

        assert recount(learner).current_days == 1

    def test_the_longest_streak_survives_the_break(self, db, student, live_question):
        learner = student()
        studied_on(learner, live_question, 9, 8, 7, 6, 5, 0)

        record = recount(learner)

        assert record.current_days == 1
        assert record.longest_days == 5

    def test_the_longest_streak_never_goes_down(self, db, student, live_question):
        learner = student()
        StudyStreak.objects.create(student=learner, longest_days=30)
        studied_on(learner, live_question, 0)

        assert recount(learner).longest_days == 30

    def test_the_longest_streak_is_raised_once_the_current_one_passes_it(self, db, student, live_question):
        learner = student()
        studied_on(learner, live_question, 1, 0)
        recount(learner)

        studied_on(learner, live_question, 3, 2)
        record = recount(learner)

        assert record.current_days == 4
        assert record.longest_days == 4

    def test_a_recount_in_the_same_day_is_not_repeated(self, db, student, live_question):
        learner = student()
        studied_on(learner, live_question, 0)
        services.record_study_streak(learner)

        studied_on(learner, live_question, 1, 2)
        unchanged = services.record_study_streak(learner)

        assert unchanged.current_days == 1

    def test_answering_a_question_records_the_streak_without_being_asked(self, api, student, live_question):
        learner = student()

        sign_in(api, learner).post(ANSWER_URL, {"questionId": live_question.pk, "selected": ["a"]}, format="json")

        assert StudyStreak.objects.get(student=learner).current_days == 1


class TestBadgesStayEarned:
    def test_three_days_earns_on_a_roll(self, db, student, live_question, badges):
        learner = student()
        studied_on(learner, live_question, 2, 1, 0)

        recount(learner)

        assert EarnedBadge.objects.filter(student=learner, badge=badges["on_a_roll"]).exists()
        assert not EarnedBadge.objects.filter(student=learner, badge=badges["week_strong"]).exists()

    def test_seven_days_earns_week_strong_too(self, db, student, live_question):
        learner = student()
        studied_on(learner, live_question, *range(7))

        recount(learner)

        assert {earned.badge.key for earned in EarnedBadge.objects.filter(student=learner)} == {
            "on_a_roll",
            "week_strong",
        }

    def test_two_days_earns_nothing_yet(self, db, student, live_question):
        learner = student()
        studied_on(learner, live_question, 1, 0)

        recount(learner)

        assert not EarnedBadge.objects.filter(student=learner).exists()

    def test_a_badge_stays_once_the_streak_breaks(self, db, student, live_question, badges):
        learner = student()
        studied_on(learner, live_question, 9, 8, 7)
        recount(learner)

        studied_on(learner, live_question, 0)
        record = recount(learner)

        assert record.current_days == 1
        assert EarnedBadge.objects.filter(student=learner, badge=badges["on_a_roll"]).exists()

    def test_earning_the_same_badge_again_makes_no_second_row(self, db, student, live_question, badges):
        learner = student()
        studied_on(learner, live_question, 2, 1, 0)

        recount(learner)
        recount(learner)
        services.award_streak_badges(learner, 7)
        services.award_streak_badges(learner, 7)

        assert EarnedBadge.objects.filter(student=learner, badge=badges["on_a_roll"]).count() == 1
        assert EarnedBadge.objects.filter(student=learner, badge=badges["week_strong"]).count() == 1

    def test_the_date_earned_is_not_moved_by_a_later_recount(self, db, student, live_question, badges):
        learner = student()
        studied_on(learner, live_question, 2, 1, 0)
        recount(learner)
        first = EarnedBadge.objects.get(student=learner, badge=badges["on_a_roll"]).earned_at

        recount(learner)

        assert EarnedBadge.objects.get(student=learner, badge=badges["on_a_roll"]).earned_at == first


class TestWhatTheProgressEndpointSays:
    def test_the_longest_streak_and_badges_are_reported(self, api, student, live_question):
        learner = student()
        studied_on(learner, live_question, 9, 8, 7, 6, 5, 0)
        recount(learner)

        summary = sign_in(api, learner).get(PROGRESS_URL).data

        assert summary["streak"] == 1
        assert summary["longestStreak"] == 5
        assert [badge["key"] for badge in summary["badges"]] == ["on_a_roll"]
        assert summary["badges"][0]["label"] == "On a Roll"

    def test_a_student_who_has_never_studied_reads_zero(self, api, student):
        summary = sign_in(api, student()).get(PROGRESS_URL).data

        assert summary["streak"] == 0
        assert summary["longestStreak"] == 0
        assert summary["badges"] == []

    def test_a_learner_with_no_streak_row_yet_is_never_shown_less_than_their_history(
        self, api, student, live_question
    ):
        learner = student()
        studied_on(learner, live_question, 4, 3, 2, 1, 0)

        summary = sign_in(api, learner).get(PROGRESS_URL).data

        assert not StudyStreak.objects.filter(student=learner).exists()
        assert summary["streak"] == 5
        assert summary["longestStreak"] == 5

    def test_a_streak_row_from_before_todays_run_is_not_believed_over_the_history(self, api, student, live_question):
        learner = student()
        studied_on(learner, live_question, 2, 1, 0)
        StudyStreak.objects.create(student=learner, current_days=1, longest_days=1)

        summary = sign_in(api, learner).get(PROGRESS_URL).data

        assert summary["streak"] == 3
        assert summary["longestStreak"] == 3

    def test_a_kept_longest_streak_still_wins_over_a_broken_run(self, api, student, live_question):
        learner = student()
        studied_on(learner, live_question, 20, 19, 18, 17, 16, 15, 14, 0)
        recount(learner)

        summary = sign_in(api, learner).get(PROGRESS_URL).data

        assert summary["streak"] == 1
        assert summary["longestStreak"] == 7

    def test_one_students_badges_are_never_another_students(self, api, student, live_question):
        earner = student()
        studied_on(earner, live_question, 2, 1, 0)
        recount(earner)

        summary = sign_in(api, student("premium")).get(PROGRESS_URL).data

        assert summary["badges"] == []
        assert summary["longestStreak"] == 0

    def test_answering_a_question_is_what_puts_the_badge_in_the_summary(self, api, student, live_question):
        learner = student()
        studied_on(learner, live_question, 2, 1)

        sign_in(api, learner).post(ANSWER_URL, {"questionId": live_question.pk, "selected": ["a"]}, format="json")
        summary = sign_in(api, learner).get(PROGRESS_URL).data

        assert summary["streak"] == 3
        assert summary["longestStreak"] == 3
        assert [badge["key"] for badge in summary["badges"]] == ["on_a_roll"]

    def test_reading_the_summary_writes_nothing(self, api, student, live_question):
        learner = student()
        studied_on(learner, live_question, 2, 1, 0)

        sign_in(api, learner).get(PROGRESS_URL)

        assert not StudyStreak.objects.filter(student=learner).exists()
        assert not EarnedBadge.objects.filter(student=learner).exists()

    def test_the_summary_still_carries_everything_it_did_before(self, api, student, live_question):
        summary = sign_in(api, student()).get(PROGRESS_URL).data

        for key in ("streak", "studyDays", "questionsAnswered", "mastery", "mockAttempts", "bestHazardScore"):
            assert key in summary


class TestStaffManagingBadges:
    def test_a_badge_staff_invented_is_awarded_like_any_other(self, db, student, live_question):
        Badge.objects.create(key="first_step", label="First Step", streak_days=1, order=0)
        learner = student()
        studied_on(learner, live_question, 0)

        recount(learner)

        assert EarnedBadge.objects.filter(student=learner, badge__key="first_step").exists()

    def test_raising_the_threshold_does_not_take_a_badge_away(self, db, student, live_question, badges):
        learner = student()
        studied_on(learner, live_question, 2, 1, 0)
        recount(learner)

        badges["on_a_roll"].streak_days = 30
        badges["on_a_roll"].save(update_fields=["streak_days"])
        recount(learner)

        assert EarnedBadge.objects.filter(student=learner, badge=badges["on_a_roll"]).exists()

    def test_lowering_the_threshold_awards_it_to_those_who_now_qualify(self, db, student, live_question, badges):
        learner = student()
        studied_on(learner, live_question, 2, 1, 0)
        recount(learner)

        badges["week_strong"].streak_days = 2
        badges["week_strong"].save(update_fields=["streak_days"])
        recount(learner)

        assert EarnedBadge.objects.filter(student=learner, badge=badges["week_strong"]).exists()

    def test_an_inactive_badge_is_not_awarded(self, db, student, live_question, badges):
        badges["on_a_roll"].is_active = False
        badges["on_a_roll"].save(update_fields=["is_active"])
        learner = student()
        studied_on(learner, live_question, 2, 1, 0)

        recount(learner)

        assert not EarnedBadge.objects.filter(student=learner).exists()

    def test_deactivating_a_badge_leaves_it_with_those_who_earned_it(self, db, student, live_question, badges):
        learner = student()
        studied_on(learner, live_question, 2, 1, 0)
        recount(learner)

        badges["on_a_roll"].is_active = False
        badges["on_a_roll"].save(update_fields=["is_active"])
        recount(learner)

        assert [badge["key"] for badge in services.badges_of(learner)] == ["on_a_roll"]

    def test_renaming_a_badge_renames_it_everywhere_it_is_reported(self, db, student, live_question, badges):
        learner = student()
        studied_on(learner, live_question, 2, 1, 0)
        recount(learner)

        badges["on_a_roll"].label = "Getting Going"
        badges["on_a_roll"].save(update_fields=["label"])

        assert services.badges_of(learner)[0]["label"] == "Getting Going"

    def test_a_badge_somebody_holds_cannot_be_deleted(self, db, student, live_question, badges):
        learner = student()
        studied_on(learner, live_question, 2, 1, 0)
        recount(learner)

        with pytest.raises(ProtectedError):
            badges["on_a_roll"].delete()

    def test_a_badge_nobody_holds_can_be_deleted(self, db, badges):
        badges["week_strong"].delete()

        assert not Badge.objects.filter(key="week_strong").exists()

    def test_no_badges_configured_means_none_are_awarded(self, db, student, live_question, badges):
        Badge.objects.all().delete()
        learner = student()
        studied_on(learner, live_question, *range(10))

        record = recount(learner)

        assert record.longest_days == 10
        assert services.badges_of(learner) == []


BADGE_CHANGELIST = reverse("admin:learning_badge_changelist")
BADGE_ADD = reverse("admin:learning_badge_add")


class TestWhoMayManageBadges:
    def test_a_content_editor_can_open_the_badge_screen(self, editor_client):
        assert editor_client.get(BADGE_CHANGELIST).status_code == 200

    def test_a_content_editor_can_add_one(self, editor_client):
        response = editor_client.post(
            BADGE_ADD,
            {"key": "first_step", "label": "First Step", "streak_days": 1, "order": 0, "is_active": "on"},
        )

        assert response.status_code == 302
        assert Badge.objects.filter(key="first_step", streak_days=1).exists()

    def test_a_content_publisher_can_too(self, publisher_client):
        assert publisher_client.get(BADGE_CHANGELIST).status_code == 200

    def test_staff_without_the_role_may_not(self, client, outsider):
        client.force_login(outsider)

        assert client.get(BADGE_CHANGELIST).status_code == 403

    def test_a_superuser_alone_is_not_enough(self, client, db):
        from apps.accounts.models import User
        from apps.learning.tests.conftest import PASSWORD

        root = User.objects.create_superuser(email="root@example.com", password=PASSWORD, first_name="Root")
        client.force_login(root)

        assert client.get(BADGE_CHANGELIST).status_code == 403

    def test_earned_badges_stay_read_only(self, editor_client):
        assert editor_client.get(reverse("admin:learning_earnedbadge_changelist")).status_code == 200
        assert editor_client.get(reverse("admin:learning_earnedbadge_add")).status_code == 403
