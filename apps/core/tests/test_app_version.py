import pytest
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse

from apps.core.models import (
    AppPlatform,
    AppVersion,
    AppVersionNotConfiguredError,
    app_version_cache_key,
    version_key,
)
from apps.core.tests.conftest import PASSWORD
from apps.core.views import VERSIONS_UNAVAILABLE

pytestmark = pytest.mark.django_db

URL = reverse("app-version")
CHANGELIST = reverse("admin:core_appversion_changelist")
ADD_URL = reverse("admin:core_appversion_add")

VALID_VERSIONS = ["1.0.0", "1.2.0", "2.10.15", "10.20.100"]
INVALID_VERSIONS = [
    "1.0",
    "1",
    "1.0.0.1",
    "v1.2.0",
    "abc",
    "1.2.x",
    "",
    "1.2.0 ",
    "-1.0.0",
    "1.2.0\n",
    "\n1.2.0",
]


def configure(platform: str, min_version: str, latest_version: str) -> AppVersion:
    version = AppVersion.objects.get(platform=platform)
    version.min_version = min_version
    version.latest_version = latest_version
    version.save()
    return version


def rewrite_behind_the_cache(platform: str, min_version: str, latest_version: str) -> None:
    AppVersion.objects.filter(platform=platform).update(min_version=min_version, latest_version=latest_version)


def expire(platform: str) -> None:
    cache.delete(app_version_cache_key(platform))


@pytest.fixture
def staff_api(client, root):
    client.login(email=root.email, password=PASSWORD)
    return client


class TestEndpoint:
    def test_it_answers_without_authentication(self, api):
        response = api.get(URL)

        assert response.status_code == 200

    def test_it_reports_both_platforms(self, api):
        payload = api.get(URL).json()

        assert set(payload) == {"ios", "android"}

    def test_each_platform_reports_both_versions(self, api):
        payload = api.get(URL).json()

        for platform in ("ios", "android"):
            assert set(payload[platform]) == {"min_version", "latest_version"}

    def test_it_returns_the_seeded_configuration_on_a_fresh_database(self, api):
        payload = api.get(URL).json()

        assert payload == {
            "ios": {"min_version": "1.0.0", "latest_version": "1.2.0"},
            "android": {"min_version": "1.0.0", "latest_version": "1.2.0"},
        }

    def test_an_expired_or_invalid_token_does_not_turn_it_into_a_401(self, api):
        api.credentials(HTTP_AUTHORIZATION="Bearer not.a.real.token")

        response = api.get(URL)

        assert response.status_code == 200
        assert "ios" in response.json()

    def test_it_returns_what_staff_configured(self, api):
        configure(AppPlatform.IOS, "1.4.0", "2.0.0")
        configure(AppPlatform.ANDROID, "1.3.1", "1.9.12")

        payload = api.get(URL).json()

        assert payload["ios"] == {"min_version": "1.4.0", "latest_version": "2.0.0"}
        assert payload["android"] == {"min_version": "1.3.1", "latest_version": "1.9.12"}

    def test_a_platform_whose_row_was_deleted_is_refused_rather_than_guessed(self, api):
        configure(AppPlatform.IOS, "1.4.0", "2.0.0")
        AppVersion.objects.filter(platform=AppPlatform.ANDROID).delete()

        response = api.get(URL)

        assert response.status_code == 503
        assert response.json() == {"detail": VERSIONS_UNAVAILABLE}

    def test_an_empty_table_is_refused_rather_than_guessed(self, api):
        AppVersion.objects.all().delete()

        response = api.get(URL)

        assert response.status_code == 503
        assert response.json() == {"detail": VERSIONS_UNAVAILABLE}

    def test_a_missing_configuration_never_advertises_a_version(self, api):
        AppVersion.objects.filter(platform=AppPlatform.IOS).delete()

        body = api.get(URL).content.decode()

        # Nothing a phone could read as "the build you are running is still supported".
        assert "min_version" not in body
        assert "1.0.0" not in body

    def test_it_reads_a_cold_configuration_in_one_query(self, api, django_assert_num_queries):
        with django_assert_num_queries(1):
            api.get(URL)

    def test_it_is_read_only(self, api):
        assert api.post(URL, {}, format="json").status_code == 405
        assert api.put(URL, {}, format="json").status_code == 405
        assert api.delete(URL).status_code == 405


class TestCaching:
    def test_a_repeated_request_is_answered_without_touching_the_database(self, api, django_assert_num_queries):
        api.get(URL)

        with django_assert_num_queries(0):
            response = api.get(URL)

        assert response.status_code == 200
        assert response.json()["ios"]["min_version"] == "1.0.0"

    def test_a_cached_answer_does_not_go_stale_behind_a_change_staff_made(
        self, api, django_capture_on_commit_callbacks
    ):
        api.get(URL)

        with django_capture_on_commit_callbacks(execute=True):
            configure(AppPlatform.IOS, "1.4.0", "2.0.0")

        assert api.get(URL).json()["ios"] == {"min_version": "1.4.0", "latest_version": "2.0.0"}

    def test_the_old_value_is_not_dropped_before_the_change_is_committed(self, api):
        api.get(URL)

        configure(AppPlatform.IOS, "1.4.0", "2.0.0")

        assert api.get(URL).json()["ios"] == {"min_version": "1.0.0", "latest_version": "1.2.0"}

    def test_each_platform_is_cached_on_its_own_key(self, api):
        api.get(URL)
        rewrite_behind_the_cache(AppPlatform.IOS, "3.0.0", "3.1.0")
        rewrite_behind_the_cache(AppPlatform.ANDROID, "4.0.0", "4.1.0")

        expire(AppPlatform.IOS)
        payload = api.get(URL).json()

        assert payload["ios"] == {"min_version": "3.0.0", "latest_version": "3.1.0"}
        assert payload["android"] == {"min_version": "1.0.0", "latest_version": "1.2.0"}

    def test_only_the_expired_platform_is_read_from_the_database(self, api, django_assert_num_queries):
        api.get(URL)
        expire(AppPlatform.ANDROID)

        with django_assert_num_queries(1):
            api.get(URL)

    def test_an_expired_entry_picks_up_the_current_configuration(self, api):
        api.get(URL)
        rewrite_behind_the_cache(AppPlatform.ANDROID, "2.2.2", "3.3.3")

        expire(AppPlatform.ANDROID)

        assert api.get(URL).json()["android"] == {"min_version": "2.2.2", "latest_version": "3.3.3"}

    def test_deleting_a_row_is_noticed_rather_than_served_from_the_cache(
        self, api, django_capture_on_commit_callbacks
    ):
        assert api.get(URL).status_code == 200

        with django_capture_on_commit_callbacks(execute=True):
            AppVersion.objects.get(platform=AppPlatform.IOS).delete()

        assert api.get(URL).status_code == 503

    def test_a_cached_answer_is_still_public(self, api):
        api.get(URL)
        api.credentials(HTTP_AUTHORIZATION="Bearer not.a.real.token")

        response = api.get(URL)

        assert response.status_code == 200


class TestThrottling:
    def test_one_address_cannot_poll_without_limit(self, api):
        for _ in range(120):
            assert api.get(URL).status_code == 200

        assert api.get(URL).status_code == 429

    def test_an_ordinary_launch_is_not_throttled(self, api):
        assert api.get(URL).status_code == 200


class TestConfigurationLookup:
    def test_a_configured_platform_returns_its_versions(self):
        configure(AppPlatform.IOS, "1.4.0", "2.0.0")

        assert AppVersion.for_platform(AppPlatform.IOS) == {"min_version": "1.4.0", "latest_version": "2.0.0"}

    def test_a_platform_without_a_row_raises(self):
        AppVersion.objects.filter(platform=AppPlatform.ANDROID).delete()

        with pytest.raises(AppVersionNotConfiguredError) as error:
            AppVersion.for_platform(AppPlatform.ANDROID)

        assert error.value.args[0] == AppPlatform.ANDROID

    def test_the_whole_configuration_raises_when_one_platform_is_missing(self):
        AppVersion.objects.filter(platform=AppPlatform.IOS).delete()

        with pytest.raises(AppVersionNotConfiguredError):
            AppVersion.current()

    def test_a_missing_row_is_never_substituted_with_a_default(self):
        AppVersion.objects.all().delete()

        for platform in AppPlatform.values:
            with pytest.raises(AppVersionNotConfiguredError):
                AppVersion.for_platform(platform)


class TestValidation:
    @pytest.mark.parametrize("value", VALID_VERSIONS)
    def test_a_semantic_version_is_accepted(self, value):
        version = configure(AppPlatform.IOS, "1.0.0", value)

        version.refresh_from_db()
        assert version.latest_version == value

    @pytest.mark.parametrize("value", INVALID_VERSIONS)
    def test_a_malformed_min_version_is_refused(self, value):
        with pytest.raises(ValidationError) as error:
            configure(AppPlatform.IOS, value, "99.0.0")

        assert "min_version" in error.value.message_dict

    @pytest.mark.parametrize("value", INVALID_VERSIONS)
    def test_a_malformed_latest_version_is_refused(self, value):
        with pytest.raises(ValidationError) as error:
            configure(AppPlatform.IOS, "1.0.0", value)

        assert "latest_version" in error.value.message_dict

    def test_the_database_refuses_a_malformed_version_written_around_the_model(self):
        with pytest.raises(IntegrityError), transaction.atomic():
            AppVersion.objects.filter(platform=AppPlatform.IOS).update(latest_version="1.2.x")

    def test_a_trailing_newline_is_a_validation_error_not_a_database_error(self):
        with pytest.raises(ValidationError) as error:
            configure(AppPlatform.IOS, "1.0.0", "1.2.0\n")

        assert "latest_version" in error.value.message_dict

    def test_digits_outside_ascii_are_refused(self):
        with pytest.raises(ValidationError) as error:
            configure(AppPlatform.IOS, "1.0.0", "١.٢.٣")

        assert "latest_version" in error.value.message_dict

    def test_a_version_with_no_trailing_newline_is_still_valid(self):
        version = configure(AppPlatform.IOS, "1.0.0", "1.2.0")

        version.refresh_from_db()
        assert version.latest_version == "1.2.0"

    @pytest.mark.parametrize(
        ("left", "right"),
        [("1.10.0", "1.9.0"), ("2.0.0", "1.99.99"), ("1.0.1", "1.0.0"), ("10.0.0", "9.9.9")],
    )
    def test_versions_compare_by_number_not_by_text(self, left, right):
        assert version_key(left) > version_key(right)

    def test_equal_versions_compare_equal(self):
        assert version_key("1.2.0") == version_key("1.2.0")

    def test_a_minimum_newer_than_the_latest_is_refused(self):
        with pytest.raises(ValidationError) as error:
            configure(AppPlatform.IOS, "1.10.0", "1.9.0")

        assert "min_version" in error.value.message_dict

    def test_a_minimum_equal_to_the_latest_is_allowed(self):
        version = configure(AppPlatform.IOS, "2.0.0", "2.0.0")

        assert version.pk is not None

    def test_a_minimum_that_only_looks_newer_as_text_is_allowed(self):
        version = configure(AppPlatform.IOS, "1.9.0", "1.10.0")

        assert version.pk is not None

    def test_a_second_row_for_a_platform_is_refused(self):
        with pytest.raises(ValidationError):
            AppVersion.objects.create(platform=AppPlatform.IOS, min_version="1.0.0", latest_version="1.2.0")

    def test_the_database_refuses_a_duplicate_platform_written_around_the_model(self):
        with pytest.raises(IntegrityError), transaction.atomic():
            AppVersion.objects.bulk_create(
                [AppVersion(platform=AppPlatform.IOS, min_version="1.0.0", latest_version="1.2.0")]
            )


class TestAdmin:
    def test_the_changelist_opens_for_authorised_staff(self, staff_api):
        response = staff_api.get(CHANGELIST)

        assert response.status_code == 200
        assert b"iOS" in response.content

    def test_signed_out_staff_are_sent_to_the_login_page(self, client):
        response = client.get(CHANGELIST)

        assert response.status_code == 302

    def test_staff_can_change_both_versions(self, staff_api):
        version = AppVersion.objects.get(platform=AppPlatform.IOS)

        response = staff_api.post(
            reverse("admin:core_appversion_change", args=[version.pk]),
            {"platform": AppPlatform.IOS, "min_version": "1.5.0", "latest_version": "2.1.3"},
            follow=True,
        )

        assert response.status_code == 200
        version.refresh_from_db()
        assert (version.min_version, version.latest_version) == ("1.5.0", "2.1.3")

    def test_the_form_refuses_a_malformed_version(self, staff_api):
        version = AppVersion.objects.get(platform=AppPlatform.IOS)

        response = staff_api.post(
            reverse("admin:core_appversion_change", args=[version.pk]),
            {"platform": AppPlatform.IOS, "min_version": "1.0.0", "latest_version": "1.2.x"},
        )

        assert response.status_code == 200
        assert b"MAJOR.MINOR.PATCH" in response.content
        version.refresh_from_db()
        assert version.latest_version == "1.2.0"

    def test_the_form_refuses_a_minimum_newer_than_the_latest(self, staff_api):
        version = AppVersion.objects.get(platform=AppPlatform.IOS)

        response = staff_api.post(
            reverse("admin:core_appversion_change", args=[version.pk]),
            {"platform": AppPlatform.IOS, "min_version": "1.10.0", "latest_version": "1.9.0"},
        )

        assert response.status_code == 200
        assert b"cannot be newer than" in response.content
        version.refresh_from_db()
        assert version.min_version == "1.0.0"

    def test_the_form_refuses_a_duplicate_platform(self, staff_api):
        AppVersion.objects.filter(platform=AppPlatform.ANDROID).delete()

        response = staff_api.post(
            ADD_URL,
            {"platform": AppPlatform.IOS, "min_version": "1.0.0", "latest_version": "1.2.0"},
        )

        assert response.status_code == 200
        assert AppVersion.objects.filter(platform=AppPlatform.IOS).count() == 1

    def test_adding_is_closed_once_both_platforms_are_configured(self, staff_api):
        response = staff_api.get(ADD_URL)

        assert response.status_code == 403

    def test_adding_reopens_when_a_platform_is_missing(self, staff_api):
        AppVersion.objects.filter(platform=AppPlatform.ANDROID).delete()

        response = staff_api.get(ADD_URL)

        assert response.status_code == 200

    def test_the_platform_can_be_chosen_when_creating_a_configuration(self, staff_api):
        AppVersion.objects.filter(platform=AppPlatform.ANDROID).delete()

        response = staff_api.get(ADD_URL)

        assert b'name="platform"' in response.content

    def test_a_platform_can_still_be_chosen_on_the_way_in(self, staff_api):
        AppVersion.objects.filter(platform=AppPlatform.ANDROID).delete()

        staff_api.post(ADD_URL, {"platform": AppPlatform.ANDROID, "min_version": "1.1.0", "latest_version": "1.2.0"})

        android = AppVersion.objects.get(platform=AppPlatform.ANDROID)
        assert (android.min_version, android.latest_version) == ("1.1.0", "1.2.0")

    def test_the_platform_cannot_be_edited_on_an_existing_configuration(self, staff_api):
        version = AppVersion.objects.get(platform=AppPlatform.IOS)

        response = staff_api.get(reverse("admin:core_appversion_change", args=[version.pk]))

        assert b'name="platform"' not in response.content

    def test_a_posted_platform_cannot_move_a_configuration_to_another_platform(self, staff_api):
        AppVersion.objects.filter(platform=AppPlatform.ANDROID).delete()
        version = AppVersion.objects.get(platform=AppPlatform.IOS)

        staff_api.post(
            reverse("admin:core_appversion_change", args=[version.pk]),
            {"platform": AppPlatform.ANDROID, "min_version": "1.0.0", "latest_version": "1.2.0"},
            follow=True,
        )

        version.refresh_from_db()
        assert version.platform == AppPlatform.IOS
        assert not AppVersion.objects.filter(platform=AppPlatform.ANDROID).exists()

    def test_a_configuration_cannot_be_deleted_from_the_admin(self, staff_api):
        version = AppVersion.objects.get(platform=AppPlatform.IOS)

        response = staff_api.post(
            reverse("admin:core_appversion_delete", args=[version.pk]),
            {"post": "yes"},
        )

        assert response.status_code == 403
        assert AppVersion.objects.filter(platform=AppPlatform.IOS).exists()

    def test_the_bulk_delete_action_is_not_offered(self, staff_api):
        response = staff_api.post(
            CHANGELIST,
            {
                "action": "delete_selected",
                "_selected_action": [str(pk) for pk in AppVersion.objects.values_list("pk", flat=True)],
                "post": "yes",
            },
            follow=True,
        )

        assert response.status_code == 200
        assert AppVersion.objects.count() == len(AppPlatform.values)

    def test_the_change_form_offers_no_way_to_delete(self, staff_api):
        version = AppVersion.objects.get(platform=AppPlatform.IOS)
        delete_url = reverse("admin:core_appversion_delete", args=[version.pk])

        response = staff_api.get(reverse("admin:core_appversion_change", args=[version.pk]))

        assert delete_url.encode() not in response.content

    def test_the_version_fields_stay_editable_on_an_existing_configuration(self, staff_api):
        version = AppVersion.objects.get(platform=AppPlatform.IOS)

        response = staff_api.get(reverse("admin:core_appversion_change", args=[version.pk]))

        assert b'name="min_version"' in response.content
        assert b'name="latest_version"' in response.content
