"""
Traçabilité anomalies ↔ sprints ↔ tickets Jira (tests de non-régression).

Principe QA : une anomalie est constatée sur un cas de test, lui-même rattaché à un ou plusieurs
tickets Jira (user stories). Tous les cas de ces tickets — le cas nominal, d'échec, limite… et ceux
planifiés dans d'autres sprints — sont concernés par l'anomalie :

- l'anomalie est rattachée (`DefectSprintLink`) à son sprint de détection et à chaque sprint du projet
  qui contient un cas du même ticket Jira ; on peut aussi la rattacher manuellement à un sprint ;
- dans un sprint postérieur à la détection, ces cas sont les tests de non-régression de l'anomalie :
  leur statut dans ce sprint donne le verdict de vérification (à vérifier, validée, régression…) ;
- une anomalie résolue/fermée dont un cas du même ticket échoue dans un sprint ultérieur est une
  régression constatée.

Les rattachements sont maintenus automatiquement (création/modification d'anomalie, ajout d'un cas à
un sprint, changement de ticket Jira d'un cas) ; le verdict, lui, est toujours calculé à la demande.
"""
from collections import defaultdict

from django.db.models import Q

from apps.core.models import ExtractedUseCase
from apps.core.use_cases import split_jira_keys

FAILED, PASSED, BLOCKED = 'Échoué', 'Passé', 'Bloqué'

PHASE_LABELS = {
    'detection': 'Sprint de détection',
    'after': 'Non-régression',
    'before': 'Historique (antérieur à la détection)',
}
VERIFICATION_LABELS = {
    'regression': 'Régression constatée',
    'still_failing': 'Toujours en échec',
    'blocked': 'Bloqué',
    'pending': 'À vérifier',
    'passed': 'Non-régression validée',
    'no_case': 'Aucun cas à rejouer',
}
_VERDICT_ORDER = list(VERIFICATION_LABELS)


def keys_of(value):
    """Tickets Jira (en majuscules) d'une cellule « QA-1, QA-2 »."""
    return frozenset(k.upper() for k in split_jira_keys(value))


def defect_cases(defect):
    cases = list(defect.related_use_cases.all())
    if defect.use_case_id:
        cases.append(defect.use_case)
    return cases


def defect_keys(defect):
    """Tickets Jira couverts par une anomalie : ceux de son cas et de ses autres cas impactés."""
    return frozenset().union(*(keys_of(c.jira_ticket) for c in defect_cases(defect)))


def _contains_any(field, keys):
    query = Q()
    for key in keys:
        query |= Q(**{f'{field}__icontains': key})
    return query


def cases_with_keys(project, keys):
    """Cas du projet partageant au moins un ticket Jira avec `keys` (correspondance exacte)."""
    keys = frozenset(k.upper() for k in keys)
    if not keys:
        return []
    candidates = ExtractedUseCase.objects.filter(project=project).filter(_contains_any('jira_ticket', keys))
    return [c for c in candidates if keys_of(c.jira_ticket) & keys]


def _matching_defects(queryset, keys):
    query = _contains_any('use_case__jira_ticket', keys) | _contains_any('related_use_cases__jira_ticket', keys)
    candidates = (queryset.filter(query).distinct()
                  .select_related('use_case', 'sprint').prefetch_related('related_use_cases'))
    return [d for d in candidates if defect_keys(d) & keys]


def defects_with_keys(project, keys):
    """Anomalies du projet dont un cas porte l'un des tickets Jira `keys`."""
    from .models import Defect
    keys = frozenset(k.upper() for k in keys)
    return _matching_defects(Defect.objects.filter(project=project), keys) if keys else []


def filter_defects_by_keys(queryset, keys):
    """Restreint `queryset` aux anomalies portant sur l'un des tickets Jira `keys`."""
    keys = frozenset(k.upper() for k in keys)
    if not keys:
        return queryset
    return queryset.filter(id__in=[d.id for d in _matching_defects(queryset, keys)])


def defect_summary(defect):
    return {
        'id': str(defect.id), 'ticket_number': defect.ticket_number, 'title': defect.title,
        'status': defect.status, 'status_label': defect.get_status_display(),
        'severity': defect.severity, 'is_open': defect.is_open, 'is_regression': defect.is_regression,
        'sprint': str(defect.sprint_id) if defect.sprint_id else None,
        'sprint_name': defect.sprint.name if defect.sprint_id else None,
    }


def defects_by_jira_key(project, keys):
    """{ticket Jira: [anomalies du projet sur ce ticket]} — aperçu d'import."""
    result = defaultdict(list)
    for defect in defects_with_keys(project, keys):
        for key in defect_keys(defect) & frozenset(k.upper() for k in keys):
            result[key].append(defect_summary(defect))
    return dict(result)


# ─────────────────────────────────────────────────────────────────────────────
# Maintien des rattachements
# ─────────────────────────────────────────────────────────────────────────────

def sync_defect(defect):
    """
    Recalcule les rattachements automatiques d'une anomalie (détection + même ticket Jira).
    Les rattachements manuels sont conservés.
    """
    from .models import DefectSprintLink, UseCaseAssignment
    Source = DefectSprintLink.Source
    keys = defect_keys(defect)
    own = {c.pk for c in defect_cases(defect)}
    wanted = defaultdict(set)   # sprint_id -> tickets Jira communs
    if keys:
        cases = {c.pk: c for c in cases_with_keys(defect.project_id, keys)}
        for case_id, sprint_id in (UseCaseAssignment.objects.filter(use_case_id__in=cases, sprint__isnull=False)
                                   .values_list('use_case_id', 'sprint_id')):
            wanted[sprint_id] |= keys_of(cases[case_id].jira_ticket) & keys
    # Les cas de l'anomalie elle-même (même sans ticket Jira) relient aussi leurs sprints.
    for sprint_id in (UseCaseAssignment.objects.filter(use_case_id__in=own, sprint__isnull=False)
                      .values_list('sprint_id', flat=True)):
        wanted.setdefault(sprint_id, set())

    existing = {link.sprint_id: link for link in DefectSprintLink.objects.filter(defect=defect)}
    for sprint_id, link in existing.items():
        if link.source == Source.MANUAL and sprint_id != defect.sprint_id:
            continue
        if sprint_id != defect.sprint_id and sprint_id not in wanted:
            link.delete()
    for sprint_id in {*wanted, *([defect.sprint_id] if defect.sprint_id else [])}:
        source = Source.DETECTION if sprint_id == defect.sprint_id else Source.JIRA
        joined = ', '.join(sorted(wanted.get(sprint_id, ())))[:200]
        link = existing.get(sprint_id)
        if link is None:
            DefectSprintLink.objects.create(defect=defect, sprint_id=sprint_id, source=source, jira_keys=joined)
        else:
            if link.source == Source.MANUAL and source == Source.JIRA:
                source = Source.MANUAL  # un rattachement choisi le reste
            if (link.source, link.jira_keys) != (source, joined):
                link.source, link.jira_keys = source, joined
                link.save(update_fields=['source', 'jira_keys'])


def set_manual_links(defect, sprints):
    """Remplace les rattachements manuels d'une anomalie par `sprints` (sprints du même projet)."""
    from .models import DefectSprintLink
    Source = DefectSprintLink.Source
    wanted = {s.pk for s in sprints} - ({defect.sprint_id} if defect.sprint_id else set())
    DefectSprintLink.objects.filter(defect=defect, source=Source.MANUAL).exclude(sprint_id__in=wanted).delete()
    existing = dict(DefectSprintLink.objects.filter(defect=defect).values_list('sprint_id', 'source'))
    for sprint_id in wanted:
        if sprint_id not in existing:
            DefectSprintLink.objects.create(defect=defect, sprint_id=sprint_id, source=Source.MANUAL)
        elif existing[sprint_id] == Source.JIRA:
            DefectSprintLink.objects.filter(defect=defect, sprint_id=sprint_id).update(source=Source.MANUAL)
    sync_defect(defect)


def sync_cases(cases, extra_keys=()):
    """Rattache aux sprints de `cases` les anomalies partageant leurs tickets Jira. Retourne ces anomalies."""
    cases = [c for c in cases if c.project_id]
    if not cases:
        return []
    project = cases[0].project_id
    keys = frozenset(extra_keys).union(*(keys_of(c.jira_ticket) for c in cases))
    defects = {d.pk: d for d in defects_with_keys(project, keys)}
    from .models import Defect
    for defect in Defect.objects.filter(Q(use_case__in=cases) | Q(related_use_cases__in=cases)).distinct():
        defects.setdefault(defect.pk, defect)
    for defect in defects.values():
        sync_defect(defect)
    return [defect_summary(d) for d in defects.values()]


def sync_project(project):
    """Recalcule les rattachements de toutes les anomalies d'un projet. Retourne leur nombre."""
    from .models import Defect
    defects = list(Defect.objects.filter(project=project).select_related('use_case', 'project')
                   .prefetch_related('related_use_cases'))
    for defect in defects:
        sync_defect(defect)
    return len(defects)


# ─────────────────────────────────────────────────────────────────────────────
# Vérification de non-régression (calculée)
# ─────────────────────────────────────────────────────────────────────────────

def phase(defect, sprint):
    if sprint.pk == defect.sprint_id:
        return 'detection'
    reference = defect.sprint.start_date if defect.sprint_id else defect.created_at.date()
    return 'before' if sprint.end_date < reference else 'after'


def _case_statuses(sprint, case_ids):
    """{case_id: statut dans le sprint} ; un cas confié à plusieurs membres prend son pire résultat."""
    from .models import UseCaseAssignment
    rank = {FAILED: 0, BLOCKED: 1, 'En cours': 2, 'À tester': 3, PASSED: 4}
    statuses = {}
    for case_id, status in (UseCaseAssignment.objects.filter(sprint=sprint, use_case_id__in=case_ids)
                            .values_list('use_case_id', 'status')):
        if case_id not in statuses or rank.get(status, 3) < rank.get(statuses[case_id], 3):
            statuses[case_id] = status
    return statuses


def verdict(defect, link_phase, statuses):
    values = list(statuses.values())
    if not values:
        return 'no_case'
    if FAILED in values:
        return 'regression' if link_phase == 'after' and not defect.is_open else 'still_failing'
    if BLOCKED in values:
        return 'blocked'
    return 'passed' if all(v == PASSED for v in values) else 'pending'


def link_report(defect, sprint, link=None, cases=None):
    """Situation d'une anomalie dans un sprint : cas concernés, leur statut et le verdict."""
    keys = defect_keys(defect)
    own = {c.pk for c in defect_cases(defect)}
    if cases is None:
        cases = {c.pk: c for c in [*cases_with_keys(defect.project_id, keys), *defect_cases(defect)]}
    statuses = _case_statuses(sprint, list(cases))
    link_phase = phase(defect, sprint)
    result = verdict(defect, link_phase, statuses)
    return {
        'sprint': str(sprint.pk), 'sprint_name': sprint.name, 'sprint_status': sprint.status,
        'sprint_kind': sprint.kind, 'start_date': sprint.start_date.isoformat(),
        'end_date': sprint.end_date.isoformat(),
        'source': link.source if link else None,
        'source_label': link.get_source_display() if link else None,
        'jira_keys': sorted(keys_of(link.jira_keys)) if link else [],
        'phase': link_phase, 'phase_label': PHASE_LABELS[link_phase],
        'verification': result, 'verification_label': VERIFICATION_LABELS[result],
        'cases': [{
            'id': str(cases[cid].pk), 'case_number': cases[cid].case_number,
            'title': cases[cid].use_case_text or cases[cid].description,
            'description': cases[cid].description, 'jira_ticket': cases[cid].jira_ticket,
            'status': status, 'is_defect_case': cid in own,
        } for cid, status in sorted(statuses.items(), key=lambda item: cases[item[0]].case_number)],
    }


def defect_traceability(defect):
    """Tous les sprints d'une anomalie, du plus ancien au plus récent, avec leur verdict."""
    keys = defect_keys(defect)
    cases = {c.pk: c for c in [*cases_with_keys(defect.project_id, keys), *defect_cases(defect)]}
    links = defect.sprint_links.select_related('sprint').order_by('sprint__start_date', 'created_at')
    sprints = [link_report(defect, link.sprint, link, cases) for link in links]
    # Un rattachement automatique devenu sans objet (cas retiré du sprint) n'est pas présenté.
    sprints = [s for s in sprints if s['cases'] or s['source'] != 'jira']
    retests = [s for s in sprints if s['phase'] == 'after']
    worst = min((s['verification'] for s in retests), key=_VERDICT_ORDER.index, default=None)
    return {
        'defect': defect_summary(defect),
        'jira_keys': sorted(keys),
        'sprints': sprints,
        'non_regression': {
            'sprints': len(retests),
            'verification': worst,
            'verification_label': VERIFICATION_LABELS.get(worst),
            'regression_detected': any(s['verification'] == 'regression' for s in retests),
        },
    }


def sprint_watch(sprint):
    """
    Anomalies à surveiller dans un sprint : celles qui y sont rattachées, avec les cas du sprint qui
    les vérifient. Les régressions constatées apparaissent en premier.
    """
    from .models import DefectSprintLink
    links = (DefectSprintLink.objects.filter(sprint=sprint)
             .select_related('defect__sprint', 'defect__use_case', 'defect__project')
             .prefetch_related('defect__related_use_cases'))
    rows = []
    for link in links:
        report = link_report(link.defect, sprint, link)
        if not report['cases'] and link.source == DefectSprintLink.Source.JIRA:
            continue
        rows.append({'defect': defect_summary(link.defect), **report})
    rows.sort(key=lambda r: (_VERDICT_ORDER.index(r['verification']), r['defect']['ticket_number']))
    counts = defaultdict(int)
    for row in rows:
        counts[row['verification']] += 1
    return {'results': rows, 'count': len(rows), 'by_verification': dict(counts),
            'regressions': counts['regression']}


def case_watch_map(sprint):
    """{case_id: [anomalies d'autres sprints que ce cas vérifie dans `sprint`]} — badges du Kanban."""
    result = defaultdict(list)
    for row in sprint_watch(sprint)['results']:
        if row['phase'] == 'detection':
            continue
        item = {**row['defect'], 'phase': row['phase'], 'verification': row['verification'],
                'verification_label': row['verification_label']}
        for case in row['cases']:
            result[case['id']].append(item)
    return dict(result)


def regression_cases_for_defects(project, statuses=('resolved', 'closed')):
    """Cas couvrant les tickets Jira d'anomalies corrigées : la campagne de non-régression les rejoue."""
    from .models import Defect
    defects = (Defect.objects.filter(project=project, status__in=statuses)
               .select_related('use_case').prefetch_related('related_use_cases'))
    keys, own = set(), set()
    for defect in defects:
        keys |= defect_keys(defect)
        own |= {c.pk for c in defect_cases(defect)}
    return {c.pk for c in cases_with_keys(project, keys)} | own
