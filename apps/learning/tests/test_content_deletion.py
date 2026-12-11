import json

import pytest
from django.urls import reverse

from apps.core.models import AuditEvent, PublishStatus
from apps.learning import services
from apps.learning.models import (
    ContentType,
    ExamKind,
    ExamQuestion,
    LearningContent,
    MockAttempt,
    PracticeExam,
    Question,
    QuestionAttempt,
    QuestionOption,
)
from apps.learning.tests.conftest import sign_in
from apps.staff.authz import PermissionDeniedError

from .test_admin import change_url, content_form
from .test_exam_attempts import attempt_url, submit
from .test_inline_deletion import exam_form

pytestmark = pytest.mark.django_db

EXAMS_URL = reverse("learn-exams")
PRACTICE_URL = reverse("learn-practice")
OFFLINE_URL = reverse("learn-offline-practice")
PROGRESS_URL = reverse("learn-progress")
ALL_ATTEMPTS_URL = reverse("learn-exam-attempts-all")
PICKER_URL = reverse("admin:learning_question_picker")


def delete_url(instance) -> str:
    meta = instance._meta
    return reverse(f"admin:{meta.app_label}_{meta.model_name}_delete", args=[instance.pk])


def changelist_url(instance) -> str:
    meta = instance._meta
    return reverse(f"admin:{meta.app_label}_{meta.model_name}_changelist")


def exam_url(slug: str) -> str:
    return reverse("learn-exam", args=[slug])


def delete_through_the_admin(client, instance):
    return client.post(delete_url(instance), {"post": "yes"}, follow=True)


def picker(client, term=""):
    response = client.get(
        PICKER_URL,
        {"app_label": "learning", "model_name": "examquestion", "field_name": "question", "term": term},
    )
    assert response.status_code == 200
    return json.loads(response.content)["results"]


@pytest.fixture
def sat_exam(api, student, live_exam):
    """A published exam of two questions, already sat once and passed."""
    learner = student()
    submit(api, learner, live_exam, right=2, seconds=600)
    return learner, live_exam, MockAttempt.objects.get(student=learner)


@pytest.fixture
def live_question(publisher, make_question, chapter):
    """A published question in a published chapter, which a student can actually reach."""
    chapter.status = PublishStatus.PUBLISHED
    chapter.save(update_fields=["status"])

    def build(key="distraction"):
        question = make_question(key=key)
        services.publish(actor=publisher, instance=question)
        return question

    return build


class TestDeletingAnExam:
    def test_a_publisher_can_delete_one(self, publisher_client, live_exam):
        response = delete_through_the_admin(publisher_client, live_exam)

        live_exam.refresh_from_db()
        assert response.status_code == 200
        assert live_exam.deleted_at is not None
        assert live_exam.status == PublishStatus.ARCHIVED
        assert PracticeExam.objects.filter(pk=live_exam.pk).exists()

    def test_the_action_on_the_list_deletes_it_the_same_way(self, publisher_client, live_exam):
        publisher_client.post(
            changelist_url(live_exam),
            {"action": "delete_selected", "_selected_action": [live_exam.pk], "post": "yes"},
            follow=True,
        )

        live_exam.refresh_from_db()
        assert live_exam.deleted_at is not None

    def test_nothing_happens_until_the_confirmation_page_is_answered(self, publisher_client, live_exam):
        page = publisher_client.get(delete_url(live_exam))

        live_exam.refresh_from_db()
        assert live_exam.deleted_at is None
        assert "Nothing students have done is affected" in page.content.decode()

    def test_an_editor_may_not(self, editor_client, live_exam):
        response = editor_client.post(delete_url(live_exam), {"post": "yes"})

        live_exam.refresh_from_db()
        assert response.status_code == 403
        assert live_exam.deleted_at is None

    def test_staff_without_the_role_may_not(self, outsider, live_exam):
        with pytest.raises(PermissionDeniedError):
            services.delete_content(actor=outsider, instance=live_exam)

        live_exam.refresh_from_db()
        assert live_exam.deleted_at is None

    def test_it_is_recorded_who_deleted_it(self, publisher, live_exam):
        services.delete_content(actor=publisher, instance=live_exam, reason="Replaced by the 2027 paper")

        event = AuditEvent.objects.get(action="learning.practiceexam.deleted")
        assert event.actor_email == publisher.email
        assert event.reason == "Replaced by the 2027 paper"
        assert event.changes["status"]["to"] == PublishStatus.ARCHIVED

    def test_deleting_it_twice_changes_nothing(self, publisher, live_exam):
        services.delete_content(actor=publisher, instance=live_exam)
        live_exam.refresh_from_db()
        first = live_exam.deleted_at

        services.delete_content(actor=publisher, instance=live_exam)

        live_exam.refresh_from_db()
        assert live_exam.deleted_at == first
        assert AuditEvent.objects.filter(action="learning.practiceexam.deleted").count() == 1

    def test_a_second_delete_is_not_offered(self, publisher, publisher_client, live_exam):
        services.delete_content(actor=publisher, instance=live_exam)

        page = publisher_client.get(change_url(live_exam)).content.decode()

        assert delete_url(live_exam) not in page

    def test_its_questions_are_left_in_the_bank_and_in_the_paper(self, publisher, live_exam):
        services.delete_content(actor=publisher, instance=live_exam)

        questions = Question.objects.filter(exam_places__exam=live_exam)
        assert questions.count() == 2
        assert all(question.is_published and not question.is_deleted for question in questions)
        assert ExamQuestion.objects.filter(exam=live_exam).count() == 2

    def test_the_sittings_and_their_answers_are_kept_as_they_were(self, publisher, sat_exam):
        _, exam, attempt = sat_exam
        before = {"score": attempt.score, "total": attempt.total, "result": attempt.result}

        services.delete_content(actor=publisher, instance=exam)

        attempt.refresh_from_db()
        assert {"score": attempt.score, "total": attempt.total, "result": attempt.result} == before
        assert QuestionAttempt.objects.count() == 2


class TestDeletingAQuestion:
    def test_a_publisher_can_delete_one(self, publisher_client, publisher, make_question):
        question = make_question()
        services.publish(actor=publisher, instance=question)

        delete_through_the_admin(publisher_client, question)

        question.refresh_from_db()
        assert question.deleted_at is not None
        assert question.status == PublishStatus.ARCHIVED
        assert Question.objects.filter(pk=question.pk).exists()

    def test_an_editor_may_not(self, editor_client, make_question):
        question = make_question()

        response = editor_client.post(delete_url(question), {"post": "yes"})

        question.refresh_from_db()
        assert response.status_code == 403
        assert question.deleted_at is None

    def test_its_answers_and_the_ones_students_gave_it_are_kept(self, publisher, student, make_question):
        question = make_question()
        learner = student()
        QuestionAttempt.objects.create(student=learner, question=question, was_correct=True)

        services.delete_content(actor=publisher, instance=question)

        assert QuestionOption.objects.filter(question=question).count() == 4
        assert QuestionAttempt.objects.filter(student=learner, question=question).count() == 1

    def test_its_place_in_an_exam_is_left_alone(self, publisher, live_exam):
        question = Question.objects.get(key="first")

        services.delete_content(actor=publisher, instance=question)

        assert ExamQuestion.objects.filter(exam=live_exam, question=question).exists()

    def test_deleting_it_twice_changes_nothing(self, publisher, make_question):
        question = make_question()
        services.delete_content(actor=publisher, instance=question)
        question.refresh_from_db()
        first = question.deleted_at

        services.delete_content(actor=publisher, instance=question)

        question.refresh_from_db()
        assert question.deleted_at == first
        assert AuditEvent.objects.filter(action="learning.question.deleted").count() == 1

    def test_the_exams_still_listing_it_are_named(self, publisher_client, live_exam):
        live_exam.pass_mark = 1
        live_exam.save(update_fields=["pass_mark"])
        question = Question.objects.get(key="first")

        page = delete_through_the_admin(publisher_client, question).content.decode()

        assert "Practice exam 1" in page
        assert "ask one question fewer" in page


class TestAnExamNobodyCouldPassAnyMore:
    def delete_every_question(self, publisher, exam):
        for place in list(exam.exam_questions.all()):
            services.delete_content(actor=publisher, instance=place.question)

    def test_the_exam_goes_back_to_being_a_draft(self, publisher, live_exam):
        self.delete_every_question(publisher, live_exam)

        live_exam.refresh_from_db()
        assert live_exam.status == PublishStatus.DRAFT
        assert live_exam.deleted_at is None

    def test_it_is_recorded_why(self, publisher, live_exam):
        live_exam.pass_mark = 1
        live_exam.save(update_fields=["pass_mark"])

        self.delete_every_question(publisher, live_exam)

        event = AuditEvent.objects.filter(action="learning.practiceexam.unpublished").get()
        assert "could no longer be passed" in event.reason.lower()
        assert "second" in event.reason

    def test_students_are_not_offered_it(self, api, student, publisher, live_exam):
        learner = student()
        self.delete_every_question(publisher, live_exam)

        assert sign_in(api, learner).get(EXAMS_URL).data["exams"] == []
        assert sign_in(api, learner).get(exam_url(live_exam.slug)).status_code == 404
        assert submit(api, learner, live_exam, right=0).status_code == 404

    def test_everything_it_was_made_of_is_kept(self, publisher, sat_exam):
        _, exam, attempt = sat_exam

        self.delete_every_question(publisher, exam)

        assert ExamQuestion.objects.filter(exam=exam).count() == 2
        assert MockAttempt.objects.filter(pk=attempt.pk).exists()

    def test_a_paper_whose_pass_mark_is_now_out_of_reach_comes_off_too(self, publisher, mock_with_clips):
        self.delete_every_question(publisher, mock_with_clips)

        mock_with_clips.refresh_from_db()
        assert mock_with_clips.status == PublishStatus.DRAFT
        assert services.clips_in_exam(mock_with_clips).count() == 2

    def test_a_paper_of_clips_alone_is_left_alone(self, publisher, mock_with_clips):
        mock_with_clips.pass_mark = None
        mock_with_clips.save(update_fields=["pass_mark"])

        self.delete_every_question(publisher, mock_with_clips)

        mock_with_clips.refresh_from_db()
        assert mock_with_clips.status == PublishStatus.PUBLISHED

    def test_a_paper_that_can_still_be_passed_stays_published(self, publisher, live_exam):
        live_exam.pass_mark = 1
        live_exam.save(update_fields=["pass_mark"])

        services.delete_content(actor=publisher, instance=Question.objects.get(key="first"))

        live_exam.refresh_from_db()
        assert live_exam.status == PublishStatus.PUBLISHED

    def test_a_paper_that_was_already_a_draft_is_left_alone(self, publisher, live_exam):
        services.unpublish(actor=publisher, instance=live_exam)
        live_exam.refresh_from_db()

        self.delete_every_question(publisher, live_exam)

        live_exam.refresh_from_db()
        assert live_exam.status == PublishStatus.DRAFT
        assert not AuditEvent.objects.filter(reason__icontains="could no longer be passed").exists()

    def test_staff_are_told_it_came_off_the_site(self, publisher, publisher_client, live_exam):
        services.delete_content(actor=publisher, instance=Question.objects.get(key="first"))

        page = delete_through_the_admin(publisher_client, Question.objects.get(key="second")).content.decode()

        assert "could no longer be passed" in page
        assert "Practice exam 1" in page

    def test_publishing_it_again_is_refused_until_it_has_something(self, publisher, live_exam):
        self.delete_every_question(publisher, live_exam)
        live_exam.refresh_from_db()

        with pytest.raises(services.NotReadyToPublishError):
            services.publish(actor=publisher, instance=live_exam)


class TestWhatStudentsCanReach:
    def test_a_deleted_exam_is_listed_nowhere_and_can_be_neither_opened_nor_sat(
        self, api, student, publisher, live_exam
    ):
        learner = student()
        services.delete_content(actor=publisher, instance=live_exam)

        assert sign_in(api, learner).get(EXAMS_URL).data["exams"] == []
        assert sign_in(api, learner).get(exam_url(live_exam.slug)).status_code == 404
        assert submit(api, learner, live_exam, right=2).status_code == 404

    def test_a_deleted_question_is_not_offered_for_practice(self, api, student, publisher, live_question):
        live_question(key="kept")
        services.delete_content(actor=publisher, instance=live_question(key="going"))

        response = sign_in(api, student()).get(PRACTICE_URL)

        assert [question["key"] for question in response.data["questions"]] == ["kept"]

    def test_a_deleted_question_is_in_neither_the_offline_pack_nor_the_bookmarks(
        self, api, student, publisher, live_question
    ):
        question = live_question()
        services.delete_content(actor=publisher, instance=question)
        learner = sign_in(api, student())

        assert learner.get(OFFLINE_URL).data["questions"] == []
        assert learner.post(reverse("learn-question-saved", args=[question.key])).status_code == 404

    def test_an_exam_asks_a_deleted_question_no_longer_and_marks_the_rest(self, api, student, publisher, live_exam):
        learner = student()
        live_exam.pass_mark = 1
        live_exam.save(update_fields=["pass_mark"])
        services.delete_content(actor=publisher, instance=Question.objects.get(key="first"))

        asked = sign_in(api, learner).get(exam_url(live_exam.slug)).data["questions"]
        marked = submit(api, learner, live_exam, right=1).data

        assert [question["key"] for question in asked] == ["second"]
        assert (marked["total"], marked["score"]) == (1, 1)

    def test_a_lesson_drops_the_step_that_checked_a_deleted_question(
        self, api, student, publisher, published_tree, subchapter, make_question
    ):
        question = make_question(key="check-me")
        services.publish(actor=publisher, instance=question)
        lesson = LearningContent.objects.create(
            subchapter=subchapter,
            slug="check-it",
            title="Check what you know",
            content_type=ContentType.QUESTION,
            question=question,
            order=2,
        )
        services.publish(actor=publisher, instance=lesson)
        learner = student()
        url = reverse("learn-lesson", args=[subchapter.slug])
        assert any(block.get("type") == "check" for block in sign_in(api, learner).get(url).data["lesson"]["blocks"])

        services.delete_content(actor=publisher, instance=question)

        blocks = sign_in(api, learner).get(url).data["lesson"]["blocks"]
        assert not any(block.get("type") == "check" for block in blocks)
        assert "check-me" not in str(blocks)


class TestHistoryIsStillThere:
    def test_a_result_still_opens_after_its_exam_is_deleted(self, api, publisher, sat_exam):
        learner, exam, attempt = sat_exam
        services.delete_content(actor=publisher, instance=exam)

        saved = sign_in(api, learner).get(attempt_url(attempt.pk))

        assert saved.status_code == 200
        assert saved.data["score"] == 2
        assert saved.data["passed"] is True
        assert [question["key"] for question in saved.data["questions"]] == ["first", "second"]
        assert saved.data["exam"]["title"] == exam.title
        assert sign_in(api, learner).get(ALL_ATTEMPTS_URL).data["attempts"][0]["id"] == attempt.pk

    def test_a_result_still_opens_after_a_question_in_it_is_deleted(self, api, publisher, sat_exam):
        learner, _, attempt = sat_exam
        services.delete_content(actor=publisher, instance=Question.objects.get(key="first"))

        saved = sign_in(api, learner).get(attempt_url(attempt.pk)).data

        assert saved["score"] == 2
        assert [question["key"] for question in saved["questions"]] == ["first", "second"]

    def test_progress_is_not_reset_by_deleting_the_exam(self, api, publisher, sat_exam):
        learner, exam, _ = sat_exam
        before = sign_in(api, learner).get(PROGRESS_URL).data

        services.delete_content(actor=publisher, instance=exam)

        assert sign_in(api, learner).get(PROGRESS_URL).data == before


class TestThePicker:
    def test_questions_that_read_alike_are_told_apart_by_their_key(self, publisher_client, make_question):
        for key in ("sign-giveway", "sign-stop"):
            make_question(key=key, prompt="What does this sign mean?")

        assert sorted(row["text"] for row in picker(publisher_client)) == [
            "What does this sign mean? (sign-giveway)",
            "What does this sign mean? (sign-stop)",
        ]

    def test_a_long_question_is_cut_short_so_the_key_still_shows(self, publisher_client, make_question):
        make_question(key="long-one", prompt="Why " * 60)

        text = picker(publisher_client)[0]["text"]

        assert text.endswith("… (long-one)")
        assert len(text) < 100

    def test_a_deleted_question_is_not_offered(self, publisher_client, publisher, make_question):
        make_question(key="kept")
        services.delete_content(actor=publisher, instance=make_question(key="going"))

        assert [row["text"].split("(")[-1] for row in picker(publisher_client)] == ["kept)"]

    def test_searching_by_key_and_by_question_still_works(self, publisher_client, make_question):
        make_question(key="sign-giveway", prompt="What does this sign mean?")
        make_question(key="priority", prompt="Who has priority on a roundabout?")

        assert [row["text"] for row in picker(publisher_client, term="giveway")] == [
            "What does this sign mean? (sign-giveway)"
        ]
        assert len(picker(publisher_client, term="roundabout")) == 1

    def test_staff_without_the_role_are_refused(self, client, outsider):
        client.force_login(outsider)

        response = client.get(
            PICKER_URL,
            {"app_label": "learning", "model_name": "examquestion", "field_name": "question"},
        )

        assert response.status_code == 403

    def test_the_exam_page_uses_it_and_keys_what_is_already_chosen(self, publisher_client, live_exam):
        page = publisher_client.get(change_url(live_exam)).content.decode()

        assert PICKER_URL in page
        assert "(first)" in page
        assert "(second)" in page

    def test_a_lesson_picking_a_question_uses_it_too(self, publisher_client, content):
        page = publisher_client.get(change_url(content)).content.decode()

        assert PICKER_URL in page


class TestDeletedContentCannotBeUsedAgain:
    def test_a_deleted_question_cannot_be_added_to_an_exam(self, publisher_client, publisher, make_question):
        exam = PracticeExam.objects.create(slug="p1", title="P1", kind=ExamKind.PRACTICE, pass_mark=1)
        question = make_question(key="going")
        services.delete_content(actor=publisher, instance=question)

        response = publisher_client.post(
            change_url(exam),
            exam_form(
                exam,
                **{
                    "exam_questions-TOTAL_FORMS": "1",
                    "exam_questions-INITIAL_FORMS": "0",
                    "exam_questions-0-question": question.pk,
                    "exam_questions-0-order": "1",
                },
            ),
        )

        assert response.status_code == 200
        assert "has been deleted" in response.content.decode()
        assert not ExamQuestion.objects.filter(exam=exam).exists()

    def test_a_lesson_cannot_be_pointed_at_a_deleted_question(
        self, publisher_client, publisher, content, make_question
    ):
        question = make_question()
        services.delete_content(actor=publisher, instance=question)

        response = publisher_client.post(
            change_url(content),
            content_form(content, content_type=ContentType.QUESTION, question=question.pk),
        )

        content.refresh_from_db()
        assert response.status_code == 200
        assert "has been deleted" in response.content.decode()
        assert content.question_id is None

    def test_an_exam_that_already_lists_one_can_still_be_saved(self, publisher_client, publisher, live_exam):
        services.delete_content(actor=publisher, instance=Question.objects.get(key="first"))

        response = publisher_client.post(change_url(live_exam), exam_form(live_exam, description="Still editable"))

        live_exam.refresh_from_db()
        assert response.status_code == 302
        assert live_exam.description == "Still editable"
        assert ExamQuestion.objects.filter(exam=live_exam).count() == 2

    def test_deleted_content_cannot_be_published(self, publisher, live_exam, make_question):
        question = make_question()
        services.delete_content(actor=publisher, instance=live_exam)
        services.delete_content(actor=publisher, instance=question)
        live_exam.refresh_from_db()
        question.refresh_from_db()

        for instance in (live_exam, question):
            with pytest.raises(services.NotReadyToPublishError):
                services.publish(actor=publisher, instance=instance)

        live_exam.refresh_from_db()
        assert live_exam.status == PublishStatus.ARCHIVED

    def test_unpublishing_a_deleted_exam_leaves_it_deleted(self, publisher, live_exam):
        services.delete_content(actor=publisher, instance=live_exam)
        live_exam.refresh_from_db()

        services.unpublish(actor=publisher, instance=live_exam)

        live_exam.refresh_from_db()
        assert live_exam.status == PublishStatus.ARCHIVED
        assert live_exam.deleted_at is not None

    def test_an_exam_listing_a_deleted_question_says_so(self, publisher, live_exam):
        services.delete_content(actor=publisher, instance=Question.objects.get(key="first"))

        problems = services.problems_with_exam(live_exam)

        assert any("deleted" in problem and "first" in problem for problem in problems)

    def test_a_lesson_checking_a_deleted_question_says_so(self, publisher, subchapter, make_question):
        question = make_question()
        lesson = LearningContent.objects.create(
            subchapter=subchapter,
            slug="check-it",
            title="Check what you know",
            content_type=ContentType.QUESTION,
            question=question,
            order=2,
        )
        services.delete_content(actor=publisher, instance=question)
        lesson = LearningContent.objects.get(pk=lesson.pk)

        assert any("has been deleted" in problem for problem in services.problems_with(lesson))

    def test_a_deleted_question_is_not_editable(self, publisher, publisher_client, make_question):
        question = make_question(prompt="As it was")
        services.delete_content(actor=publisher, instance=question)

        publisher_client.post(change_url(question), {"prompt": "Rewritten", "key": question.key})

        question.refresh_from_db()
        assert question.prompt == "As it was"


class TestTheAdminListings:
    def test_deleted_content_is_not_listed(self, publisher, publisher_client, live_exam, make_question):
        make_question(key="kept")
        services.delete_content(actor=publisher, instance=live_exam)
        services.delete_content(actor=publisher, instance=make_question(key="going"))

        exams = publisher_client.get(changelist_url(live_exam)).content.decode()
        questions = publisher_client.get(changelist_url(Question)).content.decode()

        assert live_exam.title not in exams
        assert "going" not in questions
        assert "kept" in questions

    def test_deleted_content_can_be_asked_for(self, publisher, publisher_client, make_question):
        question = make_question(key="going")
        services.delete_content(actor=publisher, instance=question)

        page = publisher_client.get(changelist_url(question), {"deleted": "yes"}).content.decode()

        assert "going" in page
        assert "Deleted" in page
