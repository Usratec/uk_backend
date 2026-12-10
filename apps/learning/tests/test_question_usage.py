import pytest
from django.urls import reverse

from apps.core.models import PublishStatus
from apps.learning import offline, services
from apps.learning.models import (
    ExamKind,
    PracticeExam,
    Question,
    QuestionOption,
    QuestionType,
    QuestionUsage,
)
from apps.learning.tests.conftest import sign_in

from .test_admin import change_url
from .test_question_images import existing_form, question_form

pytestmark = pytest.mark.django_db

ADD_URL = reverse("admin:learning_question_add")
QUESTION_LIST = reverse("admin:learning_question_changelist")
AUTOCOMPLETE_URL = reverse("admin:autocomplete")
PRACTICE_URL = reverse("learn-practice")
PROGRESS_URL = reverse("learn-progress")
TOPICS_URL = reverse("learn-topics")
PACK_URL = reverse("learn-offline-practice")
EXAMS_URL = reverse("learn-exams")
ANSWER_URL = reverse("learn-answer")


def exam_url(slug: str) -> str:
    return reverse("learn-exam", args=[slug])


@pytest.fixture
def live_chapter(chapter):
    chapter.status = PublishStatus.PUBLISHED
    chapter.save(update_fields=["status"])
    return chapter


@pytest.fixture
def publish_question(publisher):
    def publish(question: Question) -> Question:
        services.publish(actor=publisher, instance=question)
        question.refresh_from_db()
        return question

    return publish


@pytest.fixture
def live_questions(live_chapter, make_question, publish_question):
    def build() -> dict[str, Question]:
        questions = {
            usage: publish_question(make_question(key=f"in-chapter-{usage}", usage=usage))
            for usage in QuestionUsage.values
        }
        questions["loose"] = publish_question(make_question(key="no-chapter", chapter=None, usage=QuestionUsage.MOCK))
        return questions

    return build


def keys_in_practice(api, learner, **params) -> set[str]:
    response = sign_in(api, learner).get(PRACTICE_URL, {"count": 50, **params})
    assert response.status_code == 200, response.status_code
    return {question["key"] for question in response.data["questions"]}


class TestTheStoredSetting:
    def test_a_question_written_without_one_is_a_practice_question(self, chapter):
        question = Question.objects.create(chapter=chapter, key="unsaid", prompt="Why?")

        question.refresh_from_db()
        assert question.usage == QuestionUsage.PRACTICE

    @pytest.mark.parametrize("usage", QuestionUsage.values)
    def test_a_question_keeps_the_usage_it_was_saved_with(self, make_question, usage):
        question = make_question(usage=usage)

        assert Question.objects.get(pk=question.pk).usage == usage

    @pytest.mark.parametrize("usage", QuestionUsage.values)
    def test_a_question_can_be_saved_with_no_chapter_at_all(self, make_question, usage):
        question = make_question(chapter=None, usage=usage)

        stored = Question.objects.get(pk=question.pk)
        assert stored.chapter_id is None
        assert stored.usage == usage

    def test_a_chapter_can_be_taken_off_a_question_that_had_one(self, make_question):
        question = make_question()

        question.chapter = None
        question.save(update_fields=["chapter"])

        assert Question.objects.get(pk=question.pk).chapter_id is None

    def test_taking_the_chapter_off_leaves_everything_else_alone(self, make_question):
        question = make_question(key="four-answers")

        question.chapter = None
        question.save(update_fields=["chapter"])

        assert question.options.count() == 4
        assert services.problems_with_question(question) == []


class TestWritingOneInTheAdmin:
    @pytest.mark.parametrize("usage", QuestionUsage.values)
    def test_a_question_is_written_with_a_chapter_and_a_usage(self, editor_client, chapter, usage):
        response = editor_client.post(ADD_URL, question_form(chapter, usage=usage, key=f"with-{usage}"))

        assert response.status_code == 302
        written = Question.objects.get(key=f"with-{usage}")
        assert (written.chapter_id, written.usage) == (chapter.pk, usage)

    @pytest.mark.parametrize("usage", QuestionUsage.values)
    def test_a_question_is_written_without_a_chapter(self, editor_client, chapter, usage):
        form = question_form(chapter, usage=usage, key=f"loose-{usage}")
        form["chapter"] = ""

        response = editor_client.post(ADD_URL, form)

        assert response.status_code == 302
        written = Question.objects.get(key=f"loose-{usage}")
        assert written.chapter_id is None
        assert written.usage == usage

    def test_the_form_offers_the_usage_selector(self, editor_client, make_question):
        page = editor_client.get(change_url(make_question())).content.decode()

        assert 'name="usage"' in page
        assert "Mock tests" in page

    def test_the_selector_shows_what_was_saved(self, editor_client, make_question):
        page = editor_client.get(change_url(make_question(usage=QuestionUsage.MOCK))).content.decode()

        assert '<option value="mock" selected>' in page

    def test_the_usage_of_an_existing_question_is_changed(self, editor_client, chapter, make_question):
        question = make_question(key="junction-ahead")

        response = editor_client.post(change_url(question), existing_form(question, usage=QuestionUsage.MOCK))

        assert response.status_code == 302
        question.refresh_from_db()
        assert question.usage == QuestionUsage.MOCK

    def test_the_chapter_is_taken_off_an_existing_question(self, editor_client, chapter, make_question):
        question = make_question(key="junction-ahead")

        response = editor_client.post(change_url(question), existing_form(question, chapter=""))

        assert response.status_code == 302
        question.refresh_from_db()
        assert question.chapter_id is None

    def test_a_question_with_no_chapter_still_opens_in_the_admin(self, editor_client, make_question):
        question = make_question(chapter=None, usage=QuestionUsage.MOCK)

        assert editor_client.get(change_url(question)).status_code == 200
        assert editor_client.get(QUESTION_LIST).status_code == 200


class TestChapterPractice:
    def test_a_practice_question_is_asked_in_its_chapter(self, api, student, live_questions):
        live_questions()

        asked = keys_in_practice(api, student(), mode="topic", topic="road-signs")

        assert "in-chapter-practice" in asked

    def test_a_both_question_is_asked_in_its_chapter(self, api, student, live_questions):
        live_questions()

        assert "in-chapter-both" in keys_in_practice(api, student(), mode="topic", topic="road-signs")

    def test_a_mock_question_is_never_asked_in_practice_even_with_a_chapter(self, api, student, live_questions):
        live_questions()

        assert "in-chapter-mock" not in keys_in_practice(api, student(), mode="topic", topic="road-signs")

    def test_a_question_with_no_chapter_is_never_asked_in_practice(self, api, student, live_questions):
        live_questions()

        assert "no-chapter" not in keys_in_practice(api, student())

    @pytest.mark.parametrize("usage", QuestionUsage.values)
    def test_no_chapter_keeps_a_question_out_of_practice_whatever_its_usage(
        self, api, student, live_chapter, make_question, publish_question, usage
    ):
        publish_question(make_question(key=f"loose-{usage}", chapter=None, usage=usage))

        assert keys_in_practice(api, student()) == set()

    @pytest.mark.parametrize("mode", ["random", "topic", "mistakes", "saved", "weak", "review"])
    def test_every_practice_mode_leaves_the_exam_bank_out(self, api, student, live_questions, mode):
        questions = live_questions()
        learner = student()
        for question in (questions[QuestionUsage.MOCK], questions["loose"]):
            services.record_answer(learner, question, False)
            question.saved_by.create(student=learner)

        asked = keys_in_practice(api, learner, mode=mode, topic="road-signs")

        assert asked & {"in-chapter-mock", "no-chapter"} == set()

    def test_a_draft_question_stays_hidden_however_it_is_used(self, api, student, live_chapter, make_question):
        make_question(key="unfinished", usage=QuestionUsage.BOTH)

        assert keys_in_practice(api, student()) == set()

    def test_a_published_question_scheduled_for_later_is_still_withheld(
        self, api, student, live_chapter, make_question, publish_question
    ):
        from datetime import timedelta

        from django.utils import timezone

        question = make_question(key="next-week", usage=QuestionUsage.BOTH)
        publish_question(question)
        Question.objects.filter(pk=question.pk).update(publish_from=timezone.now() + timedelta(days=7))

        assert keys_in_practice(api, student()) == set()

    def test_a_question_from_another_package_is_still_withheld(
        self, api, student, live_questions, packages, live_chapter
    ):
        live_questions()
        live_chapter.only_for_packages.add(packages["premium"])

        assert keys_in_practice(api, student("starter")) == set()

    def test_moving_a_question_to_mock_tests_takes_it_out_of_practice(self, api, student, live_questions):
        questions = live_questions()
        learner = student()
        assert "in-chapter-practice" in keys_in_practice(api, learner)

        Question.objects.filter(pk=questions[QuestionUsage.PRACTICE].pk).update(usage=QuestionUsage.MOCK)

        assert "in-chapter-practice" not in keys_in_practice(api, learner)

    def test_moving_a_question_to_both_puts_it_into_practice(self, api, student, live_questions):
        questions = live_questions()
        learner = student()
        assert "in-chapter-mock" not in keys_in_practice(api, learner)

        Question.objects.filter(pk=questions[QuestionUsage.MOCK].pk).update(usage=QuestionUsage.BOTH)

        assert "in-chapter-mock" in keys_in_practice(api, learner)

    def test_giving_a_loose_question_a_chapter_puts_it_into_that_chapter(
        self, api, student, live_questions, live_chapter
    ):
        questions = live_questions()
        Question.objects.filter(pk=questions["loose"].pk).update(chapter=live_chapter, usage=QuestionUsage.PRACTICE)

        assert "no-chapter" in keys_in_practice(api, student(), mode="topic", topic="road-signs")


class TestWhatTheStudentIsSent:
    def test_a_question_with_no_chapter_reports_no_topic(self, make_question):
        view = services.student_view_of_question(make_question(chapter=None, usage=QuestionUsage.MOCK))

        assert view["topic"] is None

    def test_a_question_with_a_chapter_still_reports_it(self, make_question):
        assert services.student_view_of_question(make_question())["topic"] == "road-signs"


class TestTheAnswerCheck:
    def check(self, api, learner, question):
        return sign_in(api, learner).post(
            ANSWER_URL,
            {"questionId": question.pk, "selected": ["a"], "answeredAt": "2026-12-11T10:00:00Z"},
            format="json",
        )

    def test_a_question_in_practice_can_be_checked(self, api, student, live_questions):
        questions = live_questions()

        assert self.check(api, student(), questions[QuestionUsage.PRACTICE]).status_code == 200

    def test_a_mock_only_question_does_not_give_up_its_answer(self, api, student, live_questions):
        questions = live_questions()

        response = self.check(api, student(), questions[QuestionUsage.MOCK])

        assert response.status_code == 404
        assert "correctIds" not in response.data

    def test_a_question_with_no_chapter_does_not_give_up_its_answer(self, api, student, live_questions):
        questions = live_questions()

        assert self.check(api, student(), questions["loose"]).status_code == 404


class TestTheOfflinePack:
    def test_the_pack_holds_what_practice_would_ask(self, api, student, live_questions):
        live_questions()

        response = sign_in(api, student()).get(PACK_URL)

        assert response.status_code == 200
        assert {question["key"] for question in response.data["questions"]} == {
            "in-chapter-practice",
            "in-chapter-both",
        }
        assert response.data["total"] == 2

    def test_the_exam_bank_is_not_downloaded_for_offline_practice(self, student, live_questions):
        live_questions()

        keys = set(offline.practice_questions(student()).values_list("key", flat=True))

        assert keys & {"in-chapter-mock", "no-chapter"} == set()


class TestMastery:
    def test_a_chapter_is_measured_over_what_can_be_practised(self, api, student, published_tree, live_questions):
        questions = live_questions()
        learner = student()
        services.record_answer(learner, questions[QuestionUsage.PRACTICE], True)

        topic = next(
            topic for topic in sign_in(api, learner).get(TOPICS_URL).data["topics"] if topic["slug"] == "road-signs"
        )

        assert (topic["questions"], topic["mastery"]) == (2, 50)

    def test_answering_an_exam_only_question_cannot_push_mastery_past_everything(self, api, student, live_questions):
        questions = live_questions()
        learner = student()
        for question in questions.values():
            services.record_answer(learner, question, True)

        summary = sign_in(api, learner).get(PROGRESS_URL).data

        assert summary["mastery"] == 100
        assert summary["questionsLearnt"] == 4

    def test_loading_the_exam_bank_does_not_move_anybody_mastery(
        self, api, student, live_chapter, make_question, publish_question
    ):
        learner = student()
        practised = publish_question(make_question(key="practised"))
        services.record_answer(learner, practised, True)
        before = sign_in(api, learner).get(PROGRESS_URL).data["mastery"]

        for index in range(5):
            publish_question(make_question(key=f"exam-only-{index}", chapter=None, usage=QuestionUsage.MOCK))

        assert sign_in(api, learner).get(PROGRESS_URL).data["mastery"] == before == 100


class TestTheExamPicker:
    def test_the_picker_offers_a_question_with_no_chapter(self, editor_client, make_question):
        make_question(key="loose-one", chapter=None, usage=QuestionUsage.MOCK)

        found = editor_client.get(
            AUTOCOMPLETE_URL,
            {"app_label": "learning", "model_name": "examquestion", "field_name": "question", "term": "loose"},
        )

        assert found.status_code == 200
        assert [result["text"] for result in found.json()["results"]]

    @pytest.mark.parametrize("usage", QuestionUsage.values)
    def test_the_picker_offers_a_question_whatever_its_usage(self, editor_client, make_question, usage):
        make_question(key=f"pickable-{usage}", usage=usage, prompt=f"Pickable {usage}?")

        found = editor_client.get(
            AUTOCOMPLETE_URL,
            {
                "app_label": "learning",
                "model_name": "examquestion",
                "field_name": "question",
                "term": f"Pickable {usage}",
            },
        )

        assert len(found.json()["results"]) == 1

    def test_a_question_with_no_chapter_is_put_in_an_exam_and_sat(
        self, api, student, live_chapter, make_question, publish_question, publisher
    ):
        loose = publish_question(make_question(key="exam-only", chapter=None, usage=QuestionUsage.MOCK))
        exam = PracticeExam.objects.create(slug="paper-1", title="Paper 1", kind=ExamKind.PRACTICE, pass_mark=1)
        exam.exam_questions.create(question=loose, order=1)
        services.publish(actor=publisher, instance=exam)

        response = sign_in(api, student()).get(exam_url("paper-1"))

        assert response.status_code == 200
        assert [question["key"] for question in response.data["questions"]] == ["exam-only"]
        assert response.data["questions"][0]["topic"] is None

    def test_a_package_does_not_lose_an_exam_over_a_question_with_no_chapter(
        self, api, student, live_chapter, make_question, publish_question, publisher, packages
    ):
        live_chapter.only_for_packages.add(packages["starter"])
        loose = publish_question(make_question(key="exam-only", chapter=None, usage=QuestionUsage.MOCK))
        exam = PracticeExam.objects.create(slug="paper-1", title="Paper 1", kind=ExamKind.PRACTICE, pass_mark=1)
        exam.exam_questions.create(question=loose, order=1)
        services.publish(actor=publisher, instance=exam)

        listed = sign_in(api, student("starter")).get(EXAMS_URL).data["exams"]

        assert [exam["slug"] for exam in listed] == ["paper-1"]
        assert listed[0]["questionCount"] == 1

    def test_the_questions_an_exam_already_asks_are_untouched(self, live_exam):
        asked = list(services.questions_in_exam(live_exam))

        assert [question.key for question in asked] == ["first", "second"]
        assert live_exam.exam_questions.count() == 2
        assert all(question.usage == QuestionUsage.PRACTICE for question in asked)

    def test_putting_the_same_question_in_an_exam_twice_is_still_refused(self, live_exam):
        from django.db import IntegrityError

        with pytest.raises(IntegrityError):
            live_exam.exam_questions.create(question=live_exam.questions.first(), order=3)


class TestTheAdminListing:
    @pytest.fixture(autouse=True)
    def bank(self, live_chapter, make_question):
        from apps.learning.models import Chapter

        other = Chapter.objects.create(slug="motorways", title="Motorways", order=2)
        for usage in QuestionUsage.values:
            make_question(key=f"signs-{usage}", usage=usage, prompt=f"Signs {usage}?")
            make_question(key=f"motorway-{usage}", chapter=other, usage=usage, prompt=f"Motorway {usage}?")
            make_question(key=f"loose-{usage}", chapter=None, usage=usage, prompt=f"Loose {usage}?")
        return other

    def shown(self, client, **params) -> set[str]:
        response = client.get(QUESTION_LIST, params)
        assert response.status_code == 200, response.status_code
        return {question.key for question in response.context["cl"].result_list}

    def test_it_filters_by_one_chapter(self, editor_client, live_chapter):
        assert self.shown(editor_client, chapter__id__exact=live_chapter.pk) == {
            f"signs-{usage}" for usage in QuestionUsage.values
        }

    def test_it_filters_down_to_the_questions_with_no_chapter(self, editor_client):
        assert self.shown(editor_client, chapter__isnull="True") == {
            f"loose-{usage}" for usage in QuestionUsage.values
        }

    @pytest.mark.parametrize("usage", QuestionUsage.values)
    def test_it_filters_by_usage(self, editor_client, usage):
        assert self.shown(editor_client, usage__exact=usage) == {
            f"signs-{usage}",
            f"motorway-{usage}",
            f"loose-{usage}",
        }

    def test_the_two_filters_work_together(self, editor_client, live_chapter):
        shown = self.shown(editor_client, chapter__id__exact=live_chapter.pk, usage__exact=QuestionUsage.MOCK)

        assert shown == {"signs-mock"}

    def test_no_chapter_and_a_usage_work_together(self, editor_client):
        shown = self.shown(editor_client, chapter__isnull="True", usage__exact=QuestionUsage.BOTH)

        assert shown == {"loose-both"}

    def test_the_usage_filter_reads_the_stored_column(self, editor_client, live_chapter):
        shown = self.shown(editor_client, usage__exact=QuestionUsage.MOCK)

        assert "signs-mock" in shown

    def test_searching_still_works_beside_the_filters(self, editor_client):
        shown = self.shown(editor_client, usage__exact=QuestionUsage.PRACTICE, q="Loose")

        assert shown == {"loose-practice"}

    def test_the_filters_are_offered_with_a_choice_for_the_questions_with_no_chapter(self, editor_client):
        page = editor_client.get(QUESTION_LIST)
        offered = {
            spec.title: [choice["display"] for choice in spec.choices(page.context["cl"])]
            for spec in page.context["cl"].get_filters(page.wsgi_request)[0]
        }

        assert offered["usage"] == ["All", "Practice", "Mock tests", "Both"]
        assert offered["chapter"] == ["All", "Road signs", "Motorways", "No chapter"]

    def test_sorting_and_paging_still_work(self, editor_client):
        page = editor_client.get(QUESTION_LIST, {"o": "1", "p": "0"})
        keys = [question.key for question in page.context["cl"].result_list]

        assert page.status_code == 200
        assert keys == list(Question.objects.order_by("prompt").values_list("key", flat=True))

    def test_the_listing_shows_where_each_question_is_used(self, editor_client):
        page = editor_client.get(QUESTION_LIST).content.decode()

        assert "Mock tests" in page


class TestReadinessAndPublishing:
    def test_publishing_no_longer_decides_where_a_question_is_asked(
        self, api, student, live_chapter, make_question, publish_question
    ):
        published = publish_question(make_question(key="mock-one", usage=QuestionUsage.MOCK))

        assert published.is_published
        assert keys_in_practice(api, student()) == set()

    def test_a_mock_only_question_is_still_ready_to_publish(self, make_question):
        question = make_question(usage=QuestionUsage.MOCK)

        assert services.problems_with_question(question) == []

    def test_a_question_with_no_chapter_is_still_ready_to_publish(self, make_question):
        question = make_question(chapter=None, usage=QuestionUsage.MOCK)

        assert services.problems_with(question) == []

    def test_staff_are_told_a_mock_question_will_not_appear_in_practice(self, make_question):
        warnings = services.warnings_about(make_question(usage=QuestionUsage.MOCK))

        assert any("will not appear in" in warning for warning in warnings)

    def test_staff_are_told_a_question_with_no_chapter_will_not_appear_in_practice(self, make_question):
        warnings = services.warnings_about(make_question(chapter=None, usage=QuestionUsage.BOTH))

        assert any("belongs to no chapter" in warning for warning in warnings)

    def test_a_practice_question_is_warned_about_nothing(self, make_question):
        assert services.warnings_about(make_question()) == []


class TestWhatWasAlreadyThere:
    @pytest.fixture
    def as_before(self, live_chapter, publisher):
        question = Question.objects.create(
            chapter=live_chapter,
            key="distraction",
            question_type=QuestionType.SINGLE,
            prompt="Which of these could distract you while driving?",
        )
        for order, option_id in enumerate(("a", "b"), start=1):
            QuestionOption.objects.create(
                question=question, option_id=option_id, text=f"Answer {option_id}", is_correct=order == 1, order=order
            )
        services.publish(actor=publisher, instance=question)
        question.refresh_from_db()
        return question

    def test_it_is_still_practised_in_its_chapter(self, api, student, as_before):
        assert keys_in_practice(api, student(), mode="topic", topic="road-signs") == {"distraction"}

    def test_it_still_counts_towards_mastery(self, api, student, published_tree, as_before):
        learner = student()
        services.record_answer(learner, as_before, True)

        topic = next(
            topic for topic in sign_in(api, learner).get(TOPICS_URL).data["topics"] if topic["slug"] == "road-signs"
        )

        assert (topic["questions"], topic["mastery"]) == (1, 100)

    def test_it_is_still_in_the_offline_pack(self, api, student, as_before):
        response = sign_in(api, student()).get(PACK_URL)

        assert [question["key"] for question in response.data["questions"]] == ["distraction"]

    def test_it_can_still_be_sat_in_an_exam(self, api, student, as_before, publisher):
        exam = PracticeExam.objects.create(slug="paper-1", title="Paper 1", kind=ExamKind.PRACTICE, pass_mark=1)
        exam.exam_questions.create(question=as_before, order=1)
        services.publish(actor=publisher, instance=exam)

        response = sign_in(api, student()).get(exam_url("paper-1"))

        assert [question["key"] for question in response.data["questions"]] == ["distraction"]
        assert response.data["questions"][0]["topic"] == "road-signs"

    def test_an_edit_that_names_no_usage_leaves_the_one_it_has(self, as_before, live_chapter):
        as_before.prompt = "Which of these could distract a driver?"
        as_before.save(update_fields=["prompt"])

        as_before.refresh_from_db()
        assert as_before.usage == QuestionUsage.PRACTICE
        assert as_before.chapter_id == live_chapter.pk

    def test_it_is_saved_again_through_the_admin_unchanged(self, editor_client, as_before, live_chapter):
        response = editor_client.post(change_url(as_before), existing_form(as_before))

        assert response.status_code == 302
        as_before.refresh_from_db()
        assert as_before.usage == QuestionUsage.PRACTICE
        assert as_before.chapter_id == live_chapter.pk
