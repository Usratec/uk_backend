import pytest
from django.test import override_settings
from django.urls import reverse
from django.utils import translation

from apps.accounts.models import AuthMethod, User
from apps.accounts.tests.conftest import PASSWORD
from apps.core.errors import ErrorCode

pytestmark = pytest.mark.django_db

REGISTER_URL = reverse("auth-register")
LOGIN_URL = reverse("auth-login")
RESET_URL = reverse("auth-password-reset")
PASSWORD_CHANGE_URL = reverse("cabinet-password-change")
EMAIL_CHANGE_URL = reverse("cabinet-email-change")
REFRESH_URL = reverse("auth-token-refresh")
VERIFY_URL = reverse("auth-email-verify")

OTHER_LANGUAGES = ["ur", "cy", "pl"]

VALID = {
    "email": "new@example.com",
    "first_name": "Nina",
    "password": "Meadowlark21",
    "confirm_password": "Meadowlark21",
}


def register(api, **changes):
    return api.post(REGISTER_URL, {**VALID, **changes}, format="json")


class TestRegistration:
    def test_an_email_already_registered_returns_its_own_code(self, api, user):
        response = register(api, email=user.email)

        assert response.status_code == 409
        assert response.data["code"] == ErrorCode.EMAIL_ALREADY_EXISTS
        assert response.data["detail"] == "An account with this email already exists."

    def test_an_email_registered_through_google_is_told_apart(self, api, google_user):
        response = register(api, email=google_user.email)

        assert response.status_code == 409
        assert response.data["code"] == ErrorCode.EMAIL_REGISTERED_WITH_GOOGLE

    def test_a_password_without_an_uppercase_letter_is_weak(self, api):
        response = register(api, password="meadowlark21", confirm_password="meadowlark21")

        assert response.status_code == 400
        assert response.data["code"] == ErrorCode.WEAK_PASSWORD
        assert response.data["errors"] == {"password": [ErrorCode.WEAK_PASSWORD]}

    def test_a_password_without_a_digit_is_weak(self, api):
        response = register(api, password="Meadowlarking", confirm_password="Meadowlarking")

        assert response.data["code"] == ErrorCode.WEAK_PASSWORD

    def test_a_password_django_itself_rejects_is_weak(self, api):
        response = register(api, password="Password1", confirm_password="Password1")

        assert response.status_code == 400
        assert response.data["code"] == ErrorCode.WEAK_PASSWORD
        assert response.data["errors"] == {"password": [ErrorCode.WEAK_PASSWORD]}

    def test_a_short_password_is_weak_rather_than_merely_too_short(self, api):
        response = register(api, password="Ab1", confirm_password="Ab1")

        assert response.data["code"] == ErrorCode.WEAK_PASSWORD
        assert set(response.data["errors"]) == {"password"}
        assert set(response.data["errors"]["password"]) == {ErrorCode.WEAK_PASSWORD}

    def test_two_passwords_that_differ_are_their_own_scenario(self, api):
        response = register(api, confirm_password="Meadowlark22")

        assert response.status_code == 400
        assert response.data["code"] == ErrorCode.PASSWORD_MISMATCH
        assert response.data["errors"] == {"confirm_password": [ErrorCode.PASSWORD_MISMATCH]}

    def test_a_missing_field_is_reported_per_field(self, api):
        response = api.post(REGISTER_URL, {"email": "new@example.com"}, format="json")

        assert response.status_code == 400
        assert response.data["code"] == ErrorCode.FIELD_REQUIRED
        assert response.data["errors"] == {
            "first_name": [ErrorCode.FIELD_REQUIRED],
            "password": [ErrorCode.FIELD_REQUIRED],
            "confirm_password": [ErrorCode.FIELD_REQUIRED],
        }

    def test_an_address_that_is_not_an_address_is_not_a_weak_password(self, api):
        response = api.post(REGISTER_URL, {**VALID, "email": "not-an-address"}, format="json")

        assert response.data["errors"] == {"email": [ErrorCode.INVALID_VALUE]}
        assert response.data["code"] == ErrorCode.INVALID_VALUE

    def test_several_different_failures_report_the_generic_code_and_keep_the_detail(self, api):
        response = api.post(
            REGISTER_URL,
            {"email": "not-an-address", "first_name": "Nina", "password": "ab", "confirm_password": "ab"},
            format="json",
        )

        assert response.data["code"] == ErrorCode.VALIDATION_ERROR
        assert response.data["errors"]["email"] == [ErrorCode.INVALID_VALUE]
        assert set(response.data["errors"]["password"]) == {ErrorCode.WEAK_PASSWORD}

    def test_the_messages_people_read_are_still_there(self, api):
        response = register(api, password="meadowlark21", confirm_password="meadowlark21")

        assert response.data["password"] == ["Password must contain at least one uppercase letter."]


class TestSigningIn:
    def test_a_wrong_password_returns_invalid_credentials(self, api, user):
        response = api.post(LOGIN_URL, {"email": user.email, "password": "Wrongword9"}, format="json")

        assert response.status_code == 401
        assert response.data["code"] == ErrorCode.INVALID_CREDENTIALS

    def test_an_unknown_address_returns_the_same_code_as_a_wrong_password(self, api):
        response = api.post(LOGIN_URL, {"email": "nobody@example.com", "password": "Wrongword9"}, format="json")

        assert response.status_code == 401
        assert response.data["code"] == ErrorCode.INVALID_CREDENTIALS

    def test_a_google_only_account_gets_its_own_code(self, api, google_user):
        response = api.post(LOGIN_URL, {"email": google_user.email, "password": PASSWORD}, format="json")

        assert response.status_code == 400
        assert response.data["code"] == ErrorCode.GOOGLE_ONLY_ACCOUNT

    def test_a_disabled_account_gets_its_own_code(self, api, user):
        user.is_active = False
        user.save(update_fields=["is_active"])

        response = api.post(LOGIN_URL, {"email": user.email, "password": PASSWORD}, format="json")

        assert response.status_code == 403
        assert response.data["code"] == ErrorCode.ACCOUNT_DISABLED

    def test_too_many_attempts_are_told_apart_from_a_wrong_password(self, api, user):
        for _ in range(6):
            api.post(LOGIN_URL, {"email": user.email, "password": "Wrongword9"}, format="json")

        response = api.post(LOGIN_URL, {"email": user.email, "password": PASSWORD}, format="json")

        assert response.status_code == 429
        assert response.data["code"] == ErrorCode.ACCOUNT_LOCKED


class TestPasswordOperationsOnGoogleOnlyAccounts:
    def test_changing_a_password_is_refused_with_the_google_code(self, api, google_user):
        api.force_authenticate(user=google_user)

        response = api.post(
            PASSWORD_CHANGE_URL,
            {"current_password": PASSWORD, "password": "Meadowlark21", "confirm_password": "Meadowlark21"},
            format="json",
        )

        assert response.status_code == 400
        assert response.data["code"] == ErrorCode.GOOGLE_ONLY_ACCOUNT

    def test_asking_for_a_reset_link_answers_with_the_google_code(self, api, google_user):
        response = api.post(RESET_URL, {"email": google_user.email}, format="json")

        assert response.status_code == 200
        assert response.data["code"] == ErrorCode.GOOGLE_ONLY_ACCOUNT
        assert response.data["google_account"] is True

    def test_a_password_account_is_not_given_the_google_code(self, api, user):
        response = api.post(RESET_URL, {"email": user.email}, format="json")

        assert response.status_code == 200
        assert "code" not in response.data

    def test_the_wrong_current_password_is_its_own_scenario(self, api, user):
        api.force_authenticate(user=user)

        response = api.post(
            PASSWORD_CHANGE_URL,
            {"current_password": "Wrongword9", "password": "Meadowlark21", "confirm_password": "Meadowlark21"},
            format="json",
        )

        assert response.status_code == 400
        assert response.data["code"] == ErrorCode.INCORRECT_PASSWORD

    def test_a_new_password_that_is_weak_is_refused_as_weak(self, api, user):
        api.force_authenticate(user=user)

        response = api.post(
            PASSWORD_CHANGE_URL,
            {"current_password": PASSWORD, "password": "password", "confirm_password": "password"},
            format="json",
        )

        assert response.status_code == 400
        assert response.data["code"] == ErrorCode.WEAK_PASSWORD


class TestTheRestOfTheAccountArea:
    def test_an_address_already_taken_is_a_conflict_with_the_duplicate_code(self, api, user, google_user):
        api.force_authenticate(user=user)

        response = api.post(
            EMAIL_CHANGE_URL, {"new_email": google_user.email, "current_password": PASSWORD}, format="json"
        )

        assert response.status_code == 409
        assert response.data["code"] == ErrorCode.EMAIL_ALREADY_EXISTS

    def test_your_own_address_is_told_apart_from_someone_elses(self, api, user):
        api.force_authenticate(user=user)

        response = api.post(EMAIL_CHANGE_URL, {"new_email": user.email, "current_password": PASSWORD}, format="json")

        assert response.status_code == 400
        assert response.data["code"] == ErrorCode.EMAIL_UNCHANGED

    def test_a_missing_refresh_token_and_a_bad_one_are_different_codes(self, api):
        missing = api.post(REFRESH_URL, {}, format="json")
        bad = api.post(REFRESH_URL, {"refresh": "nonsense"}, format="json")

        assert missing.data["code"] == ErrorCode.REFRESH_TOKEN_REQUIRED
        assert bad.data["code"] == ErrorCode.INVALID_REFRESH_TOKEN

    def test_a_spent_verification_link_has_its_own_code(self, api):
        response = api.get(VERIFY_URL, {"token": "nonsense"})

        assert response.status_code == 400
        assert response.data["code"] == ErrorCode.INVALID_VERIFICATION_TOKEN

    def test_signing_in_is_required_rather_than_merely_forbidden(self, api):
        response = api.get(reverse("cabinet-profile"))

        assert response.status_code == 401
        assert response.data["code"] == ErrorCode.NOT_AUTHENTICATED


class TestCodesDoNotDependOnTheLanguage:
    @pytest.mark.parametrize("language", OTHER_LANGUAGES)
    def test_a_duplicate_email_keeps_its_code(self, api, user, language):
        with override_settings(LANGUAGE_CODE=language), translation.override(language):
            response = register(api, email=user.email)

        assert response.status_code == 409
        assert response.data["code"] == ErrorCode.EMAIL_ALREADY_EXISTS

    @pytest.mark.parametrize("language", OTHER_LANGUAGES)
    def test_a_weak_password_keeps_its_code(self, api, language):
        with override_settings(LANGUAGE_CODE=language), translation.override(language):
            response = register(api, password="password", confirm_password="password")

        assert response.status_code == 400
        assert response.data["code"] == ErrorCode.WEAK_PASSWORD
        assert response.data["errors"] == {"password": [ErrorCode.WEAK_PASSWORD]}

    @pytest.mark.parametrize("language", OTHER_LANGUAGES)
    def test_a_google_only_account_keeps_its_code(self, api, google_user, language):
        with override_settings(LANGUAGE_CODE=language), translation.override(language):
            response = api.post(LOGIN_URL, {"email": google_user.email, "password": PASSWORD}, format="json")

        assert response.status_code == 400
        assert response.data["code"] == ErrorCode.GOOGLE_ONLY_ACCOUNT

    @pytest.mark.parametrize("language", OTHER_LANGUAGES)
    def test_a_field_level_code_keeps_its_code(self, api, language):
        with override_settings(LANGUAGE_CODE=language), translation.override(language):
            response = api.post(REGISTER_URL, {"email": "new@example.com"}, format="json")

        assert response.data["code"] == ErrorCode.FIELD_REQUIRED

    @pytest.mark.parametrize("language", OTHER_LANGUAGES)
    def test_the_header_the_client_sends_changes_nothing_either(self, api, user, language):
        response = api.post(
            LOGIN_URL,
            {"email": user.email, "password": "Wrongword9"},
            format="json",
            HTTP_ACCEPT_LANGUAGE=language,
        )

        assert response.data["code"] == ErrorCode.INVALID_CREDENTIALS

    def test_every_code_is_plain_ascii_upper_case(self):
        for code in ErrorCode:
            assert code.value.isascii()
            assert code.value == code.value.upper()
            assert code.value == code.name


class TestNothingWasTakenAway:
    def test_a_successful_registration_is_unchanged(self, api):
        response = register(api)

        assert response.status_code == 201
        assert set(response.data) == {"access", "refresh", "message"}

    def test_a_successful_sign_in_is_unchanged(self, api, user):
        response = api.post(LOGIN_URL, {"email": user.email, "password": PASSWORD}, format="json")

        assert response.status_code == 200
        assert set(response.data) == {"access", "refresh"}

    def test_a_validation_error_still_maps_fields_to_their_messages(self, api):
        response = api.post(REGISTER_URL, {"email": "new@example.com"}, format="json")

        assert response.data["first_name"] == ["This field is required."]

    def test_the_link_google_action_still_accompanies_its_conflict(self, api, monkeypatch):
        from apps.accounts import views as auth_views
        from apps.integrations import google_identity

        User.objects.create_user(email="shared@example.com", password=PASSWORD, first_name="Sam")
        identity = google_identity.GoogleIdentity(subject="sub-1", email="shared@example.com", first_name="Sam")
        monkeypatch.setattr(auth_views.google_identity, "verify", lambda token: identity)

        response = api.post(reverse("auth-google"), {"id_token": "token"}, format="json")

        assert response.status_code == 409
        assert response.data["action"] == "link_google"
        assert response.data["code"] == ErrorCode.GOOGLE_LINK_REQUIRED


def test_a_google_account_cannot_be_registered_over(api):
    User.objects.create_user(email="dup@example.com", first_name="D", auth_method=AuthMethod.GOOGLE, google_id="sub-9")
    first = register(api, email="dup@example.com")

    User.objects.create_user(email="dup2@example.com", password=PASSWORD, first_name="D")
    second = register(api, email="dup2@example.com")

    assert first.data["code"] != second.data["code"]
