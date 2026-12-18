import hashlib
import secrets
from datetime import timedelta
from uuid import uuid4

from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone

from apps.core.fields import SanitizedImageField
from apps.core.models import TimestampedModel

DEFAULT_DAILY_GOAL_MINUTES = 10
MIN_DAILY_GOAL_MINUTES = 5
MAX_DAILY_GOAL_MINUTES = 60


class AuthMethod(models.TextChoices):
    """How the account was created. It is not changed when a Google account is linked later."""

    EMAIL = "email", "Email + password"
    GOOGLE = "google", "Google sign-in"
    APPLE = "apple", "Apple sign-in"


class ConfidenceLevel(models.TextChoices):
    NOT_CONFIDENT = "not_confident", "Not confident"
    SOMEWHAT_CONFIDENT = "somewhat_confident", "Somewhat confident"
    CONFIDENT = "confident", "Confident"
    VERY_CONFIDENT = "very_confident", "Very confident"


UK_POSTCODE = RegexValidator(
    regex=r"^[A-Za-z]{1,2}\d[A-Za-z\d]?\s*\d[A-Za-z]{2}$",
    message="Enter a valid UK postcode, for example SW1A 1AA.",
)


def normalise_postcode(value: str) -> str:
    compact = value.replace(" ", "").upper()
    if len(compact) < 5:
        return compact
    return f"{compact[:-3]} {compact[-3:]}"


def profile_photo_path(instance: "User", filename: str) -> str:
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else "jpg"
    return f"profile-photos/{instance.pk}/{secrets.token_hex(8)}.{extension}"


class UserManager(BaseUserManager["User"]):
    """Creates users identified by email instead of a username."""

    def create_user(self, email: str, password: str | None = None, **extra_fields):
        if not email:
            raise ValueError("Email is required.")
        user = self.model(email=self.normalize_email(email), **extra_fields)
        if password:
            user.set_password(password)
        else:
            # Accounts created by Google sign-in or by a purchase have no password of their own.
            # They can get one through the password reset flow.
            user.set_unusable_password()
        user.save(using=self._db)
        return user

    def create_superuser(self, email: str, password: str | None = None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        return self.create_user(email, password, **extra_fields)

    def normalize_email(self, email: str) -> str:  # type: ignore[override]
        """Lowercase the whole address.

        Django's version lowercases only the domain, which would let "A@b.com" and "a@b.com"
        become two accounts. Emails identify customers here (purchases are matched to accounts
        by email), so they are stored lowercased and compared case-insensitively.
        """
        return super().normalize_email(email).lower()

    def get_by_natural_key(self, email: str | None):
        if email is None:
            raise self.model.DoesNotExist
        return self.get(email=email.lower())


class User(AbstractBaseUser, PermissionsMixin, TimestampedModel):
    """A customer, student or staff member. There is deliberately no separate customer model."""

    email = models.EmailField(unique=True)
    first_name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150, blank=True)
    phone = models.CharField(max_length=20, blank=True)
    postcode = models.CharField(
        max_length=10,
        blank=True,
        validators=[UK_POSTCODE],
        help_text="UK postcode, stored uppercased as SW1A 1AA.",
    )
    theory_test_date = models.DateField(
        null=True,
        blank=True,
        help_text="The date the learner has booked, if they have booked one.",
    )
    confidence_level = models.CharField(
        max_length=20,
        choices=ConfidenceLevel.choices,
        blank=True,
        help_text="How ready the learner says they feel. Empty means they have not said.",
    )
    daily_goal_minutes = models.PositiveSmallIntegerField(
        default=DEFAULT_DAILY_GOAL_MINUTES,
        validators=[MinValueValidator(MIN_DAILY_GOAL_MINUTES), MaxValueValidator(MAX_DAILY_GOAL_MINUTES)],
        verbose_name="daily goal (minutes)",
        help_text=(
            f"Minutes a day the learner aims to study, {MIN_DAILY_GOAL_MINUTES}–{MAX_DAILY_GOAL_MINUTES}. "
            f"The app offers 5, 10, 15 and 20; the default is {DEFAULT_DAILY_GOAL_MINUTES}."
        ),
    )
    marketing_email_opt_in = models.BooleanField(
        default=False,
        help_text="Only true if the learner ticked the box themselves. Signing up is not consent.",
    )
    marketing_email_opt_in_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the learner last changed that choice. Kept as the record of consent.",
    )
    photo = SanitizedImageField(
        upload_to=profile_photo_path,
        blank=True,
        verbose_name="profile photo",
        help_text="JPG, PNG or WebP, up to 10 MB.",
    )

    auth_method = models.CharField(max_length=10, choices=AuthMethod.choices, default=AuthMethod.EMAIL)
    google_id = models.CharField("Google account id", max_length=255, unique=True, null=True, blank=True)
    apple_id = models.CharField("Apple account id", max_length=255, unique=True, null=True, blank=True)

    email_verified = models.BooleanField(default=False)

    # When the account itself stops working, as opposed to when learning access ends. Set from the
    # subscription on purchase and used by the scheduled job that deactivates expired accounts.
    account_expires_at = models.DateTimeField(null=True, blank=True)

    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    date_joined = models.DateTimeField(default=timezone.now)

    deleted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Set when the learner deleted their own account. Their details are anonymised, irreversibly.",
    )

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["first_name"]

    objects = UserManager()

    class Meta:
        verbose_name = "User"
        verbose_name_plural = "Users"
        constraints = [
            # Backs up the lowercasing done in code: two addresses differing only in case
            # can never become two accounts.
            models.UniqueConstraint(Lower("email"), name="user_email_unique_case_insensitive"),
        ]

    def __str__(self) -> str:
        return self.email

    def clean(self) -> None:
        super().clean()
        self.postcode = normalise_postcode(self.postcode)

    def get_full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip() or self.email

    def get_short_name(self) -> str:
        return self.first_name or self.email

    @property
    def is_account_active(self) -> bool:
        """Whether the account is still inside its paid lifetime. False when nothing was bought."""
        return self.account_expires_at is not None and self.account_expires_at > timezone.now()

    @property
    def has_google_auth(self) -> bool:
        return self.auth_method == AuthMethod.GOOGLE or bool(self.google_id)

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None


class GuestSession(TimestampedModel):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    token_hash = models.CharField(max_length=64, unique=True, editable=False)
    claimed_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="guest_sessions",
        help_text="The account this session's progress was moved onto. Empty while still a guest.",
    )
    claimed_at = models.DateTimeField(null=True, blank=True, help_text="When the account claimed this session.")
    last_seen_at = models.DateTimeField(
        default=timezone.now,
        help_text="When this session was last used, so stale ones can be cleared out.",
    )
    created_ip = models.CharField(
        max_length=45,
        blank=True,
        default="",
        help_text="Recorded for abuse investigations only. It never decides trial eligibility.",
    )
    email = models.EmailField(
        blank=True,
        default="",
        help_text="The address this guest gave to start a trial, lowercased. Empty until they give one.",
    )
    email_verified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the guest proved they can read this mailbox, by following the emailed link. "
            "Until it is set the address counts for nothing, so a trial cannot be started with it."
        ),
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["claimed_by"]), models.Index(fields=["email"])]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(claimed_by__isnull=True, claimed_at__isnull=True)
                | models.Q(claimed_by__isnull=False, claimed_at__isnull=False),
                name="guest_session_claim_is_dated",
            ),
            models.CheckConstraint(
                condition=~models.Q(email="") | models.Q(email_verified_at__isnull=True),
                name="guest_session_verified_email_is_not_blank",
            ),
        ]

    def __str__(self) -> str:
        owner = self.claimed_by
        return f"Guest {self.pk}" + (f" → {owner.email}" if owner is not None else "")

    @property
    def is_claimed(self) -> bool:
        return self.claimed_by_id is not None

    @property
    def has_verified_email(self) -> bool:
        return bool(self.email) and self.email_verified_at is not None


class TokenPurpose(models.TextChoices):
    EMAIL_VERIFICATION = "email_verification", "Email verification"
    PASSWORD_RESET = "password_reset", "Password reset"
    EMAIL_CHANGE = "email_change", "Email change"
    GUEST_EMAIL_VERIFICATION = "guest_email_verification", "Guest email verification"


class SecurityTokenManager(models.Manager["SecurityToken"]):
    def issue(self, purpose: str, user: "User", valid_for: timedelta, payload: dict | None = None) -> str:
        """Create a token and return the raw value. Only its hash is stored.

        ``payload`` carries anything the link needs when it comes back, such as the new address
        in an email change. Keeping it on the token means an unconfirmed change is not written to
        the account.
        """
        raw_token = secrets.token_urlsafe(48)
        self.create(
            purpose=purpose,
            user=user,
            token_hash=hash_token(raw_token),
            expires_at=timezone.now() + valid_for,
            payload=payload or {},
        )
        return raw_token

    def issue_for_guest(
        self, purpose: str, guest: "GuestSession", valid_for: timedelta, payload: dict | None = None
    ) -> str:
        raw_token = secrets.token_urlsafe(48)
        self.create(
            purpose=purpose,
            guest=guest,
            token_hash=hash_token(raw_token),
            expires_at=timezone.now() + valid_for,
            payload=payload or {},
        )
        return raw_token

    def consume(self, purpose: str, raw_token: str) -> "SecurityToken | None":
        """Return the matching unused, unexpired token and mark it used, or None."""
        now = timezone.now()
        token = self.filter(
            purpose=purpose,
            token_hash=hash_token(raw_token),
            used_at__isnull=True,
            expires_at__gt=now,
        ).first()
        if token is None:
            return None
        token.used_at = now
        token.save(update_fields=["used_at", "updated_at"])
        return token


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode()).hexdigest()


class SecurityToken(TimestampedModel):
    """A single-use link token, for example the one in a password reset email.

    Tokens are stored in the database rather than the cache, so links keep working if the cache
    is cleared, and so expired or used links can be told apart from ones that never existed.
    """

    purpose = models.CharField(max_length=32, choices=TokenPurpose.choices)
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="security_tokens",
        help_text="The account this link belongs to. Empty only on a guest session's link.",
    )
    guest = models.ForeignKey(
        "accounts.GuestSession",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="security_tokens",
        help_text="The guest session this link belongs to, for someone verifying an address before signing up.",
    )
    token_hash = models.CharField(max_length=64, unique=True)
    payload = models.JSONField(default=dict, blank=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    # Set once a link for this row has been sent, or a replacement link has been sent in its place.
    # A redelivered job sees this and stops, which a cleared cache cannot tell from "never sent".
    emailed_at = models.DateTimeField(null=True, blank=True)

    objects = SecurityTokenManager()

    class Meta:
        indexes = [models.Index(fields=["purpose", "token_hash"])]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(user__isnull=False, guest__isnull=True)
                | models.Q(user__isnull=True, guest__isnull=False),
                name="security_token_has_exactly_one_owner",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_purpose_display()} for {self.recipient or 'nobody'}"

    @property
    def recipient(self) -> str:
        owner = self.user or self.guest
        return owner.email if owner is not None else ""
