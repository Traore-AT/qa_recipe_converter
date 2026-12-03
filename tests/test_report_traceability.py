"""
Rapports enrichis : couverture des tickets Jira (types de cas), suivi de non-régression des anomalies
et environnements de test — dans les données, les phrases clés, le PDF, l'Excel et l'e-mail de sprint.
"""
import io

import pytest
from django.core import mail
from openpyxl import load_workbook

from apps.core.models import ExtractedUseCase
from apps.qamanagement.analytics import build_report
from apps.qamanagement.models import Defect, ProjectDocument, ProjectFolder, UseCaseAssignment
from apps.qamanagement.notifications import send_sprint_report
from apps.teams.excel_reports import generate_project_workbook
from apps.teams.reports import generate_portfolio_report, generate_project_report
from tests.test_report_narrative import pdf_text, set_status
from tests.test_sprint_separation_jira_import import env  # noqa: F401  (fixture)

pytestmark = pytest.mark.django_db

VARIANTS = [
    ('Connexion', 'Cas nominal : identifiants valides'),
    ('Connexion', "Cas d'échec : mot de passe erroné"),
    ('Connexion', 'Cas limite : mot de passe de 64 caractères'),
]


@pytest.fixture
def scenario(env):
    """
    Sprint 1 (terminé) : anomalie détectée sur QA-5 puis corrigée. Sprint 2 (actif) : les trois variantes
    de QA-5 sont rejouées — le cas limite casse le correctif — et QA-6 n'a qu'un seul cas, validé.
    """
    ExtractedUseCase.objects.filter(pk=env.cases[0].pk).update(jira_ticket='QA-5')
    env.defect = Defect.objects.create(project=env.project, title='Connexion refusée', sprint=env.s1,
                                       use_case=env.cases[0], status='resolved', severity='major')
    env.variants = []
    for title, description in VARIANTS:
        case = ExtractedUseCase.objects.create(project=env.project, use_case_text=title, description=description,
                                               jira_ticket='QA-5')
        UseCaseAssignment.objects.create(use_case=case, sprint=env.s2, assigned_by=env.owner)
        env.variants.append(case)
    ExtractedUseCase.objects.filter(pk=env.cases[2].pk).update(jira_ticket='QA-6')
    for case in env.variants[:2] + [env.cases[2]]:
        set_status(case, 'Passé', env.s2)
    set_status(env.variants[2], 'Échoué', env.s2)
    recette = ProjectFolder.objects.create(project=env.project, name='Recette', created_by=env.owner,
                                           environment_url='https://recette.example.com')
    guides = ProjectFolder.objects.create(project=env.project, parent=recette, name='Guides', created_by=env.owner)
    ProjectDocument.objects.create(folder=guides, file='project_docs/x.pdf', original_name='Guide.pdf', size=10)
    return env


class TestReportData:
    def test_sprint_report_data(self, scenario):
        data = build_report(scenario.project, [scenario.s2])
        coverage = {r['jira_ticket']: r for r in data['jira_coverage']['rows']}
        assert coverage['QA-5']['verdict'] == 'failed' and coverage['QA-6']['verdict'] == 'validated'
        assert coverage['QA-5']['case_types'] == {'Cas nominal': 1, "Cas d'échec": 1, 'Cas limite': 1}
        assert coverage['QA-6']['single_case'] is True and coverage['QA-5']['single_case'] is False
        assert data['jira_coverage']['summary']['tickets'] == 2

        nr = data['non_regression']
        assert nr['summary']['regression'] == 1 and nr['summary']['defects'] == 1
        row = nr['rows'][0]
        assert (row['ticket_number'], row['detection_sprint'], row['sprint_name']) == (
            scenario.defect.ticket_number, 'Sprint 1', 'Sprint 2')
        assert row['passed'] == 2 and len(row['cases']) == 3

        assert data['environments']['rows'] == [
            {'name': 'Recette', 'url': 'https://recette.example.com', 'description': '', 'documents': 1}]
        assert {c['case_type'] for c in data['cases']} >= {'Cas nominal', "Cas d'échec", 'Cas limite'}

    def test_detection_sprint_has_no_non_regression(self, scenario):
        assert build_report(scenario.project, [scenario.s1])['non_regression']['rows'] == []

    def test_defect_rows_show_followed_sprints(self, scenario):
        data = build_report(scenario.project)
        row = next(d for d in data['defects'] if d['ticket_number'] == scenario.defect.ticket_number)
        assert row['linked_sprints'] == ['Sprint 2'] and row['jira_tickets'] == ['QA-5']


class TestNarrative:
    def test_regression_drives_points_recommendations_and_conclusion(self, scenario):
        n = build_report(scenario.project, [scenario.s2])['narrative']
        points = ' '.join(n['key_points'])
        assert '2 tickets Jira couverts' in points and 'Non-régression' in points
        assert '1 régression constatée' in points
        recos = ' '.join(n['recommendations'])
        assert f'Rouvrir et analyser {scenario.defect.ticket_number}' in recos
        assert 'QA-6' in recos and "cas d'échec et les cas limites" in recos
        assert any('mise en défaut' in line for line in n['conclusion'])
        assert n['satisfaction']['code'] not in ('very_satisfying', 'satisfying')
        assert 'Aucune anomalie active sur le périmètre.' not in n['key_points']
        item = next(i for i in n['attention_cases'] if i['case_number'] == scenario.variants[2].case_number)
        assert item['action'].startswith(f'Rouvrir {scenario.defect.ticket_number}')
        assert [d['ticket_number'] for d in item['defects']] == [scenario.defect.ticket_number]

    def test_fix_regression_lowers_stability(self, scenario):
        perf = build_report(scenario.project, [scenario.s2])['performance']
        assert perf['regressed_cases'] == 1 and perf['components']['stability_rate'] == 75.0

    def test_validated_non_regression(self, scenario):
        set_status(scenario.variants[2], 'Passé', scenario.s2)
        n = build_report(scenario.project, [scenario.s2])['narrative']
        assert any('sont concluantes' in line for line in n['conclusion'])
        assert '1 validée' in ' '.join(n['key_points'])


class TestDocuments:
    def test_pdf_contains_the_new_sections(self, scenario):
        text = pdf_text(generate_project_report(scenario.project, [scenario.s2], 'QA'))
        for expected in ('Environnements de test', 'https://recette.example.com', 'Tickets Jira couverts',
                         'Couverture des tickets Jira', 'Suivi de non-régression des anomalies',
                         'Régression constatée', 'Cas limite'):
            assert expected in text, expected
        # Rapport projet : l'anomalie du sprint 1 est aussi suivie dans le sprint 2.
        assert 'Suivie : Sprint 2' in pdf_text(generate_project_report(scenario.project, None, 'QA'))

    def test_pdf_without_traceability_data_stays_clean(self, env):
        text = pdf_text(generate_project_report(env.project, None, 'QA'))
        assert 'Couverture des tickets Jira' not in text and 'Suivi de non-régression' not in text

    def test_excel_sheets(self, scenario):
        wb = load_workbook(io.BytesIO(generate_project_workbook(scenario.project, [scenario.s2], 'QA')))
        assert {'Non-régression', 'Couverture Jira', 'Environnements'} <= set(wb.sheetnames)
        values = lambda name: [c.value for row in wb[name].iter_rows() for c in row]  # noqa: E731
        assert 'Régression constatée' in values('Non-régression')
        assert 'QA-5' in values('Couverture Jira') and 'En échec' in values('Couverture Jira')
        assert 'https://recette.example.com' in values('Environnements')
        assert 'Type de cas' in values('Cas de test') and 'Sprints suivis (non-régression)' in values('Anomalies')

    def test_portfolio_summarizes_traceability(self, scenario):
        text = pdf_text(generate_portfolio_report(scenario.team, [scenario.project], 'QA'))
        assert 'Tickets Jira validés : 1 / 2' in text and '1 régression(s) constatée(s)' in text

    def test_sprint_email(self, scenario):
        assert send_sprint_report(scenario.s2.pk, automatic=False)
        body = mail.outbox[-1].body
        assert 'Non-régression' in body and '1 régression(s) constatée(s)' in body
