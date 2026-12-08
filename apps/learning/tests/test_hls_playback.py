import base64
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.integrations import cloudfront
from apps.learning import hls, key_auth, media_processing
from apps.learning.models import MediaAsset
from apps.learning.tests.conftest import sign_in
from apps.learning.tests.test_video_playback import KEY, a_pass, key_url, playback_url, ready_video

pytestmark = pytest.mark.django_db

DISTRIBUTION = "media.1theory.test"

API = "https://api.1theory.test/"


MASTER = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-STREAM-INF:BANDWIDTH=623000,RESOLUTION=640x360,CODECS="avc1.4d401e,mp4a.40.2"
360p/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2803000,RESOLUTION=1280x720,CODECS="avc1.640020,mp4a.40.2"
720p/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=4416000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2"
1080p/index.m3u8
"""


def variant(key_url_in_playlist: str) -> str:
    return (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:4\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        "#EXT-X-PLAYLIST-TYPE:VOD\n"
        f'#EXT-X-KEY:METHOD=AES-128,URI="{key_url_in_playlist}",IV=0x8c3e1b5f0a7d2946c1b8e5740f3a62dd\n'
        "#EXTINF:4.000000,\n"
        "segment_00000.ts\n"
        "#EXTINF:4.000000,\n"
        "segment_00001.ts\n"
        "#EXTINF:2.120000,\n"
        "segment_00002.ts\n"
        "#EXT-X-ENDLIST\n"
    )


@pytest.fixture
def distribution(settings, signing_key_pem):
    settings.BACKEND_BASE_URL = API
    settings.CLOUDFRONT_DOMAIN = DISTRIBUTION
    settings.CLOUDFRONT_KEY_PAIR_ID = "K1EXAMPLE"
    settings.CLOUDFRONT_PRIVATE_KEY = signing_key_pem
    cloudfront._load_private_key.cache_clear()
    return settings


def store_playlists(bucket, asset: MediaAsset) -> str:
    run = asset.hls_prefix
    bucket.put_text(f"{run}/master.m3u8", MASTER)
    for name in ("360p", "720p", "1080p"):
        bucket.put_text(f"{run}/{name}/index.m3u8", variant(media_processing.key_url_for(asset)))
    return run


@pytest.fixture
def streaming(published_tree, bucket, distribution):
    from apps.core.models import PublishStatus
    from apps.learning.models import ContentType, LearningContent

    _, subchapter, _ = published_tree
    asset = ready_video()
    LearningContent.objects.create(
        subchapter=subchapter,
        slug="braking-distances",
        title="Braking distances",
        content_type=ContentType.VIDEO,
        media=asset,
        order=2,
        status=PublishStatus.PUBLISHED,
    )
    MediaAsset.objects.filter(pk=asset.pk).update(hls_key=KEY, mp4_key=f"{asset.hls_prefix}/video.mp4")
    asset.refresh_from_db()
    store_playlists(bucket, asset)
    return asset


@pytest.fixture
def learner(api, student):
    return sign_in(api, student())


def playlist_url(media_id, name: str) -> str:
    return reverse("learn-media-playlist", args=[media_id, name])


def lines_of(playlist: str) -> list[str]:
    return [line for line in playlist.splitlines() if line and not line.startswith("#")]


def uris_in_tags(playlist: str) -> list[str]:
    return [found["uri"] for found in hls.URI_ATTRIBUTE.finditer(playlist)]


def auth_of(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query)


def policy_in(url: str) -> str:
    encoded = auth_of(url)["Policy"][0]
    return base64.b64decode(encoded.translate(str.maketrans("-_~", "+=/"))).decode()


class TestTheMasterPlaylist:
    def test_a_learner_who_may_watch_is_served_it(self, learner, streaming):
        response = learner.get(playlist_url(streaming.upload_token, "master.m3u8"))

        assert response.status_code == 200
        assert response["Content-Type"] == media_processing.MANIFEST_CONTENT_TYPE
        assert response.content.decode().startswith("#EXTM3U")

    def test_it_is_never_stored_on_the_way_back_because_it_holds_an_authorization(self, learner, streaming):
        response = learner.get(playlist_url(streaming.upload_token, "master.m3u8"))

        assert response["Cache-Control"] == "private, no-store"
        assert response["Pragma"] == "no-cache"

    def test_a_variant_playlist_is_not_stored_either(self, learner, streaming):
        response = learner.get(playlist_url(streaming.upload_token, "720p/index.m3u8"))

        assert response["Cache-Control"] == "private, no-store"
        assert response["Pragma"] == "no-cache"

    def test_every_variant_is_an_absolute_url_back_here_with_its_own_pass(self, learner, streaming):
        body = learner.get(playlist_url(streaming.upload_token, "master.m3u8")).content.decode()

        children = lines_of(body)
        assert len(children) == 3
        for child, name in zip(children, ("360p", "720p", "1080p"), strict=True):
            assert child.startswith(f"{API}api/learn/media/{streaming.upload_token}/hls/{name}/index.m3u8?")
            assert auth_of(child)[key_auth.PASS_PARAM]

    def test_nothing_but_the_uris_is_touched(self, learner, streaming):
        body = learner.get(playlist_url(streaming.upload_token, "master.m3u8")).content.decode()

        for original, served in zip(MASTER.splitlines(), body.splitlines(), strict=True):
            if original.startswith("#"):
                assert served == original

    def test_the_bandwidths_and_codecs_a_player_chooses_by_survive(self, learner, streaming):
        body = learner.get(playlist_url(streaming.upload_token, "master.m3u8")).content.decode()

        assert 'CODECS="avc1.640028,mp4a.40.2"' in body
        assert "BANDWIDTH=4416000" in body
        assert "RESOLUTION=1920x1080" in body

    def test_the_playback_endpoint_points_at_it_and_not_at_the_distribution(self, learner, streaming):
        body = learner.get(playback_url(streaming.upload_token)).json()

        assert body["url"].startswith(f"{API}api/learn/media/{streaming.upload_token}/hls/master.m3u8?")
        assert DISTRIBUTION not in body["url"]

    def test_the_url_the_playback_endpoint_hands_over_works_as_handed_over(self, api, learner, streaming):

        url = learner.get(playback_url(streaming.upload_token)).json()["url"]

        response = APIClient().get(url.removeprefix(API.rstrip("/")))

        assert response.status_code == 200
        assert response.content.decode().startswith("#EXTM3U")


class TestAVariantPlaylist:
    def served(self, learner, asset, name: str = "720p/index.m3u8") -> str:
        response = learner.get(playlist_url(asset.upload_token, name))
        assert response.status_code == 200
        return response.content.decode()

    def test_every_segment_is_an_absolute_distribution_url(self, learner, streaming):
        body = self.served(learner, streaming)

        segments = lines_of(body)
        assert len(segments) == 3
        for index, segment in enumerate(segments):
            expected = f"https://{DISTRIBUTION}/{streaming.hls_prefix}/720p/segment_{index:05d}.ts"
            assert segment.startswith(f"{expected}?")

    def test_every_segment_carries_all_three_authentication_parameters(self, learner, streaming):
        body = self.served(learner, streaming)

        for segment in lines_of(body):
            assert sorted(auth_of(segment)) == ["Key-Pair-Id", "Policy", "Signature"]

    def test_the_segments_share_one_authorization_so_the_cdn_can_still_cache_them(self, learner, streaming):
        body = self.served(learner, streaming)

        authorizations = {urlsplit(segment).query for segment in lines_of(body)}
        assert len(authorizations) == 1

    def test_no_segment_url_is_authorized_for_another_video(self, learner, streaming):
        other = ready_video("Another video")

        body = self.served(learner, streaming)

        for segment in lines_of(body):
            assert str(other.upload_token) not in policy_in(segment)
            assert str(streaming.upload_token) in policy_in(segment)

    def test_the_policy_is_scoped_to_this_video_s_own_folder(self, learner, streaming):
        body = self.served(learner, streaming)

        policy = policy_in(lines_of(body)[0])
        assert f"https://{DISTRIBUTION}/{media_processing.hls_prefix_for(streaming)}/*" in policy

    def test_the_segment_durations_and_sequence_are_left_alone(self, learner, streaming):
        body = self.served(learner, streaming)

        assert "#EXT-X-TARGETDURATION:4" in body
        assert "#EXTINF:2.120000," in body
        assert "#EXT-X-MEDIA-SEQUENCE:0" in body
        assert body.rstrip().endswith("#EXT-X-ENDLIST")

    def test_each_rendition_is_served_from_its_own_folder(self, learner, streaming):
        for name in ("360p", "720p", "1080p"):
            body = self.served(learner, streaming, f"{name}/index.m3u8")

            assert all(f"/{name}/segment_" in segment for segment in lines_of(body))

    def test_nothing_in_a_url_is_escaped_into_something_a_player_cannot_follow(self, learner, streaming):
        body = self.served(learner, streaming)

        for segment in lines_of(body):
            assert "%" not in urlsplit(segment).query
            assert segment.count("?") == 1
            assert "&&" not in segment


class TestTheEncryptionKeyReference:
    def test_it_still_points_at_this_api_and_never_at_the_distribution(self, learner, streaming):
        body = learner.get(playlist_url(streaming.upload_token, "720p/index.m3u8")).content.decode()

        uri = uris_in_tags(body)[0]
        assert uri.startswith(f"{API}api/learn/media/{streaming.upload_token}/key/?")
        assert DISTRIBUTION not in uri

    def test_it_carries_a_pass_so_a_native_player_can_fetch_it(self, api, streaming, learner):

        body = learner.get(playlist_url(streaming.upload_token, "720p/index.m3u8")).content.decode()

        uri = uris_in_tags(body)[0]
        response = APIClient().get(uri.removeprefix(API.rstrip("/")))
        assert response.status_code == 200
        assert response.content == KEY

    def test_the_method_and_iv_are_exactly_what_the_encoder_wrote(self, learner, streaming):
        body = learner.get(playlist_url(streaming.upload_token, "720p/index.m3u8")).content.decode()

        line = next(line for line in body.splitlines() if line.startswith("#EXT-X-KEY"))
        assert line.startswith("#EXT-X-KEY:METHOD=AES-128,URI=")
        assert line.endswith(",IV=0x8c3e1b5f0a7d2946c1b8e5740f3a62dd")

    def test_a_stale_host_in_a_published_playlist_is_not_carried_over(self, learner, streaming, bucket):
        bucket.put_text(f"{streaming.hls_prefix}/720p/index.m3u8", variant("https://old-api.invalid/api/key/"))

        body = learner.get(playlist_url(streaming.upload_token, "720p/index.m3u8")).content.decode()

        assert "old-api.invalid" not in body
        assert uris_in_tags(body)[0].startswith(f"{API}api/learn/media/{streaming.upload_token}/key/")


class TestWhoMayFetchAPlaylist:
    def test_an_anonymous_request_without_a_pass_is_refused(self, api, streaming):
        response = api.get(playlist_url(streaming.upload_token, "master.m3u8"))

        assert response.status_code == 401
        assert b"EXTM3U" not in response.content

    def test_a_forged_pass_is_refused(self, api, streaming):
        url = playlist_url(streaming.upload_token, "master.m3u8")

        response = api.get(f"{url}?{key_auth.PASS_PARAM}=not-a-real-signature")

        assert response.status_code == 401

    def test_an_expired_pass_is_refused(self, api, streaming, student):
        token = a_pass(student(), streaming, lasting=timedelta(seconds=-1))

        response = api.get(f"{playlist_url(streaming.upload_token, 'master.m3u8')}?{key_auth.PASS_PARAM}={token}")

        assert response.status_code == 401

    def test_a_signed_in_user_without_a_plan_is_refused(self, api, editor, streaming):
        response = sign_in(api, editor).get(playlist_url(streaming.upload_token, "master.m3u8"))

        assert response.status_code == 403
        assert b"EXTM3U" not in response.content

    def test_a_pass_for_one_video_does_not_open_another_s_playlists(self, api, streaming, student, bucket):
        other = ready_video("Something they never bought")
        MediaAsset.objects.filter(pk=other.pk).update(hls_prefix=other.hls_prefix)
        store_playlists(bucket, other)
        token = a_pass(student(), streaming)

        response = api.get(f"{playlist_url(other.upload_token, 'master.m3u8')}?{key_auth.PASS_PARAM}={token}")

        assert response.status_code == 403
        assert b"EXTM3U" not in response.content

    def test_a_pass_for_one_video_does_not_open_another_s_key(self, api, streaming, student):
        other = ready_video("Something they never bought")
        MediaAsset.objects.filter(pk=other.pk).update(hls_key=KEY)
        token = a_pass(student(), streaming)

        response = api.get(f"{key_url(other.upload_token)}?{key_auth.PASS_PARAM}={token}")

        assert response.status_code == 403
        assert KEY not in response.content

    def test_losing_access_between_the_master_and_a_variant_stops_the_variant(
        self, api, student, streaming, django_capture_on_commit_callbacks
    ):
        from apps.entitlements import services as entitlements
        from apps.entitlements.models import RevocationReason, Subscription

        learner = student()
        signed_in = sign_in(api, learner)
        assert signed_in.get(playlist_url(streaming.upload_token, "master.m3u8")).status_code == 200

        order = Subscription.objects.get(user=learner).order
        with django_capture_on_commit_callbacks(execute=True):
            entitlements.revoke(order, RevocationReason.REFUND)

        response = signed_in.get(playlist_url(streaming.upload_token, "720p/index.m3u8"))

        assert response.status_code == 403


class TestWhatCannotBeAskedFor:
    @pytest.mark.parametrize(
        "name",
        [
            "../master.m3u8",
            "../../other/master.m3u8",
            "720p/../../master.m3u8",
            "/etc/passwd.m3u8",
            "720p/index.m3u8/../../../../secret.m3u8",
        ],
    )
    def test_a_name_that_climbs_out_of_the_video_s_folder_is_refused(self, learner, streaming, name):
        response = learner.get(f"/api/learn/media/{streaming.upload_token}/hls/{name}")

        assert response.status_code in (404, 409)
        assert b"EXTM3U" not in response.content

    @pytest.mark.parametrize("name", ["video.mp4", "720p/segment_00000.ts", "master"])
    def test_only_a_playlist_is_served_from_here(self, learner, streaming, name):
        response = learner.get(playlist_url(streaming.upload_token, name))

        assert response.status_code == 409

    def test_a_playlist_that_is_not_in_the_bucket_is_not_ready_rather_than_a_crash(self, learner, streaming):
        response = learner.get(playlist_url(streaming.upload_token, "2160p/index.m3u8"))

        assert response.status_code == 409

    def test_an_unknown_video_is_not_found(self, learner, streaming):
        assert learner.get(playlist_url(uuid4(), "master.m3u8")).status_code == 404

    def test_a_video_with_nothing_published_has_no_playlists(self, learner, streaming):
        from apps.learning.models import VideoProcessingStatus

        MediaAsset.objects.filter(pk=streaming.pk).update(
            processing_status=VideoProcessingStatus.CANCELLED, hls_master_key="", hls_prefix=""
        )

        assert learner.get(playlist_url(streaming.upload_token, "master.m3u8")).status_code == 409


class TestTheBucketIsAskedOnlyOnce:
    def test_a_second_request_does_not_fetch_the_playlist_again(self, learner, streaming, bucket, monkeypatch):
        from apps.integrations import s3_client

        reads: list[str] = []
        original = s3_client.read_object

        def counted(*, key: str, maximum_bytes: int):
            reads.append(key)
            return original(key=key, maximum_bytes=maximum_bytes)

        monkeypatch.setattr(s3_client, "read_object", counted)
        url = playlist_url(streaming.upload_token, "master.m3u8")

        assert learner.get(url).status_code == 200
        assert learner.get(url).status_code == 200

        assert reads == [f"{streaming.hls_prefix}/master.m3u8"]

    def test_a_remembered_playlist_is_still_authorized_when_it_is_served_again(self, learner, streaming):
        url = playlist_url(streaming.upload_token, "720p/index.m3u8")
        learner.get(url)

        again = learner.get(url).content.decode()

        for segment in lines_of(again):
            assert sorted(auth_of(segment)) == ["Key-Pair-Id", "Policy", "Signature"]
        assert uris_in_tags(again)[0].startswith(f"{API}api/learn/media/{streaming.upload_token}/key/?")


class TestTheRealRunLayout:
    @pytest.fixture
    def with_job(self, streaming, bucket):
        run = f"{media_processing.hls_prefix_for(streaming)}/{uuid4()}"
        MediaAsset.objects.filter(pk=streaming.pk).update(hls_prefix=run, hls_master_key=f"{run}/master.m3u8")
        streaming.refresh_from_db()
        store_playlists(bucket, streaming)
        return streaming

    def test_the_master_names_variants_relative_to_the_run_and_not_to_the_bucket(self, learner, with_job):
        body = learner.get(playlist_url(with_job.upload_token, "master.m3u8")).content.decode()

        paths = [urlsplit(child).path for child in lines_of(body)]
        assert paths == [
            f"/api/learn/media/{with_job.upload_token}/hls/{name}/index.m3u8" for name in ("360p", "720p", "1080p")
        ]
        assert with_job.hls_prefix not in body

    def test_following_the_master_to_a_variant_finds_its_segments(self, learner, with_job):
        master = learner.get(playlist_url(with_job.upload_token, "master.m3u8")).content.decode()
        variant_url = next(url for url in lines_of(master) if "720p" in url)

        response = learner.get(variant_url.removeprefix(API.rstrip("/")))

        assert response.status_code == 200
        for segment in lines_of(response.content.decode()):
            assert segment.startswith(f"https://{DISTRIBUTION}/{with_job.hls_prefix}/720p/segment_")

    def test_the_policy_still_covers_the_whole_video_rather_than_one_run(self, learner, with_job):
        body = learner.get(playlist_url(with_job.upload_token, "720p/index.m3u8")).content.decode()

        policy = policy_in(lines_of(body)[0])
        assert f"/{media_processing.hls_prefix_for(with_job)}/*" in policy
        assert with_job.hls_prefix in with_job.hls_master_key


class TestAPassCannotExtendItself:
    def served(self, api, asset, name: str, token: str) -> str:
        response = api.get(f"{playlist_url(asset.upload_token, name)}?{key_auth.PASS_PARAM}={token}")

        assert response.status_code == 200
        return response.content.decode()

    def expiry_of(self, segment: str) -> int:
        statement = json.loads(policy_in(segment))["Statement"][0]
        return int(statement["Condition"]["DateLessThan"]["AWS:EpochTime"])

    def test_the_playlists_it_fetches_carry_the_very_same_pass(self, api, streaming, student):
        token = a_pass(student(), streaming, lasting=timedelta(minutes=1))

        body = self.served(api, streaming, "master.m3u8", token)

        for child in lines_of(body):
            assert auth_of(child)[key_auth.PASS_PARAM] == [token]

    def test_the_key_url_it_is_given_carries_the_very_same_pass(self, api, streaming, student):
        token = a_pass(student(), streaming, lasting=timedelta(minutes=1))

        body = self.served(api, streaming, "720p/index.m3u8", token)

        assert auth_of(uris_in_tags(body)[0])[key_auth.PASS_PARAM] == [token]

    def test_the_segments_it_reaches_stop_working_when_the_pass_does(self, api, streaming, student):
        deadline = timezone.now() + timedelta(minutes=1)
        token = key_auth.issue(learner=student(), asset=streaming, expires_at=deadline)

        body = self.served(api, streaming, "720p/index.m3u8", token)

        assert self.expiry_of(lines_of(body)[0]) == int(deadline.timestamp())

    def test_a_bearer_token_is_still_answered_with_a_full_window(self, learner, streaming, settings):
        body = learner.get(playlist_url(streaming.upload_token, "720p/index.m3u8")).content.decode()

        granted = self.expiry_of(lines_of(body)[0]) - int(timezone.now().timestamp())
        assert granted > settings.CLOUDFRONT_SIGNED_TTL_SECONDS - 60


class TestTheRewriterItself:
    def resolve(self, uri: str, tag: str) -> str:
        return f"https://cdn.test/{uri}?Policy=p" if not tag else "https://api.test/key?pass=x"

    def test_comments_tags_and_blank_lines_come_through_unchanged(self):
        playlist = "#EXTM3U\n#EXT-X-VERSION:3\n\n#EXTINF:4.000000,\nsegment_00000.ts\n#EXT-X-ENDLIST\n"

        rewritten = hls.rewrite(playlist, resolve=self.resolve)

        assert rewritten.splitlines()[:4] == ["#EXTM3U", "#EXT-X-VERSION:3", "", "#EXTINF:4.000000,"]
        assert rewritten.splitlines()[-1] == "#EXT-X-ENDLIST"

    def test_a_tag_keeps_its_other_attributes_around_the_rewritten_uri(self):
        playlist = '#EXT-X-KEY:METHOD=AES-128,URI="https://old/key",IV=0xdeadbeef\n'

        rewritten = hls.rewrite(playlist, resolve=self.resolve)

        assert rewritten == '#EXT-X-KEY:METHOD=AES-128,URI="https://api.test/key?pass=x",IV=0xdeadbeef\n'

    def test_an_initialisation_segment_is_rewritten_like_any_other_resource(self):
        playlist = '#EXT-X-MAP:URI="init.mp4"\n'

        rewritten = hls.rewrite(playlist, resolve=lambda uri, tag: f"https://cdn.test/{uri}?Policy=p")

        assert rewritten == '#EXT-X-MAP:URI="https://cdn.test/init.mp4?Policy=p"\n'

    def test_windows_line_endings_do_not_leak_into_a_url(self):
        rewritten = hls.rewrite("#EXTM3U\r\nsegment_00000.ts\r\n", resolve=self.resolve)

        assert rewritten == "#EXTM3U\nhttps://cdn.test/segment_00000.ts?Policy=p\n"

    @pytest.mark.parametrize(
        "uri", ["../secret.ts", "/absolute.ts", "a/../../b.ts", "segment.ts?x=1", "https://elsewhere.test/a.ts", ""]
    )
    def test_a_uri_that_is_not_a_plain_relative_path_is_refused(self, uri):
        with pytest.raises(hls.PlaylistError):
            hls.key_under(directory="learning/video-hls/abc/720p", uri=uri)

    @pytest.mark.parametrize("uri", ["segment_00000.ts", "index.m3u8", "nested/segment_00000.ts"])
    def test_a_plain_relative_path_resolves_under_the_folder(self, uri):
        key = hls.key_under(directory="learning/video-hls/abc/720p", uri=uri)

        assert key == f"learning/video-hls/abc/720p/{uri}"

    def test_an_empty_folder_is_refused_rather_than_signing_the_whole_bucket(self):
        with pytest.raises(hls.PlaylistError):
            hls.key_under(directory="", uri="segment_00000.ts")
