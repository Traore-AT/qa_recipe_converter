"""
Cas multiples d'un même ticket Jira (nominal, échec, limite) et traçabilité anomalies ↔ sprints.

1. Un ticket Jira est couvert par plusieurs cas qui partagent souvent l'intitulé du Use Case : ce ne sont
   pas des doublons. Seul un cas au contenu identique (et aux mêmes tickets) en est un.
2. Une anomalie appartient à son sprint de détection et aux sprints contenant un cas du même ticket
   Jira, où ces cas servent de tests de non-régression (verdict calculé).
"""
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from apps.core.models import ExtractedUseCase
from apps.qamanagement import traceability
from apps.qamanagement.models import Defect, DefectSprintLink, Sprint, UseCaseAssignment
from apps.qamanagement.sprint_import import detect_case_type
from tests.test_sprint_separation_jira_import import DOCX, api, env, make_docx  # noqa: F401  (fixture)

pytestmark = pytest.mark.django_db

HEADERS = ['Use Case', 'Description', 'Tickets Jira', 'Étapes', 'Résultats attendus']
# La cellule « Use Case » vide reprend la valeur du dessus (cellule fusionnée dans Word).
VARIANTS = [
    ['Connexion', 'Cas nominal : identifiants valides', 'QA-5', 'Saisir login et mot de passe', 'Accueil affiché'],
    ['', "Cas d'échec : mot de passe erroné", 'QA-5', 'Saisir un mauvais mot de passe', 'Message d’erreur'],
    ['', 'Cas limite : mot de passe de 64 caractères', 'QA-5', 'Saisir 64 caractères', 'Connexion acceptée'],
    ['Profil', 'Consulter son profil', 'QA-6', 'Ouvrir le profil', 'Profil affiché'],
]


def post(env, sprint, rows=VARIANTS, **data):
    upload = SimpleUploadedFile('recette.docx', make_docx(HEADERS, rows), content_type=DOCX)
    return api(env.owner).post(f'{env.base}/sprints/{sprint.id}/import-cases/',
                               {'word_file': upload, **data}, format='multipart')


def set_status(env, case, sprint, value):
    resp = api(env.owner).patch(f'{env.base}/use-cases/{case.id}/status/',
                                {'status': value, 'sprint_id': str(sprint.id)}, format='json')
    assert resp.status_code == 200, resp.data


def detected_defect(env, **kwargs):
    """Anomalie détectée au sprint 1 sur le cas 1, rattaché au ticket QA-5."""
    ExtractedUseCase.objects.filter(pk=env.cases[0].pk).update(jira_ticket='QA-5')
    env.cases[0].refresh_from_db()
    return Defect.objects.create(project=env.project, title='Connexion KO', sprint=env.s1,
                                 use_case=env.cases[0], **kwargs)


class TestVariantsAreNotDuplicates:
    def test_preview_keeps_every_variant_and_labels_its_type(self, env):
        resp = post(env, env.s2, dry_run='true')
        assert resp.status_code == 200, resp.data
        assert resp.data['new_cases'] == 4 and resp.data['duplicates'] == 0
        rows = resp.data['rows']
        assert [r['case_type'] for r in rows] == ['nominal', 'echec', 'limite', '']
        assert rows[0]['same_jira_rows'] == [2, 3] and rows[3]['same_jira_rows'] == []
        summary = {s['jira_ticket']: s for s in resp.data['jira_summary']}
        assert summary['QA-5']['new_cases'] == 3
        assert summary['QA-5']['case_types'] == {'Cas nominal': 1, "Cas d'échec": 1, 'Cas limite': 1}

    def test_all_variants_are_imported_and_reimport_creates_nothing(self, env):
        resp = post(env, env.s2)
        assert resp.status_code == 201, resp.data
        assert resp.data['imported'] == 4 and resp.data['skipped'] == []
        variants = ExtractedUseCase.objects.filter(project=env.project, jira_ticket='QA-5')
        assert variants.count() == 3 and {c.use_case_text for c in variants} == {'Connexion'}
        again = post(env, env.s2)
        assert again.status_code == 400 and 'Aucun nouveau cas' in again.data['error']

    def test_a_row_identical_in_every_field_is_still_a_duplicate(self, env):
        rows = VARIANTS + [['Connexion', *VARIANTS[1][1:]]]  # ligne 2 recopiée (Use Case explicite)
        resp = post(env, env.s2, rows=rows, dry_run='true')
        assert resp.data['duplicates'] == 1 and resp.data['rows'][4]['duplicate_row'] == 2

    def test_same_content_on_another_jira_ticket_is_a_new_case(self, env):
        rows = [VARIANTS[0], [*VARIANTS[0][:2], 'QA-9', *VARIANTS[0][3:]]]
        resp = post(env, env.s2, rows=rows, dry_run='true')
        assert resp.data['duplicates'] == 0

    @pytest.mark.parametrize('text,expected', [
        ('Cas nominal', 'nominal'), ('Scénario passant', 'nominal'), ("Cas d'échec", 'echec'),
        ('Saisie invalide', 'echec'), ('Valeur limite haute', 'limite'), ('Test aux bornes', 'limite'),
        ('Parcours alternatif', 'alternatif'), ('Consulter son profil', ''),
    ])
    def test_case_type_detection(self, text, expected):
        assert detect_case_type({'description': text}) == expected


class TestDefectBelongsToSeveralSprints:
    def test_import_links_known_defect_to_the_new_sprint(self, env):
        defect = detected_defect(env)
        preview = post(env, env.s2, dry_run='true').data
        assert [d['ticket_number'] for d in preview['rows'][0]['known_defects']] == [defect.ticket_number]

        resp = post(env, env.s2)
        assert [d['id'] for d in resp.data['linked_defects']] == [str(defect.id)]
        links = {link.sprint_id: link for link in defect.sprint_links.all()}
        assert links[env.s1.id].source == 'detection'
        assert links[env.s2.id].source == 'jira' and links[env.s2.id].jira_keys == 'QA-5'

        listed = api(env.owner).get(f'{env.base}/defects/', {'sprint': str(env.s2.id)}).data
        assert [d['id'] for d in listed['results']] == [str(defect.id)]
        assert [s['phase'] for s in listed['results'][0]['linked_sprints']] == ['detection', 'after']
        assert listed['results'][0]['jira_tickets'] == ['QA-5']
        assert api(env.owner).get(f'{env.base}/defects/', {
            'sprint': str(env.s2.id), 'sprint_scope': 'detection'}).data['count'] == 0
        assert api(env.owner).get(f'{env.base}/defects/', {'jira': 'qa-5'}).data['count'] == 1

    def test_board_flags_the_cases_to_retest(self, env):
        defect = detected_defect(env)
        post(env, env.s2)
        board = api(env.owner).get(f'{env.base}/sprints/{env.s2.id}/board/').data
        cards = [a for column in board['columns'].values() for a in column]
        flagged = {a['jira_ticket'] for a in cards if a['non_regression_defects']}
        assert flagged == {'QA-5'}
        card = next(a for a in cards if a['non_regression_defects'])
        assert card['non_regression_defects'][0]['ticket_number'] == defect.ticket_number

    def test_verdict_follows_the_cases_of_the_sprint(self, env):
        defect = detected_defect(env, status='resolved')
        post(env, env.s2)
        url = f'{env.base}/sprints/{env.s2.id}/non-regression/'
        watch = api(env.owner).get(url).data
        assert watch['count'] == 1 and watch['results'][0]['verification'] == 'pending'
        assert len(watch['results'][0]['cases']) == 3

        variants = list(ExtractedUseCase.objects.filter(jira_ticket='QA-5', job__isnull=False))
        for case in variants:
            set_status(env, case, env.s2, 'Passé')
        assert api(env.owner).get(url).data['results'][0]['verification'] == 'passed'

        set_status(env, variants[2], env.s2, 'Échoué')  # le cas limite casse le correctif
        watch = api(env.owner).get(url).data
        assert watch['regressions'] == 1 and watch['results'][0]['verification'] == 'regression'

        trace = api(env.owner).get(f'{env.base}/defects/{defect.id}/traceability/').data
        assert [s['sprint_name'] for s in trace['sprints']] == ['Sprint 1', 'Sprint 2']
        assert trace['non_regression']['regression_detected'] is True

    def test_open_defect_still_failing_is_not_a_regression(self, env):
        detected_defect(env)
        post(env, env.s2)
        case = ExtractedUseCase.objects.filter(jira_ticket='QA-5', job__isnull=False).first()
        set_status(env, case, env.s2, 'Échoué')
        row = traceability.sprint_watch(env.s2)['results'][0]
        assert row['verification'] == 'still_failing'

    def test_defect_reported_after_the_cases_were_planned(self, env):
        post(env, env.s2)
        ExtractedUseCase.objects.filter(pk=env.cases[0].pk).update(jira_ticket='QA-5')
        resp = api(env.owner).post(f'{env.base}/defects/', {
            'title': 'Bug', 'sprint': str(env.s1.id), 'use_case': str(env.cases[0].id)}, format='json')
        assert resp.status_code == 201, resp.data
        assert {s['name'] for s in resp.data['linked_sprints']} == {'Sprint 1', 'Sprint 2'}

    def test_case_entering_a_sprint_later_links_the_defect(self, env):
        defect = detected_defect(env)
        s3 = Sprint.objects.create(project=env.project, name='Sprint 3', start_date=env.s2.start_date,
                                   end_date=env.s2.end_date, created_by=env.owner)
        UseCaseAssignment.objects.create(use_case=env.cases[0], sprint=s3, assigned_by=env.owner)
        assert defect.sprint_links.filter(sprint=s3, source='jira').exists()

    def test_changing_a_case_jira_ticket_relinks(self, env):
        defect = detected_defect(env)
        ExtractedUseCase.objects.filter(pk=env.cases[2].pk).update(jira_ticket='QA-5')
        traceability.sync_defect(defect)
        assert defect.sprint_links.filter(sprint=env.s2).exists()
        case = ExtractedUseCase.objects.get(pk=env.cases[2].pk)
        case.jira_ticket = 'QA-77'
        case.save()
        assert not defect.sprint_links.filter(sprint=env.s2).exists()

    def test_manual_links_are_kept_and_validated(self, env):
        defect = detected_defect(env)
        url = f'{env.base}/defects/{defect.id}/'
        resp = api(env.owner).patch(url, {'linked_sprint_ids': [str(env.s2.id)]}, format='json')
        assert resp.status_code == 200, resp.data
        assert {(s['name'], s['source']) for s in resp.data['linked_sprints']} == {
            ('Sprint 1', 'detection'), ('Sprint 2', 'manual')}
        traceability.sync_defect(defect)
        assert defect.sprint_links.filter(sprint=env.s2, source='manual').exists()

        from apps.teams.models import Project
        foreign = Project.objects.create(team=env.team, name='Autre', created_by=env.owner)
        alien = Sprint.objects.create(project=foreign, name='X', start_date=env.s2.start_date,
                                      end_date=env.s2.end_date, created_by=env.owner)
        refused = api(env.owner).patch(url, {'linked_sprint_ids': [str(alien.id)]}, format='json')
        assert refused.status_code == 400 and 'linked_sprint_ids' in refused.data

        cleared = api(env.owner).patch(url, {'linked_sprint_ids': []}, format='json')
        assert [s['name'] for s in cleared.data['linked_sprints']] == ['Sprint 1']

    def test_jira_keys_match_exactly(self, env):
        detected_defect(env)
        ExtractedUseCase.objects.filter(pk=env.cases[2].pk).update(jira_ticket='QA-55')
        traceability.sync_project(env.project)
        assert not DefectSprintLink.objects.filter(sprint=env.s2).exists()


class TestNonRegressionCampaign:
    def test_campaign_replays_every_case_of_fixed_tickets(self, env):
        detected_defect(env, status='closed')
        post(env, env.s2)
        counts = api(env.owner).get(f'{env.base}/regression-campaign/').data
        assert counts['defects'] == 4  # cas d'origine + 3 variantes QA-5
        resp = api(env.owner).post(f'{env.base}/regression-campaign/', {'scope': 'defects'}, format='json')
        assert resp.status_code == 201, resp.data
        assert resp.data['cases'] == 4
        sprint = Sprint.objects.get(pk=resp.data['sprint']['id'])
        assert sprint.kind == 'regression' and 'correctifs' in sprint.goal

    def test_no_fixed_defect_no_campaign(self, env):
        detected_defect(env)  # encore ouverte
        resp = api(env.owner).post(f'{env.base}/regression-campaign/', {'scope': 'defects'}, format='json')
        assert resp.status_code == 400
