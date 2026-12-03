"""
Import de cas de test directement dans un sprint (Kanban), à la manière de l'import de tickets Jira.

Règles :
- les cas importés appartiennent à ce sprint : ils ne sont jamais proposés ni acceptés dans un autre
  sprint (seul un report explicite « Reporter les cas » les partage) ;
- un ticket Jira (une user story) est couvert par plusieurs cas de test — cas nominal, cas d'échec,
  cas limite… — qui partagent souvent le même intitulé de Use Case. Ce ne sont PAS des doublons :
  un cas n'est un doublon que si TOUT son contenu de conception (intitulé, description, préconditions,
  étapes, résultats attendus) et ses tickets Jira sont identiques à ceux d'un cas existant du projet
  ou d'une ligne précédente du document. Ré-importer un document ne crée donc pas de doublons ;
- les cas importés dont un ticket Jira porte déjà une anomalie du projet sont signalés : l'anomalie
  est rattachée au sprint pour les tests de non-régression (voir `traceability`) ;
- tout est créé en une seule transaction : un échec n'enregistre rien.
"""
import re
import unicodedata

from django.db import transaction

from apps.core.models import ConversionJob, ExtractedUseCase
from apps.core.use_cases import save_extracted_use_cases, split_jira_keys
from .models import UseCaseAssignment
from .services import assign_cases

# Contenu qui définit un cas de test (le résultat observé dépend de l'exécution : il n'en fait pas partie).
IDENTITY_FIELDS = ('use_case_text', 'description', 'preconditions', 'steps', 'expected_results')

CASE_TYPES = {
    'nominal': 'Cas nominal',
    'echec': "Cas d'échec",
    'limite': 'Cas limite',
    'alternatif': 'Cas alternatif',
}
# Ordre de priorité : « cas limite d'un scénario d'échec » est d'abord un cas limite.
_CASE_TYPE_PATTERNS = (
    ('limite', re.compile(r'\b(limites?|bornes?|aux limites|valeurs? (?:min|max)\w*|extremes?)\b')),
    ('echec', re.compile(r'\b(echecs?|echoue\w*|erreurs?|negatifs?|non passants?|invalides?|refuse\w*|ko)\b')),
    ('alternatif', re.compile(r'\b(alternatifs?|alternatives?|variantes?)\b')),
    ('nominal', re.compile(r'\b(nominal|nominaux|passants?|happy path|cas normal)\b')),
)


class SprintImportError(Exception):
    """Import impossible (message destiné à l'utilisateur)."""


def _normalize(text):
    text = ''.join(c for c in unicodedata.normalize('NFD', str(text or '').lower()) if unicodedata.category(c) != 'Mn')
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', text).split())


def _title(row):
    return (row.get('use_case_text') or row.get('description') or '').strip()


def _jira_keys(value):
    return frozenset(k.upper() for k in split_jira_keys(value))


def _fingerprint(fields, jira):
    """
    Identité d'un cas : son contenu de conception normalisé + l'ensemble de ses tickets Jira.

    Le ticket Jira seul (ou avec l'intitulé du Use Case) ne suffit pas : les cas nominal, d'échec et
    limite d'une même story partagent ticket et intitulé mais diffèrent par leur description, leurs
    étapes ou leurs résultats attendus.
    """
    content = tuple(_normalize(fields.get(f)) for f in IDENTITY_FIELDS)
    return (content, _jira_keys(jira)) if any(content) else None


def detect_case_type(fields):
    """Type de cas déduit de son intitulé et de sa description (« » si non reconnu)."""
    text = _normalize(f"{fields.get('use_case_text') or ''} {fields.get('description') or ''}")
    return next((kind for kind, pattern in _CASE_TYPE_PATTERNS if pattern.search(text)), '')


def plan_rows(project, rows):
    """
    Chaque ligne du document avec son éventuel doublon (cas existant ou ligne précédente), son type de
    cas, les autres lignes couvrant le même ticket Jira et les anomalies déjà signalées sur ce ticket.
    """
    from .traceability import defects_by_jira_key

    existing = {}
    for case in ExtractedUseCase.objects.filter(project=project).order_by('case_number'):
        key = _fingerprint({f: getattr(case, f) for f in IDENTITY_FIELDS}, case.jira_ticket)
        if key:
            existing.setdefault(key, case.case_number)

    by_jira = {}
    for index, row in enumerate(rows, start=1):
        for jira_key in _jira_keys(row.get('jira_ticket')):
            by_jira.setdefault(jira_key, []).append(index)
    known_defects = defects_by_jira_key(project, by_jira)

    seen, plan = {}, []
    for index, row in enumerate(rows, start=1):
        key = _fingerprint(row, row.get('jira_ticket'))
        keys = sorted(_jira_keys(row.get('jira_ticket')))
        case_type = detect_case_type(row)
        defects = {d['id']: d for k in keys for d in known_defects.get(k, [])}
        entry = {
            'row': index, 'title': _title(row), 'jira_ticket': row.get('jira_ticket', ''),
            'case_type': case_type, 'case_type_label': CASE_TYPES.get(case_type, ''),
            'same_jira_rows': sorted({r for k in keys for r in by_jira[k]} - {index}),
            'known_defects': list(defects.values()),
            'duplicate_of': None, 'duplicate_row': None,
        }
        if key in existing:
            entry['duplicate_of'] = existing[key]
        elif key in seen:
            entry['duplicate_row'] = seen[key]
        elif key:
            seen[key] = index
        plan.append(entry)
    return plan


def is_duplicate(entry):
    return bool(entry['duplicate_of'] or entry['duplicate_row'])


def jira_summary(plan):
    """Par ticket Jira : cas du document (avec leur type), doublons et anomalies déjà connues."""
    summary = {}
    for entry in plan:
        for key in sorted(_jira_keys(entry['jira_ticket'])):
            item = summary.setdefault(key, {'jira_ticket': key, 'rows': [], 'new_cases': 0, 'duplicates': 0,
                                            'case_types': {}, 'known_defects': {}})
            item['rows'].append(entry['row'])
            item['duplicates' if is_duplicate(entry) else 'new_cases'] += 1
            label = entry['case_type_label'] or 'Non précisé'
            item['case_types'][label] = item['case_types'].get(label, 0) + 1
            item['known_defects'].update({d['id']: d for d in entry['known_defects']})
    return [{**item, 'known_defects': list(item['known_defects'].values())} for item in summary.values()]


def import_into_sprint(project, sprint, user, word_file, rows, members):
    """Crée la recette, ses nouveaux cas et leurs affectations dans `sprint`. Retourne le résumé."""
    from .traceability import sync_cases

    if sprint.is_frozen:
        raise SprintImportError("Ce sprint est terminé : rouvrez-le pour y importer des cas.")
    plan = plan_rows(project, rows)
    keep = [row for row, entry in zip(rows, plan) if not is_duplicate(entry)]
    if not keep:
        raise SprintImportError('Aucun nouveau cas à importer : tous les cas du document existent déjà dans le projet.')

    job = None
    try:
        with transaction.atomic():
            job = ConversionJob.objects.create(
                source_filename=word_file.name, word_file=word_file, project=project, sprint=sprint,
                uploaded_by=user, status=ConversionJob.Status.DONE)
            save_extracted_use_cases(job, keep)
            cases = list(job.use_cases.order_by('order'))
            job.use_cases_count = len(cases)
            job.save(update_fields=['use_cases_count'])
            if members:
                assignments, _, received = assign_cases(sprint, members, cases, user)
            else:
                assignments = UseCaseAssignment.objects.bulk_create([
                    UseCaseAssignment(use_case=case, sprint=sprint, assigned_by=user, status=case.status)
                    for case in cases])
                received = {}
            # Anomalies déjà signalées sur ces tickets Jira : rattachées à ce sprint (non-régression).
            linked_defects = sync_cases(cases)
    except Exception:
        if job is not None and job.word_file:
            job.word_file.storage.delete(job.word_file.name)  # pas de fichier orphelin si la transaction échoue
        raise

    return {
        'job': job,
        'cases': cases,
        'assignments': assignments,
        'skipped': [e for e in plan if is_duplicate(e)],
        'linked_defects': linked_defects,
        'distribution': [{'user_id': pm.user_id, 'username': pm.user.username,
                          'full_name': pm.user.get_full_name() or pm.user.username,
                          'count': received.get(pm.pk, 0)} for pm in members],
    }
