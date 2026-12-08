import django.db.models.deletion
from django.db import migrations, models
from django.db.models.functions import Lower


class Migration(migrations.Migration):
    dependencies = [
        ("content", "0007_contact_retry_cadence"),
    ]

    operations = [
        migrations.CreateModel(
            name="SitePage",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "slug",
                    models.SlugField(
                        help_text=(
                            "What the site asks for, e.g. about. Lower case, words joined by hyphens. "
                            "Changing it stops the page that asks for the old one from finding its questions, "
                            "so agree a change with the frontend first."
                        ),
                        max_length=50,
                        unique=True,
                    ),
                ),
                (
                    "name",
                    models.CharField(help_text="What staff see in these lists, e.g. About us.", max_length=60),
                ),
                (
                    "sort_order",
                    models.PositiveSmallIntegerField(default=0, help_text="Lower numbers come first in these lists."),
                ),
            ],
            options={
                "verbose_name": "site page",
                "verbose_name_plural": "site pages",
                "ordering": ["sort_order", "name"],
            },
        ),
        migrations.AddConstraint(
            model_name="sitepage",
            constraint=models.UniqueConstraint(Lower("slug"), name="content_site_page_slug_unique"),
        ),
        migrations.AddField(
            model_name="faq",
            name="page",
            field=models.ForeignKey(
                blank=True,
                help_text=(
                    "Which page of the site shows this question. Each page has its own set and its own order. "
                    "Left empty the question is on no page of its own: it still reaches the site through the "
                    "list of every question, but no page asks for it by name."
                ),
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="faqs",
                to="content.sitepage",
            ),
        ),
        migrations.AddIndex(
            model_name="faq",
            index=models.Index(fields=["page", "sort_order"], name="content_faq_page_order"),
        ),
    ]
