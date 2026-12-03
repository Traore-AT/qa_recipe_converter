"""Espace documentaire d'un projet : dossiers d'environnement, sous-dossiers et documents."""
import os

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from apps.qamanagement.models import ActivityLog, ProjectDocument, ProjectFolder
from apps.teams.models import Project, TeamMember
from tests.test_sprint_separation_jira_import import api, env  # noqa: F401  (fixture)

pytestmark = pytest.mark.django_db


def url(env, path=''):
    return f'{env.base}/{path}'


def create_folder(env, user=None, **data):
    return api(user or env.owner).post(url(env, 'folders/'), data, format='json')


def upload(env, folder_id, *files, user=None, **data):
    files = files or (SimpleUploadedFile('Guide utilisateur.pdf', b'%PDF-1.4 guide', content_type='application/pdf'),)
    return api(user or env.owner).post(url(env, f'folders/{folder_id}/documents/'),
                                       {'files': list(files), **data}, format='multipart')


@pytest.fixture
def viewer(env):
    user = type(env.owner).objects.create_user('viewer', 'v@test.com', 'pass1234')
    TeamMember.objects.create(team=env.team, user=user, role='viewer')
    return user


@pytest.fixture
def recette(env):
    resp = create_folder(env, name='Recette', environment_url='https://recette.example.com/app')
    assert resp.status_code == 201, resp.data
    return resp.data


class TestFolders:
    def test_environment_folder_with_subfolders(self, env, recette):
        assert recette['environment_url'] == 'https://recette.example.com/app'
        guides = create_folder(env, name='Guides utilisateurs', parent=recette['id'])
        assert guides.status_code == 201, guides.data
        create_folder(env, name='Administration', parent=guides.data['id'])
        create_folder(env, name='Préproduction', environment_url='https://preprod.example.com')

        tree = api(env.tester).get(url(env, 'folders/')).data
        assert [f['name'] for f in tree['results']] == ['Préproduction', 'Recette']
        recette_node = tree['results'][1]
        assert recette_node['children'][0]['name'] == 'Guides utilisateurs'
        assert recette_node['children'][0]['children'][0]['name'] == 'Administration'
        assert tree['folders_count'] == 4 and tree['can_write'] is True
        assert ActivityLog.objects.filter(action_type='folder_created').count() == 4

        detail = api(env.owner).get(url(env, f"folders/{guides.data['id']}/")).data
        assert [b['name'] for b in detail['breadcrumb']] == ['Recette', 'Guides utilisateurs']

    @pytest.mark.parametrize('value', ['javascript:alert(1)', 'ftp://x.example.com', 'pas une url'])
    def test_only_http_urls(self, env, value):
        resp = create_folder(env, name='Env', environment_url=value)
        assert resp.status_code == 400 and 'environment_url' in resp.data

    def test_names_are_unique_per_location(self, env, recette):
        assert create_folder(env, name='recette').status_code == 400
        assert create_folder(env, name='Recette', parent=recette['id']).status_code == 201
        assert create_folder(env, name='').status_code == 400
        assert create_folder(env, name='a/b').status_code == 400

    def test_depth_limit_and_no_cycles(self, env):
        parent = None
        for level in range(ProjectFolder.MAX_DEPTH):
            resp = create_folder(env, name=f'N{level}', **({'parent': parent} if parent else {}))
            assert resp.status_code == 201, resp.data
            parent = resp.data['id']
        too_deep = create_folder(env, name='Trop', parent=parent)
        assert too_deep.status_code == 400 and 'parent' in too_deep.data

        root = ProjectFolder.objects.get(name='N0')
        moved = api(env.owner).patch(url(env, f'folders/{root.id}/'), {'parent': parent}, format='json')
        assert moved.status_code == 400

    def test_rename_and_edit_url(self, env, recette):
        resp = api(env.tester).patch(url(env, f"folders/{recette['id']}/"),
                                     {'name': 'Recette V2', 'environment_url': 'http://10.0.0.5:8080'}, format='json')
        assert resp.status_code == 200, resp.data
        assert resp.data['name'] == 'Recette V2' and resp.data['environment_url'] == 'http://10.0.0.5:8080'

    def test_folder_of_another_project_is_invisible(self, env, recette):
        other = Project.objects.create(team=env.team, name='Autre', created_by=env.owner)
        base = f'/api/teams/{env.team.slug}/projects/{other.slug}'
        assert api(env.owner).get(f"{base}/folders/{recette['id']}/").status_code == 404
        assert api(env.owner).post(f'{base}/folders/', {'name': 'X', 'parent': recette['id']},
                                   format='json').status_code == 400


class TestDocuments:
    def test_upload_any_document_type(self, env, recette):
        files = [
            SimpleUploadedFile('Guide.pdf', b'%PDF-1.4', content_type='application/pdf'),
            SimpleUploadedFile('Procédure.docx', b'PK docx', content_type='application/octet-stream'),
            SimpleUploadedFile('Données.xlsx', b'PK xlsx'),
            SimpleUploadedFile('capture.png', b'\x89PNG'),
            SimpleUploadedFile('archive.zip', b'PK zip'),
            SimpleUploadedFile('video.mp4', b'mp4'),
        ]
        resp = upload(env, recette['id'], *files, description='Version 1.2')
        assert resp.status_code == 201, resp.data
        assert resp.data['count'] == 6
        names = {d['original_name']: d for d in resp.data['results']}
        assert names['Procédure.docx']['extension'] == 'docx' and names['Guide.pdf']['previewable'] is True
        assert names['archive.zip']['previewable'] is False and names['Guide.pdf']['description'] == 'Version 1.2'
        doc = ProjectDocument.objects.get(original_name='Procédure.docx')
        assert 'Proc' not in doc.file.name and doc.file.name.startswith(f'project_docs/{env.project.id}/')

        tree = api(env.owner).get(url(env, 'folders/')).data
        assert tree['documents_count'] == 6 and tree['results'][0]['documents_count'] == 6

    def test_executables_empty_and_oversized_files_are_refused(self, env, recette, settings):
        resp = upload(env, recette['id'], SimpleUploadedFile('setup.exe', b'MZ'), SimpleUploadedFile('ok.pdf', b'x'))
        assert resp.status_code == 400 and 'setup.exe' in resp.data['files'][0]
        assert ProjectDocument.objects.count() == 0  # tout ou rien
        assert upload(env, recette['id'], SimpleUploadedFile('vide.pdf', b'')).status_code == 400
        settings.MAX_UPLOAD_SIZE = 10
        assert upload(env, recette['id'], SimpleUploadedFile('gros.pdf', b'x' * 11)).status_code == 400
        assert api(env.owner).post(url(env, f"folders/{recette['id']}/documents/"), {},
                                   format='multipart').status_code == 400

    def test_download_is_authenticated_and_forced(self, env, recette, viewer):
        doc_id = upload(env, recette['id']).data['results'][0]['id']
        resp = api(viewer).get(url(env, f'documents/{doc_id}/download/'))
        assert resp.status_code == 200
        assert b''.join(resp.streaming_content) == b'%PDF-1.4 guide'
        assert 'attachment' in resp['Content-Disposition'] and resp['X-Content-Type-Options'] == 'nosniff'
        inline = api(viewer).get(url(env, f'documents/{doc_id}/download/'), {'inline': '1'})
        assert 'inline' in inline['Content-Disposition'] and inline['Content-Type'] == 'application/pdf'

        html_id = upload(env, recette['id'], SimpleUploadedFile('page.html', b'<script>alert(1)</script>')).data['results'][0]['id']
        html = api(viewer).get(url(env, f'documents/{html_id}/download/'), {'inline': '1'})
        assert 'attachment' in html['Content-Disposition'] and html['Content-Type'] == 'application/octet-stream'

        outsider = type(env.owner).objects.create_user('out', 'o@test.com', 'pass1234')
        assert api(outsider).get(url(env, f'documents/{doc_id}/download/')).status_code == 403

    def test_rename_and_move_document(self, env, recette):
        guides = create_folder(env, name='Guides', parent=recette['id']).data
        doc_id = upload(env, recette['id']).data['results'][0]['id']
        resp = api(env.owner).patch(url(env, f'documents/{doc_id}/'),
                                    {'original_name': 'Guide v2.pdf', 'folder': guides['id']}, format='json')
        assert resp.status_code == 200, resp.data
        assert resp.data['folder'] == guides['id'] and resp.data['original_name'] == 'Guide v2.pdf'
        bad = api(env.owner).patch(url(env, f'documents/{doc_id}/'), {'original_name': 'Guide.exe'}, format='json')
        assert bad.status_code == 400

    def test_deleting_a_folder_removes_its_files(self, env, recette):
        guides = create_folder(env, name='Guides', parent=recette['id']).data
        upload(env, guides['id'])
        path = ProjectDocument.objects.get().file.path
        assert os.path.exists(path)
        assert api(env.owner).delete(url(env, f"folders/{recette['id']}/")).status_code == 204
        assert not ProjectFolder.objects.exists() and not ProjectDocument.objects.exists()
        assert not os.path.exists(path)


class TestPermissions:
    def test_viewer_reads_but_cannot_write(self, env, recette, viewer):
        assert api(viewer).get(url(env, 'folders/')).data['can_write'] is False
        assert create_folder(env, user=viewer, name='X').status_code == 403
        assert upload(env, recette['id'], user=viewer).status_code == 403

    def test_only_author_or_manager_deletes(self, env, recette):
        own = create_folder(env, user=env.tester, name='Perso').data
        doc_id = upload(env, recette['id']).data['results'][0]['id']  # déposé par le propriétaire
        assert api(env.tester).delete(url(env, f'documents/{doc_id}/')).status_code == 403
        assert api(env.tester).delete(url(env, f"folders/{recette['id']}/")).status_code == 403
        assert api(env.tester).delete(url(env, f"folders/{own['id']}/")).status_code == 204
        assert api(env.owner).delete(url(env, f'documents/{doc_id}/')).status_code == 204

    def test_archived_project_is_read_only(self, env, recette):
        Project.objects.filter(pk=env.project.pk).update(status='archived')
        assert create_folder(env, name='Nouveau').status_code == 403
        assert api(env.owner).get(url(env, 'folders/')).status_code == 200
