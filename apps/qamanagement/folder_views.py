"""
Espace documentaire d'un projet : dossiers d'environnement de test et documents (guides utilisateurs…).

- un dossier peut porter l'URL d'un environnement de test, que l'interface copie en un clic ;
- chaque dossier peut contenir des sous-dossiers (jusqu'à `ProjectFolder.MAX_DEPTH` niveaux) et des
  documents de tout type, à l'exception des exécutables et scripts ;
- les fichiers ne sont jamais servis par leur URL de stockage : le téléchargement passe par l'API, qui
  vérifie l'accès au projet et force le téléchargement (affichage dans le navigateur réservé aux PDF,
  images et textes, avec un type déterminé par le serveur).

Droits : lecture pour quiconque voit le projet ; création, renommage et dépôt pour les membres
(pas les lecteurs, pas sur un projet archivé) ; suppression par l'auteur ou un gestionnaire du projet.
"""
import mimetypes
import os

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, Sum
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.teams.permissions import can_manage_project, can_write_project
from apps.teams.serializers import UserPublicSerializer
from .models import ProjectDocument, ProjectFolder
from .views import _get_team_and_project, _log_activity, _require_write

# Exécutables et scripts : un guide utilisateur n'en a jamais besoin, et ils exposeraient les testeurs.
BLOCKED_EXTENSIONS = {
    '.exe', '.msi', '.bat', '.cmd', '.com', '.scr', '.pif', '.cpl', '.dll', '.sys', '.ps1', '.psm1',
    '.vbs', '.vbe', '.js', '.jse', '.wsf', '.wsh', '.hta', '.jar', '.sh', '.app', '.dmg', '.apk',
    '.reg', '.lnk', '.msp', '.gadget',
}
# Affichables dans le navigateur sans risque (le type est déterminé par le serveur, pas par le client).
INLINE_TYPES = {
    '.pdf': 'application/pdf', '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
    '.gif': 'image/gif', '.webp': 'image/webp', '.txt': 'text/plain; charset=utf-8',
}
MAX_FILES_PER_UPLOAD = 20


def max_document_size():
    return getattr(settings, 'MAX_UPLOAD_SIZE', 50 * 1024 * 1024)


def _can_delete(user, project, author_id):
    return can_manage_project(user, project) or (author_id == user.id and can_write_project(user, project))


# ─────────────────────────────────────────────────────────────────────────────
# Sérialisation
# ─────────────────────────────────────────────────────────────────────────────

class ProjectDocumentSerializer(serializers.ModelSerializer):
    uploaded_by_user = UserPublicSerializer(source='uploaded_by', read_only=True)
    folder = serializers.CharField(source='folder_id', read_only=True)
    extension = serializers.SerializerMethodField()
    previewable = serializers.SerializerMethodField()
    can_delete = serializers.SerializerMethodField()

    class Meta:
        model = ProjectDocument
        fields = ['id', 'folder', 'original_name', 'extension', 'size', 'content_type', 'description',
                  'previewable', 'uploaded_by_user', 'uploaded_at', 'can_delete']
        read_only_fields = fields

    def get_extension(self, obj):
        return os.path.splitext(obj.original_name)[1].lower().lstrip('.')

    def get_previewable(self, obj):
        return os.path.splitext(obj.original_name)[1].lower() in INLINE_TYPES

    def get_can_delete(self, obj):
        request = self.context.get('request')
        project = self.context.get('project')
        return bool(request and project and _can_delete(request.user, project, obj.uploaded_by_id))


class ProjectFolderWriteSerializer(serializers.ModelSerializer):
    parent = serializers.PrimaryKeyRelatedField(queryset=ProjectFolder.objects.all(), required=False, allow_null=True)

    class Meta:
        model = ProjectFolder
        fields = ['name', 'description', 'environment_url', 'parent']
        extra_kwargs = {'environment_url': {'validators': []}}
        validators = []  # unicité du nom contrôlée dans validate(), sans tenir compte de la casse

    def validate_name(self, value):
        value = ' '.join(value.split())
        if not value:
            raise serializers.ValidationError('Le nom du dossier est obligatoire.')
        if any(c in value for c in '/\\'):
            raise serializers.ValidationError('Le nom ne peut pas contenir « / » ni « \\ ».')
        return value

    def validate_environment_url(self, value):
        value = (value or '').strip()
        if value:
            serializers.URLField().run_validators(value)
            if not value.lower().startswith(('http://', 'https://')):
                raise serializers.ValidationError("L'URL doit commencer par http:// ou https://.")
        return value

    def validate_parent(self, parent):
        if parent is None:
            return None
        if parent.project_id != self.context['project'].id:
            raise serializers.ValidationError('Le dossier parent doit appartenir à ce projet.')
        if self.instance:
            if parent.pk == self.instance.pk or self.instance in parent.ancestors():
                raise serializers.ValidationError('Un dossier ne peut pas être déplacé dans lui-même ni dans un de ses sous-dossiers.')
        return parent

    def validate(self, attrs):
        project = self.context['project']
        parent = attrs.get('parent', getattr(self.instance, 'parent', None))
        name = attrs.get('name', getattr(self.instance, 'name', ''))
        depth = (parent.depth if parent else 0) + 1 + (_subtree_height(self.instance) if self.instance else 0)
        if depth > ProjectFolder.MAX_DEPTH:
            raise serializers.ValidationError(
                {'parent': f'Profondeur maximale atteinte ({ProjectFolder.MAX_DEPTH} niveaux de dossiers).'})
        siblings = ProjectFolder.objects.filter(project=project, parent=parent, name__iexact=name)
        if self.instance:
            siblings = siblings.exclude(pk=self.instance.pk)
        if siblings.exists():
            raise serializers.ValidationError({'name': f'Un dossier « {name} » existe déjà à cet emplacement.'})
        return attrs


def _subtree_height(folder):
    """Nombre de niveaux sous `folder` (0 s'il n'a pas de sous-dossier)."""
    children = list(folder.children.all())
    return 1 + max(_subtree_height(c) for c in children) if children else 0


class DocumentUpdateSerializer(serializers.ModelSerializer):
    folder = serializers.PrimaryKeyRelatedField(queryset=ProjectFolder.objects.all(), required=False)

    class Meta:
        model = ProjectDocument
        fields = ['original_name', 'description', 'folder']

    def validate_original_name(self, value):
        value = value.strip()
        if not value or any(c in value for c in '/\\'):
            raise serializers.ValidationError('Nom de fichier invalide.')
        old_ext = os.path.splitext(self.instance.original_name)[1].lower()
        if os.path.splitext(value)[1].lower() != old_ext:
            raise serializers.ValidationError("L'extension du fichier ne peut pas être modifiée.")
        return value

    def validate_folder(self, folder):
        if folder.project_id != self.context['project'].id:
            raise serializers.ValidationError('Le dossier doit appartenir à ce projet.')
        return folder


def folder_tree(project, request):
    """Arborescence complète du projet : dossiers imbriqués, avec leurs documents."""
    folders = list(ProjectFolder.objects.filter(project=project).select_related('created_by'))
    documents = ProjectDocument.objects.filter(folder__project=project).select_related('uploaded_by')
    by_folder = {}
    context = {'request': request, 'project': project}
    for doc in documents:
        by_folder.setdefault(doc.folder_id, []).append(ProjectDocumentSerializer(doc, context=context).data)
    nodes = {f.pk: _folder_data(f, request, project, by_folder.get(f.pk, [])) for f in folders}
    roots = []
    for folder in sorted(folders, key=lambda f: f.name.lower()):
        (nodes[folder.parent_id]['children'] if folder.parent_id else roots).append(nodes[folder.pk])
    for node in nodes.values():
        node['documents_count'] = _count(node, 'documents')
        node['total_size'] = _size(node)
    return roots


def _count(node, key):
    return len(node[key]) + sum(_count(child, key) for child in node['children'])


def _size(node):
    return sum(d['size'] for d in node['documents']) + sum(_size(child) for child in node['children'])


def _folder_data(folder, request, project, documents):
    return {
        'id': str(folder.pk), 'parent': str(folder.parent_id) if folder.parent_id else None,
        'name': folder.name, 'description': folder.description, 'environment_url': folder.environment_url,
        'created_by_user': UserPublicSerializer(folder.created_by).data if folder.created_by else None,
        'created_at': folder.created_at, 'updated_at': folder.updated_at,
        'can_delete': _can_delete(request.user, project, folder.created_by_id),
        'documents': documents, 'children': [],
    }


# ─────────────────────────────────────────────────────────────────────────────
# Vues
# ─────────────────────────────────────────────────────────────────────────────

class _FolderAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def context(self, slug, project_slug):
        team, project = _get_team_and_project(slug, project_slug, self.request.user)
        return team, project

    def folder(self, project, folder_id):
        return get_object_or_404(ProjectFolder.objects.select_related('parent'), project=project, pk=folder_id)

    def document(self, project, document_id):
        return get_object_or_404(ProjectDocument.objects.select_related('folder'), folder__project=project,
                                 pk=document_id)


class ProjectFolderListCreateView(_FolderAPIView):
    parser_classes = [JSONParser]

    def get(self, request, slug, project_slug):
        _, project = self.context(slug, project_slug)
        totals = ProjectDocument.objects.filter(folder__project=project).aggregate(count=Count('id'), size=Sum('size'))
        return Response({
            'results': folder_tree(project, request),
            'folders_count': ProjectFolder.objects.filter(project=project).count(),
            'documents_count': totals['count'], 'total_size': totals['size'] or 0,
            'can_write': can_write_project(request.user, project),
            'max_depth': ProjectFolder.MAX_DEPTH,
            'max_file_size': max_document_size(),
            'blocked_extensions': sorted(BLOCKED_EXTENSIONS),
        })

    def post(self, request, slug, project_slug):
        team, project = self.context(slug, project_slug)
        _require_write(request.user, project)
        s = ProjectFolderWriteSerializer(data=request.data, context={'project': project})
        s.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                folder = s.save(project=project, created_by=request.user)
        except IntegrityError:
            return Response({'name': ['Un dossier de ce nom existe déjà à cet emplacement.']},
                            status=status.HTTP_400_BAD_REQUEST)
        _log_activity(project, team, request.user, 'folder_created', f'Dossier « {folder} » créé',
                      metadata={'folder_id': str(folder.pk)})
        return Response(_folder_data(folder, request, project, []), status=status.HTTP_201_CREATED)


class ProjectFolderDetailView(_FolderAPIView):
    parser_classes = [JSONParser]

    def get(self, request, slug, project_slug, folder_id):
        _, project = self.context(slug, project_slug)
        folder = self.folder(project, folder_id)
        node = next(_find(folder_tree(project, request), str(folder.pk)))
        node['breadcrumb'] = [{'id': str(f.pk), 'name': f.name} for f in folder.ancestors(include_self=True)]
        return Response(node)

    def patch(self, request, slug, project_slug, folder_id):
        team, project = self.context(slug, project_slug)
        _require_write(request.user, project)
        folder = self.folder(project, folder_id)
        s = ProjectFolderWriteSerializer(folder, data=request.data, partial=True, context={'project': project})
        s.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                s.save()
        except IntegrityError:
            return Response({'name': ['Un dossier de ce nom existe déjà à cet emplacement.']},
                            status=status.HTTP_400_BAD_REQUEST)
        return self.get(request, slug, project_slug, folder_id)

    def delete(self, request, slug, project_slug, folder_id):
        team, project = self.context(slug, project_slug)
        _require_write(request.user, project)
        folder = self.folder(project, folder_id)
        if not _can_delete(request.user, project, folder.created_by_id):
            raise PermissionDenied("Seul l'auteur du dossier ou un gestionnaire du projet peut le supprimer.")
        label = str(folder)
        folder.delete()  # sous-dossiers et documents (fichiers compris) supprimés en cascade
        _log_activity(project, team, request.user, 'folder_deleted', f'Dossier « {label} » supprimé')
        return Response(status=status.HTTP_204_NO_CONTENT)


def _find(nodes, folder_id):
    for node in nodes:
        if node['id'] == folder_id:
            yield node
        yield from _find(node['children'], folder_id)


class FolderDocumentUploadView(_FolderAPIView):
    """Dépose un ou plusieurs fichiers (champ `files`, répété) dans un dossier."""
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, slug, project_slug, folder_id):
        team, project = self.context(slug, project_slug)
        _require_write(request.user, project)
        folder = self.folder(project, folder_id)
        files = request.FILES.getlist('files') or request.FILES.getlist('file')
        if not files:
            return Response({'files': ['Sélectionnez au moins un fichier.']}, status=status.HTTP_400_BAD_REQUEST)
        if len(files) > MAX_FILES_PER_UPLOAD:
            return Response({'files': [f'{MAX_FILES_PER_UPLOAD} fichiers au maximum par envoi.']},
                            status=status.HTTP_400_BAD_REQUEST)
        errors = [e for e in (_upload_error(f) for f in files) if e]
        if errors:
            return Response({'files': errors}, status=status.HTTP_400_BAD_REQUEST)
        description = str(request.data.get('description', '')).strip()[:300]

        created = []
        try:
            with transaction.atomic():
                for upload in files:
                    name = os.path.basename(upload.name).strip()[:255]
                    created.append(ProjectDocument.objects.create(
                        folder=folder, file=upload, original_name=name, size=upload.size,
                        content_type=(mimetypes.guess_type(name)[0] or 'application/octet-stream')[:150],
                        description=description, uploaded_by=request.user))
        except Exception:
            for doc in created:  # aucun fichier orphelin si l'enregistrement échoue
                doc.file.storage.delete(doc.file.name)
            raise
        _log_activity(project, team, request.user, 'documents_uploaded',
                      f'{len(created)} document(s) ajouté(s) dans « {folder} »',
                      metadata={'folder_id': str(folder.pk)})
        context = {'request': request, 'project': project}
        return Response({'results': ProjectDocumentSerializer(created, many=True, context=context).data,
                         'count': len(created)}, status=status.HTTP_201_CREATED)


def _upload_error(upload):
    name = os.path.basename(upload.name or '').strip()
    ext = os.path.splitext(name)[1].lower()
    if not name:
        return 'Fichier sans nom.'
    if ext in BLOCKED_EXTENSIONS:
        return f'« {name} » : les exécutables et scripts ({ext}) ne sont pas acceptés.'
    if upload.size == 0:
        return f'« {name} » est vide.'
    if upload.size > max_document_size():
        return f'« {name} » dépasse la taille maximale de {max_document_size() // (1024 * 1024)} Mo.'
    return None


class ProjectDocumentDetailView(_FolderAPIView):
    parser_classes = [JSONParser]

    def patch(self, request, slug, project_slug, document_id):
        _, project = self.context(slug, project_slug)
        _require_write(request.user, project)
        doc = self.document(project, document_id)
        s = DocumentUpdateSerializer(doc, data=request.data, partial=True, context={'project': project})
        s.is_valid(raise_exception=True)
        s.save()
        return Response(ProjectDocumentSerializer(doc, context={'request': request, 'project': project}).data)

    def delete(self, request, slug, project_slug, document_id):
        team, project = self.context(slug, project_slug)
        _require_write(request.user, project)
        doc = self.document(project, document_id)
        if not _can_delete(request.user, project, doc.uploaded_by_id):
            raise PermissionDenied("Seul l'auteur du document ou un gestionnaire du projet peut le supprimer.")
        label = f'{doc.original_name} ({doc.folder})'
        doc.delete()
        _log_activity(project, team, request.user, 'document_deleted', f'Document « {label} » supprimé')
        return Response(status=status.HTTP_204_NO_CONTENT)


class ProjectDocumentDownloadView(_FolderAPIView):
    """Téléchargement (`?inline=1` : affichage dans le navigateur pour les PDF, images et textes)."""

    def get(self, request, slug, project_slug, document_id):
        _, project = self.context(slug, project_slug)
        doc = self.document(project, document_id)
        ext = os.path.splitext(doc.original_name)[1].lower()
        inline = request.query_params.get('inline') in ('1', 'true') and ext in INLINE_TYPES
        try:
            handle = doc.file.open('rb')
        except (FileNotFoundError, OSError):
            return Response({'error': 'Fichier introuvable sur le stockage.'}, status=status.HTTP_404_NOT_FOUND)
        response = FileResponse(handle, as_attachment=not inline, filename=doc.original_name,
                                content_type=INLINE_TYPES.get(ext) if inline else 'application/octet-stream')
        response['X-Content-Type-Options'] = 'nosniff'  # le navigateur ne devine jamais un autre type
        return response
