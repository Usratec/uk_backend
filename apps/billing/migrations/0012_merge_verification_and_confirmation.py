from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0006_merge_consent_and_verification"),
        ("billing", "0011_ga4_purchase_attempt"),
    ]

    operations = []
