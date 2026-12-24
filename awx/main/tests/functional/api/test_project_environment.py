from unittest import mock

import pytest

from ansible_base.rbac.models import RoleDefinition

from awx.api.generics import CopyAPIView
from awx.api.versioning import reverse
from awx.main.models import (
    ActivityStream,
    Job,
    JobLaunchConfig,
    JobTemplate,
    Project,
    ProjectEnvironment,
    Schedule,
    WorkflowJob,
    WorkflowJobNode,
    WorkflowJobTemplate,
    WorkflowJobTemplateNode,
)

from awx.main.tasks.jobs import RunProjectUpdate

RRULE = 'DTSTART:20301202T000000Z RRULE:FREQ=DAILY;INTERVAL=1'


@pytest.fixture
def production(project):
    return project.environments.create(name='production', scm_branch='v1.4.0')


@pytest.fixture
def staging(project):
    return project.environments.create(name='staging', scm_branch='develop')


@pytest.fixture
def foreign_env(organization):
    other = Project.objects.create(name='other-proj', organization=organization, scm_type='git', scm_url='https://foo.invalid')
    return other.environments.create(name='production', scm_branch='release')


@pytest.fixture
def env_jt(project, inventory, production):
    """Runs in production by default, prompts for environment, and the project does not allow branch override"""
    assert project.allow_override is False
    return JobTemplate.objects.create(
        name='deploy', project=project, inventory=inventory, playbook='helloworld.yml', project_environment=production, ask_project_environment_on_launch=True
    )


@pytest.fixture
def launch(post):
    def rf(jt, user, data=None, expect=201):
        with mock.patch('awx.main.models.unified_jobs.UnifiedJob.signal_start', return_value=True):
            return post(reverse('api:job_template_launch', kwargs={'pk': jt.pk}), data or {}, user, expect=expect)

    return rf


@pytest.fixture(autouse=True)
def known_playbooks(project):
    """The environments of the tests have the same playbooks as the project"""

    def update_playbooks(self):
        self._set_playbooks('successful', ['helloworld.yml', 'alt-helloworld.yml'])

    with mock.patch.object(ProjectEnvironment, 'update_playbooks', update_playbooks):
        yield


def detail_url(env):
    return reverse('api:project_environment_detail', kwargs={'pk': env.pk})


@pytest.mark.django_db
class TestEnvironmentCRUD:
    def test_create_from_project(self, post, project, admin_user):
        url = reverse('api:project_environments_list', kwargs={'pk': project.pk})
        r = post(url, {'name': 'staging', 'scm_branch': 'develop'}, admin_user, expect=201)
        env = ProjectEnvironment.objects.get(pk=r.data['id'])
        assert (env.project, env.name, env.scm_branch) == (project, 'staging', 'develop')
        assert r.data['type'] == 'project_environment'
        assert r.data['related']['project'] == reverse('api:project_detail', kwargs={'pk': project.pk})
        assert r.data['summary_fields']['user_capabilities'] == dict.fromkeys(('edit', 'delete', 'use', 'admin', 'change_version', 'approve'), True)

    def test_create_and_list_top_level(self, get, post, project, admin_user):
        url = reverse('api:project_environment_list')
        post(url, {'name': 'staging', 'scm_branch': 'develop', 'project': project.pk}, admin_user, expect=201)
        assert [e['name'] for e in get(url, admin_user, expect=200).data['results']] == ['staging']

    @pytest.mark.parametrize(
        'data, field', [({'name': 'staging'}, 'scm_branch'), ({'name': 'staging', 'scm_branch': ''}, 'scm_branch'), ({'scm_branch': 'x'}, 'name')]
    )
    def test_required_fields(self, post, project, admin_user, data, field):
        r = post(reverse('api:project_environments_list', kwargs={'pk': project.pk}), data, admin_user, expect=400)
        assert field in r.data

    def test_unique_name_in_project(self, post, project, production, foreign_env, admin_user):
        # the same name in another project is not a problem
        assert foreign_env.name == production.name
        post(reverse('api:project_environments_list', kwargs={'pk': project.pk}), {'name': 'production', 'scm_branch': 'x'}, admin_user, expect=400)

    @pytest.mark.parametrize('scm_type, expect', [('git', 201), ('svn', 201), ('', 400), ('archive', 400), ('insights', 400)])
    def test_scm_type(self, post, project, admin_user, scm_type, expect):
        Project.objects.filter(pk=project.pk).update(scm_type=scm_type)
        post(reverse('api:project_environments_list', kwargs={'pk': project.pk}), {'name': 'x', 'scm_branch': 'x'}, admin_user, expect=expect)

    def test_project_scm_type_change_with_environments(self, patch, project, production, admin_user):
        url = reverse('api:project_detail', kwargs={'pk': project.pk})
        with mock.patch('awx.main.models.projects.Project.update'):
            assert 'scm_type' in patch(url, {'scm_type': 'archive'}, admin_user, expect=400).data
            patch(url, {'scm_type': 'svn', 'scm_url': 'svn://foo.invalid/repo'}, admin_user, expect=200)

    def test_change_branch_but_not_project(self, patch, production, foreign_env, admin_user):
        patch(detail_url(production), {'scm_branch': 'v1.5.0'}, admin_user, expect=200)
        r = patch(detail_url(production), {'project': foreign_env.project_id}, admin_user, expect=400)
        assert 'project' in r.data
        production.refresh_from_db()
        assert production.scm_branch == 'v1.5.0'

    def test_activity_stream(self, get, patch, project, production, admin_user):
        patch(detail_url(production), {'scm_branch': 'v1.5.0'}, admin_user, expect=200)
        entry = ActivityStream.objects.filter(project_environment=production, operation='update').get()
        assert 'v1.5.0' in entry.changes
        for url in (
            reverse('api:project_environment_activity_stream_list', kwargs={'pk': production.pk}),
            reverse('api:project_activity_stream_list', kwargs={'pk': project.pk}),
        ):
            ids = [e['id'] for e in get(url, admin_user, expect=200).data['results']]
            assert ids.count(entry.pk) == 1

    def test_project_copy_includes_environments(self, project, production, staging, admin_user):
        new_project, sub_objs = CopyAPIView.copy_model_obj(None, None, Project, project, admin_user, copy_name='copied', create_kwargs={'scm_type': 'git'})
        assert {pk for *_, pk in sub_objs} == {production.pk, staging.pk}
        for env in (production, staging):
            CopyAPIView.copy_model_obj(project, new_project, ProjectEnvironment, env, admin_user)
        assert set(new_project.environments.values_list('name', 'scm_branch')) == {('production', 'v1.4.0'), ('staging', 'develop')}


@pytest.mark.django_db
class TestEnvironmentRBAC:
    @pytest.mark.parametrize(
        'role, can_read, can_edit', [(None, False, False), ('read_role', True, False), ('use_role', True, False), ('admin_role', True, True)]
    )
    def test_project_roles(self, get, post, patch, delete, project, production, rando, role, can_read, can_edit):
        if role:
            getattr(project, role).members.add(rando)
        assert get(reverse('api:project_environment_list'), rando, expect=200).data['count'] == int(can_read)
        get(detail_url(production), rando, expect=200 if can_read else 403)
        post(reverse('api:project_environments_list', kwargs={'pk': project.pk}), {'name': 'new', 'scm_branch': 'x'}, rando, expect=201 if can_edit else 403)
        patch(detail_url(production), {'scm_branch': 'x'}, rando, expect=200 if can_edit else 403)
        delete(detail_url(production), rando, expect=204 if can_edit else 403)

    def test_cannot_create_in_project_of_others(self, post, foreign_env, project, rando):
        project.admin_role.members.add(rando)
        post(reverse('api:project_environment_list'), {'name': 'x', 'scm_branch': 'x', 'project': foreign_env.project_id}, rando, expect=403)

    def test_job_template_executor(self, get, env_jt, staging, foreign_env, rando, launch):
        """Without access to the project, can only see and launch the default environment of the job template"""
        env_jt.execute_role.members.add(rando)
        assert [e['name'] for e in get(reverse('api:project_environment_list'), rando, expect=200).data['results']] == ['production']
        assert Job.objects.get(pk=launch(env_jt, rando).data['id']).scm_branch == 'v1.4.0'
        launch(env_jt, rando, {'project_environment': staging.pk}, expect=403)


@pytest.mark.django_db
class TestDelete:
    def test_unused(self, delete, project, staging, admin_user):
        delete(detail_url(staging), admin_user, expect=204)
        assert not project.environments.exists()

    def test_default_of_job_template(self, delete, env_jt, production, admin_user):
        r = delete(detail_url(production), admin_user, expect=409)
        assert r.data['dependents'] == {'job_templates': [env_jt.pk]}
        assert ProjectEnvironment.objects.filter(pk=production.pk).exists()

    def test_saved_prompts(self, delete, env_jt, staging, admin_user):
        schedule = Schedule.objects.create(name='s', unified_job_template=env_jt, rrule=RRULE, project_environment=staging)
        node = WorkflowJobTemplateNode.objects.create(
            workflow_job_template=WorkflowJobTemplate.objects.create(name='wf'), unified_job_template=env_jt, project_environment=staging
        )
        assert staging.get_dependent_resources() == {'schedules': [schedule.pk], 'workflow_job_template_nodes': [node.pk]}
        delete(detail_url(staging), admin_user, expect=409)

    @pytest.mark.parametrize('status, expect', [('running', 409), ('successful', 204)])
    def test_running_workflow(self, delete, env_jt, staging, admin_user, status, expect):
        wfj = WorkflowJob.objects.create(name='wf', status=status)
        WorkflowJobNode.objects.create(workflow_job=wfj, unified_job_template=env_jt, project_environment=staging)
        delete(detail_url(staging), admin_user, expect=expect)

    def test_jobs_keep_branch(self, delete, env_jt, staging, admin_user):
        job = env_jt.create_unified_job(project_environment=staging)
        delete(detail_url(staging), admin_user, expect=204)
        job.refresh_from_db()
        assert (job.project_environment, job.scm_branch) == (None, 'develop')

    def test_project_deletion(self, env_jt, project, production, staging):
        project.delete()
        env_jt.refresh_from_db()
        assert env_jt.project_environment is None
        assert not ProjectEnvironment.objects.exists()


@pytest.mark.django_db
class TestJobTemplateFields:
    def test_set_without_allow_override(self, patch, project, inventory, production, admin_user):
        jt = JobTemplate.objects.create(name='plain', project=project, inventory=inventory, playbook='helloworld.yml')
        url = reverse('api:job_template_detail', kwargs={'pk': jt.pk})
        r = patch(url, {'project_environment': production.pk, 'ask_project_environment_on_launch': True}, admin_user, expect=200)
        assert r.data['summary_fields']['project_environment'] == {'id': production.pk, 'name': 'production', 'description': '', 'scm_branch': 'v1.4.0'}
        assert r.data['related']['project_environment'] == detail_url(production)

    def test_environment_of_other_project(self, patch, env_jt, foreign_env, admin_user):
        url = reverse('api:job_template_detail', kwargs={'pk': env_jt.pk})
        assert 'project_environment' in patch(url, {'project_environment': foreign_env.pk}, admin_user, expect=400).data
        # moving to another project needs to deal with the environment too
        assert 'project_environment' in patch(url, {'project': foreign_env.project_id}, admin_user, expect=400).data
        patch(url, {'project': foreign_env.project_id, 'project_environment': foreign_env.pk}, admin_user, expect=200)

    def test_exclusive_with_branch(self, patch, env_jt, project, admin_user):
        project.allow_override = True
        project.save()
        url = reverse('api:job_template_detail', kwargs={'pk': env_jt.pk})
        assert 'project_environment' in patch(url, {'scm_branch': 'foo'}, admin_user, expect=400).data
        patch(url, {'scm_branch': 'foo', 'project_environment': None}, admin_user, expect=200)


@pytest.mark.django_db
class TestLaunch:
    def test_launch_info(self, get, env_jt, production, admin_user):
        data = get(reverse('api:job_template_launch', kwargs={'pk': env_jt.pk}), admin_user, expect=200).data
        assert data['ask_project_environment_on_launch'] is True
        assert data['can_start_without_user_input'] is False
        assert data['defaults']['project_environment'] == {'id': production.pk, 'name': 'production', 'scm_branch': 'v1.4.0'}

    def test_default(self, env_jt, production, admin_user, launch):
        r = launch(env_jt, admin_user)
        assert r.data['project_environment'] == production.pk
        assert r.data['scm_branch'] == 'v1.4.0'
        # not something the user provided
        assert JobLaunchConfig.objects.get(job=r.data['id']).prompts_dict() == {}

    def test_prompt(self, env_jt, staging, admin_user, launch):
        r = launch(env_jt, admin_user, {'project_environment': staging.pk})
        assert r.data['summary_fields']['project_environment']['name'] == 'staging'
        assert r.data['scm_branch'] == 'develop'
        assert r.data['ignored_fields'] == {}
        assert JobLaunchConfig.objects.get(job=r.data['id']).prompts_dict() == {'project_environment': staging}

    def test_not_prompted(self, env_jt, production, staging, admin_user, launch):
        env_jt.ask_project_environment_on_launch = False
        env_jt.save()
        r = launch(env_jt, admin_user, {'project_environment': staging.pk})
        assert r.data['ignored_fields'] == {'project_environment': staging.pk}
        assert r.data['scm_branch'] == 'v1.4.0'

    def test_other_project(self, env_jt, foreign_env, admin_user, launch):
        assert 'project_environment' in launch(env_jt, admin_user, {'project_environment': foreign_env.pk}, expect=400).data
        assert not Job.objects.exists()

    def test_updated_environment(self, env_jt, production):
        old_job = env_jt.create_unified_job()
        production.scm_branch = 'v1.5.0'
        production.save()
        assert JobTemplate.objects.get(pk=env_jt.pk).create_unified_job().scm_branch == 'v1.5.0'
        old_job.refresh_from_db()
        assert old_job.scm_branch == 'v1.4.0'

    def test_relaunch(self, env_jt, staging):
        job = env_jt.create_unified_job(project_environment=staging)
        relaunched = job.copy_unified_job()
        assert (relaunched.project_environment, relaunched.scm_branch) == (staging, 'develop')

    def test_job_template_without_environment(self, env_jt):
        env_jt.project_environment = None
        env_jt.save()
        job = env_jt.create_unified_job()
        assert (job.project_environment, job.scm_branch) == (None, '')


@pytest.mark.django_db
class TestBranchPrompt:
    @pytest.fixture(autouse=True)
    def ask_branch(self, env_jt, project):
        project.allow_override = True
        project.scm_branch = 'main'
        project.save()
        env_jt.ask_scm_branch_on_launch = True
        env_jt.save()

    @pytest.mark.parametrize('branch', ['foo', 'main'])
    def test_overrides_only_the_branch(self, env_jt, production, staging, admin_user, launch, branch):
        """Applies to the default branch of the project as well, which is not what would run otherwise"""
        r = launch(env_jt, admin_user, {'scm_branch': branch})
        assert (r.data['project_environment'], r.data['scm_branch']) == (production.pk, branch)
        r = launch(env_jt, admin_user, {'scm_branch': branch, 'project_environment': staging.pk})
        assert (r.data['project_environment'], r.data['scm_branch']) == (staging.pk, branch)

    def test_blank_branch(self, env_jt, production, staging, admin_user, launch):
        """The UI sends every prompt, also the ones that were left blank"""
        r = launch(env_jt, admin_user, {'scm_branch': ''})
        assert (r.data['project_environment'], r.data['scm_branch']) == (production.pk, 'v1.4.0')
        r = launch(env_jt, admin_user, {'scm_branch': '', 'project_environment': staging.pk})
        assert (r.data['project_environment'], r.data['scm_branch']) == (staging.pk, 'develop')

    def test_branch_needs_allow_override(self, env_jt, project, staging, admin_user, launch):
        project.allow_override = False
        project.save()
        assert 'scm_branch' in launch(env_jt, admin_user, {'scm_branch': 'foo', 'project_environment': staging.pk}, expect=400).data

    def test_environment_replaces_branch_of_job_template(self, env_jt, staging, admin_user, launch):
        env_jt.project_environment = None
        env_jt.scm_branch = 'foo'
        env_jt.save()
        r = launch(env_jt, admin_user, {'scm_branch': 'foo', 'project_environment': staging.pk})
        assert r.data['scm_branch'] == 'develop'

    def test_workflow_branch_replaces_branch_of_node(self, env_jt, staging):
        wfj = WorkflowJob.objects.create(name='wf', char_prompts={'scm_branch': 'foo'})
        node = WorkflowJobNode.objects.create(workflow_job=wfj, unified_job_template=env_jt, project_environment=staging)
        job = env_jt.create_unified_job(**node.get_job_kwargs())
        assert (job.project_environment, job.scm_branch) == (staging, 'foo')

    def test_saved_prompts(self, post, patch, env_jt, staging, admin_user):
        url = reverse('api:job_template_schedules_list', kwargs={'pk': env_jt.pk})
        r = post(url, {'name': 'a', 'rrule': RRULE, 'project_environment': staging.pk, 'scm_branch': 'foo'}, admin_user, expect=201)
        job = env_jt.create_unified_job(**Schedule.objects.get(pk=r.data['id']).get_job_kwargs())
        assert (job.project_environment, job.scm_branch) == (staging, 'foo')
        patch(r.data['url'], {'scm_branch': None}, admin_user, expect=200)
        job = env_jt.create_unified_job(**Schedule.objects.get(pk=r.data['id']).get_job_kwargs())
        assert (job.project_environment, job.scm_branch) == (staging, 'develop')

    @pytest.mark.parametrize('prompts, expect', [({'scm_branch': 'foo'}, 'foo'), ({}, 'v1.4.0')])
    def test_sliced(self, env_jt, inventory, prompts, expect):
        self._slice(env_jt, inventory)
        wfj = env_jt.create_unified_job(**prompts)
        assert _slice_branches(wfj) == {expect}

    @staticmethod
    def _slice(jt, inventory):
        for i in range(2):
            inventory.hosts.create(name=f'host{i}')
        jt.job_slice_count = 2
        jt.save()


def _slice_branches(wfj):
    assert isinstance(wfj, WorkflowJob)
    nodes = list(wfj.workflow_job_nodes.all())
    assert len(nodes) == 2
    return {node.unified_job_template.create_unified_job(**node.get_job_kwargs()).scm_branch for node in nodes}


@pytest.mark.django_db
class TestSavedPrompts:
    def test_sliced(self, env_jt, inventory, staging):
        TestBranchPrompt._slice(env_jt, inventory)
        wfj = env_jt.create_unified_job(project_environment=staging)
        assert wfj.project_environment == staging
        assert _slice_branches(wfj) == {'develop'}
        assert _slice_branches(wfj.copy_unified_job()) == {'develop'}

    def test_schedule(self, post, env_jt, staging, foreign_env, admin_user):
        url = reverse('api:job_template_schedules_list', kwargs={'pk': env_jt.pk})
        post(url, {'name': 'a', 'rrule': RRULE, 'project_environment': foreign_env.pk}, admin_user, expect=400)
        r = post(url, {'name': 'a', 'rrule': RRULE, 'project_environment': staging.pk}, admin_user, expect=201)
        assert r.data['summary_fields']['project_environment']['name'] == 'staging'
        job = env_jt.create_unified_job(**Schedule.objects.get(pk=r.data['id']).get_job_kwargs())
        assert job.scm_branch == 'develop'

    def test_create_schedule_from_job(self, get, post, env_jt, staging, admin_user):
        job = env_jt.create_unified_job(project_environment=staging)
        url = reverse('api:job_create_schedule', kwargs={'pk': job.pk})
        assert get(url, admin_user, expect=200).data['prompts']['project_environment']['name'] == 'staging'
        assert post(url, {}, admin_user, expect=201).data['project_environment'] == staging.pk

    def test_workflow(self, post, env_jt, production, staging, foreign_env, admin_user):
        wfjt = WorkflowJobTemplate.objects.create(name='promote')
        url = reverse('api:workflow_job_template_workflow_nodes_list', kwargs={'pk': wfjt.pk})
        post(url, {'unified_job_template': env_jt.pk, 'project_environment': foreign_env.pk}, admin_user, expect=400)
        for env in (staging, production):
            post(url, {'unified_job_template': env_jt.pk, 'project_environment': env.pk, 'identifier': env.name}, admin_user, expect=201)

        copied, sub_objs = CopyAPIView.copy_model_obj(None, None, WorkflowJobTemplate, wfjt, admin_user, copy_name='copied')
        for *_, pk in sub_objs:
            CopyAPIView.copy_model_obj(wfjt, copied, WorkflowJobTemplateNode, WorkflowJobTemplateNode.objects.get(pk=pk), admin_user)
        for template in (wfjt, copied):
            wfj = template.create_unified_job()
            jobs = {node.identifier: env_jt.create_unified_job(**node.get_job_kwargs()).scm_branch for node in wfj.workflow_job_nodes.all()}
            assert sorted(jobs.values()) == ['develop', 'v1.4.0']

    def test_bulk(self, post, env_jt, staging, foreign_env, organization, rando, setup_managed_roles):
        organization.member_role.members.add(rando)
        env_jt.execute_role.members.add(rando)
        for env in (staging, foreign_env):
            RoleDefinition.objects.get(name='ProjectEnvironment Use').give_permission(rando, env)
        url = reverse('api:bulk_job_launch')
        with mock.patch('awx.main.models.unified_jobs.UnifiedJob.signal_start', return_value=True):
            post(url, {'jobs': [{'unified_job_template': env_jt.pk, 'project_environment': foreign_env.pk}]}, rando, expect=400)
            r = post(url, {'jobs': [{'unified_job_template': env_jt.pk, 'project_environment': staging.pk}]}, rando, expect=201)
        node = WorkflowJob.objects.get(pk=r.data['id']).workflow_job_nodes.get()
        assert env_jt.create_unified_job(**node.get_job_kwargs()).scm_branch == 'develop'


@pytest.mark.django_db
@pytest.mark.parametrize('has_environment', [True, False])
def test_project_update_fetches_all_branches(project, has_environment):
    """The branches of the environments have to be in the local copy of the project before a job can check them out"""
    if has_environment:
        project.environments.create(name='staging', scm_branch='develop')
    project_update = project.create_unified_job()
    task = RunProjectUpdate()
    task.instance = project_update
    with mock.patch.object(task, '_write_extra_vars_file') as write, mock.patch('awx.main.tasks.jobs.get_license', return_value={}):
        task.build_extra_vars_file(project_update, '/tmp')
    extra_vars = write.call_args.args[1]
    assert ('scm_refspec' in extra_vars) is has_environment


@pytest.mark.django_db
class TestJobs:
    @pytest.fixture
    def jobs(self, env_jt, staging):
        without = JobTemplate.objects.create(name='other', project=env_jt.project, inventory=env_jt.inventory, playbook='helloworld.yml')
        return [env_jt.create_unified_job(), env_jt.create_unified_job(project_environment=staging), without.create_unified_job()]

    def test_filter(self, get, jobs, env_jt, staging, admin_user):
        url = reverse('api:unified_job_list')
        results = get(url, admin_user, expect=200).data['results']
        assert {r['id']: r['summary_fields'].get('project_environment', {}).get('name') for r in results} == {
            jobs[0].pk: 'production',
            jobs[1].pk: 'staging',
            jobs[2].pk: None,
        }
        assert get(f'{url}?job__project_environment__name__icontains=stag', admin_user, expect=200).data['count'] == 1
        assert get(f'{url}?job__project_environment={staging.pk}', admin_user, expect=200).data['results'][0]['id'] == jobs[1].pk

    def test_variables(self, jobs):
        """So that the playbook knows where it is running"""
        for prefix in ('awx', 'tower'):
            assert [job.awx_meta_vars().get(f'{prefix}_project_environment_name') for job in jobs] == ['production', 'staging', None]
            assert jobs[0].awx_meta_vars()[f'{prefix}_project_environment_id'] == jobs[0].project_environment_id
