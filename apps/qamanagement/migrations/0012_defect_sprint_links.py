"""
Une anomalie appartient à un ou plusieurs sprints : son sprint de détection et les sprints contenant
un cas du même ticket Jira (tests de non-régression). Les anomalies existantes sont rattachées ici.
"""
import re
import uuid
from collections import defaultdict

import django.db.models.deletion
from django.db import migrations, models

_SEPARATORS = re.compile(r'[\n\r;,]+')


def _keys(value):
    return {p.strip().upper() for p in _SEPARATORS.split(value or '') if p.strip()}


def backfill_links(apps, schema_editor):
    Defect = apps.get_model('qamanagement', 'Defect')
    Link = apps.get_model('qamanagement', 'DefectSprintLink')
    Case = apps.get_model('core', 'ExtractedUseCase')
    Assignment = apps.get_model('qamanagement', 'UseCaseAssignment')
    cases_by_project = defaultdict(list)
    for case in Case.objects.exclude(project__isnull=True).only('id', 'project_id', 'jira_ticket'):
        cases_by_project[case.project_id].append(case)
    sprints_of = defaultdict(set)
    for case_id, sprint_id in Assignment.objects.filter(sprint__isnull=False).values_list('use_case_id', 'sprint_id'):
        sprints_of[case_id].add(sprint_id)

    links = []
    for defect in Defect.objects.select_related('use_case').prefetch_related('related_use_cases'):
        own = list(defect.related_use_cases.all()) + ([defect.use_case] if defect.use_case_id else [])
        keys = set().union(*(_keys(c.jira_ticket) for c in own)) if own else set()
        wanted = defaultdict(set)
        for case in own:
            for sprint_id in sprints_of[case.id]:
                wanted[sprint_id] |= _keys(case.jira_ticket) & keys
        if keys:
            for case in cases_by_project[defect.project_id]:
                shared = _keys(case.jira_ticket) & keys
                for sprint_id in sprints_of[case.id] if shared else ():
                    wanted[sprint_id] |= shared
        if defect.sprint_id:
            wanted.setdefault(defect.sprint_id, set())
        for sprint_id, shared in wanted.items():
            links.append(Link(defect_id=defect.id, sprint_id=sprint_id,
                              source='detection' if sprint_id == defect.sprint_id else 'jira',
                              jira_keys=', '.join(sorted(shared))[:200]))
    Link.objects.bulk_create(links, batch_size=500)


class Migration(migrations.Migration):

    dependencies = [
        ('qamanagement', '0011_status_per_sprint'),
        ('core', '0010_conversionjob_sprint'),
    ]

    operations = [
        migrations.CreateModel(
            name='DefectSprintLink',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('source', models.CharField(choices=[('detection', 'Sprint de détection'), ('jira', 'Même ticket Jira'), ('manual', 'Rattachement manuel')], default='jira', max_length=10)),
                ('jira_keys', models.CharField(blank=True, default='', help_text='Tickets Jira communs ayant motivé le rattachement', max_length=200)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('defect', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='sprint_links', to='qamanagement.defect')),
                ('sprint', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='defect_links', to='qamanagement.sprint')),
            ],
            options={
                'verbose_name': 'Sprint concerné par une anomalie',
                'verbose_name_plural': 'Sprints concernés par des anomalies',
                'ordering': ['sprint__start_date', 'created_at'],
            },
        ),
        migrations.AddField(
            model_name='defect',
            name='sprints',
            field=models.ManyToManyField(blank=True, related_name='linked_defects', through='qamanagement.DefectSprintLink', to='qamanagement.sprint'),
        ),
        migrations.AddConstraint(
            model_name='defectsprintlink',
            constraint=models.UniqueConstraint(fields=('defect', 'sprint'), name='uniq_defect_sprint_link'),
        ),
        migrations.RunPython(backfill_links, migrations.RunPython.noop),
    ]
