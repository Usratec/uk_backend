import base64
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from apps.core.models import PublishStatus
from apps.integrations import cloudfront
from apps.learning import key_auth, media_processing
from apps.learning.models import (
    ContentType,
    EbookSection,
    HazardClip,
    HazardClipUsage,
    HazardWindow,
    LearningContent,
    MediaAsset,
    MediaKind,
    VideoProcessingStatus,
)
from apps.learning.tests.conftest import sign_in

pytestmark = pytest.mark.django_db

DISTRIBUTION = "media.1theory.test"


def playback_url(media_id) -> str:
    return reverse("learn-media-playback", args=[media_id])


def the_pass(body: dict) -> str:
    return parse_qs(urlsplit(body["url"]).query)[key_auth.PASS_PARAM][0]


def a_pass(user, asset, *, lasting: timedelta = timedelta(hours=1)) -> str:
    return key_auth.issue(learner=user, asset=asset, expires_at=timezone.now() + lasting)


def lesson_url(slug: str) -> str:
    return reverse("learn-lesson", args=[slug])


def signing_key_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(Encoding.PEM, PrivateFormat.TraditionalOpenSSL, NoEncryption()).decode()


@pytest.fixture(scope="session")
def signing_key() -> str:
    return signing_key_pem()


@pytest.fixture
def distribution(settings, signing_key):
    settings.CLOUDFRONT_DOMAIN = DISTRIBUTION
    settings.CLOUDFRONT_KEY_PAIR_ID = "K1EXAMPLE"
    settings.CLOUDFRONT_PRIVATE_KEY = signing_key
    settings.BACKEND_BASE_URL = "https://api.1theory.test/"
    cloudfront._load_private_key.cache_clear()
    return settings


def ready_video(title: str = "Braking distances") -> MediaAsset:
    token = uuid4()
    prefix = f"learning/video-hls/{token}"
    asset = MediaAsset(
        title=title,
        kind=MediaKind.VIDEO,
        file=f"learning/video-source/2026/10/{token.hex}.mp4",
        content_type="video/mp4",
        size_bytes=4096,
        upload_token=token,
        processing_status=VideoProcessingStatus.READY,
        duration_seconds="120.50",
        source_width=1920,
        source_height=1080,
        renditions=[{"name": "360p"}, {"name": "720p"}, {"name": "1080p"}],
        hls_prefix=prefix,
        hls_master_key=f"{prefix}/master.m3u8",
    )
    asset.save()
    return asset


@pytest.fixture
def lesson_video(published_tree):
    """A published video lesson whose media has been processed into HLS."""
    _, subchapter, _ = published_tree
    asset = ready_video()
    content = LearningContent.objects.create(
        subchapter=subchapter,
        slug="braking-distances",
        title="Braking distances",
        content_type=ContentType.VIDEO,
        media=asset,
        order=2,
        status=PublishStatus.PUBLISHED,
    )
    return content, asset


@pytest.fixture
def learner(api, student):
    return sign_in(api, student())


class TestWhoMayPlay:
    def test_a_learner_with_access_is_given_a_playback_url(self, learner, lesson_video, distribution):
        _, asset = lesson_video

        response = learner.get(playback_url(asset.upload_token))

        assert response.status_code == 200
        body = response.json()
        assert body["playbackType"] == "hls"
        assert body["url"] == media_processing.playlist_url_for(asset, name="master.m3u8", media_pass=the_pass(body))
        assert body["qualities"] == ["360p", "720p", "1080p"]
        assert body["withCredentials"] is False

    def test_an_anonymous_request_is_refused(self, api, lesson_video, distribution):
        _, asset = lesson_video

        assert api.get(playback_url(asset.upload_token)).status_code == 401

    def test_a_learner_who_never_bought_anything_is_refused(self, api, lesson_video, distribution):
        from apps.accounts.models import User

        _, asset = lesson_video
        nobody = User.objects.create_user(email="nobody@example.com", first_name="Nobody")

        response = sign_in(api, nobody).get(playback_url(asset.upload_token))

        assert response.status_code == 402
        assert "url" not in response.json()

    def test_a_video_outside_the_learner_s_package_is_refused(self, learner, lesson_video, packages, distribution):
        content, asset = lesson_video
        content.only_for_packages.add(packages["premium"])

        response = learner.get(playback_url(asset.upload_token))

        assert response.status_code == 402

    def test_an_unpublished_lesson_s_video_is_refused(self, learner, lesson_video, distribution):
        content, asset = lesson_video
        content.status = PublishStatus.DRAFT
        content.save(update_fields=["status"])

        assert learner.get(playback_url(asset.upload_token)).status_code == 402

    def test_a_video_no_live_content_refers_to_is_refused(self, learner, distribution):
        orphan = ready_video("An orphan")

        assert learner.get(playback_url(orphan.upload_token)).status_code == 402

    def test_a_video_still_processing_is_served_from_its_source_meanwhile(self, learner, lesson_video, distribution):
        _, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(
            processing_status=VideoProcessingStatus.PROCESSING, hls_master_key=""
        )

        response = learner.get(playback_url(asset.upload_token))

        assert response.status_code == 200
        assert response.json()["playbackType"] == "progressive"

    def test_a_video_whose_upload_never_finished_says_it_is_not_ready(self, learner, lesson_video, distribution):
        _, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(
            processing_status=VideoProcessingStatus.PENDING_UPLOAD, hls_master_key=""
        )

        response = learner.get(playback_url(asset.upload_token))

        assert response.status_code == 409
        assert "url" not in response.json()

    def test_staff_without_a_subscription_get_no_playback(self, api, editor, lesson_video, distribution):
        _, asset = lesson_video

        assert sign_in(api, editor).get(playback_url(asset.upload_token)).status_code == 402


class TestNothingHoldsOnToTheCredentials:
    def test_a_signed_playback_response_may_not_be_stored(self, learner, lesson_video, distribution):
        _, asset = lesson_video

        response = learner.get(playback_url(asset.upload_token))

        assert response.status_code == 200
        assert response["Cache-Control"] == "private, no-store"
        assert response["Pragma"] == "no-cache"

    def test_the_credentials_are_still_there_to_be_protected(self, learner, lesson_video, distribution):
        _, asset = lesson_video

        response = learner.get(playback_url(asset.upload_token))

        assert sorted(response.json()["auth"]) == ["Key-Pair-Id", "Policy", "Signature"]
        assert response["Cache-Control"] == "private, no-store"

    def test_a_progressive_response_is_not_stored_either_because_its_url_is_signed(
        self, learner, lesson_video, distribution
    ):
        _, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(
            processing_status=VideoProcessingStatus.LEGACY, hls_master_key="", hls_prefix=""
        )

        response = learner.get(playback_url(asset.upload_token))

        assert response.json()["playbackType"] == "progressive"
        assert "Signature=" in response.json()["url"]
        assert response["Cache-Control"] == "private, no-store"

    def test_the_bucket_fallback_is_not_stored_either(self, learner, lesson_video):
        _, asset = lesson_video

        response = learner.get(playback_url(asset.upload_token))

        assert response.json()["playbackType"] == "progressive"
        assert response["Cache-Control"] == "private, no-store"

    @pytest.mark.parametrize(
        ("status", "code"),
        [
            (VideoProcessingStatus.PENDING_UPLOAD, 409),
            (VideoProcessingStatus.CANCELLED, 409),
        ],
    )
    def test_a_refusal_is_not_stored_against_the_next_request_either(
        self, learner, lesson_video, distribution, status, code
    ):
        _, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(processing_status=status, hls_master_key="")

        response = learner.get(playback_url(asset.upload_token))

        assert response.status_code == code
        assert response["Cache-Control"] == "private, no-store"

    def test_a_learner_without_a_plan_is_refused_and_that_is_not_stored(self, api, lesson_video, distribution):
        from apps.accounts.models import User

        _, asset = lesson_video
        nobody = User.objects.create_user(email="uncached@example.com", first_name="Nobody")

        response = sign_in(api, nobody).get(playback_url(asset.upload_token))

        assert response.status_code == 402
        assert response["Cache-Control"] == "private, no-store"
        assert "auth" not in response.json()

    def test_an_unknown_video_is_not_stored_either(self, learner, distribution):
        response = learner.get(playback_url(uuid4()))

        assert response.status_code == 404
        assert response["Cache-Control"] == "private, no-store"

    def test_no_playback_path_is_publicly_cacheable(self, learner, lesson_video, distribution):
        content, asset = lesson_video

        for url in (playback_url(asset.upload_token), playback_url(uuid4())):
            policy = learner.get(url).get("Cache-Control", "")
            assert "public" not in policy
            assert "no-store" in policy

        assert "public" not in learner.get(lesson_url(content.subchapter.slug)).get("Cache-Control", "")

    def test_the_authorization_itself_is_never_logged(self, learner, lesson_video, distribution, caplog):
        _, asset = lesson_video

        with caplog.at_level(0):
            body = learner.get(playback_url(asset.upload_token)).json()

        logged = caplog.text
        assert body["auth"]["Signature"] not in logged
        assert body["auth"]["Policy"] not in logged


class TestWhatIsHandedOver:
    def test_no_cookie_is_set_at_all(self, learner, lesson_video, distribution):
        _, asset = lesson_video

        response = learner.get(playback_url(asset.upload_token))

        assert response.status_code == 200
        assert not response.cookies
        assert "Set-Cookie" not in response

    def test_the_authentication_parameters_are_in_the_body(self, learner, lesson_video, distribution):
        _, asset = lesson_video

        body = learner.get(playback_url(asset.upload_token)).json()

        assert sorted(body["auth"]) == ["Key-Pair-Id", "Policy", "Signature"]
        assert body["auth"]["Key-Pair-Id"] == "K1EXAMPLE"
        assert body["auth"]["Policy"] and body["auth"]["Signature"]

    def test_the_policy_covers_every_file_of_this_video_and_no_other(self, learner, lesson_video, distribution):
        _, asset = lesson_video
        other = ready_video("Another video")

        body = learner.get(playback_url(asset.upload_token)).json()

        policy = json.loads(base64.b64decode(body["auth"]["Policy"].translate(str.maketrans("-_~", "+=/"))))
        resource = policy["Statement"][0]["Resource"]
        assert resource == f"https://{DISTRIBUTION}/{media_processing.hls_prefix_for(asset)}/*"
        assert str(other.upload_token) not in resource

    def test_the_policy_expires_with_the_authorization(self, learner, lesson_video, distribution):
        _, asset = lesson_video

        body = learner.get(playback_url(asset.upload_token)).json()

        policy = json.loads(base64.b64decode(body["auth"]["Policy"].translate(str.maketrans("-_~", "+=/"))))
        expires_at = parse_datetime(body["expiresAt"])
        assert expires_at is not None
        assert policy["Statement"][0]["Condition"]["DateLessThan"]["AWS:EpochTime"] == int(expires_at.timestamp())

    def test_the_progressive_mp4_is_signed_for_the_same_window(self, learner, lesson_video, distribution):
        _, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(mp4_key=f"{asset.hls_prefix}/video.mp4")

        body = learner.get(playback_url(asset.upload_token)).json()

        assert body["mp4Url"].startswith(f"https://{DISTRIBUTION}/{asset.hls_prefix}/video.mp4?")
        assert parse_qs(urlsplit(body["mp4Url"]).query)["Policy"] == [body["auth"]["Policy"]]

    def test_no_signing_material_is_handed_over(self, learner, lesson_video, distribution, signing_key):
        _, asset = lesson_video

        body = learner.get(playback_url(asset.upload_token)).content.decode()

        assert "PRIVATE KEY" not in body
        assert signing_key.splitlines()[1] not in body

    def test_the_private_bucket_key_is_never_in_the_response(self, learner, lesson_video, distribution):
        _, asset = lesson_video

        body = learner.get(playback_url(asset.upload_token)).content.decode()

        assert asset.file.name not in body
        assert "test-bucket" not in body
        assert "X-Amz-Signature" not in body

    def test_without_a_distribution_the_signed_bucket_url_is_served_instead(self, learner, lesson_video):
        _, asset = lesson_video

        response = learner.get(playback_url(asset.upload_token))

        assert response.status_code == 200
        assert response.json()["playbackType"] == "progressive"
        assert response.json()["withCredentials"] is False
        assert response.json()["auth"] == {}
        assert not response.cookies


def published_clip(publisher, asset: MediaAsset, slug: str = "country-lane") -> HazardClip:
    from apps.learning import services

    clip = HazardClip.objects.create(
        slug=slug, title=slug.replace("-", " ").title(), media=asset, usage=HazardClipUsage.BOTH
    )
    HazardWindow.objects.create(clip=clip, label="A cyclist", starts_at="10.00", ends_at="15.00", order=1)
    services.publish(actor=publisher, instance=clip)
    return clip


class TestNoRawSourceUrlReachesALearner:
    def leaks(self, body: str) -> bool:
        return any(mark in body for mark in ("test-bucket", "X-Amz-Signature", "bucket.test", "AWSAccessKeyId"))

    def test_a_lesson_sends_the_playback_endpoint_not_the_object(self, learner, lesson_video, distribution):
        content, asset = lesson_video

        response = learner.get(lesson_url(content.subchapter.slug))

        block = next(item for item in response.json()["lesson"]["blocks"] if item["type"] == "video")
        assert block["url"] == playback_url(asset.upload_token)
        assert not self.leaks(response.content.decode())

    def test_a_hazard_clip_sends_the_playback_endpoint_not_the_object(self, learner, publisher, distribution):
        asset = ready_video("Country lane")
        published_clip(publisher, asset)

        response = learner.get(reverse("learn-hazard-clip", args=["country-lane"]))

        assert response.json()["url"] == playback_url(asset.upload_token)
        assert not self.leaks(response.content.decode())

    def test_an_ebook_section_sends_the_playback_endpoint_not_the_object(
        self, learner, publisher, make_ebook, distribution
    ):
        from apps.learning import services

        asset = ready_video("A chapter clip")
        book = make_ebook(file=None)
        services.publish(actor=publisher, instance=book)
        section = EbookSection.objects.create(ebook=book, slug="hierarchy", title="The hierarchy", media=asset)
        services.publish(actor=publisher, instance=section)

        blocks = services.blocks_of_section(section)

        block = next(item for item in blocks if item["type"] == "video")
        assert block["url"] == playback_url(asset.upload_token)
        assert not self.leaks(json.dumps(blocks))

    def test_a_video_still_uploading_offers_no_url_at_all(self, learner, lesson_video, distribution):
        content, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(
            processing_status=VideoProcessingStatus.PENDING_UPLOAD, hls_master_key="", hls_prefix=""
        )

        response = learner.get(lesson_url(content.subchapter.slug))

        block = next(item for item in response.json()["lesson"]["blocks"] if item["type"] == "video")
        assert block["url"] == ""
        assert block["playback"]["playbackType"] == ""
        assert not self.leaks(response.content.decode())

    def test_a_video_whose_first_encode_failed_offers_no_url(self, learner, lesson_video, distribution):
        content, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(
            processing_status=VideoProcessingStatus.FAILED, hls_master_key="", hls_prefix=""
        )

        response = learner.get(lesson_url(content.subchapter.slug))

        block = next(item for item in response.json()["lesson"]["blocks"] if item["type"] == "video")
        assert block["url"] == ""
        assert not self.leaks(response.content.decode())

    def test_a_legacy_video_is_served_through_the_distribution(self, learner, lesson_video, distribution):
        _, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(
            processing_status=VideoProcessingStatus.LEGACY, hls_master_key="", hls_prefix=""
        )

        body = learner.get(playback_url(asset.upload_token)).json()

        assert body["playbackType"] == "progressive"
        assert body["url"].startswith(f"https://{DISTRIBUTION}/")
        assert "Signature=" in body["url"] and "Key-Pair-Id=" in body["url"]
        assert not self.leaks(body["url"])

    def test_a_replacement_being_processed_keeps_the_old_version_playing(self, learner, lesson_video, distribution):
        _, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(processing_status=VideoProcessingStatus.PROCESSING)

        response = learner.get(playback_url(asset.upload_token))

        assert response.status_code == 200
        assert response.json()["playbackType"] == "hls"
        assert f"/api/learn/media/{asset.upload_token}/hls/master.m3u8" in response.json()["url"]

    def test_a_replacement_that_failed_keeps_the_old_version_playing(self, learner, lesson_video, distribution):
        _, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(
            processing_status=VideoProcessingStatus.FAILED, processing_error="ffmpeg gave up"
        )

        response = learner.get(playback_url(asset.upload_token))

        assert response.status_code == 200
        assert response.json()["playbackType"] == "hls"

    def test_a_learner_without_a_plan_still_gets_nothing(self, api, lesson_video, distribution):
        from apps.accounts.models import User

        _, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(processing_status=VideoProcessingStatus.PROCESSING)
        nobody = User.objects.create_user(email="nobody2@example.com", first_name="Nobody")

        response = sign_in(api, nobody).get(playback_url(asset.upload_token))

        assert response.status_code == 402
        assert not response.cookies


class TestADeploymentWithoutADistribution:
    @pytest.fixture
    def deployed(self, settings):
        settings.VIDEO_ALLOW_UNSIGNED_PLAYBACK = False
        settings.CLOUDFRONT_DOMAIN = ""
        settings.CLOUDFRONT_KEY_PAIR_ID = ""
        settings.CLOUDFRONT_PRIVATE_KEY = ""
        cloudfront._load_private_key.cache_clear()
        return settings

    def test_no_signed_bucket_url_is_handed_to_a_learner(self, learner, lesson_video, deployed):
        _, asset = lesson_video

        response = learner.get(playback_url(asset.upload_token))

        assert response.status_code == 409
        body = response.content.decode()
        assert "test-bucket" not in body
        assert "X-Amz-Signature" not in body
        assert asset.file.name not in body

    def test_the_lesson_payload_offers_no_url_at_all(self, learner, lesson_video, deployed):
        content, asset = lesson_video

        response = learner.get(lesson_url(content.subchapter.slug))

        block = next(item for item in response.json()["lesson"]["blocks"] if item["type"] == "video")
        assert block["url"] == ""
        assert block["playback"]["playbackType"] == ""
        assert "test-bucket" not in response.content.decode()

    def test_a_configured_distribution_plays_normally(self, learner, lesson_video, distribution):
        distribution.VIDEO_ALLOW_UNSIGNED_PLAYBACK = False
        _, asset = lesson_video

        response = learner.get(playback_url(asset.upload_token))

        assert response.status_code == 200
        assert response.json()["playbackType"] == "hls"
        assert response.json()["url"].startswith("https://api.1theory.test/api/")

    def test_a_developer_machine_still_gets_the_bucket_url(self, learner, lesson_video, settings):
        settings.VIDEO_ALLOW_UNSIGNED_PLAYBACK = True
        _, asset = lesson_video

        response = learner.get(playback_url(asset.upload_token))

        assert response.status_code == 200
        assert response.json()["playbackType"] == "progressive"


class TestWhatIsAdvertisedIsWhatIsServed:
    def status_of(self, learner, asset) -> int:
        return learner.get(playback_url(asset.upload_token)).status_code

    def block_url(self, learner, content) -> str:
        response = learner.get(lesson_url(content.subchapter.slug))
        block = next(item for item in response.json()["lesson"]["blocks"] if item["type"] == "video")
        return block["url"]

    @pytest.mark.parametrize(
        "status",
        [VideoProcessingStatus.QUEUED, VideoProcessingStatus.PROCESSING, VideoProcessingStatus.FAILED],
    )
    def test_a_url_is_offered_only_when_playback_answers_with_one(self, learner, lesson_video, status):
        content, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(processing_status=status)

        offered = bool(self.block_url(learner, content))

        assert offered is (self.status_of(learner, asset) == 200)

    @pytest.mark.parametrize(
        "status",
        [VideoProcessingStatus.QUEUED, VideoProcessingStatus.PROCESSING, VideoProcessingStatus.FAILED],
    )
    def test_the_same_holds_with_a_distribution(self, learner, lesson_video, distribution, status):
        content, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(processing_status=status)

        offered = bool(self.block_url(learner, content))

        assert offered is True
        assert self.status_of(learner, asset) == 200

    def test_a_video_that_never_published_is_offered_nowhere(self, learner, lesson_video, distribution):
        content, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(
            processing_status=VideoProcessingStatus.FAILED, hls_master_key="", hls_prefix=""
        )

        assert self.block_url(learner, content) == ""
        assert self.status_of(learner, asset) == 409

    def test_a_cancelled_video_is_offered_nowhere(self, learner, lesson_video, distribution):
        content, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(processing_status=VideoProcessingStatus.CANCELLED)

        assert self.block_url(learner, content) == ""
        assert self.status_of(learner, asset) == 409

    def test_a_replacement_that_succeeds_takes_over(self, learner, lesson_video, distribution):
        _, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(processing_status=VideoProcessingStatus.PROCESSING)
        replacement = f"learning/video-hls/{asset.upload_token}/{uuid4()}"
        MediaAsset.objects.filter(pk=asset.pk).update(
            processing_status=VideoProcessingStatus.READY,
            hls_prefix=replacement,
            hls_master_key=f"{replacement}/master.m3u8",
        )

        body = learner.get(playback_url(asset.upload_token)).json()

        assert body["url"] == media_processing.playlist_url_for(asset, name="master.m3u8", media_pass=the_pass(body))
        assert str(asset.upload_token) in body["url"]

    def test_an_unsubscribed_learner_is_still_refused_during_reprocessing(self, api, lesson_video, distribution):
        from apps.accounts.models import User

        _, asset = lesson_video
        MediaAsset.objects.filter(pk=asset.pk).update(processing_status=VideoProcessingStatus.PROCESSING)
        nobody = User.objects.create_user(email="nobody3@example.com", first_name="Nobody")

        response = sign_in(api, nobody).get(playback_url(asset.upload_token))

        assert response.status_code == 402
        assert not response.cookies


class TestOtherPlacesAVideoIsUsed:
    def test_a_hazard_clip_s_video_can_be_played(self, learner, publisher, distribution):
        asset = ready_video("Country lane")
        published_clip(publisher, asset)

        assert learner.get(playback_url(asset.upload_token)).status_code == 200

    def test_an_unpublished_hazard_clip_s_video_cannot(self, learner, distribution):
        asset = ready_video("Country lane")
        HazardClip.objects.create(slug="country-lane", title="Country lane", media=asset, usage=HazardClipUsage.BOTH)

        assert learner.get(playback_url(asset.upload_token)).status_code == 402

    def test_an_ebook_section_s_video_can_be_played(self, learner, publisher, make_ebook, distribution):
        from apps.learning import services

        asset = ready_video("A chapter video")
        book = make_ebook(file=None)
        services.publish(actor=publisher, instance=book)
        section = EbookSection.objects.create(ebook=book, slug="hierarchy", title="The hierarchy", media=asset)
        services.publish(actor=publisher, instance=section)

        assert learner.get(playback_url(asset.upload_token)).status_code == 200


class TestTheLessonPayload:
    def test_the_video_block_carries_a_playback_summary(self, learner, lesson_video, distribution):
        content, asset = lesson_video

        response = learner.get(lesson_url(content.subchapter.slug))

        block = next(item for item in response.json()["lesson"]["blocks"] if item["type"] == "video")
        assert block["playback"]["mediaId"] == str(asset.upload_token)
        assert block["playback"]["status"] == "ready"
        assert block["playback"]["playbackType"] == "hls"
        assert block["playback"]["qualities"] == ["360p", "720p", "1080p"]
        assert block["playback"]["playbackUrl"] == playback_url(asset.upload_token)

    def test_the_existing_url_key_is_still_sent_for_players_that_use_it(self, learner, lesson_video, distribution):
        content, asset = lesson_video

        response = learner.get(lesson_url(content.subchapter.slug))

        block = next(item for item in response.json()["lesson"]["blocks"] if item["type"] == "video")
        assert block["url"]
        assert block["slug"] == "braking-distances"
        assert "progress" in block
        assert "subtitles" in block

    def test_a_legacy_video_keeps_working_exactly_as_before(self, learner, published_tree, distribution):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.learning.tests.conftest import mp4_bytes

        _, subchapter, _ = published_tree
        asset = MediaAsset.objects.create(
            title="An old clip",
            kind=MediaKind.VIDEO,
            file=SimpleUploadedFile("old.mp4", mp4_bytes(), content_type="video/mp4"),
        )
        LearningContent.objects.create(
            subchapter=subchapter,
            slug="old-clip",
            title="An old clip",
            content_type=ContentType.VIDEO,
            media=asset,
            order=3,
            status=PublishStatus.PUBLISHED,
        )

        response = learner.get(lesson_url(subchapter.slug))

        block = next(item for item in response.json()["lesson"]["blocks"] if item["title"] == "An old clip")
        assert block["url"]
        assert block["playback"]["status"] == "legacy"
        assert block["playback"]["playbackType"] == "progressive"

    def test_listing_a_lesson_signs_nothing_for_cloudfront(self, learner, lesson_video, distribution, monkeypatch):
        content, _ = lesson_video

        def refuse(**kwargs):
            raise AssertionError("A listing must not sign playback")

        monkeypatch.setattr(cloudfront, "signed_auth", refuse)
        monkeypatch.setattr(cloudfront, "signed_url", refuse)

        assert learner.get(lesson_url(content.subchapter.slug)).status_code == 200


@pytest.mark.django_db
class TestDedicatedVideoBucket:
    def test_existing_video_keeps_its_storage_url_when_hls_is_enabled(
        self, learner, lesson_video, distribution, settings, monkeypatch
    ):
        _, asset = lesson_video
        settings.VIDEO_S3_BUCKET_NAME = "dedicated-video"
        MediaAsset.objects.filter(pk=asset.pk).update(
            processing_status=VideoProcessingStatus.LEGACY, hls_master_key="", hls_prefix=""
        )

        def refuse(**kwargs):
            raise AssertionError("Legacy media must not be redirected to the HLS bucket")

        monkeypatch.setattr(cloudfront, "signed_url", refuse)
        response = learner.get(playback_url(asset.upload_token))
        assert response.status_code == 200
        assert response.json()["playbackType"] == "progressive"
        assert DISTRIBUTION not in response.json()["url"]


KEY = b"0123456789abcdef"


def key_url(media_id) -> str:
    return reverse("learn-media-key", args=[media_id])


@pytest.fixture
def encrypted_lesson(lesson_video):
    content, asset = lesson_video
    MediaAsset.objects.filter(pk=asset.pk).update(hls_key=KEY)
    asset.refresh_from_db()
    return content, asset


class TestTheSegmentKeyEndpoint:
    def test_a_learner_who_may_watch_is_given_the_raw_key(self, learner, encrypted_lesson):
        _, asset = encrypted_lesson

        response = learner.get(key_url(asset.upload_token))

        assert response.status_code == 200
        assert response.content == KEY
        assert len(response.content) == 16

    def test_it_is_served_as_bytes_a_player_can_use(self, learner, encrypted_lesson):
        _, asset = encrypted_lesson

        response = learner.get(key_url(asset.upload_token))

        assert response["Content-Type"] == "application/octet-stream"
        assert response["Content-Length"] == "16"

    def test_it_is_never_cached(self, learner, encrypted_lesson):
        _, asset = encrypted_lesson

        response = learner.get(key_url(asset.upload_token))

        assert response["Cache-Control"] == "private, no-store"

    def test_a_signed_out_visitor_is_refused(self, api, encrypted_lesson):
        _, asset = encrypted_lesson

        response = api.get(key_url(asset.upload_token))

        assert response.status_code == 401
        assert KEY not in response.content

    def test_a_signed_in_user_without_a_subscription_is_refused(self, api, editor, encrypted_lesson):
        _, asset = encrypted_lesson
        no_plan = sign_in(api, editor)

        response = no_plan.get(key_url(asset.upload_token))

        assert response.status_code == 403
        assert KEY not in response.content

    def test_a_learner_cannot_fetch_the_key_of_a_video_they_have_not_bought(self, learner, encrypted_lesson):
        other = ready_video("Something they never bought")
        MediaAsset.objects.filter(pk=other.pk).update(hls_key=KEY)

        response = learner.get(key_url(other.upload_token))

        assert response.status_code == 403
        assert KEY not in response.content

    def test_an_unknown_video_is_not_found(self, learner):
        assert learner.get(key_url(uuid4())).status_code == 404

    def test_a_video_with_no_key_is_not_found(self, learner, lesson_video):
        _, asset = lesson_video

        assert learner.get(key_url(asset.upload_token)).status_code == 404


class TestThePassAPlayerCarriesInAUrl:
    def test_the_master_playlist_url_carries_a_pass(self, learner, encrypted_lesson, distribution):
        _, asset = encrypted_lesson

        body = learner.get(playback_url(asset.upload_token)).json()

        assert key_auth.PASS_PARAM in parse_qs(urlsplit(body["url"]).query)
        assert not learner.cookies

    def test_the_pass_alone_fetches_the_key_without_a_token(self, api, learner, encrypted_lesson, distribution):
        _, asset = encrypted_lesson
        body = learner.get(playback_url(asset.upload_token)).json()

        response = APIClient().get(f"{key_url(asset.upload_token)}?{key_auth.PASS_PARAM}={the_pass(body)}")

        assert response.status_code == 200
        assert response.content == KEY

    def test_a_forged_pass_is_refused(self, api, encrypted_lesson):
        _, asset = encrypted_lesson

        response = api.get(f"{key_url(asset.upload_token)}?{key_auth.PASS_PARAM}=not-a-real-signature")

        assert response.status_code == 401
        assert KEY not in response.content

    def test_an_expired_pass_is_refused(self, student, lesson_video):
        _, asset = lesson_video
        token = a_pass(student(), asset)

        assert key_auth.holder_of(token, max_age_seconds=-1) is None

    def test_a_pass_whose_own_deadline_has_passed_is_refused(self, student, lesson_video):
        _, asset = lesson_video
        token = a_pass(student(), asset, lasting=timedelta(seconds=-1))

        assert key_auth.holder_of(token, max_age_seconds=3600) is None

    def test_a_pass_says_which_video_it_is_for(self, student, lesson_video):
        _, asset = lesson_video
        held = key_auth.holder_of(a_pass(student(), asset), max_age_seconds=60)

        assert held is not None
        _, scope = held
        assert scope.media_id == str(asset.upload_token)

    def test_the_pass_still_does_not_let_them_watch_something_else(self, api, learner, encrypted_lesson, distribution):
        _, asset = encrypted_lesson
        body = learner.get(playback_url(asset.upload_token)).json()
        other = ready_video("Something they never bought")
        MediaAsset.objects.filter(pk=other.pk).update(hls_key=KEY)

        response = APIClient().get(f"{key_url(other.upload_token)}?{key_auth.PASS_PARAM}={the_pass(body)}")

        assert response.status_code == 403
        assert KEY not in response.content

    def test_a_bearer_token_still_fetches_the_key_for_the_web_player(self, learner, encrypted_lesson, distribution):
        _, asset = encrypted_lesson

        response = learner.get(key_url(asset.upload_token))

        assert response.status_code == 200
        assert response.content == KEY

    def test_no_pass_is_handed_out_when_there_is_no_distribution(self, learner, encrypted_lesson):
        _, asset = encrypted_lesson

        body = learner.get(playback_url(asset.upload_token)).json()

        assert body["playbackType"] == "progressive"
        assert key_auth.PASS_PARAM not in parse_qs(urlsplit(body["url"]).query)
        assert not learner.cookies
