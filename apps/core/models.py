import logging

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models, transaction

logger = logging.getLogger(__name__)
SEMANTIC_VERSION_PATTERN = r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z"

validate_semantic_version = RegexValidator(
    regex=SEMANTIC_VERSION_PATTERN,
    message="Use MAJOR.MINOR.PATCH, for example 1.2.0.",
    code="invalid_version",
)


def version_key(value: str) -> tuple[int, int, int]:
    major, minor, patch = (int(part) for part in value.split("."))
    return major, minor, patch


class TimestampedModel(models.Model):
    """Abstract base adding creation and last-modification timestamps."""

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class PublishStatus(models.TextChoices):
    DRAFT = "draft", "Draft"
    PUBLISHED = "published", "Published"
    ARCHIVED = "archived", "Archived"


class PublishableModel(models.Model):
    """Abstract base for anything students only see once staff say so.

    Saving is not publishing: content stays a draft until somebody with the publish permission
    says otherwise, so a half-written lesson cannot reach students because an editor pressed save.
    Publishing goes through a service that checks the permission, validates the content and
    records who did it.
    """

    status = models.CharField(max_length=10, choices=PublishStatus.choices, default=PublishStatus.DRAFT)
    publish_from = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Leave empty to go live as soon as it is published. Otherwise students see it from this time.",
    )
    published_at = models.DateTimeField(null=True, blank=True, editable=False)
    published_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="+",
    )

    class Meta:
        abstract = True

    @property
    def is_published(self) -> bool:
        """Whether staff have released it. Not the same as students being able to see it."""
        return self.status == PublishStatus.PUBLISHED

    def is_live(self, at=None) -> bool:
        """Whether students can see it now: published, and past its scheduled time."""
        if not self.is_published:
            return False
        if self.publish_from is None:
            return True

        from django.utils import timezone

        return self.publish_from <= (at or timezone.now())


class DeletableModel(models.Model):
    deleted_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When staff deleted it. Deleted content is hidden everywhere but kept, so "
        "students' attempts and results still have the content they were marked against.",
    )

    class Meta:
        abstract = True

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None


class AuditEvent(models.Model):
    """A record of one change a staff member made to somebody else's data.

    Kept even if the staff account or the record it describes is later deleted, because the point
    of an audit trail is to answer questions about the past. That is why the actor's email and the
    target's description are copied in as text rather than only referenced.
    """

    actor = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_events",
    )
    actor_email = models.EmailField(blank=True, help_text="Copied in, so it survives the account.")

    action = models.CharField(max_length=100, help_text="For example crm.candidate.updated")

    target_type = models.ForeignKey("contenttypes.ContentType", on_delete=models.SET_NULL, null=True)
    target_id = models.CharField(max_length=64)
    target_label = models.CharField(max_length=255, blank=True)

    changes = models.JSONField(default=dict, blank=True, help_text='{"field": {"from": …, "to": …}}')
    reason = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["target_type", "target_id"]),
            models.Index(fields=["-created_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.actor_email or 'system'} {self.action} {self.target_label}"


class AppPlatform(models.TextChoices):
    IOS = "ios", "iOS"
    ANDROID = "android", "Android"


DEFAULT_MIN_VERSION = "1.0.0"
DEFAULT_LATEST_VERSION = "1.2.0"

APP_VERSION_CACHE_NAMESPACE = "app_version"
APP_VERSION_CACHE_TTL_SECONDS = 60


class AppVersionNotConfiguredError(Exception):
    """A platform has no version configuration, so there is nothing truthful to report for it."""


def app_version_cache_key(platform: str) -> str:
    return f"{APP_VERSION_CACHE_NAMESPACE}:{platform}"


def _remembered_versions(keys: list[str]) -> dict[str, dict[str, str]]:
    try:
        return cache.get_many(keys)
    except Exception:
        logger.exception("Could not read the cached app version configuration")
        return {}


def _remember_versions(key: str, versions: dict[str, str]) -> None:
    try:
        cache.set(key, versions, APP_VERSION_CACHE_TTL_SECONDS)
    except Exception:
        logger.exception("Could not cache the app version configuration")


def _forget_versions(platform: str) -> None:
    transaction.on_commit(lambda: _forget_versions_now(platform))


def _forget_versions_now(platform: str) -> None:
    try:
        cache.delete(app_version_cache_key(platform))
    except Exception:
        logger.exception("Could not clear the cached app version configuration of %s", platform)


class AppVersion(TimestampedModel):
    platform = models.CharField(
        max_length=10,
        choices=AppPlatform.choices,
        help_text="The mobile platform this configuration applies to.",
    )
    min_version = models.CharField(
        max_length=20,
        default=DEFAULT_MIN_VERSION,
        validators=[validate_semantic_version],
        verbose_name="minimum supported version",
        help_text="MAJOR.MINOR.PATCH. Anything older than this is asked to update.",
    )
    latest_version = models.CharField(
        max_length=20,
        default=DEFAULT_LATEST_VERSION,
        validators=[validate_semantic_version],
        verbose_name="latest available version",
        help_text="MAJOR.MINOR.PATCH. The newest build in the store.",
    )

    class Meta:
        ordering = ["platform"]
        verbose_name = "mobile app version"
        verbose_name_plural = "mobile app versions"
        constraints = [
            models.UniqueConstraint(fields=["platform"], name="core_appversion_one_per_platform"),
            models.CheckConstraint(
                condition=models.Q(min_version__regex=SEMANTIC_VERSION_PATTERN),
                name="core_appversion_min_version_is_semantic",
            ),
            models.CheckConstraint(
                condition=models.Q(latest_version__regex=SEMANTIC_VERSION_PATTERN),
                name="core_appversion_latest_version_is_semantic",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_platform_display()} {self.min_version} – {self.latest_version}"

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)
        _forget_versions(self.platform)

    def delete(self, *args, **kwargs):
        platform = self.platform
        deleted = super().delete(*args, **kwargs)
        _forget_versions(platform)
        return deleted

    def clean(self) -> None:
        super().clean()
        try:
            validate_semantic_version(self.min_version)
            validate_semantic_version(self.latest_version)
        except ValidationError:
            return
        if version_key(self.min_version) > version_key(self.latest_version):
            raise ValidationError(
                {"min_version": "The minimum supported version cannot be newer than the latest available version."}
            )

    @classmethod
    def for_platform(cls, platform: str) -> dict[str, str]:
        return cls._versions([platform])[platform]

    @classmethod
    def current(cls) -> dict[str, dict[str, str]]:
        return cls._versions(list(AppPlatform.values))

    @classmethod
    def _versions(cls, platforms: list[str]) -> dict[str, dict[str, str]]:
        keys = {platform: app_version_cache_key(platform) for platform in platforms}
        remembered = _remembered_versions(list(keys.values()))
        found = {platform: remembered[key] for platform, key in keys.items() if key in remembered}

        unknown = [platform for platform in platforms if platform not in found]
        if unknown:
            stored = {
                row["platform"]: {"min_version": row["min_version"], "latest_version": row["latest_version"]}
                for row in cls.objects.filter(platform__in=unknown).values("platform", "min_version", "latest_version")
            }
            for platform in unknown:
                if platform not in stored:
                    raise AppVersionNotConfiguredError(platform)
                _remember_versions(keys[platform], stored[platform])
                found[platform] = stored[platform]

        return {platform: found[platform] for platform in platforms}
