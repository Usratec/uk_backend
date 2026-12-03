from datetime import timedelta
from decimal import Decimal
from io import BytesIO

import pytest
from django.contrib.auth.models import Group
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts import cabinet_services
from apps.accounts.models import AuthMethod, ConfidenceLevel, SecurityToken, TokenPurpose, User
from apps.billing.models import Order, OrderStatus
from apps.catalog.models import Package, ProductLine
from apps.core.models import AuditEvent
from apps.crm.models import Candidate
from apps.entitlements.models import Subscription
from apps.learning.models import (
    Chapter,
    LessonProgress,
    Question,
    QuestionAttempt,
    QuestionType,
    SavedQuestion,
    Subchapter,
)
from apps.notifications.models import Notification, NotificationKind, PushSubscription

from .conftest import PASSWORD

pytestmark = pytest.mark.django_db

DELETE_URL = reverse("cabinet-account-delete")
PROFILE_URL = reverse("cabinet-profile")
LOGIN_URL = reverse("auth-login")
REGISTER_URL = reverse("auth-register")


def filled_in(user: User) -> User:
    user.last_name = "Student"
    user.phone = "07700 900123"
    user.postcode = "SW1A 1AA"
    user.theory_test_date = timezone.localdate() + timedelta(days=30)
    user.confidence_level = ConfidenceLevel.CONFIDENT
    user.marketing_email_opt_in = True
    user.marketing_email_opt_in_at = timezone.now()
    user.email_verified = True
    user.google_id = "google-sub-999"
    user.save()
    return user


def make_package() -> Package:
    return Package.objects.create(
        name="30 day access",
        slug="30-day-access",
        product_line=ProductLine.COURSE,
        price=Decimal("29.99"),
        duration_days=30,
        is_active=True,
    )


def make_paid_order(user: User, package: Package) -> Order:
    return Order.objects.create(
        user=user,
        package=package,
        email=user.email,
        first_name=user.first_name,
        status=OrderStatus.PAID,
        original_price=package.price,
        final_price=package.price,
        transaction_id=f"pi_{user.pk}",
        paid_at=timezone.now(),
    )


def make_subscription(user: User, package: Package, order: Order) -> Subscription:
    now = timezone.now()
    return Subscription.objects.create(
        user=user,
        order=order,
        package=package,
        starts_at=now,
        package_expires_at=now + timedelta(days=30),
        account_expires_at=now + timedelta(days=45),
    )


def make_learning_data(user: User) -> None:
    chapter = Chapter.objects.create(slug="road-signs", title="Road signs", order=1)
    subchapter = Subchapter.objects.create(
        chapter=chapter, slug="warning-signs", title="Warning signs", minutes=5, order=1
    )
    question = Question.objects.create(
        chapter=chapter, key="distraction", question_type=QuestionType.SINGLE, prompt="What distracts you?"
    )
    QuestionAttempt.objects.create(student=user, question=question, was_correct=True)
    LessonProgress.objects.create(student=user, subchapter=subchapter)
    SavedQuestion.objects.create(student=user, question=question)


def make_notification_data(user: User) -> None:
    Notification.objects.create(
        user=user,
        kind=NotificationKind.choices[0][0],
        title="Your access is ending",
        text="Three days left.",
    )
    PushSubscription.objects.create(
        user=user,
        endpoint=f"https://push.example.com/{user.pk}",
        p256dh="a-public-key",
        auth="an-auth-secret",
    )


def delete_account(api, current_password=PASSWORD, confirm=True):
    body: dict = {"confirm": confirm}
    if current_password is not None:
        body["current_password"] = current_password
    return api.post(DELETE_URL, body, format="json")


class TestEndpoint:
    def test_an_anonymous_request_is_refused(self, api):
        assert api.post(DELETE_URL, {"confirm": True}, format="json").status_code == 401

    def test_a_learner_deletes_their_own_account(self, authenticated_api, user):
        response = delete_account(authenticated_api)

        assert response.status_code == 200
        assert response.json() == {"detail": "Your account has been deleted."}

        user.refresh_from_db()
        assert user.is_deleted
        assert not user.is_active

    def test_the_wrong_password_deletes_nothing(self, authenticated_api, user):
        response = delete_account(authenticated_api, current_password="Wrongword42")

        assert response.status_code == 400
        assert response.json()["detail"] == "Current password is incorrect."

        user.refresh_from_db()
        assert not user.is_deleted
        assert user.is_active

    def test_a_missing_password_deletes_nothing(self, authenticated_api, user):
        response = delete_account(authenticated_api, current_password=None)

        assert response.status_code == 400

        user.refresh_from_db()
        assert not user.is_deleted

    def test_the_request_must_be_confirmed(self, authenticated_api, user):
        response = delete_account(authenticated_api, confirm=False)

        assert response.status_code == 400
        assert "confirm" in response.json()

        user.refresh_from_db()
        assert not user.is_deleted

    def test_a_google_only_account_needs_no_password(self, api, google_user):
        api.force_authenticate(user=google_user)

        assert delete_account(api, current_password=None).status_code == 200

        google_user.refresh_from_db()
        assert google_user.is_deleted

    def test_a_staff_account_cannot_be_deleted_from_the_app(self, api, user):
        user.is_staff = True
        user.save(update_fields=["is_staff"])
        api.force_authenticate(user=user)

        response = delete_account(api)

        assert response.status_code == 403
        user.refresh_from_db()
        assert not user.is_deleted

    def test_deleting_twice_answers_409(self, api, user):
        api.force_authenticate(user=user)
        cabinet_services.delete_account(user)

        response = delete_account(api)

        assert response.status_code == 409

    def test_the_endpoint_is_throttled(self, api, user):
        api.force_authenticate(user=user)
        for _ in range(5):
            delete_account(api, current_password="Wrongword42")

        assert delete_account(api, current_password="Wrongword42").status_code == 429


class TestPersonalData:
    def test_every_identifying_field_is_cleared(self, user):
        filled_in(user)

        cabinet_services.delete_account(user)
        user.refresh_from_db()

        assert user.email.endswith("@deleted.invalid")
        assert user.email != "student@example.com"
        assert user.first_name == "Deleted"
        assert user.last_name == ""
        assert user.phone == ""
        assert user.postcode == ""
        assert user.theory_test_date is None
        assert user.confidence_level == ""
        assert user.marketing_email_opt_in is False
        assert user.marketing_email_opt_in_at is None
        assert user.google_id is None
        assert user.email_verified is False
        assert user.last_login is None
        assert not user.has_usable_password()

    def test_the_address_is_freed_for_a_new_account(self, api, user):
        cabinet_services.delete_account(user)

        response = api.post(
            REGISTER_URL,
            {
                "email": "student@example.com",
                "first_name": "Sam",
                "password": PASSWORD,
                "confirm_password": PASSWORD,
            },
            format="json",
        )

        assert response.status_code == 201
        assert User.objects.filter(email="student@example.com", deleted_at__isnull=True).count() == 1

    def test_two_deleted_accounts_do_not_collide(self, user, google_user):
        cabinet_services.delete_account(user)
        cabinet_services.delete_account(google_user)

        user.refresh_from_db()
        google_user.refresh_from_db()
        assert user.email != google_user.email

    def test_study_progress_and_notifications_are_erased(self, user):
        make_learning_data(user)
        make_notification_data(user)
        SecurityToken.objects.issue(TokenPurpose.PASSWORD_RESET, user, timedelta(hours=1))

        cabinet_services.delete_account(user)

        assert not QuestionAttempt.objects.filter(student=user).exists()
        assert not LessonProgress.objects.filter(student=user).exists()
        assert not SavedQuestion.objects.filter(student=user).exists()
        assert not Notification.objects.filter(user=user).exists()
        assert not PushSubscription.objects.filter(user=user).exists()
        assert not SecurityToken.objects.filter(user=user).exists()

    def test_every_erased_relation_exists_on_the_model(self, user):
        for relation in cabinet_services.ERASED_RELATIONS:
            assert hasattr(user, relation), relation

    def test_group_membership_is_dropped(self, user):
        user.groups.add(Group.objects.create(name="Some group"))

        cabinet_services.delete_account(user)

        assert not user.groups.exists()

    def test_the_profile_photo_file_is_deleted(self, user):
        from PIL import Image

        buffer = BytesIO()
        Image.new("RGB", (2, 2), "red").save(buffer, format="PNG")
        user.photo.save("face.png", SimpleUploadedFile("face.png", buffer.getvalue(), content_type="image/png"))
        stored = user.photo.name
        storage = user.photo.storage

        cabinet_services.delete_account(user)

        user.refresh_from_db()
        assert user.photo.name in ("", None)
        assert not storage.exists(stored)


class TestRetainedRecords:
    def test_purchases_survive_without_personal_details(self, user):
        package = make_package()
        order = make_paid_order(user, package)
        subscription = make_subscription(user, package, order)

        cabinet_services.delete_account(user)

        order.refresh_from_db()
        subscription.refresh_from_db()
        assert order.status == OrderStatus.PAID
        assert order.final_price == package.price
        assert subscription.user_id == user.pk

    def test_the_deletion_is_audited_without_the_old_address(self, user):
        cabinet_services.delete_account(user, reason="Asked in the app")
        user.refresh_from_db()

        event = AuditEvent.objects.get(action="accounts.user.deleted")
        assert event.actor_id == user.pk
        assert event.reason == "Asked in the app"
        assert "student@example.com" not in event.actor_email
        assert "student@example.com" not in event.target_label


class TestSessions:
    def test_refresh_tokens_stop_working(self, api, user):
        refresh = str(RefreshToken.for_user(user))

        cabinet_services.delete_account(user)

        response = api.post(reverse("auth-token-refresh"), {"refresh": refresh}, format="json")
        assert response.status_code == 401

    def test_an_access_token_stops_working(self, api, user):
        signed_in = api.post(LOGIN_URL, {"email": user.email, "password": PASSWORD}, format="json")
        access = signed_in.json()["access"]

        cabinet_services.delete_account(user)

        api.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        assert api.get(PROFILE_URL).status_code == 401

    def test_the_account_cannot_sign_in_again(self, api, user):
        cabinet_services.delete_account(user)

        response = api.post(LOGIN_URL, {"email": "student@example.com", "password": PASSWORD}, format="json")
        assert response.status_code == 401


class TestNotice:
    def test_the_old_address_is_told(self, user):
        cabinet_services.delete_account(user)

        assert len(mail.outbox) == 1
        message = mail.outbox[0]
        assert message.to == ["student@example.com"]
        assert message.subject == "Your 1Theory account has been deleted"

    def test_a_mail_failure_does_not_undo_the_deletion(self, user, monkeypatch):
        def explode(*args, **kwargs):
            raise RuntimeError("mail is down")

        monkeypatch.setattr(cabinet_services.emails, "send_account_deleted", explode)

        cabinet_services.delete_account(user)

        user.refresh_from_db()
        assert user.is_deleted


class TestBackOffice:
    def test_a_deleted_account_leaves_the_candidate_list(self, user):
        assert Candidate.objects.filter(pk=user.pk).exists()

        cabinet_services.delete_account(user)

        assert not Candidate.objects.filter(pk=user.pk).exists()


class TestAuthMethodUnchanged:
    def test_the_sign_in_method_is_kept_as_history(self, google_user):
        cabinet_services.delete_account(google_user)

        google_user.refresh_from_db()
        assert google_user.auth_method == AuthMethod.GOOGLE
