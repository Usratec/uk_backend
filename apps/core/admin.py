from django.contrib import admin
from django.db.models import QuerySet
from django.http import HttpRequest
from django.utils.safestring import SafeString

from apps.core.models import AppPlatform, AppVersion, AuditEvent
from apps.staff.admin import ReadOnlyAdminMixin, placeholder


@admin.register(AppVersion)
class AppVersionAdmin(admin.ModelAdmin):
    list_display = ["platform_name", "min_version", "latest_version", "updated_at"]
    list_display_links = ["platform_name"]
    readonly_fields = ["created_at", "updated_at"]
    fields = ["platform", "min_version", "latest_version", "created_at", "updated_at"]

    def get_readonly_fields(self, request: HttpRequest, obj: AppVersion | None = None) -> list[str]:
        if obj is None:
            return self.readonly_fields
        return [*self.readonly_fields, "platform"]

    @admin.display(description="Platform", ordering="platform")
    def platform_name(self, version: AppVersion) -> str:
        return version.get_platform_display()

    def has_add_permission(self, request: HttpRequest) -> bool:
        if not super().has_add_permission(request):
            return False
        return AppVersion.objects.count() < len(AppPlatform.values)

    def delete_queryset(self, request: HttpRequest, queryset: QuerySet) -> None:
        for version in queryset:
            version.delete()


@admin.register(AuditEvent)
class AuditEventAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    """The audit trail. Read-only by definition: an editable audit trail records nothing."""

    list_display = ["created_at", "actor_email", "action", "target_label", "summary"]
    list_filter = ["action", "created_at"]
    search_fields = ["actor_email", "action", "target_label", "target_id", "reason"]
    date_hierarchy = "created_at"
    fields = [
        "created_at",
        "actor",
        "actor_email",
        "action",
        "target_type",
        "target_id",
        "target_label",
        "changes",
        "reason",
    ]

    @admin.display(description="Changes")
    def summary(self, event: AuditEvent) -> str | SafeString:
        if not event.changes:
            return placeholder()
        return ", ".join(
            f"{field}: {change.get('from') or '—'} → {change.get('to') or '—'}"
            for field, change in event.changes.items()
        )
