from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.entitlements import trial
from apps.entitlements.models import Subscription
from apps.learning import free_practice
from apps.learning.api import PLAN_NEEDED
from apps.learning.models import FREE_PRACTICE_QUESTIONS_A_DAY, FreePracticeDay, Question, QuestionAttempt
from apps.learning.tests.conftest import as_guest, expire, sign_in

pytestmark = pytest.mark.django_db

ANSWER_URL = reverse("learn-answer")
PRACTICE_URL = reverse("learn-practice")
SIGNS_URL = reverse("learn-signs")


def answer(client, question, selected=("a",)):
    return client.post(ANSWER_URL, {"questionId": question.pk, "selected": list(selected)}, format="json")


@pytest.fixture
def eight_live_questions(make_question, chapter, publisher):
    from apps.core.models import PublishStatus
    from apps.learning import services

    chapter.status = PublishStatus.PUBLISHED
    chapter.save(update_fields=["status"])

    built = []
    for index in range(8):
        question = make_question(key=f"spare-{index}")
        services.publish(actor=publisher, instance=question)
        question.refresh_from_db()
        built.append(question)
    return built


@pytest.fixture
def two_chapters(chapter, make_question, publisher):
    from apps.core.models import PublishStatus
    from apps.learning import services
    from apps.learning.models import Chapter

    chapter.status = PublishStatus.PUBLISHED
    chapter.order = 1
    chapter.save(update_fields=["status", "order"])
    second = Chapter.objects.create(slug="second-area", title="Second area", order=2, status=PublishStatus.PUBLISHED)

    for owner, how_many in ((chapter, 3), (second, 10)):
        for index in range(how_many):
            question = make_question(key=f"{owner.slug}-{index}", chapter=owner)
            services.publish(actor=publisher, instance=question)

    return chapter, second


@pytest.fixture
def live_question(make_question, chapter, publisher):
    from apps.core.models import PublishStatus
    from apps.learning import services

    chapter.status = PublishStatus.PUBLISHED
    chapter.save(update_fields=["status"])
    question = make_question()
    services.publish(actor=publisher, instance=question)
    question.refresh_from_db()
    return question


@pytest.fixture
def lapsed(db):
    return User.objects.create_user(email="lapsed@example.com", first_name="Lee")


@pytest.fixture
def mock_learner(db):
    from apps.billing.models import Order, OrderStatus
    from apps.catalog.models import Feature, Package, ProductLine
    from apps.entitlements import services as entitlements

    package = Package.objects.create(
        name="Mock tests",
        duration_days=30,
        price=Decimal("9.00"),
        product_line=ProductLine.MOCK_TESTS,
        features=[Feature.EXAMS, Feature.COMPACT_EBOOK],
        exam_sittings=2,
    )
    user = User.objects.create_user(email="mocks@example.com", first_name="Mo")
    order = Order.objects.create(
        package=package,
        email=user.email,
        user=user,
        status=OrderStatus.PAID,
        paid_at=timezone.now(),
        original_price=package.price,
        final_price=package.price,
    )
    entitlements.activate(order, user)
    return user


@pytest.fixture
def expired_student(student):
    user = student()
    Subscription.objects.filter(user=user).update(
        starts_at=timezone.now() - timedelta(days=40), package_expires_at=timezone.now() - timedelta(days=1)
    )
    return user


class TestWhoTheAllowanceIsFor:
    def test_an_expired_student_may_answer_their_first_free_question(self, api, expired_student, live_question):
        response = answer(sign_in(api, expired_student), live_question)

        assert response.status_code == 200
        assert response.data["correct"] is True
        assert response.data["remainingFreeQuestions"] == 4

    def test_somebody_who_never_bought_anything_may_answer_too(self, api, lapsed, live_question):
        response = answer(sign_in(api, lapsed), live_question)

        assert response.status_code == 200
        assert response.data["remainingFreeQuestions"] == 4

    def test_a_student_on_a_plan_is_not_counted_against_the_allowance(self, api, student, live_question):
        client = sign_in(api, student())

        for _ in range(FREE_PRACTICE_QUESTIONS_A_DAY + 2):
            response = answer(client, live_question)
            assert response.status_code == 200
            assert response.data["remainingFreeQuestions"] is None

        assert FreePracticeDay.objects.count() == 0

    def test_a_mock_test_package_keeps_its_own_refusal(self, api, mock_learner, live_question):
        response = answer(sign_in(api, mock_learner), live_question)

        assert response.status_code == 402
        assert response.data == {"detail": PLAN_NEEDED}
        assert FreePracticeDay.objects.count() == 0

    def test_a_student_on_the_trial_is_not_put_on_the_allowance(self, api, lapsed, live_question):
        trial.start(lapsed)

        response = answer(sign_in(api, lapsed), live_question)

        assert response.data["remainingFreeQuestions"] is None
        assert FreePracticeDay.objects.count() == 0

    def test_a_guest_whose_trial_expired_still_asks_for_a_plan(self, api, guest, live_question):
        session, token = guest
        expire(trial.start(session))

        response = answer(as_guest(api, token), live_question)

        assert response.status_code == 402
        assert FreePracticeDay.objects.count() == 0

    def test_a_deactivated_account_is_refused_rather_than_given_free_questions(self, api, lapsed, live_question):
        lapsed.is_active = False
        lapsed.save(update_fields=["is_active"])

        assert answer(sign_in(api, lapsed), live_question).status_code == 403
        assert FreePracticeDay.objects.count() == 0


class TestWhereTheLimitBites:
    def test_a_set_is_never_longer_than_what_is_left_to_spend(self, api, lapsed, eight_live_questions):
        response = sign_in(api, lapsed).get(PRACTICE_URL, {"count": 50})

        assert len(response.data["questions"]) == 5
        assert response.data["remainingFreeQuestions"] == 5

    def test_the_set_shrinks_as_the_day_is_spent(self, api, lapsed, eight_live_questions):
        client = sign_in(api, lapsed)
        served = client.get(PRACTICE_URL, {"count": 50}).data["questions"]
        answer(client, eight_live_questions[0])
        answer(client, eight_live_questions[1])

        after = client.get(PRACTICE_URL, {"count": 50})

        assert len(served) == 5
        assert len(after.data["questions"]) == 3
        assert after.data["remainingFreeQuestions"] == 3

    def test_a_spent_day_hands_over_no_questions_at_all(self, api, lapsed, eight_live_questions):
        client = sign_in(api, lapsed)
        for question in eight_live_questions[:5]:
            answer(client, question)

        response = client.get(PRACTICE_URL, {"count": 50})

        assert response.status_code == 200
        assert response.data["questions"] == []
        assert response.data["remainingFreeQuestions"] == 0

    def test_asking_for_fewer_than_the_allowance_is_still_honoured(self, api, lapsed, eight_live_questions):
        response = sign_in(api, lapsed).get(PRACTICE_URL, {"count": 2})

        assert len(response.data["questions"]) == 2

    def test_a_student_on_a_plan_is_not_cut_down(self, api, student, eight_live_questions):
        response = sign_in(api, student()).get(PRACTICE_URL, {"count": 50})

        assert len(response.data["questions"]) == 8
        assert response.data["remainingFreeQuestions"] is None

    def test_a_set_never_carries_what_was_paid_for(self, api, lapsed, eight_live_questions):
        served = sign_in(api, lapsed).get(PRACTICE_URL, {"count": 50}).data["questions"][0]

        assert "correctIds" not in served
        assert "explanation" not in served
        assert "is_correct" not in str(served)

    def test_answering_past_the_allowance_is_still_refused_at_the_server(self, api, lapsed, eight_live_questions):
        client = sign_in(api, lapsed)

        marked = [answer(client, question).status_code for question in eight_live_questions]

        assert marked == [200] * 5 + [402] * 3
        assert QuestionAttempt.objects.filter(student=lapsed).count() == 5

    def test_the_refusal_reveals_nothing(self, api, lapsed, eight_live_questions):
        client = sign_in(api, lapsed)
        for question in eight_live_questions[:5]:
            answer(client, question)

        refused = answer(client, eight_live_questions[5])

        assert refused.status_code == 402
        assert set(refused.data) == {"detail", "remainingFreeQuestions"}


class TestTheWalkThroughTheCourse:
    def test_it_starts_at_the_first_chapter_in_order(self, api, lapsed, two_chapters):
        first, _second = two_chapters

        served = sign_in(api, lapsed).get(PRACTICE_URL, {"count": 50}).data["questions"]

        assert [question["key"] for question in served][:3] == [f"{first.slug}-{n}" for n in range(3)]

    def test_a_short_chapter_is_topped_up_from_the_next_one(self, api, lapsed, two_chapters):
        first, second = two_chapters

        served = sign_in(api, lapsed).get(PRACTICE_URL, {"count": 50}).data["questions"]

        assert [question["key"] for question in served] == [
            f"{first.slug}-0",
            f"{first.slug}-1",
            f"{first.slug}-2",
            f"{second.slug}-0",
            f"{second.slug}-1",
        ]

    def test_the_next_day_carries_on_where_it_stopped(self, api, lapsed, two_chapters):
        first, second = two_chapters
        client = sign_in(api, lapsed)
        for question in Question.objects.order_by(*free_practice.WALK_ORDER)[:5]:
            answer(client, question)
        FreePracticeDay.objects.filter(student=lapsed).update(day=timezone.localdate() - timedelta(days=1))

        served = client.get(PRACTICE_URL, {"count": 50}).data["questions"]

        assert [question["key"] for question in served] == [f"{second.slug}-{n}" for n in range(2, 7)]

    def test_a_half_spent_day_leaves_the_rest_for_tomorrow(self, api, lapsed, two_chapters):
        first, _second = two_chapters
        client = sign_in(api, lapsed)
        answer(client, Question.objects.order_by(*free_practice.WALK_ORDER).first())
        FreePracticeDay.objects.filter(student=lapsed).update(day=timezone.localdate() - timedelta(days=1))

        served = client.get(PRACTICE_URL, {"count": 50}).data["questions"]

        assert served[0]["key"] == f"{first.slug}-1"
        assert len(served) == 5

    def test_the_same_day_keeps_offering_the_same_questions(self, api, lapsed, two_chapters):
        client = sign_in(api, lapsed)

        first = [q["key"] for q in client.get(PRACTICE_URL, {"count": 50}).data["questions"]]
        again = [q["key"] for q in client.get(PRACTICE_URL, {"count": 50}).data["questions"]]

        assert first == again

    def test_a_bank_with_nothing_left_is_not_an_error(self, api, lapsed, two_chapters):
        client = sign_in(api, lapsed)
        for question in Question.objects.all():
            QuestionAttempt.objects.create(student=lapsed, question=question, was_correct=True)

        response = client.get(PRACTICE_URL, {"count": 50})

        assert response.status_code == 200
        assert response.data["questions"] == []
        assert response.data["remainingFreeQuestions"] == 5

    def test_a_lapsed_student_carries_on_past_what_they_answered_on_a_plan(self, api, lapsed, two_chapters):
        first, second = two_chapters
        for question in Question.objects.filter(chapter=first):
            QuestionAttempt.objects.create(student=lapsed, question=question, was_correct=True)

        served = sign_in(api, lapsed).get(PRACTICE_URL, {"count": 50}).data["questions"]

        assert [question["key"] for question in served] == [f"{second.slug}-{n}" for n in range(5)]

    def test_a_gated_chapter_is_not_walked_into(self, api, lapsed, two_chapters, packages):
        first, second = two_chapters
        second.only_for_packages.add(packages["premium"])

        served = sign_in(api, lapsed).get(PRACTICE_URL, {"count": 50}).data["questions"]

        assert [question["key"] for question in served] == [f"{first.slug}-{n}" for n in range(3)]

    def test_a_plan_still_gets_a_random_set_rather_than_a_walk(self, api, student, two_chapters):
        response = sign_in(api, student()).get(PRACTICE_URL, {"count": 50})

        assert len(response.data["questions"]) == 13


class TestTheModesThatChooseTheirOwnMaterial:
    def test_a_quick_check_keeps_its_linked_chapter(
        self, api, lapsed, two_chapters, make_ebook, make_section, publisher
    ):
        from apps.learning import services

        _first, second = two_chapters
        book = make_ebook(slug="guide", title="Guide", file=None)
        services.publish(actor=publisher, instance=book)
        section = make_section(book, slug="second-bit", title="Second bit", chapter=second)
        services.publish(actor=publisher, instance=section)

        served = (
            sign_in(api, lapsed)
            .get(PRACTICE_URL, {"mode": "quick-check", "section": "second-bit", "count": 50})
            .data["questions"]
        )

        assert len(served) == 5
        assert all(question["key"].startswith(second.slug) for question in served)

    def test_a_topic_keeps_its_own_chapter(self, api, lapsed, two_chapters):
        _first, second = two_chapters

        served = (
            sign_in(api, lapsed)
            .get(PRACTICE_URL, {"mode": "topic", "topic": second.slug, "count": 50})
            .data["questions"]
        )

        assert len(served) == 5
        assert all(question["key"].startswith(second.slug) for question in served)

    def test_they_spend_the_same_daily_counter(self, api, lapsed, two_chapters):
        _first, second = two_chapters
        client = sign_in(api, lapsed)
        served = client.get(PRACTICE_URL, {"mode": "topic", "topic": second.slug, "count": 50}).data["questions"]
        for key in [question["key"] for question in served][:3]:
            answer(client, Question.objects.get(key=key))

        walk = client.get(PRACTICE_URL, {"count": 50})

        assert walk.data["remainingFreeQuestions"] == 2
        assert len(walk.data["questions"]) == 2


class TestSpendingTheAllowance:
    def test_the_count_comes_down_one_question_at_a_time(self, api, lapsed, live_question):
        client = sign_in(api, lapsed)

        counted = [answer(client, live_question).data["remainingFreeQuestions"] for _ in range(5)]

        assert counted == [4, 3, 2, 1, 0]

    def test_the_sixth_question_of_the_day_is_refused(self, api, lapsed, live_question):
        client = sign_in(api, lapsed)
        for _ in range(5):
            answer(client, live_question)

        response = answer(client, live_question)

        assert response.status_code == 402
        assert response.data["detail"] == free_practice.ALLOWANCE_SPENT
        assert response.data["remainingFreeQuestions"] == 0

    def test_a_refused_question_is_not_recorded_as_an_attempt(self, api, lapsed, live_question):
        client = sign_in(api, lapsed)
        for _ in range(6):
            answer(client, live_question)

        assert QuestionAttempt.objects.filter(student=lapsed).count() == 5
        assert FreePracticeDay.objects.get(student=lapsed).used == 5

    def test_the_practice_set_reports_five_before_anything_is_answered(self, api, lapsed, live_question):
        response = sign_in(api, lapsed).get(PRACTICE_URL)

        assert response.status_code == 200
        assert response.data["remainingFreeQuestions"] == 5
        assert [question["key"] for question in response.data["questions"]] == ["distraction"]

    def test_the_practice_set_keeps_reporting_what_is_left(self, api, lapsed, live_question):
        client = sign_in(api, lapsed)
        answer(client, live_question)
        answer(client, live_question)

        assert client.get(PRACTICE_URL).data["remainingFreeQuestions"] == 3

    def test_the_practice_set_still_loads_once_the_allowance_is_spent(self, api, lapsed, live_question):
        client = sign_in(api, lapsed)
        for _ in range(5):
            answer(client, live_question)

        response = client.get(PRACTICE_URL)

        assert response.status_code == 200
        assert response.data["remainingFreeQuestions"] == 0

    def test_a_plan_reports_no_limit_rather_than_a_number(self, api, student, live_question):
        assert sign_in(api, student()).get(PRACTICE_URL).data["remainingFreeQuestions"] is None


class TestWhatDoesNotConsumeIt:
    def test_a_malformed_answer_costs_nothing(self, api, lapsed, live_question):
        response = sign_in(api, lapsed).post(ANSWER_URL, {"selected": ["a"]}, format="json")

        assert response.status_code == 400
        assert free_practice.used_today(lapsed) == 0

    def test_answering_the_same_question_again_costs_another_one(self, api, lapsed, live_question):
        client = sign_in(api, lapsed)

        first = answer(client, live_question)
        second = answer(client, live_question)

        assert [first.data["remainingFreeQuestions"], second.data["remainingFreeQuestions"]] == [4, 3]
        assert QuestionAttempt.objects.filter(student=lapsed).count() == 2

    def test_answering_a_question_that_does_not_exist_costs_nothing(self, api, lapsed, live_question):
        response = sign_in(api, lapsed).post(
            ANSWER_URL, {"questionId": live_question.pk + 999, "selected": ["a"]}, format="json"
        )

        assert response.status_code == 404
        assert free_practice.used_today(lapsed) == 0

    def test_answering_a_draft_question_costs_nothing(self, api, lapsed, make_question, chapter):
        from apps.core.models import PublishStatus

        chapter.status = PublishStatus.PUBLISHED
        chapter.save(update_fields=["status"])
        unfinished = make_question(key="unfinished")

        assert answer(sign_in(api, lapsed), unfinished).status_code == 404
        assert free_practice.used_today(lapsed) == 0

    def test_a_wrong_answer_still_costs_one(self, api, lapsed, live_question):
        response = answer(sign_in(api, lapsed), live_question, selected=["d"])

        assert response.data["correct"] is False
        assert response.data["remainingFreeQuestions"] == 4

    def test_a_failure_to_record_the_answer_refunds_the_question(self, api, lapsed, live_question, monkeypatch):
        from apps.learning import trial_progress

        def explode(*args, **kwargs):
            raise RuntimeError("the attempt could not be written")

        monkeypatch.setattr(trial_progress, "record_answer", explode)

        with pytest.raises(RuntimeError):
            answer(sign_in(api, lapsed), live_question)

        assert free_practice.used_today(lapsed) == 0

    def test_a_question_behind_a_package_is_not_free(self, api, lapsed, live_question, packages):
        live_question.chapter.only_for_packages.add(packages["premium"])

        assert answer(sign_in(api, lapsed), live_question).status_code == 404
        assert free_practice.used_today(lapsed) == 0

    def test_a_gated_question_is_kept_out_of_the_free_practice_set(self, api, lapsed, live_question, packages):
        live_question.chapter.only_for_packages.add(packages["premium"])

        assert sign_in(api, lapsed).get(PRACTICE_URL).data["questions"] == []


class TestTheDayItBelongsTo:
    def test_each_day_starts_again(self, api, lapsed, live_question):
        client = sign_in(api, lapsed)
        for _ in range(5):
            answer(client, live_question)
        FreePracticeDay.objects.filter(student=lapsed).update(day=timezone.localdate() - timedelta(days=1))

        response = answer(client, live_question)

        assert response.status_code == 200
        assert response.data["remainingFreeQuestions"] == 4

    def test_yesterday_is_left_where_it_was(self, api, lapsed, live_question):
        yesterday = timezone.localdate() - timedelta(days=1)
        FreePracticeDay.objects.create(student=lapsed, day=yesterday, used=5)

        answer(sign_in(api, lapsed), live_question)

        assert FreePracticeDay.objects.get(student=lapsed, day=yesterday).used == 5
        assert FreePracticeDay.objects.get(student=lapsed, day=timezone.localdate()).used == 1

    def test_the_allowance_does_not_come_back_within_the_same_day(self, api, lapsed, live_question):
        client = sign_in(api, lapsed)
        for _ in range(5):
            answer(client, live_question)

        assert answer(client, live_question).status_code == 402
        assert free_practice.remaining(lapsed) == 0

    def test_the_day_is_the_project_s_own_local_date(self, lapsed):
        free_practice.claim(lapsed)

        assert FreePracticeDay.objects.get(student=lapsed).day == timezone.localdate()

    def test_a_named_day_is_counted_on_its_own(self, lapsed):
        a_week_ago = timezone.localdate() - timedelta(days=7)

        free_practice.claim(lapsed, day=a_week_ago)

        assert free_practice.used_today(lapsed, day=a_week_ago) == 1
        assert free_practice.used_today(lapsed) == 0


class TestOnePersonAtATime:
    def test_one_student_s_answers_do_not_spend_another_s(self, api, lapsed, live_question, db):
        other = User.objects.create_user(email="other@example.com", first_name="Ola")
        client = sign_in(api, lapsed)
        for _ in range(5):
            answer(client, live_question)

        fresh = sign_in(type(api)(), other)

        assert answer(fresh, live_question).data["remainingFreeQuestions"] == 4
        assert free_practice.remaining(lapsed) == 0

    def test_the_allowance_is_the_signed_in_account_s_whatever_is_posted(self, api, lapsed, live_question, db):
        other = User.objects.create_user(email="other@example.com", first_name="Ola")

        sign_in(api, lapsed).post(
            ANSWER_URL,
            {"questionId": live_question.pk, "selected": ["a"], "student": other.pk, "user": other.pk},
            format="json",
        )

        assert free_practice.used_today(lapsed) == 1
        assert free_practice.used_today(other) == 0


class TestTheClaimItself:
    def test_the_allowance_cannot_be_overdrawn_by_claiming_twice_over(self, lapsed):
        taken = [free_practice.claim(lapsed) for _ in range(8)]

        assert taken == [True] * 5 + [False] * 3
        assert FreePracticeDay.objects.get(student=lapsed).used == 5

    def test_a_spent_day_is_refused_without_attempting_an_insert(self, lapsed, django_assert_num_queries):
        FreePracticeDay.objects.create(student=lapsed, day=timezone.localdate(), used=5)

        with django_assert_num_queries(2):
            assert free_practice.claim(lapsed) is False

    def test_a_row_opened_by_another_request_is_claimed_rather_than_duplicated(self, lapsed):
        FreePracticeDay.objects.create(student=lapsed, day=timezone.localdate(), used=2)

        assert free_practice.claim(lapsed) is True
        assert FreePracticeDay.objects.filter(student=lapsed).count() == 1
        assert FreePracticeDay.objects.get(student=lapsed).used == 3

    @pytest.mark.django_db(transaction=True)
    def test_simultaneous_answers_cannot_take_the_same_last_question(self):
        from concurrent.futures import ThreadPoolExecutor

        from django.db import connections

        racer = User.objects.create_user(email="racer@example.com", first_name="Ray")
        FreePracticeDay.objects.create(student=racer, day=timezone.localdate(), used=4)

        def take(_) -> bool:
            try:
                return free_practice.claim(racer)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            taken = list(pool.map(take, range(2)))

        assert sorted(taken) == [False, True]
        assert FreePracticeDay.objects.get(student=racer).used == 5

    def test_the_database_refuses_an_overdrawn_row_outright(self, lapsed):
        from django.db import IntegrityError

        with pytest.raises(IntegrityError):
            FreePracticeDay.objects.create(
                student=lapsed, day=timezone.localdate(), used=FREE_PRACTICE_QUESTIONS_A_DAY + 1
            )


class TestWhatTheAllowanceDoesNotOpen:
    def test_the_sign_library_still_asks_for_a_plan(self, api, lapsed, sign):
        assert sign_in(api, lapsed).get(SIGNS_URL).status_code == 402

    def test_the_offline_pack_still_asks_for_a_plan(self, api, lapsed, live_question):
        assert sign_in(api, lapsed).get(reverse("learn-offline-practice")).status_code == 402

    def test_synchronising_offline_answers_still_asks_for_a_plan(self, api, lapsed, live_question):
        response = sign_in(api, lapsed).post(reverse("learn-answers-batch"), [], format="json")

        assert response.status_code == 402

    def test_the_lessons_still_ask_for_a_plan(self, api, lapsed, published_tree):
        _, subchapter, _ = published_tree

        assert sign_in(api, lapsed).get(reverse("learn-lesson", args=[subchapter.slug])).status_code == 402

    def test_the_exams_still_ask_for_a_plan(self, api, lapsed, live_exam):
        assert sign_in(api, lapsed).get(reverse("learn-exam", args=[live_exam.slug])).status_code == 402

    def test_the_hazard_clips_still_ask_for_a_plan(self, api, lapsed, make_clip, publisher):
        from apps.learning import services

        clip = make_clip()
        services.publish(actor=publisher, instance=clip)

        assert sign_in(api, lapsed).get(reverse("learn-hazard-clip", args=[clip.slug])).status_code == 402

    def test_the_ebooks_still_ask_for_a_plan(self, api, lapsed, read_online):
        url = reverse("learn-ebook-detail", args=[read_online.slug])

        assert sign_in(api, lapsed).get(url).status_code == 402
