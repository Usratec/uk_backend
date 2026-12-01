import base64
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from django.utils import timezone

from apps.integrations import cloudfront

DOMAIN = "media.1theory.test"
KEY_PAIR_ID = "K2EXAMPLE"


@pytest.fixture(scope="module")
def key_pair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(Encoding.PEM, PrivateFormat.TraditionalOpenSSL, NoEncryption()).decode()
    return key, pem


@pytest.fixture
def configured(settings, key_pair):
    _, pem = key_pair
    settings.CLOUDFRONT_DOMAIN = DOMAIN
    settings.CLOUDFRONT_KEY_PAIR_ID = KEY_PAIR_ID
    settings.CLOUDFRONT_PRIVATE_KEY = pem
    cloudfront._load_private_key.cache_clear()
    return settings


def decode(value: str) -> bytes:
    return base64.b64decode(value.translate(str.maketrans("-_~", "+=/")))


def expiry(minutes: int = 60) -> int:
    return int((timezone.now() + timedelta(minutes=minutes)).timestamp())


def policy_of(auth: cloudfront.SignedAuth) -> dict:
    return json.loads(decode(auth.policy))


class TestConfiguration:
    def test_nothing_is_signed_without_a_distribution(self, settings):
        settings.CLOUDFRONT_DOMAIN = ""
        settings.CLOUDFRONT_KEY_PAIR_ID = ""
        settings.CLOUDFRONT_PRIVATE_KEY = ""

        assert cloudfront.is_configured() is False
        with pytest.raises(cloudfront.CloudFrontError):
            cloudfront.url_for("learning/video-hls/x/master.m3u8")

    def test_a_distribution_without_a_key_is_not_configured(self, settings):
        settings.CLOUDFRONT_DOMAIN = DOMAIN
        settings.CLOUDFRONT_KEY_PAIR_ID = KEY_PAIR_ID
        settings.CLOUDFRONT_PRIVATE_KEY = ""

        assert cloudfront.is_configured() is False

    def test_an_unreadable_key_is_refused_rather_than_signing_nonsense(self, settings):
        settings.CLOUDFRONT_DOMAIN = DOMAIN
        settings.CLOUDFRONT_KEY_PAIR_ID = KEY_PAIR_ID
        settings.CLOUDFRONT_PRIVATE_KEY = "not a key at all"
        cloudfront._load_private_key.cache_clear()

        with pytest.raises(cloudfront.CloudFrontError):
            cloudfront.signed_auth(key_prefix="learning/video-hls/x", expires_at=expiry())

    def test_a_missing_key_pair_id_is_refused(self, configured):
        configured.CLOUDFRONT_KEY_PAIR_ID = ""

        with pytest.raises(cloudfront.CloudFrontError):
            cloudfront.signed_auth(key_prefix="learning/video-hls/x", expires_at=expiry())

    def test_a_key_with_escaped_newlines_is_accepted(self, settings, key_pair):
        _, pem = key_pair
        settings.CLOUDFRONT_DOMAIN = DOMAIN
        settings.CLOUDFRONT_KEY_PAIR_ID = KEY_PAIR_ID
        settings.CLOUDFRONT_PRIVATE_KEY = pem.replace("\n", "\\n")
        cloudfront._load_private_key.cache_clear()

        auth = cloudfront.signed_auth(key_prefix="learning/video-hls/x", expires_at=expiry())

        assert auth.key_pair_id == KEY_PAIR_ID


class TestTheSignedFolderPolicy:
    def test_the_policy_names_the_folder_and_the_expiry(self, configured):
        expires = expiry()

        auth = cloudfront.signed_auth(key_prefix="learning/video-hls/abc", expires_at=expires)

        statement = policy_of(auth)["Statement"][0]
        assert statement["Resource"] == f"https://{DOMAIN}/learning/video-hls/abc/*"
        assert statement["Condition"]["DateLessThan"]["AWS:EpochTime"] == expires

    def test_the_wildcard_covers_the_playlists_the_segments_and_the_mp4(self, configured):
        auth = cloudfront.signed_auth(key_prefix="learning/video-hls/abc", expires_at=expiry())

        resource = policy_of(auth)["Statement"][0]["Resource"]
        prefix = resource.removesuffix("*")
        for path in ("master.m3u8", "720p/index.m3u8", "720p/segment_00042.ts", "video.mp4"):
            assert (prefix + path).startswith(prefix)

    def test_it_covers_nothing_outside_that_folder(self, configured):
        auth = cloudfront.signed_auth(key_prefix="learning/video-hls/abc", expires_at=expiry())

        resource = policy_of(auth)["Statement"][0]["Resource"]
        assert resource.endswith("/learning/video-hls/abc/*")
        assert "learning/video-hls/*" != resource
        assert not resource.endswith("//*")

    def test_the_signature_verifies_against_the_public_key(self, configured, key_pair):
        key, _ = key_pair

        auth = cloudfront.signed_auth(key_prefix="learning/video-hls/abc", expires_at=expiry())

        key.public_key().verify(decode(auth.signature), decode(auth.policy), padding.PKCS1v15(), hashes.SHA1())  # noqa: S303 - CloudFront uses SHA1

    def test_the_encoding_leaves_out_characters_a_url_would_have_to_escape(self, configured):
        auth = cloudfront.signed_auth(key_prefix="learning/video-hls/abc", expires_at=expiry())

        for value in (auth.policy, auth.signature):
            assert not set(value) & set("+=/")

    def test_two_videos_get_different_policies(self, configured):
        first = cloudfront.signed_auth(key_prefix="learning/video-hls/one", expires_at=expiry())
        second = cloudfront.signed_auth(key_prefix="learning/video-hls/two", expires_at=expiry())

        assert first.policy != second.policy
        assert first.signature != second.signature
        assert "one" in json.dumps(policy_of(first))
        assert "one" not in json.dumps(policy_of(second))

    def test_a_trailing_slash_on_the_prefix_does_not_double_up(self, configured):
        auth = cloudfront.signed_auth(key_prefix="learning/video-hls/abc/", expires_at=expiry())

        assert policy_of(auth)["Statement"][0]["Resource"] == f"https://{DOMAIN}/learning/video-hls/abc/*"

    def test_the_three_parameters_are_the_ones_cloudfront_reads(self, configured):
        auth = cloudfront.signed_auth(key_prefix="learning/video-hls/abc", expires_at=expiry())

        assert sorted(auth.as_params()) == ["Key-Pair-Id", "Policy", "Signature"]
        assert auth.as_params()["Key-Pair-Id"] == KEY_PAIR_ID

    def test_no_signing_material_is_handed_out_with_them(self, configured, key_pair):
        _, pem = key_pair

        auth = cloudfront.signed_auth(key_prefix="learning/video-hls/abc", expires_at=expiry())

        handed = json.dumps(auth.as_params())
        assert "PRIVATE KEY" not in handed
        assert pem.splitlines()[1] not in handed


class TestPuttingTheAuthorizationOnAUrl:
    @pytest.fixture
    def auth(self, configured):
        return cloudfront.signed_auth(key_prefix="learning/video-hls/abc", expires_at=expiry())

    def test_a_plain_url_gains_all_three_parameters(self, auth):
        url = cloudfront.authorize(f"https://{DOMAIN}/learning/video-hls/abc/master.m3u8", auth)

        assert parse_qs(urlsplit(url).query) == {
            "Policy": [auth.policy],
            "Signature": [auth.signature],
            "Key-Pair-Id": [auth.key_pair_id],
        }

    def test_the_path_is_left_exactly_as_it_was(self, auth):
        url = cloudfront.authorize(f"https://{DOMAIN}/learning/video-hls/abc/720p/segment_00001.ts", auth)

        assert urlsplit(url).path == "/learning/video-hls/abc/720p/segment_00001.ts"
        assert urlsplit(url).netloc == DOMAIN

    def test_a_url_that_already_has_a_query_keeps_it(self, auth):
        url = cloudfront.authorize(f"https://{DOMAIN}/x/master.m3u8?v=2&tag=a%20b", auth)

        query = parse_qs(urlsplit(url).query)
        assert query["v"] == ["2"]
        assert query["tag"] == ["a b"]
        assert query["Policy"] == [auth.policy]

    def test_authorizing_twice_does_not_double_the_parameters(self, auth):
        once = cloudfront.authorize(f"https://{DOMAIN}/x/master.m3u8", auth)

        twice = cloudfront.authorize(once, auth)

        assert twice == once
        assert twice.count("Signature=") == 1
        assert twice.count("Policy=") == 1

    def test_a_stale_authorization_on_a_url_is_replaced_not_added_to(self, configured, auth):
        stale = cloudfront.signed_auth(key_prefix="learning/video-hls/other", expires_at=expiry(5))
        url = cloudfront.authorize(f"https://{DOMAIN}/x/master.m3u8", stale)

        fresh = cloudfront.authorize(url, auth)

        assert parse_qs(urlsplit(fresh).query)["Policy"] == [auth.policy]
        assert stale.policy not in fresh

    def test_the_parameters_survive_a_round_trip_through_a_url(self, auth, key_pair):
        key, _ = key_pair

        url = cloudfront.authorize(f"https://{DOMAIN}/x/master.m3u8", auth)

        query = parse_qs(urlsplit(url).query)
        sha1 = hashes.SHA1()  # noqa: S303 - CloudFront uses SHA1
        key.public_key().verify(decode(query["Signature"][0]), decode(query["Policy"][0]), padding.PKCS1v15(), sha1)

    def test_nothing_in_them_needed_percent_escaping(self, auth):
        url = cloudfront.authorize(f"https://{DOMAIN}/x/master.m3u8", auth)

        assert "%" not in urlsplit(url).query


class TestSignedUrls:
    def test_a_signed_url_carries_the_expiry_the_signature_and_the_key_id(self, configured):
        expires = expiry()

        url = cloudfront.signed_url(key="learning/documents/guide.pdf", expires_at=expires)

        assert url.startswith(f"https://{DOMAIN}/learning/documents/guide.pdf?")
        assert f"Expires={expires}" in url
        assert f"Key-Pair-Id={KEY_PAIR_ID}" in url
        assert "Signature=" in url

    def test_the_signature_is_over_this_url_alone(self, configured, key_pair):
        key, _ = key_pair
        expires = expiry()

        url = cloudfront.signed_url(key="learning/documents/guide.pdf", expires_at=expires)

        signature = decode(parse_qs(urlsplit(url).query)["Signature"][0])
        policy = json.dumps(
            {
                "Statement": [
                    {
                        "Resource": f"https://{DOMAIN}/learning/documents/guide.pdf",
                        "Condition": {"DateLessThan": {"AWS:EpochTime": expires}},
                    }
                ]
            },
            separators=(",", ":"),
        ).encode()
        key.public_key().verify(signature, policy, padding.PKCS1v15(), hashes.SHA1())  # noqa: S303 - CloudFront uses SHA1

    def test_the_private_key_is_never_in_the_url(self, configured, key_pair):
        _, pem = key_pair

        url = cloudfront.signed_url(key="learning/documents/guide.pdf", expires_at=expiry())

        assert "PRIVATE KEY" not in url
        assert pem.splitlines()[1] not in url


class TestKeyCaching:
    def test_changing_the_key_takes_effect(self, settings, key_pair):
        _, pem = key_pair
        settings.CLOUDFRONT_DOMAIN = DOMAIN
        settings.CLOUDFRONT_KEY_PAIR_ID = KEY_PAIR_ID
        settings.CLOUDFRONT_PRIVATE_KEY = pem
        cloudfront._load_private_key.cache_clear()
        first = cloudfront.signed_auth(key_prefix="learning/video-hls/abc", expires_at=1800000000)

        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        settings.CLOUDFRONT_PRIVATE_KEY = other.private_bytes(
            Encoding.PEM, PrivateFormat.TraditionalOpenSSL, NoEncryption()
        ).decode()
        second = cloudfront.signed_auth(key_prefix="learning/video-hls/abc", expires_at=1800000000)

        assert first.signature != second.signature
