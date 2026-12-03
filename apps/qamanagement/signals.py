"""
Traçabilité des exécutions : tout changement de statut d'un cas de test — quel que
soit l'écran d'origine (Kanban, recette, API) — est historisé et synchronisé.

Statut par sprint : `ExtractedUseCase.status` est le dernier résultat connu du cas ;
chaque affectation garde le résultat du cas dans SON sprint. Un changement ne met à jour
que le sprint d'exécution (et les affectations hors sprint), jamais les autres sprints.

Les appelants peuvent préciser le contexte via deux attributs transitoires :
    use_case._status_actor   → utilisateur à l'origine du changement
    use_case._status_sprint  → sprint dans lequel le cas a été exécuté
"""
from datetime import timedelta

from django.db.models import Q
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver
from django.utils import timezone

from apps.core.background import run_in_background
from apps.core.models import ExtractedUseCase
from apps.teams.models import ProjectMember, TeamMember
from .models import Defect, ProjectDocument, Sprint, UseCaseAssignment, UseCaseExecution, UseCaseScreenshot
from .notifications import queue_regression, send_sprint_report
from . import traceability

OPEN_SPRINTS = (Sprint.Status.ACTIVE, Sprint.Status.PLANNED)


def _default_sprint(use_case):
    """Sprint ouvert le plus pertinent contenant ce cas (actif en priorité)."""
    sprints = Sprint.objects.filter(assignments__use_case=use_case, status__in=OPEN_SPRINTS)
    return (sprints.filter(status=Sprint.Status.ACTIVE).order_by('-start_date').first()
            or sprints.order_by('-start_date').first())


def is_regression(use_case, old_status, new_status):
    """Un cas régresse s'il échoue alors que son dernier résultat concluant était « Passé »."""
    if new_status != 'Échoué':
        return False
    last = (UseCaseExecution.objects.filter(use_case=use_case, new_status__in=('Passé', 'Échoué'))
            .order_by('-executed_at').values_list('new_status', flat=True).first())
    return (last or old_status) == 'Passé'


@receiver(pre_save, sender=ExtractedUseCase)
def remember_previous_status(sender, instance, raw=False, **kwargs):
    instance._previous_status = instance._previous_jira = None
    if not raw and not instance._state.adding:
        previous = ExtractedUseCase.objects.filter(pk=instance.pk).values_list('status', 'jira_ticket').first()
        if previous:
            instance._previous_status, instance._previous_jira = previous


@receiver(post_save, sender=ExtractedUseCase)
def relink_defects_on_jira_change(sender, instance, created, raw=False, **kwargs):
    """Un cas change de ticket Jira : les anomalies de l'ancien et du nouveau ticket sont re-rattachées."""
    if raw or created or not instance.project_id:
        return
    old = getattr(instance, '_previous_jira', None)
    if old is not None and traceability.keys_of(old) != traceability.keys_of(instance.jira_ticket):
        traceability.sync_cases([instance], extra_keys=traceability.keys_of(old))


@receiver(post_save, sender=ExtractedUseCase)
def track_status_change(sender, instance, created, raw=False, update_fields=None, **kwargs):
    if raw or not instance.project_id:
        return
    if update_fields is not None and 'status' not in update_fields:
        return
    new = instance.status
    old = '' if created else (instance._previous_status or '')
    sprint = getattr(instance, '_status_sprint', None)
    if sprint is not None and not created:
        # Exécution dans un sprint précis (Kanban, import de résultats) : le statut de départ est celui
        # du cas dans ce sprint, qui peut différer de son dernier statut global.
        in_sprint = (UseCaseAssignment.objects.filter(use_case=instance, sprint=sprint)
                     .values_list('status', flat=True).first())
        old = in_sprint if in_sprint is not None else old
    elif not created and old != new:
        # Sans contexte (recette, API) : le sprint ouvert le plus pertinent contenant le cas.
        sprint = _default_sprint(instance)
    if old == new or (created and new == ExtractedUseCase.UCStatus.TO_TEST):
        return

    # Horodatage strictement croissant : deux changements rapprochés restent ordonnés.
    executed_at = timezone.now()
    last = instance.executions.order_by('-executed_at').values_list('executed_at', flat=True).first()
    if last and executed_at <= last:
        executed_at = last + timedelta(microseconds=1)
    execution = UseCaseExecution.objects.create(
        use_case=instance, project_id=instance.project_id, sprint=sprint, executed_at=executed_at,
        old_status=old, new_status=new,
        is_regression=is_regression(instance, old, new),
        executed_by=getattr(instance, '_status_actor', None),
    )
    # Seul le sprint d'exécution suit (s'il est ouvert) : les autres sprints gardent leurs propres résultats.
    scope = Q(sprint__isnull=True)
    if sprint is not None and sprint.status in OPEN_SPRINTS:
        scope |= Q(sprint=sprint)
    UseCaseAssignment.objects.filter(use_case=instance).filter(scope).update(status=new)
    if execution.is_regression:
        queue_regression(execution)


@receiver(post_save, sender=UseCaseAssignment)
def link_defects_to_new_sprint(sender, instance, created, raw=False, update_fields=None, **kwargs):
    """Un cas entre dans un sprint : les anomalies de son ticket Jira y sont suivies en non-régression."""
    if raw or not instance.sprint_id:
        return
    if created or update_fields is None or 'sprint' in update_fields:
        traceability.sync_cases([instance.use_case])


@receiver(pre_save, sender=Defect)
def remember_defect_scope(sender, instance, raw=False, **kwargs):
    instance._previous_scope = None
    if not raw and not instance._state.adding:
        instance._previous_scope = (
            Defect.objects.filter(pk=instance.pk).values_list('sprint_id', 'use_case_id').first())


@receiver(post_save, sender=Defect)
def link_defect_to_sprints(sender, instance, created, raw=False, **kwargs):
    """Sprint de détection et sprints du même ticket Jira, dès que l'anomalie ou son cas change."""
    if raw:
        return
    if created or getattr(instance, '_previous_scope', None) != (instance.sprint_id, instance.use_case_id):
        traceability.sync_defect(instance)


@receiver(m2m_changed, sender=Defect.related_use_cases.through)
def relink_defect_on_related_cases(sender, instance, action, reverse, pk_set=None, **kwargs):
    if action not in ('post_add', 'post_remove', 'post_clear'):
        return
    if not reverse:
        traceability.sync_defect(instance)
    else:  # depuis le cas : `pk_set` désigne les anomalies concernées
        for defect in Defect.objects.filter(pk__in=pk_set or ()):
            traceability.sync_defect(defect)


@receiver(pre_save, sender=Sprint)
def freeze_results_on_completion(sender, instance, raw=False, **kwargs):
    """Repère la clôture d'un sprint (ses affectations portent déjà leurs résultats, désormais figés)."""
    instance._just_completed = False
    if raw or instance._state.adding or not instance.is_frozen:
        return
    previous = Sprint.objects.filter(pk=instance.pk).first()
    instance._just_completed = bool(previous and not previous.is_frozen)


@receiver(post_save, sender=Sprint)
def send_report_on_completion(sender, instance, raw=False, **kwargs):
    if not raw and getattr(instance, '_just_completed', False):
        instance._just_completed = False
        run_in_background(send_sprint_report, instance.pk)


@receiver(post_delete, sender=UseCaseScreenshot)
def delete_screenshot_file(sender, instance, **kwargs):
    _delete_file(instance.image)


@receiver(post_delete, sender=Defect)
def delete_defect_attachment(sender, instance, **kwargs):
    _delete_file(instance.attachment)


@receiver(post_delete, sender=ProjectDocument)
def delete_project_document_file(sender, instance, **kwargs):
    """Document supprimé (seul ou avec son dossier / son projet) : son fichier l'est aussi."""
    _delete_file(instance.file)


def _delete_file(field_file):
    """Supprime le fichier stocké une fois la suppression en base validée."""
    if field_file and field_file.name:
        storage, name = field_file.storage, field_file.name
        run_in_background(storage.delete, name)


def _drop_duplicate(assignment, survivor):
    """Supprime une affectation en double sans perdre ses captures d'écran."""
    UseCaseScreenshot.objects.filter(assignment=assignment).update(assignment=survivor)
    assignment.delete()


@receiver(pre_delete, sender=Sprint)
def merge_assignments_before_sprint_delete(sender, instance, **kwargs):
    """Évite une collision d'unicité quand les affectations repassent « hors sprint »."""
    for assignment in list(instance.assignments.filter(assigned_to__isnull=False)):
        survivor = UseCaseAssignment.objects.filter(
            use_case_id=assignment.use_case_id, assigned_to_id=assignment.assigned_to_id, sprint__isnull=True,
        ).first()
        if survivor:
            _drop_duplicate(assignment, survivor)


@receiver(pre_delete, sender=ProjectMember)
def release_member_cases(sender, instance, **kwargs):
    """Le cas reste dans le sprint (non assigné) ; une copie assignée à un autre membre prime."""
    for assignment in list(instance.uc_assignments.all()):
        survivor = UseCaseAssignment.objects.filter(
            use_case_id=assignment.use_case_id, sprint_id=assignment.sprint_id,
        ).exclude(pk=assignment.pk).first()
        if survivor:
            _drop_duplicate(assignment, survivor)


@receiver(pre_delete, sender=TeamMember)
def leave_team_projects(sender, instance, **kwargs):
    """Quitter l'équipe retire aussi l'accès à ses projets."""
    for member in ProjectMember.objects.filter(project__team_id=instance.team_id, user_id=instance.user_id):
        member.delete()
