"""Étiquette « Bug » sur un cas d'un sprint : alimente les anomalies du projet et la non-régression."""
import pytest

from apps.core.models import ExtractedUseCase
from apps.qamanagement.analytics import build_report
from apps.qamanagement.models import ActivityLog, CaseLabel, Defect, DefectComment, Sprint, UseCaseAssignment
from tests.test_report_narrative import set_status
from tests.test_sprint_separation_jira_import import api, env  # noqa: F401  (fixture)

pytestmark = pytest.mark.django_db


def label_url(env, sprint, case, label_id=None):
    base = f'{env.base}/sprints/{sprint.id}/tickets/{case.id}/labels/'
    return f'{base}{label_id}/' if label_id else base


def add(env, sprint, case, user=None, **data):
    return api(user or env.owner).post(label_url(env, sprint, case), {'kind': 'bug', **data}, format='json')


@pytest.fixture
def story(env):
    """Trois variantes de QA-7 dans le sprint 2 (actif), dont le cas d'échec est en échec."""
    env.variants = []
    for description in ('Cas nominal', "Cas d'échec : solde insuffisant", 'Cas limite : montant maximal'):
        case = ExtractedUseCase.objects.create(project=env.project, use_case_text='Virement', description=description,
                                               jira_ticket='QA-7', steps='1. Saisir', expected_results='Refus',
                                               observed_results='Accepté')
        UseCaseAssignment.objects.create(use_case=case, sprint=env.s2, assigned_by=env.owner)
        env.variants.append(case)
    set_status(env.variants[1], 'Échoué', env.s2)
    return env


class TestBugLabel:
    def test_bug_label_creates_the_defect_prefilled_from_the_case(self, story):
        resp = add(story, story.s2, story.variants[1], note='Le virement passe malgré le solde', severity='critical')
        assert resp.status_code == 201, resp.data
        assert resp.data['defect_created'] is True
        defect = Defect.objects.get()
        assert defect.origin == 'case_label' and defect.sprint == story.s2 and defect.use_case == story.variants[1]
        assert defect.title.startswith('QA-7 — Virement') and "(Cas d'échec)" in defect.title
        assert defect.severity == 'critical' and defect.description == 'Le virement passe malgré le solde'
        assert (defect.steps_to_reproduce, defect.expected_behavior, defect.actual_behavior) == (
            '1. Saisir', 'Refus', 'Accepté')
        labels = resp.data['assignment']['labels']
        assert labels[0]['kind'] == 'bug' and labels[0]['defect']['ticket_number'] == defect.ticket_number
        assert ActivityLog.objects.filter(action_type='case_labelled_bug').exists()

        listed = api(story.owner).get(f'{story.base}/defects/', {'origin': 'case_label'}).data
        assert listed['count'] == 1 and listed['results'][0]['bug_labels'][0]['sprint_name'] == story.s2.name
        assert listed['results'][0]['origin_label'] == 'Étiquette « Bug » sur un cas'

    def test_variants_of_one_ticket_feed_a_single_defect(self, story):
        add(story, story.s2, story.variants[1])
        resp = add(story, story.s2, story.variants[2])
        assert resp.status_code == 201 and resp.data['defect_created'] is False
        defect = Defect.objects.get()
        assert set(defect.related_use_cases.all()) == {story.variants[2]}
        assert CaseLabel.objects.filter(defect=defect).count() == 2

    def test_existing_defect_on_the_case_is_reused(self, story):
        manual = Defect.objects.create(project=story.project, title='Déjà signalée', use_case=story.variants[1])
        resp = add(story, story.s2, story.variants[1])
        assert resp.data['defect_created'] is False and Defect.objects.count() == 1
        assert CaseLabel.objects.get().defect == manual

    def test_closed_defect_is_not_reused(self, story):
        Defect.objects.create(project=story.project, title='Ancienne', use_case=story.variants[1], status='closed')
        assert add(story, story.s2, story.variants[1]).data['defect_created'] is True

    def test_other_labels_do_not_create_defects(self, story):
        resp = add(story, story.s2, story.variants[0], kind='to_clarify')
        assert resp.status_code == 201 and resp.data['label']['label'] == 'À clarifier'
        assert not Defect.objects.exists()

    def test_validation(self, story):
        assert add(story, story.s2, story.variants[0], kind='inconnu').status_code == 400
        add(story, story.s2, story.variants[1])
        assert add(story, story.s2, story.variants[1]).status_code == 400  # déjà étiqueté
        assert add(story, story.s2, story.variants[1], severity='énorme').status_code == 400
        Sprint.objects.filter(pk=story.s2.pk).update(status='completed')
        assert add(story, story.s2, story.variants[0]).status_code == 400

    def test_viewer_cannot_label(self, story):
        from apps.teams.models import TeamMember
        viewer = type(story.owner).objects.create_user('viewer', 'v@test.com', 'pass1234')
        TeamMember.objects.create(team=story.team, user=viewer, role='viewer')
        assert add(story, story.s2, story.variants[1], user=viewer).status_code == 403


class TestRemoveLabel:
    def test_removing_cancels_an_untouched_defect(self, story):
        label_id = add(story, story.s2, story.variants[1]).data['label']['id']
        resp = api(story.owner).delete(label_url(story, story.s2, story.variants[1], label_id))
        assert resp.status_code == 200 and resp.data['defect_outcome'] == 'deleted'
        assert not Defect.objects.exists() and resp.data['assignment']['labels'] == []

    def test_removing_keeps_a_defect_someone_worked_on(self, story):
        label_id = add(story, story.s2, story.variants[1]).data['label']['id']
        DefectComment.objects.create(defect=Defect.objects.get(), author=story.owner, content='Analyse en cours')
        resp = api(story.owner).delete(label_url(story, story.s2, story.variants[1], label_id))
        assert resp.data['defect_outcome'] == 'kept' and Defect.objects.count() == 1

    def test_removing_a_variant_unlinks_it(self, story):
        add(story, story.s2, story.variants[1])
        label_id = add(story, story.s2, story.variants[2]).data['label']['id']
        resp = api(story.owner).delete(label_url(story, story.s2, story.variants[2], label_id))
        assert resp.data['defect_outcome'] == 'unlinked'
        assert not Defect.objects.get().related_use_cases.exists()


class TestNonRegression:
    def test_labelled_defect_is_followed_in_later_sprints_of_the_same_ticket(self, story):
        add(story, story.s2, story.variants[1])
        defect = Defect.objects.get()
        later = Sprint.objects.create(project=story.project, name='Sprint 3', created_by=story.owner,
                                      start_date=story.s2.end_date, end_date=story.s2.end_date)
        replay = ExtractedUseCase.objects.create(project=story.project, use_case_text='Virement',
                                                 description="Cas d'échec : solde insuffisant", jira_ticket='QA-7')
        UseCaseAssignment.objects.create(use_case=replay, sprint=later, assigned_by=story.owner)
        defect.apply_status('resolved')
        defect.save()

        listed = api(story.owner).get(f'{story.base}/defects/', {'sprint': str(later.id)}).data
        assert [d['ticket_number'] for d in listed['results']] == [defect.ticket_number]
        set_status(replay, 'Passé', later)
        nr = build_report(story.project, [later])['non_regression']
        assert nr['rows'][0]['ticket_number'] == defect.ticket_number
        assert nr['rows'][0]['verification'] == 'passed'

    def test_excel_export_shows_the_origin(self, story):
        import io
        from openpyxl import load_workbook
        add(story, story.s2, story.variants[1])
        resp = api(story.owner).get(f'{story.base}/defects/export/xlsx/')
        wb = load_workbook(io.BytesIO(b''.join(resp.streaming_content) if resp.streaming else resp.content))
        values = [c.value for row in wb['Anomalies'].iter_rows() for c in row]
        assert 'Origine' in values and 'Étiquette « Bug » sur un cas' in values
