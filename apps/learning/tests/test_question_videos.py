from uuid import uuid4

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from apps.accounts.models import User
from apps.core.models import PublishStatus
from apps.integrations import cloudfront
from apps.learning import services
from apps.learning.models import (
    Chapter,
    ContentType,
    LearningContent,
    MediaAsset,
    MediaKind,
    Question,
    QuestionUsage,
    VideoProcessingStatus,
)

from .conftest import mp4_bytes, png_bytes, sign_in
from .test_admin import change_url
from .test_query_counts import queries_for
from .test_question_images import ADD_URL, existing_form, question_form

pytestmark = pytest.mark.django_db

PRACTICE_URL = reverse("learn-practice")


def playback_url(media_id) -> str:
    return reverse("learn-media-playback", args=[media_id])


def ready_video(title: str = "Approaching the junction") -> MediaAsset:
    token = uuid4()
    prefix = f"learning/video-hls/{token}"
    asset = MediaAsset(
        title=title,
        kind=MediaKind.VIDEO,
        file=f"learning/video-source/2026/12/{token.hex}.mp4",
        content_type="video/mp4",
        size_bytes=4096,
        upload_token=token,
        processing_status=VideoProcessingStatus.READY,
        duration_seconds="18.00",
        renditions=[{"name": "360p"}, {"name": "720p"}],
        hls_prefix=prefix,
        hls_master_key=f"{prefix}/master.m3u8",
    )
    asset.save()
    return asset


def video_form(chapter, **overrides) -> dict:
    return question_form(chapter, **{"media_video": "", **overrides})


def kept_form(question, **overrides) -> dict:
    return existing_form(question, **{"media_video": question.media_video_id or "", **overrides})


def make_question_in(chapter, publisher, *, key: str) -> Question:
    from apps.learning.models import QuestionOption

    question = Question.objects.create(chapter=chapter, key=key, prompt="Which lane?")
    for order, option_id in enumerate(("a", "b"), start=1):
        QuestionOption.objects.create(
            question=question,
            option_id=option_id,
            text=f"Answer {option_id}",
            is_correct=option_id == "a",
            order=order,
        )
    services.publish(actor=publisher, instance=question)
    return question


@pytest.fixture
def distribution(settings, signing_key_pem):
    settings.CLOUDFRONT_DOMAIN = "media.1theory.test"
    settings.CLOUDFRONT_KEY_PAIR_ID = "K1EXAMPLE"
    settings.CLOUDFRONT_PRIVATE_KEY = signing_key_pem
    settings.BACKEND_BASE_URL = "https://api.1theory.test/"
    cloudfront._load_private_key.cache_clear()
    return settings


@pytest.fixture
def learner(api, student):
    return sign_in(api, student())


@pytest.fixture
def question_with_video(make_question, publisher):
    question = make_question(key="junction-video", usage=QuestionUsage.BOTH)
    question.media_video = ready_video()
    question.save(update_fields=["media_video"])
    services.publish(actor=publisher, instance=question)
    question.refresh_from_db()
    return question


class TestChoosingAVideoInTheQuestionForm:
    def test_a_question_is_still_saved_without_one(self, editor_client, chapter):
        response = editor_client.post(ADD_URL, video_form(chapter))

        assert response.status_code == 302
        assert Question.objects.get(key="junction-ahead").media_video is None

    def test_a_video_from_the_library_is_attached(self, editor_client, chapter):
        asset = ready_video()

        response = editor_client.post(ADD_URL, video_form(chapter, media_video=asset.pk))

        assert response.status_code == 302
        assert Question.objects.get(key="junction-ahead").media_video == asset

    def test_a_video_can_be_replaced_with_another(self, editor_client, chapter):
        first, second = ready_video("First"), ready_video("Second")
        editor_client.post(ADD_URL, video_form(chapter, media_video=first.pk))
        question = Question.objects.get(key="junction-ahead")

        editor_client.post(change_url(question), kept_form(question, media_video=second.pk))

        question.refresh_from_db()
        assert question.media_video == second
        assert MediaAsset.objects.filter(pk=first.pk).exists()

    def test_a_video_can_be_removed_again(self, editor_client, chapter):
        asset = ready_video()
        editor_client.post(ADD_URL, video_form(chapter, media_video=asset.pk))
        question = Question.objects.get(key="junction-ahead")

        editor_client.post(change_url(question), kept_form(question, media_video=""))

        question.refresh_from_db()
        assert question.media_video is None
        assert MediaAsset.objects.filter(pk=asset.pk).exists()

    def test_editing_another_field_keeps_the_video(self, editor_client, chapter):
        asset = ready_video()
        editor_client.post(ADD_URL, video_form(chapter, media_video=asset.pk))
        question = Question.objects.get(key="junction-ahead")

        editor_client.post(change_url(question), kept_form(question, prompt="What is ahead of you?"))

        question.refresh_from_db()
        assert question.media_video == asset
        assert question.prompt == "What is ahead of you?"

    def test_removing_it_leaves_another_question_s_video_alone(self, editor_client, chapter, make_question):
        asset = ready_video()
        neighbour = make_question(key="still-watching")
        neighbour.media_video = asset
        neighbour.save(update_fields=["media_video"])
        editor_client.post(ADD_URL, video_form(chapter, media_video=asset.pk))
        question = Question.objects.get(key="junction-ahead")

        editor_client.post(change_url(question), kept_form(question, media_video=""))

        neighbour.refresh_from_db()
        assert neighbour.media_video == asset

    def test_removing_it_twice_changes_nothing_the_second_time(self, editor_client, chapter):
        editor_client.post(ADD_URL, video_form(chapter, media_video=ready_video().pk))
        question = Question.objects.get(key="junction-ahead")

        for _ in range(2):
            editor_client.post(change_url(question), kept_form(question, media_video=""))
            question.refresh_from_db()

        assert question.media_video is None
        assert MediaAsset.objects.count() == 1

    def test_a_still_cannot_be_chosen_as_the_video(self, editor_client, chapter, editor):
        picture = services.image_asset_from_upload(
            upload=SimpleUploadedFile("junction.png", png_bytes(), content_type="image/png"), uploaded_by=editor
        )

        response = editor_client.post(ADD_URL, video_form(chapter, media_video=picture.pk))

        assert response.status_code == 200
        assert "valid choice" in response.content.decode()
        assert not Question.objects.filter(key="junction-ahead").exists()

    def test_a_video_in_use_cannot_be_deleted_out_from_under_the_question(self, question_with_video):
        from django.db.models import ProtectedError

        with pytest.raises(ProtectedError):
            question_with_video.media_video.delete()


class TestWhatTheLibraryAccepts:
    MEDIA_ADD_URL = reverse("admin:learning_mediaasset_add")
    NO_SUBTITLES = {
        "subtitles-TOTAL_FORMS": "0",
        "subtitles-INITIAL_FORMS": "0",
        "subtitles-MIN_NUM_FORMS": "0",
        "subtitles-MAX_NUM_FORMS": "1000",
    }

    def upload(self, name: str, content: bytes, content_type: str) -> dict:
        return {
            "title": "A question clip",
            "kind": MediaKind.VIDEO,
            "file": SimpleUploadedFile(name, content, content_type=content_type),
            **self.NO_SUBTITLES,
        }

    def test_an_mp4_is_accepted_and_queued_for_processing(self, editor_client, bucket):
        response = editor_client.post(
            self.MEDIA_ADD_URL, self.upload("junction.mp4", mp4_bytes(), "video/mp4"), follow=True
        )

        assert response.status_code == 200
        asset = MediaAsset.objects.get(title="A question clip")
        assert asset.processing_status == VideoProcessingStatus.QUEUED

    def test_a_picture_renamed_mp4_is_refused(self, editor_client, bucket):
        response = editor_client.post(self.MEDIA_ADD_URL, self.upload("junction.mp4", png_bytes(), "video/mp4"))

        assert response.status_code == 200
        assert MediaAsset.objects.count() == 0

    def test_nonsense_called_a_video_is_refused(self, editor_client, bucket):
        response = editor_client.post(self.MEDIA_ADD_URL, self.upload("junction.mp4", b"not a video", "video/mp4"))

        assert response.status_code == 200
        assert MediaAsset.objects.count() == 0

    def test_a_video_over_the_limit_is_refused_before_it_is_started(self, settings, editor, bucket):
        from apps.learning import media_services

        settings.VIDEO_MAX_UPLOAD_BYTES = 1024

        with pytest.raises(media_services.UploadTooLargeError):
            media_services.start_video_upload(
                actor=editor, title="Too big", filename="junction.mp4", content_type="video/mp4", size_bytes=2048
            )

    def test_a_format_the_pipeline_cannot_take_is_refused(self, editor, bucket):
        from apps.learning import media_services

        with pytest.raises(media_services.UnsupportedVideoError):
            media_services.start_video_upload(
                actor=editor, title="A slideshow", filename="junction.avi", content_type="video/mp4", size_bytes=2048
            )

    def test_an_outsider_cannot_start_an_upload(self, outsider):
        from apps.learning import media_services
        from apps.staff.authz import PermissionDeniedError

        with pytest.raises(PermissionDeniedError):
            media_services.start_video_upload(
                actor=outsider, title="A clip", filename="junction.mp4", content_type="video/mp4", size_bytes=2048
            )


class TestWhatTheQuestionApisSend:
    def test_a_question_without_a_video_says_so(self, make_question):
        assert services.student_view_of_question(make_question())["video"] is None

    def test_a_question_with_one_sends_how_to_play_it(self, question_with_video, distribution):
        video = services.student_view_of_question(question_with_video)["video"]

        assert video == {
            "mediaId": str(question_with_video.media_video.upload_token),
            "status": VideoProcessingStatus.READY,
            "playbackType": "hls",
            "playbackUrl": playback_url(question_with_video.media_video.upload_token),
            "durationSeconds": 18.0,
            "qualities": ["360p", "720p"],
        }

    def test_the_storage_key_is_never_in_the_payload(self, question_with_video):
        sent = str(services.student_view_of_question(question_with_video))

        assert question_with_video.media_video.file.name not in sent
        assert "video-hls" not in sent

    def test_a_video_still_processing_plays_from_its_source_as_a_lesson_s_does(
        self, question_with_video, distribution
    ):
        MediaAsset.objects.filter(pk=question_with_video.media_video_id).update(
            processing_status=VideoProcessingStatus.PROCESSING, hls_master_key="", renditions=[]
        )
        question_with_video.refresh_from_db()

        video = services.student_view_of_question(question_with_video)["video"]

        assert video["status"] == VideoProcessingStatus.PROCESSING
        assert video["playbackType"] == "progressive"

    def test_a_video_whose_processing_failed_is_not_offered_for_playback(self, question_with_video, distribution):
        MediaAsset.objects.filter(pk=question_with_video.media_video_id).update(
            processing_status=VideoProcessingStatus.FAILED, hls_master_key="", renditions=[]
        )
        question_with_video.refresh_from_db()

        assert services.student_view_of_question(question_with_video)["video"]["playbackType"] == ""

    def test_a_video_whose_upload_never_finished_is_not_offered_for_playback(self, question_with_video, distribution):
        MediaAsset.objects.filter(pk=question_with_video.media_video_id).update(
            processing_status=VideoProcessingStatus.PENDING_UPLOAD, hls_master_key="", renditions=[]
        )
        question_with_video.refresh_from_db()

        assert services.student_view_of_question(question_with_video)["video"]["playbackType"] == ""

    def test_practice_sends_the_video_with_the_question(self, learner, question_with_video, publisher):
        services.publish(actor=publisher, instance=question_with_video.chapter)

        body = learner.get(PRACTICE_URL).json()

        asked = {question["key"]: question for question in body["questions"]}
        assert asked["junction-video"]["video"]["mediaId"] == str(question_with_video.media_video.upload_token)

    def test_practice_keeps_the_fields_it_already_sent(self, learner, question_with_video, publisher):
        services.publish(actor=publisher, instance=question_with_video.chapter)

        asked = learner.get(PRACTICE_URL).json()["questions"][0]

        assert set(asked) == {"id", "key", "topic", "type", "prompt", "media", "video", "options", "pick"}

    def test_an_exam_sends_the_video_with_the_question(self, api, student, live_exam, publisher):
        question = live_exam.questions.first()
        question.media_video = ready_video()
        question.save(update_fields=["media_video"])

        body = sign_in(api, student()).get(reverse("learn-exam", args=[live_exam.slug])).json()

        asked = {item["key"]: item for item in body["questions"]}
        assert asked[question.key]["video"]["mediaId"] == str(question.media_video.upload_token)
        assert asked["second"]["video"] is None

    def test_a_marked_sitting_sends_the_video_back_for_review(self, api, student, live_exam):
        question = live_exam.questions.first()
        question.media_video = ready_video()
        question.save(update_fields=["media_video"])
        learner = sign_in(api, student())

        marked = learner.post(
            reverse("learn-exam-submit", args=[live_exam.slug]),
            {"answers": {str(question.pk): ["a"]}},
            format="json",
        ).json()

        reviewed = {item["key"]: item for item in marked["questions"]}
        assert reviewed[question.key]["video"]["mediaId"] == str(question.media_video.upload_token)
        assert reviewed["second"]["video"] is None

    def test_reopening_a_past_sitting_sends_the_video_too(self, api, student, live_exam):
        question = live_exam.questions.first()
        question.media_video = ready_video()
        question.save(update_fields=["media_video"])
        learner = sign_in(api, student())
        attempt = learner.post(
            reverse("learn-exam-submit", args=[live_exam.slug]),
            {"answers": {str(question.pk): ["a"]}},
            format="json",
        ).json()["attemptId"]

        reviewed = learner.get(reverse("learn-exam-attempt", args=[attempt])).json()

        videos = {item["key"]: item["video"] for item in reviewed["questions"]}
        assert videos[question.key]["mediaId"] == str(question.media_video.upload_token)
        assert videos["second"] is None

    def test_a_sitting_recorded_before_videos_existed_still_reads(self, api, student, live_exam):
        from apps.learning.models import MockAttempt

        learner_user = student()
        attempt = MockAttempt.objects.create(
            student=learner_user,
            exam=live_exam,
            score=2,
            total=2,
            passed=True,
            result={"score": 2, "total": 2, "questions": [{"id": 1, "key": "first", "correct": True}], "clips": []},
        )

        reviewed = sign_in(api, learner_user).get(reverse("learn-exam-attempt", args=[attempt.pk])).json()

        assert reviewed["questions"] == [{"id": 1, "key": "first", "correct": True, "video": None}]

    def test_a_sitting_whose_rows_never_named_a_question_still_reads(self, api, student, live_exam):
        from apps.learning.models import MockAttempt

        learner_user = student()
        attempt = MockAttempt.objects.create(
            student=learner_user,
            exam=live_exam,
            score=1,
            total=1,
            passed=False,
            result={"score": 1, "total": 1, "questions": [{"id": 1, "correct": True}], "clips": []},
        )

        reviewed = sign_in(api, learner_user).get(reverse("learn-exam-attempt", args=[attempt.pk])).json()

        assert reviewed["questions"] == [{"id": 1, "correct": True, "video": None}]

    def test_the_offline_pack_carries_it_as_well(self, api, student, question_with_video, publisher, distribution):
        services.publish(actor=publisher, instance=question_with_video.chapter)

        body = sign_in(api, student()).get(reverse("learn-offline-practice")).json()

        asked = {question["key"]: question for question in body["questions"]}
        assert asked["junction-video"]["video"]["playbackType"] == "hls"


class TestWhoMayPlayAQuestionVideo:
    @pytest.fixture
    def practisable(self, question_with_video, publisher):
        services.publish(actor=publisher, instance=question_with_video.chapter)
        return question_with_video

    def test_a_learner_practising_it_may_play_it(self, learner, practisable, distribution):
        response = learner.get(playback_url(practisable.media_video.upload_token))

        assert response.status_code == 200
        assert response.json()["playbackType"] == "hls"

    def test_an_anonymous_request_is_refused(self, api, practisable, distribution):
        assert api.get(playback_url(practisable.media_video.upload_token)).status_code == 401

    def test_a_learner_who_bought_nothing_is_refused(self, api, practisable, distribution):
        nobody = User.objects.create_user(email="nobody@example.com", first_name="Nobody")

        response = sign_in(api, nobody).get(playback_url(practisable.media_video.upload_token))

        assert response.status_code == 402
        assert "url" not in response.json()

    def test_an_unpublished_question_s_video_is_refused(self, learner, practisable, distribution):
        Question.objects.filter(pk=practisable.pk).update(status=PublishStatus.DRAFT)

        assert learner.get(playback_url(practisable.media_video.upload_token)).status_code == 402

    def test_a_question_outside_the_learner_s_package_is_refused(self, learner, practisable, packages, distribution):
        practisable.chapter.only_for_packages.add(packages["premium"])

        assert learner.get(playback_url(practisable.media_video.upload_token)).status_code == 402

    def test_a_video_on_no_question_a_learner_meets_is_refused(self, learner, make_question, distribution):
        hidden = make_question(key="drafted")
        hidden.media_video = ready_video("Nobody's")
        hidden.save(update_fields=["media_video"])

        assert learner.get(playback_url(hidden.media_video.upload_token)).status_code == 402

    def test_a_question_kept_for_mock_tests_is_playable_from_its_exam(
        self, api, student, live_exam, publisher, distribution
    ):
        question = live_exam.questions.first()
        question.usage = QuestionUsage.MOCK
        question.media_video = ready_video()
        question.save(update_fields=["usage", "media_video"])

        response = sign_in(api, student()).get(playback_url(question.media_video.upload_token))

        assert response.status_code == 200

    def test_a_question_in_a_lesson_is_playable_from_the_lesson(
        self, learner, published_tree, make_question, publisher, distribution
    ):
        _, subchapter, _ = published_tree
        question = make_question(key="in-a-lesson", usage=QuestionUsage.MOCK, chapter=None)
        question.media_video = ready_video()
        question.save(update_fields=["media_video"])
        services.publish(actor=publisher, instance=question)
        LearningContent.objects.create(
            subchapter=subchapter,
            slug="check-yourself",
            title="Check yourself",
            content_type=ContentType.QUESTION,
            question=question,
            order=2,
            status=PublishStatus.PUBLISHED,
        )

        assert learner.get(playback_url(question.media_video.upload_token)).status_code == 200

    def test_a_question_withdrawn_from_a_lesson_stops_playing(
        self, learner, published_tree, make_question, publisher, distribution
    ):
        question, block, asset = self.in_a_lesson(published_tree, make_question, publisher)

        Question.objects.filter(pk=question.pk).update(status=PublishStatus.DRAFT)

        assert learner.get(playback_url(asset.upload_token)).status_code == 402
        block.refresh_from_db()
        assert block.status == PublishStatus.PUBLISHED

    def test_a_deleted_question_in_a_lesson_stops_playing(
        self, learner, published_tree, make_question, publisher, distribution
    ):
        question, block, asset = self.in_a_lesson(published_tree, make_question, publisher)

        services.delete_content(actor=publisher, instance=question)

        assert learner.get(playback_url(asset.upload_token)).status_code == 402
        block.refresh_from_db()
        assert block.status == PublishStatus.PUBLISHED

    def test_a_video_in_an_exam_the_learner_may_not_sit_is_refused(
        self, api, student, live_exam, packages, publisher, chapter, distribution
    ):
        shut_out = Chapter.objects.create(slug="motorways", title="Motorways", order=2)
        shut_out.only_for_packages.add(packages["premium"])
        sibling = make_question_in(shut_out, publisher, key="motorway-rules")
        live_exam.exam_questions.create(question=sibling, order=3)
        question = live_exam.questions.get(key="first")
        question.usage = QuestionUsage.MOCK
        question.media_video = ready_video()
        question.save(update_fields=["usage", "media_video"])
        learner = sign_in(api, student())

        assert learner.get(reverse("learn-exam", args=[live_exam.slug])).status_code == 402
        assert learner.get(playback_url(question.media_video.upload_token)).status_code == 402

    def in_a_lesson(self, published_tree, make_question, publisher) -> tuple[Question, LearningContent, MediaAsset]:
        _, subchapter, _ = published_tree
        question = make_question(key="in-a-lesson", usage=QuestionUsage.MOCK, chapter=None)
        asset = ready_video()
        question.media_video = asset
        question.save(update_fields=["media_video"])
        services.publish(actor=publisher, instance=question)
        block = LearningContent.objects.create(
            subchapter=subchapter,
            slug="check-yourself",
            title="Check yourself",
            content_type=ContentType.QUESTION,
            question=question,
            order=2,
            status=PublishStatus.PUBLISHED,
        )
        return question, block, asset

    def test_staff_without_a_subscription_get_no_playback(self, api, editor, practisable, distribution):
        assert sign_in(api, editor).get(playback_url(practisable.media_video.upload_token)).status_code == 402


class TestItCostsNoExtraQueries:
    def build(self, make_question, publisher, count: int, *, first: int = 0) -> None:
        for index in range(first, first + count):
            question = make_question(key=f"watch-{index}")
            question.media_video = ready_video(f"Clip {index}")
            question.save(update_fields=["media_video"])
            services.publish(actor=publisher, instance=question)

    def test_practice_does_not_query_once_per_video(self, api, student, chapter, make_question, publisher):
        services.publish(actor=publisher, instance=chapter)
        learner = sign_in(api, student())

        self.build(make_question, publisher, 2)
        few = queries_for(learner, PRACTICE_URL)

        self.build(make_question, publisher, 8, first=2)
        many = queries_for(learner, PRACTICE_URL)

        assert many == few, f"{few} queries for 2 question videos but {many} for 10"

    def test_a_question_without_a_video_costs_what_it_always_did(
        self, api, student, chapter, make_question, publisher
    ):
        services.publish(actor=publisher, instance=chapter)
        services.publish(actor=publisher, instance=make_question(key="no-video"))
        learner = sign_in(api, student())
        without = queries_for(learner, PRACTICE_URL)

        self.build(make_question, publisher, 1)

        assert queries_for(learner, PRACTICE_URL) == without
