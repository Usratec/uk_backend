import pytest
from django.conf import settings
from django.urls import reverse

from apps.accounts import guest_services

FAQ_URL = reverse("faq-list")
TRIAL_URL = reverse("learn-trial")
CONTACT_URL = reverse("contact-create")

IOS_ORIGIN = "capacitor://localhost"
ANDROID_ORIGIN = "https://localhost"

MOBILE_ORIGINS = [IOS_ORIGIN, ANDROID_ORIGIN]

CONTACT_PAYLOAD = {
    "name": "Ada Lovelace",
    "email": "ada@example.com",
    "topic": "billing",
    "message": "The app will not play a lesson video.",
}


def preflight(client, origin, method="POST", headers="authorization,content-type"):
    return client.options(
        CONTACT_URL,
        HTTP_ORIGIN=origin,
        HTTP_ACCESS_CONTROL_REQUEST_METHOD=method,
        HTTP_ACCESS_CONTROL_REQUEST_HEADERS=headers,
    )


@pytest.mark.parametrize("origin", MOBILE_ORIGINS)
class TestMobileOrigins:
    def test_the_origin_is_allowed_without_being_configured_in_the_environment(self, client, origin):
        assert origin in settings.CORS_ALLOWED_ORIGINS

    def test_a_preflight_is_answered_before_authentication(self, client, origin):
        response = preflight(client, origin)

        assert response.status_code == 200
        assert response.headers["Access-Control-Allow-Origin"] == origin

    @pytest.mark.parametrize("method", ["GET", "POST", "PATCH", "DELETE"])
    def test_every_method_the_app_uses_is_allowed(self, client, origin, method):
        allowed = preflight(client, origin, method=method).headers["Access-Control-Allow-Methods"]

        assert method in [entry.strip() for entry in allowed.split(",")]

    @pytest.mark.parametrize("header", ["authorization", "content-type", "x-guest-token"])
    def test_the_headers_the_app_sends_are_allowed(self, client, origin, header):
        allowed = preflight(client, origin).headers["Access-Control-Allow-Headers"]

        assert header in [entry.strip().lower() for entry in allowed.split(",")]

    def test_a_guest_trial_request_may_send_its_session_token(self, client, origin):
        response = client.options(
            TRIAL_URL,
            HTTP_ORIGIN=origin,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS=guest_services.HEADER.lower(),
        )

        allowed = [entry.strip().lower() for entry in response.headers["Access-Control-Allow-Headers"].split(",")]
        assert guest_services.HEADER.lower() in allowed

    def test_retry_after_is_exposed_to_the_app(self, client, origin):
        exposed = preflight(client, origin).headers["Access-Control-Expose-Headers"]

        assert "Retry-After" in [entry.strip() for entry in exposed.split(",")]

    def test_credentials_are_allowed_so_the_video_cookies_survive(self, client, origin):
        response = preflight(client, origin)

        assert response.headers["Access-Control-Allow-Credentials"] == "true"

    @pytest.mark.django_db
    def test_a_real_request_carries_the_headers_too(self, client, origin):
        response = client.get(FAQ_URL, HTTP_ORIGIN=origin)

        assert response.status_code == 200
        assert response.headers["Access-Control-Allow-Origin"] == origin
        assert response.headers["Access-Control-Allow-Credentials"] == "true"
        assert "Retry-After" in response.headers["Access-Control-Expose-Headers"]


@pytest.mark.django_db
class TestRetryAfter:
    def test_a_throttled_response_sends_a_retry_after_the_app_can_read(self, client):
        attempts = int(settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]["contact_anon"].split("/")[0]) + 1

        for _ in range(attempts):
            response = client.post(
                CONTACT_URL, CONTACT_PAYLOAD, content_type="application/json", HTTP_ORIGIN=IOS_ORIGIN
            )

        assert response.status_code == 429
        assert "Retry-After" in response.headers
        assert "Retry-After" in response.headers["Access-Control-Expose-Headers"]


@pytest.mark.django_db
class TestGuestTrial:
    def test_the_app_can_carry_a_guest_session_through_a_real_request(self, client):
        started = client.post(
            reverse("learn-trial-email"),
            data={"email": "learner@example.com"},
            HTTP_ORIGIN=IOS_ORIGIN,
        )
        token = started.json()["guestToken"]

        response = client.get(TRIAL_URL, HTTP_ORIGIN=IOS_ORIGIN, HTTP_X_GUEST_TOKEN=token)

        assert response.status_code == 200
        assert response.headers["Access-Control-Allow-Origin"] == IOS_ORIGIN
        assert response.json()["emailVerificationRequired"] is True


class TestOtherOrigins:
    def test_an_unknown_origin_is_still_refused(self, client):
        response = preflight(client, "https://evil.example")

        assert "Access-Control-Allow-Origin" not in response.headers

    def test_a_configured_browser_origin_is_still_allowed(self, client, settings):
        settings.CORS_ALLOWED_ORIGINS = [*settings.CORS_ALLOWED_ORIGINS, "https://app.1theory.co.uk"]

        response = preflight(client, "https://app.1theory.co.uk")

        assert response.headers["Access-Control-Allow-Origin"] == "https://app.1theory.co.uk"
