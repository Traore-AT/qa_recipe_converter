"""
Étiquettes de cas dans un sprint et alimentation de la gestion des anomalies.

Poser l'étiquette « Bug » sur un cas d'un sprint :
- rattache le cas à l'anomalie ouverte, issue d'une étiquette, qui porte déjà sur son ticket Jira (ou sur
  ce cas) : les cas nominal, d'échec et limite d'une même story alimentent une seule anomalie, sans doublon ;
- sinon crée l'anomalie, pré-remplie depuis le cas (étapes, résultat attendu, résultat observé),
  rattachée au sprint et marquée « régression » si le cas passait auparavant ;
- dans tous les cas, l'anomalie est suivie dans les sprints du même ticket Jira (non-régression) et
  poussée vers Jira si l'intégration est active.

Retirer l'étiquette annule une anomalie créée par erreur tant que personne n'y a travaillé (ouverte,
sans commentaire, sans historique, non synchronisée avec Jira, sans autre cas) ; sinon l'anomalie est
conservée et seul le lien avec ce cas est retiré.
"""
from django.db import transaction

from . import jira, traceability
from .models import ActivityLog, CaseLabel, Defect, UseCaseAssignment, UseCaseExecution
from .notifications import alert_if_critical


class LabelError(Exception):
    """Règle métier non respectée (message destiné à l'utilisateur)."""


def label_summary(label):
    data = {'id': str(label.id), 'kind': label.kind, 'label': label.get_kind_display(), 'note': label.note,
            'sprint': str(label.sprint_id), 'created_at': label.created_at.isoformat(), 'defect': None}
    if label.defect_id:
        d = label.defect
        data['defect'] = {'id': str(d.id), 'ticket_number': d.ticket_number, 'title': d.title,
                          'status': d.status, 'status_label': d.get_status_display(), 'severity': d.severity}
    return data


def _log(project, actor, action, description, metadata):
    ActivityLog.objects.create(project=project, team=project.team, actor=actor, action_type=action,
                               description=description, metadata=metadata)


def _reusable_defect(case):
    """
    Anomalie ouverte déjà signalée sur ce cas (quelle que soit son origine), sinon anomalie ouverte issue
    d'une étiquette « Bug » sur le même ticket Jira : jamais de doublon pour un même bug.
    """
    keys = traceability.keys_of(case.jira_ticket)
    candidates = (Defect.objects.filter(project_id=case.project_id).exclude(status__in=Defect.DONE_STATUSES)
                  .select_related('use_case').prefetch_related('related_use_cases').order_by('created_at'))
    same_ticket = None
    for defect in candidates:
        if case.pk in {c.pk for c in traceability.defect_cases(defect)}:
            return defect
        if (same_ticket is None and keys and defect.origin == Defect.Origin.CASE_LABEL
                and traceability.defect_keys(defect) & keys):
            same_ticket = defect
    return same_ticket


def _new_defect(case, sprint, user, note, severity):
    from .sprint_import import CASE_TYPES, detect_case_type
    kind = CASE_TYPES.get(detect_case_type({'use_case_text': case.use_case_text, 'description': case.description}))
    keys = ', '.join(sorted(traceability.keys_of(case.jira_ticket)))
    title = ' — '.join(p for p in (keys, case.use_case_text or case.description or f'CAS-{case.case_number:03d}') if p)
    if kind:
        title += f' ({kind})'
    in_sprint = (UseCaseAssignment.objects.filter(use_case=case, sprint=sprint)
                 .values_list('status', flat=True).first())
    regressed = in_sprint == 'Échoué' and UseCaseExecution.objects.filter(use_case=case, is_regression=True).exists()
    return Defect.objects.create(
        project_id=case.project_id, sprint=sprint, use_case=case, origin=Defect.Origin.CASE_LABEL,
        title=title[:300], severity=severity or Defect.Severity.MAJOR, reported_by=user, is_regression=regressed,
        description=note or f'Anomalie signalée par l’étiquette « Bug » sur CAS-{case.case_number:03d} '
                            f'dans le sprint « {sprint.name} ».',
        steps_to_reproduce='\n\n'.join(p for p in (case.preconditions, case.steps) if p),
        expected_behavior=case.expected_results, actual_behavior=case.observed_results,
    )


def add_label(case, sprint, kind, user, note='', severity=None, defect=None):
    """Pose l'étiquette ; pour « Bug », crée ou rattache l'anomalie. Retourne (étiquette, anomalie créée ?)."""
    if kind not in CaseLabel.Kind.values:
        raise LabelError('Étiquette inconnue.')
    if sprint.is_frozen:
        raise LabelError('Ce sprint est terminé : rouvrez-le pour étiqueter ses cas.')
    if not UseCaseAssignment.objects.filter(use_case=case, sprint=sprint).exists():
        raise LabelError(f'CAS-{case.case_number:03d} n’appartient pas au sprint « {sprint.name} ».')
    if defect is not None and defect.project_id != case.project_id:
        raise LabelError("L'anomalie doit appartenir à ce projet.")
    if CaseLabel.objects.filter(use_case=case, sprint=sprint, kind=kind).exists():
        raise LabelError('Ce cas porte déjà cette étiquette dans ce sprint.')

    created = False
    with transaction.atomic():
        label = CaseLabel(use_case=case, sprint=sprint, kind=kind, note=note.strip()[:500], created_by=user)
        if kind == CaseLabel.Kind.BUG:
            target = defect or _reusable_defect(case)
            if target is None:
                target, created = _new_defect(case, sprint, user, label.note, severity), True
            elif target.use_case_id != case.pk:
                target.related_use_cases.add(case)  # rattache aussi le sprint (même ticket Jira)
            traceability.sync_defect(target)
            label.defect = target
        label.save()

    project = case.project
    if label.defect_id:
        d = label.defect
        verb = 'créée' if created else 'complétée'
        _log(project, user, 'case_labelled_bug',
             f'Étiquette « Bug » sur CAS-{case.case_number:03d} ({sprint.name}) : anomalie {d.ticket_number} {verb}',
             {'defect_id': str(d.id), 'sprint_id': str(sprint.id), 'use_case_id': str(case.id)})
        if created:
            alert_if_critical(d)
        jira.queue_push(d)
    else:
        _log(project, user, 'case_labelled',
             f'Étiquette « {label.get_kind_display()} » sur CAS-{case.case_number:03d} ({sprint.name})',
             {'sprint_id': str(sprint.id), 'use_case_id': str(case.id), 'kind': kind})
    return label, created


def _untouched(defect, case):
    """Anomalie créée par l'étiquette et sur laquelle personne n'a encore travaillé."""
    return (defect.origin == Defect.Origin.CASE_LABEL and defect.status == Defect.Status.OPEN
            and defect.use_case_id == case.pk and not defect.related_use_cases.exists()
            and not defect.comments.exists() and not defect.history.exists() and not defect.jira_key
            and not defect.case_labels.exclude(use_case=case).exists())


def remove_label(label, user):
    """Retire l'étiquette. Retourne 'deleted' (anomalie annulée), 'unlinked', 'kept' ou None."""
    case, sprint, defect = label.use_case, label.sprint, label.defect
    if sprint.is_frozen:
        raise LabelError('Ce sprint est terminé : rouvrez-le pour modifier ses étiquettes.')
    outcome = None
    with transaction.atomic():
        label.delete()
        if defect is not None:
            still_labelled = CaseLabel.objects.filter(defect=defect, use_case=case).exists()
            if _untouched(defect, case) and not still_labelled:
                defect.delete()
                outcome = 'deleted'
            elif not still_labelled and defect.related_use_cases.filter(pk=case.pk).exists():
                defect.related_use_cases.remove(case)
                traceability.sync_defect(defect)
                outcome = 'unlinked'
            else:
                outcome = 'kept'
    _log(case.project, user, 'case_unlabelled',
         f'Étiquette « {CaseLabel.Kind(label.kind).label} » retirée de CAS-{case.case_number:03d} ({sprint.name})'
         + (f' — anomalie {defect.ticket_number} annulée' if outcome == 'deleted' else ''),
         {'sprint_id': str(sprint.id), 'use_case_id': str(case.id), 'kind': label.kind})
    return outcome
