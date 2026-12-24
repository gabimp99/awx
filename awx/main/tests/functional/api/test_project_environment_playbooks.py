import os
import subprocess
from unittest import mock

import git
import pytest

from awx.api.versioning import reverse
from awx.main.models import (
    Job,
    JobTemplate,
    Project,
    ProjectEnvironment,
    ProjectEnvironmentVersion,
    ProjectUpdate,
    Schedule,
    WorkflowJob,
    WorkflowJobNode,
    WorkflowJobTemplate,
)
from awx.main.tasks.jobs import RunProjectUpdate
from awx.main.utils.ansible import get_playbooks_from_git

RRULE = 'DTSTART:20301202T000000Z RRULE:FREQ=DAILY;INTERVAL=1'
PLAY = '- hosts: all\n'


@pytest.fixture(autouse=True)
def no_dispatcher():
    with mock.patch('awx.main.models.unified_jobs.UnifiedJob.signal_start', return_value=True):
        yield


@pytest.fixture
def add_environment(project):
    def rf(name, scm_branch=None, status='successful', playbook_files=('helloworld.yml',), **kwargs):
        env = project.environments.create(name=name, scm_branch=scm_branch or name, **kwargs)
        ProjectEnvironment.objects.filter(pk=env.pk).update(status=status, playbook_files=list(playbook_files))
        env.refresh_from_db()
        return env

    return rf


@pytest.fixture
def jt(project, inventory):
    return JobTemplate.objects.create(
        name='deploy', project=project, inventory=inventory, playbook='helloworld.yml', ask_project_environment_on_launch=True, ask_inventory_on_launch=True
    )


@pytest.fixture
def prod_inventory(inventory_factory):
    return inventory_factory('prod-inv')


@pytest.fixture
def locked(add_environment, prod_inventory):
    return add_environment('production', 'v1', inventory=prod_inventory, locked=True)


def jt_url(jt, name='detail'):
    return reverse(f'api:job_template_{name}', kwargs={'pk': jt.pk})


def env_url(env, name='detail'):
    return reverse(f'api:project_environment_{name}', kwargs={'pk': env.pk})


@pytest.mark.django_db
class TestPlaybookRule:
    def test_job_template(self, patch, jt, add_environment, admin_user):
        good, bad = add_environment('good'), add_environment('bad', playbook_files=['other.yml'])
        r = patch(jt_url(jt), {'project_environment': bad.pk}, admin_user, expect=400)
        assert 'Playbook helloworld.yml is not in branch bad' in str(r.data['project_environment'])
        patch(jt_url(jt), {'project_environment': bad.pk, 'playbook': 'other.yml'}, admin_user, expect=200)
        assert 'project_environment' in patch(jt_url(jt), {'playbook': 'helloworld.yml'}, admin_user, expect=400).data
        patch(jt_url(jt), {'project_environment': good.pk, 'playbook': 'helloworld.yml'}, admin_user, expect=200)

    def test_allow_override_does_not_skip_it(self, patch, project, jt, add_environment, admin_user):
        project.allow_override = True
        project.save()
        bad = add_environment('bad', playbook_files=['other.yml'])
        patch(jt_url(jt), {'project_environment': bad.pk}, admin_user, expect=400)

    @pytest.mark.parametrize('status, message', [('failed', 'failed'), ('pending', 'not known yet'), ('never updated', 'not known yet')])
    def test_unknown_playbooks(self, patch, post, jt, add_environment, admin_user, status, message):
        env = add_environment('x', status=status, playbook_files=[])
        assert message in str(patch(jt_url(jt), {'project_environment': env.pk}, admin_user, expect=400).data['project_environment'])
        post(jt_url(jt, 'launch'), {'project_environment': env.pk}, admin_user, expect=201)  # the job updates the branch

    def test_other_fields_can_be_edited(self, patch, jt, add_environment, admin_user):
        jt.project_environment = add_environment('bad', playbook_files=[])
        jt.save()
        patch(jt_url(jt), {'description': 'foo'}, admin_user, expect=200)

    def test_prompted_environment(self, patch, jt, add_environment, admin_user):
        """Without a default environment, the playbook has to be in one of the branches"""
        env = add_environment('x', playbook_files=['only_x.yml'])
        patch(jt_url(jt), {'playbook': 'only_x.yml'}, admin_user, expect=200)
        assert 'playbook' in patch(jt_url(jt), {'playbook': 'typo.yml'}, admin_user, expect=400).data
        ProjectEnvironment.objects.filter(pk=env.pk).update(status='pending')
        patch(jt_url(jt), {'playbook': 'maybe_x.yml'}, admin_user, expect=200)

    def test_launch_schedule_and_node(self, post, jt, add_environment, organization, admin_user):
        bad = add_environment('bad', playbook_files=['other.yml'])
        data = {'project_environment': bad.pk}
        assert 'project_environment' in post(jt_url(jt, 'launch'), data, admin_user, expect=400).data
        assert 'project_environment' in post(jt_url(jt, 'schedules_list'), dict(data, name='s', rrule=RRULE), admin_user, expect=400).data
        wfjt = WorkflowJobTemplate.objects.create(name='wf', organization=organization)
        url = reverse('api:workflow_job_template_workflow_nodes_list', kwargs={'pk': wfjt.pk})
        assert 'project_environment' in post(url, dict(data, unified_job_template=jt.pk), admin_user, expect=400).data
        r = post(reverse('api:bulk_job_launch'), {'jobs': [dict(data, unified_job_template=jt.pk, identifier='a')]}, admin_user, expect=400)
        assert 'project_environment' in r.data['jobs']['a']

    def test_launch_with_other_branch(self, post, project, jt, add_environment, admin_user):
        project.allow_override = jt.ask_scm_branch_on_launch = True
        project.save()
        jt.save()
        bad = add_environment('bad', playbook_files=['other.yml'])
        post(jt_url(jt, 'launch'), {'project_environment': bad.pk, 'scm_branch': 'fix'}, admin_user, expect=201)

    def test_playbooks_endpoint(self, get, add_environment, admin_user, rando):
        env = add_environment('x', playbook_files=['a.yml', 'b.yml'])
        assert get(env_url(env), admin_user, expect=200).data['related']['playbooks'] == env_url(env, 'playbooks')
        assert get(env_url(env, 'playbooks'), admin_user, expect=200).data == ['a.yml', 'b.yml']
        get(env_url(env, 'playbooks'), rando, expect=403)


@pytest.mark.django_db
class TestLocked:
    def test_needs_inventory(self, post, patch, project, locked, inventory, admin_user):
        url = reverse('api:project_environments_list', kwargs={'pk': project.pk})
        data = {'name': 'x', 'scm_branch': 'x', 'locked': True}
        assert 'inventory' in post(url, data, admin_user, expect=400).data
        assert post(url, dict(data, inventory=inventory.pk), admin_user, expect=201).data['locked'] is True
        assert 'inventory' in patch(env_url(locked), {'inventory': None}, admin_user, expect=400).data
        patch(env_url(locked), {'inventory': None, 'locked': False}, admin_user, expect=200)

    def test_launch(self, post, jt, locked, prod_inventory, inventory, admin_user):
        url = jt_url(jt, 'launch')
        r = post(url, {'project_environment': locked.pk, 'inventory': inventory.pk}, admin_user, expect=400)
        assert 'is locked' in str(r.data['inventory'])
        for data in ({}, {'inventory': prod_inventory.pk}):
            r = post(url, dict(data, project_environment=locked.pk), admin_user, expect=201)
            assert (r.data['inventory'], r.data['scm_branch']) == (prod_inventory.pk, 'v1')
        assert post(url, {'inventory': inventory.pk}, admin_user, expect=201).data['inventory'] == inventory.pk  # another environment

    def test_branch(self, post, project, jt, locked, admin_user):
        project.allow_override = jt.ask_scm_branch_on_launch = True
        project.save()
        jt.save()
        r = post(jt_url(jt, 'launch'), {'project_environment': locked.pk, 'scm_branch': 'untested'}, admin_user, expect=400)
        assert 'scm_branch' in r.data
        post(jt_url(jt, 'launch'), {'project_environment': locked.pk, 'scm_branch': 'v1'}, admin_user, expect=201)

    def test_launch_info(self, get, jt, locked, admin_user):
        assert get(jt_url(jt, 'launch'), admin_user, expect=200).data['ask_inventory_on_launch'] is True
        data = get(f"{jt_url(jt, 'launch')}?project_environment={locked.pk}", admin_user, expect=200).data
        assert (data['ask_inventory_on_launch'], data['defaults']['inventory']['name']) == (False, 'prod-inv')
        assert data['ask_project_environment_on_launch'] is True

    def test_saved_prompts(self, post, jt, locked, inventory, organization, admin_user):
        data = {'project_environment': locked.pk, 'inventory': inventory.pk}
        assert 'inventory' in post(jt_url(jt, 'schedules_list'), dict(data, name='s', rrule=RRULE), admin_user, expect=400).data
        r = post(reverse('api:bulk_job_launch'), {'jobs': [dict(data, unified_job_template=jt.pk, identifier='a')]}, admin_user, expect=400)
        assert 'inventory' in r.data['jobs']['a']

    def test_locked_after_saving_prompts(self, jt, add_environment, inventory, prod_inventory):
        """Schedules, workflows and relaunches of before are still launched, but only where it is allowed"""
        env = add_environment('production', inventory=prod_inventory)
        schedule = Schedule.objects.create(name='s', unified_job_template=jt, rrule=RRULE, project_environment=env, inventory=inventory)
        node = WorkflowJobNode.objects.create(
            workflow_job=WorkflowJob.objects.create(name='wf', inventory=inventory), unified_job_template=jt, project_environment=env
        )
        old_job = jt.create_unified_job(project_environment=env, inventory=inventory)
        assert old_job.inventory == inventory
        ProjectEnvironment.objects.filter(pk=env.pk).update(locked=True)

        schedule = Schedule.objects.get(pk=schedule.pk)
        assert jt.create_unified_job(**schedule.get_job_kwargs()).inventory == prod_inventory
        node = WorkflowJobNode.objects.get(pk=node.pk)
        assert jt.create_unified_job(**node.get_job_kwargs()).inventory == prod_inventory
        job = Job.objects.get(pk=old_job.pk).copy_unified_job()
        assert job.inventory == prod_inventory
        assert 'inventory' not in job.launch_config.prompts_dict()


@pytest.mark.django_db
class TestUpdateOnSave:
    @pytest.fixture(autouse=True)
    def update_of_project(self, project):
        project.project_updates.all().delete()

    def create(self, post, project, user, **data):
        r = post(reverse('api:project_environments_list', kwargs={'pk': project.pk}), dict({'name': 'x', 'scm_branch': 'x'}, **data), user, expect=201)
        return ProjectEnvironment.objects.get(pk=r.data['id'])

    def test_updates_only_the_branch(self, post, patch, project, admin_user):
        env = self.create(post, project, admin_user)
        assert env.status == 'pending'
        update = ProjectUpdate.objects.get()
        # job_type run is what keeps the revision and the status of the project as they are
        assert (update.job_type, update.job_tags, update.scm_branch, update.branch_override) == ('run', 'update_git', 'x', True)
        patch(env_url(env), {'description': 'foo'}, admin_user, expect=200)
        assert ProjectUpdate.objects.count() == 1
        patch(env_url(env), {'scm_branch': 'y'}, admin_user, expect=200)
        assert ProjectUpdate.objects.filter(scm_branch='y').count() == 1

    def test_retry(self, patch, add_environment, admin_user):
        env = add_environment('x', status='failed')
        ProjectUpdate.objects.all().delete()
        assert patch(env_url(env), {'description': 'foo'}, admin_user, expect=200).data['status'] == 'pending'
        assert ProjectUpdate.objects.count() == 1

    def test_default_branch(self, post, project, admin_user):
        Project.objects.filter(pk=project.pk).update(scm_branch='main')
        env = self.create(post, project, admin_user, scm_branch='main')
        assert (env.status, env.playbook_files) == ('successful', project.playbook_files)
        assert not ProjectUpdate.objects.exists()

    def test_project_not_updated_yet(self, post, project, admin_user):
        Project.objects.filter(pk=project.pk).update(scm_revision='')
        assert self.create(post, project, admin_user).status == 'never updated'
        assert not ProjectUpdate.objects.exists()


@pytest.fixture
def checkout(tmp_path):
    """A clone, like the ones that project updates leave in the projects folder"""

    def run(*args, cwd):
        env = {**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_SYSTEM': '/dev/null'}
        for role in ('AUTHOR', 'COMMITTER'):
            env.update({f'GIT_{role}_NAME': 'x', f'GIT_{role}_EMAIL': 'x@example.org'})
        return subprocess.run(['git', *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()

    origin = tmp_path / 'origin'
    origin.mkdir()
    run('init', '-b', 'main', cwd=origin)

    def commit(files, *args):
        for name, content in files.items():
            path = origin / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        run('add', '-A', cwd=origin)
        run('commit', '-m', 'x', cwd=origin)

    commit({'site.yml': PLAY})
    run('checkout', '-b', 'develop', cwd=origin)
    commit(
        {
            'play/new.yaml': '---\n- import_playbook: ../site.yml\n',
            'vault.yml': '$ANSIBLE_VAULT;1.1;AES256\n00\n',
            'vars.yml': 'a: 1\n',
            'readme.md': PLAY,
            'roles/x/tasks/main.yml': PLAY,
            'latin.yml': '# \udce9\n'.encode('utf-8', 'surrogateescape').decode('latin-1') + PLAY,
        }
    )
    (origin / 'link.yml').symlink_to('play/new.yaml')
    (origin / 'linked').symlink_to('play')
    (origin / 'loop.yml').symlink_to('loop.yml')
    (origin / 'outside.yml').symlink_to('/etc/hostname')
    commit({'only_v1.yml': PLAY})
    run('tag', '-a', 'v1', '-m', 'x', cwd=origin)
    run('rm', 'site.yml', cwd=origin)
    commit({'feature/x.yml': PLAY})
    run('branch', 'feature/a', cwd=origin)
    run('checkout', 'main', cwd=origin)
    path = tmp_path / 'clone'
    run('clone', str(origin), str(path), cwd=tmp_path)
    return path


class TestGitPlaybooks:
    V1 = ['latin.yml', 'link.yml', 'only_v1.yml', 'play/new.yaml', 'site.yml', 'vault.yml']

    @pytest.mark.django_db
    @pytest.mark.parametrize('follow_links', [True, False])
    def test_same_as_checkout(self, checkout, settings, follow_links):
        settings.AWX_SHOW_PLAYBOOK_LINKS = follow_links
        with git.Repo(checkout) as repo:
            for reference in ('main', 'develop', 'v1', 'feature/a'):
                playbooks = get_playbooks_from_git(str(checkout), reference, follow_links=follow_links)
                assert ('linked/new.yaml' in playbooks) is (follow_links and reference != 'main')
                repo.git.checkout(reference)
                with mock.patch.object(Project, 'get_project_path', return_value=str(checkout)):
                    assert playbooks == Project(scm_type='git').playbooks

    def test_references(self, checkout):
        assert get_playbooks_from_git(str(checkout), 'main') == ['site.yml']
        assert get_playbooks_from_git(str(checkout), 'v1') == self.V1
        assert get_playbooks_from_git(str(checkout), 'refs/tags/v1') == self.V1
        with git.Repo(checkout) as repo:
            commit = repo.commit('v1').hexsha
        assert get_playbooks_from_git(str(checkout), commit) == self.V1
        assert get_playbooks_from_git(str(checkout), commit[:8]) == self.V1
        for reference in ('nope', 'HEAD~100', '--help', 'f' * 40):
            assert get_playbooks_from_git(str(checkout), reference) is None

    def test_ignores_stale_local_branch(self, checkout):
        with git.Repo(checkout) as repo:
            repo.git.branch('old')
        assert get_playbooks_from_git(str(checkout), 'old') is None


@pytest.mark.django_db
class TestProjectUpdateHook:
    def run_hook(self, update, checkout, status='successful'):
        task = RunProjectUpdate()
        task.instance = update
        task.runner_callback = mock.Mock(playbook_new_revision='a' * 40)
        with (
            mock.patch.object(Project, 'get_project_path', return_value=str(checkout)),
            mock.patch.object(ProjectUpdate, 'get_cache_path', return_value=str(checkout.parent / 'cache')),
            mock.patch.object(task, 'release_lock'),
            mock.patch.object(task, 'clear_project_cache'),
            mock.patch.object(task, '_sync_requirements_cache'),
        ):
            task.post_run_hook(update, status)

    def test_a_broken_environment_only_affects_itself(self, project, add_environment, checkout):
        envs = {name: add_environment(name, status='pending', playbook_files=[]) for name in ('develop', 'v1', 'deleted-branch')}
        update = project.create_project_update()
        self.run_hook(update, checkout)
        for env in envs.values():
            env.refresh_from_db()
        assert {name: env.status for name, env in envs.items()} == {'develop': 'successful', 'v1': 'successful', 'deleted-branch': 'failed'}
        assert 'only_v1.yml' in envs['v1'].playbook_files
        project.refresh_from_db()
        assert project.playbook_files == ['site.yml']

        # If the update of the project fails, what was known is kept
        for status in ('failed', 'error', 'canceled'):
            self.run_hook(update, checkout.parent / 'missing', status=status)
            envs['v1'].refresh_from_db()
            assert envs['v1'].status == 'successful'

    def test_references_that_are_not_fetched(self, project, add_environment, checkout):
        """The update of the project does not say anything about them, so they need their own"""
        known = add_environment('refs/pull/1/head')
        new = add_environment('refs/pull/2/head', status='never updated', playbook_files=[])
        ProjectUpdate.objects.all().delete()
        self.run_hook(project.create_project_update(), checkout)
        for env in (known, new):
            env.refresh_from_db()
        assert (known.status, new.status) == ('successful', 'pending')
        assert list(ProjectUpdate.objects.filter(job_type='run').values_list('scm_branch', flat=True)) == ['refs/pull/2/head']

    @pytest.mark.parametrize('status, expected', [('successful', 'successful'), ('failed', 'failed'), ('error', 'failed')])
    def test_update_of_branch(self, project, add_environment, checkout, status, expected):
        env, other = add_environment('v1', status='pending', playbook_files=[]), add_environment('other')
        with git.Repo(checkout) as repo:
            repo.git.checkout('v1')
        update = ProjectUpdate.objects.get(scm_branch='v1')
        self.run_hook(update, checkout, status)
        env.refresh_from_db()
        other.refresh_from_db()
        project.refresh_from_db()
        assert (env.status, 'only_v1.yml' in env.playbook_files) == (expected, expected == 'successful')
        assert (other.status, other.playbook_files) == ('successful', ['helloworld.yml'])
        assert (project.scm_revision, project.playbook_files) == ('1234567890123456789012345678901234567890', ['helloworld.yml', 'alt-helloworld.yml'])

    def test_commits(self, project, add_environment, checkout):
        """The commit of each environment is saved, and it is what is used if the versions need approval"""
        follows, approved = add_environment('develop'), add_environment('v1', requires_approval=True)
        main = add_environment('main', requires_approval=True)
        Project.objects.filter(pk=project.pk).update(scm_branch='main')
        project.refresh_from_db()
        with git.Repo(checkout) as repo:
            develop, v1 = repo.commit('origin/develop').hexsha, repo.commit('v1').hexsha
        self.run_hook(project.create_project_update(), checkout)
        for env in (follows, approved, main):
            env.refresh_from_db()
        assert (follows.scm_branch, follows.scm_revision) == ('develop', develop)
        assert (approved.scm_branch, approved.scm_revision, approved.current_version.scm_branch) == (v1, v1, 'v1')
        assert main.scm_branch == 'a' * 40

    @pytest.mark.parametrize('status, expected', [('successful', ('pending', 'a' * 40)), ('failed', ('failed', ''))])
    def test_version_that_waits_for_approval(self, project, add_environment, checkout, status, expected):
        env = add_environment('b' * 40, requires_approval=True)
        version = ProjectEnvironmentVersion(scm_branch='v1')
        env.request_version(version, None)
        self.run_hook(ProjectUpdate.objects.get(scm_branch='v1'), checkout, status)
        version.refresh_from_db()
        assert (version.status, version.scm_revision) == expected

    def test_canceled_job(self, project, add_environment, checkout):
        env = add_environment('v1')
        update = project.create_project_update(_eager_fields={'job_type': 'run', 'job_tags': 'update_git', 'scm_branch': 'v1', 'launch_type': 'sync'})
        self.run_hook(update, checkout, 'canceled')
        env.refresh_from_db()
        assert env.status == 'successful'
