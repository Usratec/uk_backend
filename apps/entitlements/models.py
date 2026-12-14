from datetime import timedelta

from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone

from apps.catalog.models import Feature, all_features
from apps.core.models import TimestampedModel

TRIAL_DURATION = timedelta(hours=48)


class TrialStatus(models.TextChoices):
    ACTIVE = "active", "Active"
    COMPLETED = "completed", "Completed early"
    EXPIRED = "expired", "Expired"


NOT_STARTED = "not_started"

TRIAL_STATUS_CHOICES = [*TrialStatus.choices, (NOT_STARTED, "Not started")]


class Trial(TimestampedModel):
    user = models.OneToOneField(
        "accounts.User",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="trial",
        help_text="The account that started this trial, if it was started while signed in.",
    )
    guest = models.OneToOneField(
        "accounts.GuestSession",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="trial",
        help_text="The guest session that started this trial, if it was started before signing up.",
    )

    email = models.EmailField(
        blank=True,
        default="",
        help_text=(
            "The verified address this trial was spent against, lowercased. It is what stops a "
            "second trial once the guest token is gone, so it outlives the session that made it. "
            "Empty on trials started before addresses were recorded, which stop nobody."
        ),
    )

    started_at = models.DateTimeField(help_text="When the 48 hours began, by the server's clock.")
    expires_at = models.DateTimeField(help_text="When the 48 hours are up. Set on creation and never moved.")
    completed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When every piece of trial content had been finished, which ends the trial early.",
    )

    class Meta:
        ordering = ["-started_at"]
        indexes = [models.Index(fields=["expires_at"])]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(user__isnull=False, guest__isnull=True)
                | models.Q(user__isnull=True, guest__isnull=False),
                name="trial_has_exactly_one_owner",
            ),
            models.CheckConstraint(
                condition=models.Q(expires_at__gt=models.F("started_at")), name="trial_ends_after_it_starts"
            ),
            models.UniqueConstraint(
                Lower("email"),
                condition=~models.Q(email=""),
                name="trial_email_spent_once",
            ),
        ]

    def __str__(self) -> str:
        owner = self.user
        whose = owner.email if owner is not None else f"guest {self.guest_id}"
        return f"Trial for {whose} ({self.status})"

    @property
    def status(self) -> str:
        if self.completed_at is not None:
            return TrialStatus.COMPLETED
        return TrialStatus.ACTIVE if timezone.now() < self.expires_at else TrialStatus.EXPIRED

    @property
    def is_active(self) -> bool:
        return self.status == TrialStatus.ACTIVE

    @property
    def seconds_remaining(self) -> int:
        if not self.is_active:
            return 0
        return max(0, int((self.expires_at - timezone.now()).total_seconds()))


class RevocationReason(models.TextChoices):
    """Why a period of access was withdrawn before its end date."""

    REFUND = "refund", "Refunded"
    DISPUTE = "dispute", "Payment disputed"


class Subscription(TimestampedModel):
    """A period of access bought by one order.

    Two dates, because they end different things:

    * ``package_expires_at`` — when learning access stops. This is what was paid for.
    * ``account_expires_at`` — when the account itself is closed, later than the first by the
      ``ACCOUNT_LIFETIME_COEFFICIENT`` (1.5 by default). Between the two dates the customer can
      still sign in and see their cabinet, so they can buy again, but cannot study.

    Subscriptions are kept as history: buying again adds a row rather than replacing one, so past
    purchases stay visible. "Current" is worked out by the service layer, never stored.

    ``features`` and ``exam_sittings`` are copied from the package when access is granted, so
    changing a package in the admin afterwards never changes what somebody already bought.
    """

    user = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="subscriptions",
        null=True,
        blank=True,
    )
    # One subscription per order: a payment grants access exactly once, however many times the
    # webhook is delivered.
    order = models.OneToOneField("billing.Order", on_delete=models.PROTECT, related_name="subscription")
    package = models.ForeignKey("catalog.Package", on_delete=models.PROTECT, related_name="subscriptions")

    starts_at = models.DateTimeField(help_text="When this period of access begins.")
    package_expires_at = models.DateTimeField(help_text="When learning access ends.")
    account_expires_at = models.DateTimeField(help_text="When the account is closed.")

    features = ArrayField(
        models.CharField(max_length=20, choices=Feature.choices),
        default=all_features,
        help_text="What this purchase unlocks, as the package stood when it was bought.",
    )
    exam_sittings = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="How many exams this purchase allows. Empty for no limit.",
    )

    expiry_reminder_sent_at = models.DateTimeField(null=True, blank=True)

    revoked_at = models.DateTimeField(null=True, blank=True, help_text="When this access was withdrawn.")
    revoked_reason = models.CharField(max_length=20, choices=RevocationReason.choices, blank=True)

    class Meta:
        ordering = ["-package_expires_at"]
        indexes = [models.Index(fields=["user", "-package_expires_at"])]

    def __str__(self) -> str:
        who = self.user.email if self.user else "unlinked"
        return f"{who} | {self.package.name} | until {self.package_expires_at:%d %b %Y}"

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None

    def grants(self, feature: str) -> bool:
        return feature in self.features

    @property
    def sittings_used(self) -> int:
        """Exams charged to this purchase. Only counted against a limit, but recorded either way."""
        return self.sittings.count()

    @property
    def sittings_left(self) -> int | None:
        """Exams still to sit on this purchase, never negative. None when there is no limit."""
        if self.exam_sittings is None:
            return None
        return max(0, self.exam_sittings - self.sittings_used)

    @property
    def is_active(self) -> bool:
        """Whether learning access is live right now."""
        if self.is_revoked:
            return False
        return self.starts_at <= timezone.now() < self.package_expires_at

    @property
    def status_display(self) -> str:
        if self.is_revoked:
            return self.get_revoked_reason_display() or "Revoked"
        now = timezone.now()
        if now < self.starts_at:
            return "Scheduled"
        return "Active" if now < self.package_expires_at else "Expired"

    @property
    def days_remaining(self) -> int:
        """Whole days of learning access left, never negative."""
        remaining = self.package_expires_at - timezone.now()
        return max(0, remaining.days)
