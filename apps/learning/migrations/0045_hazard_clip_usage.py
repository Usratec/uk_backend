from django.conf import settings
from django.db import migrations, models


def keep_existing_clips_in_practice_and_tests(apps, schema_editor):
    HazardClip = apps.get_model("learning", "HazardClip")
    HazardClip.objects.update(usage="both")


class Migration(migrations.Migration):
    dependencies = [
        ("learning", "0044_hazard_clip_explanation"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="hazardclip",
            name="usage",
            field=models.CharField(
                choices=[("practice", "Practice"), ("mock", "Mock tests"), ("both", "Both")],
                default="mock",
                help_text=(
                    "Where students meet this clip. Publishing puts it on the site; this decides "
                    "where it appears. A clip kept for mock tests is never listed in hazard "
                    "perception practice."
                ),
                max_length=10,
                verbose_name="where it is used",
            ),
        ),
        migrations.RunPython(
            keep_existing_clips_in_practice_and_tests,
            migrations.RunPython.noop,
            elidable=False,
        ),
        migrations.AddConstraint(
            model_name="hazardclip",
            constraint=models.CheckConstraint(
                condition=models.Q(("usage__in", ["practice", "mock", "both"])),
                name="hazard_clip_usage_is_known",
            ),
        ),
    ]
