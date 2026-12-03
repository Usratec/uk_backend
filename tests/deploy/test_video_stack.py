import re
from pathlib import Path

import pytest
from django.conf import settings

STACK = (Path(settings.BASE_DIR) / "infrastructure" / "video" / "stack.yaml").read_text()


def allowed_origin_pattern() -> str:
    _, _, below = STACK.partition("\n  AllowedOrigins:\n")
    assert below, "The video stack no longer declares an AllowedOrigins parameter."

    found = re.search(r"^    AllowedPattern: (?P<pattern>.+)$", below, re.MULTILINE)
    assert found, "The AllowedOrigins parameter no longer constrains what an origin may look like."
    return found.group("pattern")


PATTERN = allowed_origin_pattern()


class TestAllowedOrigins:
    @pytest.mark.parametrize("origin", settings.MOBILE_APP_ORIGINS)
    def test_a_mobile_app_origin_can_be_passed_to_the_stack(self, origin):
        assert re.fullmatch(PATTERN, origin)

    def test_a_browser_origin_can_still_be_passed(self):
        assert re.fullmatch(PATTERN, "https://app.1theory.co.uk")

    @pytest.mark.parametrize("origin", ["*", "https://*.1theory.co.uk", "http://app.1theory.co.uk", "1theory.co.uk"])
    def test_a_wildcard_or_insecure_origin_is_refused(self, origin):
        assert not re.fullmatch(PATTERN, origin)

    def test_the_cdn_answers_the_origins_the_stack_was_given(self):
        assert "AccessControlAllowOrigins:\n            Items:\n              Ref: AllowedOrigins" in STACK

    def test_credentials_stay_allowed_so_a_player_on_the_old_backend_is_not_broken(self):
        assert "AccessControlAllowCredentials: true" in STACK
        assert "AccessControlAllowCredentials: false" not in STACK

    def test_the_origin_is_in_the_cache_key_so_one_app_s_cors_answer_is_not_served_to_another(self):
        assert "HeaderBehavior: whitelist" in STACK
        assert "\n            - Origin\n" in STACK

    def test_the_signature_parameters_are_not_in_the_cache_key(self):
        assert "QueryStringBehavior: none" in STACK

    def test_the_behaviour_uses_the_cache_policy_rather_than_the_legacy_forwarding(self):
        assert "CachePolicyId:" in STACK
        assert "ForwardedValues" not in STACK

    def test_only_a_trusted_signature_reaches_the_video_bucket(self):
        assert "TrustedKeyGroups:" in STACK

    def test_no_cookie_setting_is_handed_to_the_containers_any_more(self):
        assert "CLOUDFRONT_COOKIE_DOMAIN" not in STACK
        assert "CookieDomain" not in STACK
