"""
Étiquettes de cas par sprint (« Bug » alimente la gestion des anomalies) et origine des anomalies.
Les anomalies existantes importées de Jira ou créées par un import de résultats sont reconnues.
"""
import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


def backfill_origin(apps, schema_editor):
    Defect = apps.get_model('qamanagement', 'Defect')
    Defect.objects.filter(jira_key__isnull=False, reported_by__isnull=True).update(origin='jira')
    Defect.objects.filter(description__startswith='Créée automatiquement lors de l’import des résultats').update(
        origin='test_run')


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0010_conversionjob_sprint'),
        ('qamanagement', '0013_project_folders_documents'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='defect',
            name='origin',
            field=models.CharField(choices=[('manual', 'Signalée manuellement'), ('case_label', 'Étiquette « Bug » sur un cas'), ('test_run', 'Import de résultats automatisés'), ('jira', 'Importée depuis Jira')], default='manual', max_length=12),
        ),
        migrations.CreateModel(
            name='CaseLabel',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('kind', models.CharField(choices=[('bug', 'Bug'), ('evolution', 'Évolution'), ('to_clarify', 'À clarifier')], max_length=12)),
                ('note', models.CharField(blank=True, default='', max_length=500)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('created_by', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='case_labels', to=settings.AUTH_USER_MODEL)),
                ('defect', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='case_labels', to='qamanagement.defect')),
                ('sprint', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='case_labels', to='qamanagement.sprint')),
                ('use_case', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='labels', to='core.extractedusecase')),
            ],
            options={
                'verbose_name': 'Étiquette de cas',
                'verbose_name_plural': 'Étiquettes de cas',
                'ordering': ['created_at'],
                'constraints': [models.UniqueConstraint(fields=('use_case', 'sprint', 'kind'), name='uniq_case_sprint_label')],
            },
        ),
        migrations.RunPython(backfill_origin, migrations.RunPython.noop),
    ]
