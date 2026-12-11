import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('learning', '0042_content_deletion_roles'),
    ]

    operations = [
        migrations.AddField(
            model_name='question',
            name='usage',
            field=models.CharField(choices=[('practice', 'Practice'), ('mock', 'Mock tests'), ('both', 'Both')], default='practice', help_text="Where students can meet this question. 'Practice' and 'Both' put it in its chapter's practice section; 'Mock tests' keeps it out of practice. Any of them can be put in an exam by hand. A question with no chapter never appears in practice.", max_length=10),
        ),
        migrations.AlterField(
            model_name='question',
            name='chapter',
            field=models.ForeignKey(blank=True, help_text='The area this question belongs to. Students practise and are scored by it. Leave it empty for a question written for exams alone.', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='questions', to='learning.chapter'),
        ),
    ]
