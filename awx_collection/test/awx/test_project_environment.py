from __future__ import absolute_import, division, print_function

__metaclass__ = type

from unittest import mock

import pytest

from awx.main.models import Job, JobTemplate, Project, ProjectEnvironment, Schedule, WorkflowJobTemplate

RRULE = 'DTSTART;TZID=Zulu:20301202T034507 RRULE:FREQ=MONTHLY;INTERVAL=1'


@pytest.fixture(autouse=True)
def known_playbooks():
    """Nothing runs the updates that get the playbooks of the branches"""

    def update_playbooks(self):
        self._set_playbooks('failed' if self.scm_branch == 'missing' else 'successful', ['helloworld.yml'])

    with mock.patch.object(ProjectEnvironment, 'update_playbooks', update_playbooks):
        yield


@pytest.fixture
def staging(project):
    return project.environments.create(name='staging', scm_branch='develop')


@pytest.fixture
def production(project, organization):
    # The name is not unique, modules have to find the one in the right project
    other = Project.objects.create(name='other-proj', organization=organization, scm_type='git', scm_url='https://foo.invalid')
    other.environments.create(name='production', scm_branch='other')
    return project.environments.create(name='production', scm_branch='v1')


@pytest.fixture
def env_jt(project, inventory, staging):
    return JobTemplate.objects.create(
        name='env-jt', project=project, inventory=inventory, playbook='helloworld.yml', project_environment=staging, ask_project_environment_on_launch=True
    )


@pytest.fixture
def run(run_module, admin_user):
    def rf(module, params, changed=True):
        result = run_module(module, dict(params), admin_user)
        assert not result.get('failed', False), result.get('msg', result)
        assert result['changed'] is changed
        return result

    return rf


@pytest.mark.django_db
def test_project_environment(run, project, production):
    params = {'name': 'production', 'project': project.name, 'scm_branch': 'v1'}
    run('project_environment', params, changed=False)
    run('project_environment', dict(params, scm_branch='v2'))
    production.refresh_from_db()
    assert production.scm_branch == 'v2'

    result = run('project_environment', dict(params, name='qa', description='for testers'))
    created = ProjectEnvironment.objects.get(id=result['id'])
    assert (created.name, created.description, created.project, created.scm_branch) == ('qa', 'for testers', project, 'v1')

    run('project_environment', {'name': 'production', 'project': project.name, 'state': 'absent'})
    assert set(project.environments.values_list('name', flat=True)) == {'qa'}
    assert ProjectEnvironment.objects.filter(name='production').count() == 1


@pytest.mark.django_db
def test_project_environment_approval(run, run_module, project, admin_user):
    commit = 'a' * 40
    params = {'name': 'production', 'project': project.name, 'scm_branch': commit, 'requires_approval': True}
    run('project_environment', params)
    run('project_environment', params, changed=False)
    # The branch does not change until someone approves it
    result = run('project_environment', dict(params, scm_branch='v2'))
    environment = ProjectEnvironment.objects.get(name='production')
    version = environment.pending_version
    assert (environment.scm_branch, version.pk, version.scm_branch) == (commit, result['pending_version'], 'v2')
    run('project_environment', dict(params, scm_branch='v2'), changed=False)
    assert 'already has' in run_module('project_environment', dict(params, scm_branch='v3'), admin_user)['msg']


@pytest.mark.django_db
def test_project_environment_resources(run, project, inventory, machine_credential, production):
    params = {
        'name': 'production',
        'project': project.name,
        'inventory': inventory.name,
        'credentials': [machine_credential.name],
        'extra_vars': {'replicas': 5},
    }
    run('project_environment', params)
    production.refresh_from_db()
    assert (production.inventory, list(production.credentials.all()), production.extra_vars_dict) == (inventory, [machine_credential], {'replicas': 5})
    run('project_environment', params, changed=False)

    # Giving the resources again makes the environment usable after one is deleted
    ProjectEnvironment.objects.filter(pk=production.pk).update(missing_resources=True)
    run('project_environment', {'name': 'production', 'project': project.name, 'scm_branch': 'v1'}, changed=False)
    run('project_environment', params)
    production.refresh_from_db()
    assert production.missing_resources is False

    run('project_environment', {'name': 'production', 'project': project.name, 'inventory': '', 'credentials': []})
    production.refresh_from_db()
    assert (production.inventory, production.credentials.count(), production.extra_vars_dict) == (None, 0, {'replicas': 5})


@pytest.mark.django_db
def test_locked(run, run_module, admin_user, project, inventory, production):
    params = {'name': 'production', 'project': project.name, 'locked': True}
    assert 'needs an inventory' in str(run_module('project_environment', params, admin_user)['response'])
    params['inventory'] = inventory.name
    run('project_environment', params)
    run('project_environment', params, changed=False)
    production.refresh_from_db()
    assert production.locked is True


@pytest.mark.django_db
def test_locked_inventory(run, run_module, admin_user, project, inventory, production):
    base = {'name': inventory.name, 'organization': inventory.organization.name}
    allowed = {'allowed_environments': [{'name': 'production', 'project': project.name}]}
    run('inventory', dict(base, locked=True, **allowed))
    inventory.refresh_from_db()
    assert inventory.locked is True and list(inventory.allowed_environments.all()) == [production]
    run('inventory', dict(base, locked=True, **allowed), changed=False)
    run('inventory', dict(base, description=inventory.description), changed=False)
    run('inventory', dict(base, allowed_environments=[]))
    assert inventory.allowed_environments.count() == 0
    result = run_module('inventory', dict(base, allowed_environments=[{'name': 'missing', 'project': project.name}]), admin_user)
    assert result['failed']


@pytest.mark.django_db
def test_wait_for_branch(run, run_module, admin_user, project):
    params = {'name': 'qa', 'project': project.name, 'scm_branch': 'missing'}
    result = run_module('project_environment', params, admin_user)
    assert result['failed'] and 'Failed to update missing' in result['msg']

    with mock.patch.object(ProjectEnvironment, 'update_playbooks', lambda self: self._set_playbooks('pending', [])):
        result = run_module('project_environment', dict(params, scm_branch='slow', timeout=1, interval=0.4), admin_user)
        assert result['failed'], result
        run('project_environment', dict(params, scm_branch='slower', wait=False))


@pytest.mark.django_db
def test_job_template(run, project, inventory, production):
    params = {
        'name': 'foo',
        'playbook': 'helloworld.yml',
        'project': project.name,
        'inventory': inventory.name,
        'project_environment': 'production',
        'ask_project_environment_on_launch': True,
    }
    run('job_template', params)
    jt = JobTemplate.objects.get(name='foo')
    assert (jt.project_environment, jt.ask_project_environment_on_launch) == (production, True)
    run('job_template', params, changed=False)

    # Finds the environment without giving the project
    run('job_template', {'name': 'foo', 'project_environment': 'production'}, changed=False)
    run('job_template', {'name': 'foo', 'project_environment': ''})
    run('job_template', {'name': 'foo', 'project_environment': ''}, changed=False)
    jt.refresh_from_db()
    assert jt.project_environment is None


@pytest.mark.django_db
def test_job_launch(run, run_module, env_jt, production, admin_user):
    with mock.patch('awx.main.models.unified_jobs.UnifiedJob.signal_start', return_value=True):
        result = run('job_launch', {'job_template': env_jt.name, 'project_environment': 'production'})
        job = Job.objects.get(id=result['id'])
        assert (job.project_environment, job.scm_branch) == (production, 'v1')

        env_jt.ask_project_environment_on_launch = False
        env_jt.save()
        result = run_module('job_launch', {'job_template': env_jt.name, 'project_environment': 'production'}, admin_user)
        assert result.get('failed', False)
        assert 'project_environment' in result['errors'][0]


@pytest.mark.django_db
def test_schedule(run, env_jt, production):
    run('schedule', {'name': 'sched', 'unified_job_template': env_jt.name, 'rrule': RRULE, 'project_environment': 'production'})
    schedule = Schedule.objects.get(name='sched')
    assert schedule.project_environment == production

    # Finds the environment without giving the job template
    run('schedule', {'name': 'sched', 'project_environment': 'production'}, changed=False)
    run('schedule', {'name': 'sched', 'project_environment': ''})
    schedule.refresh_from_db()
    assert schedule.project_environment is None


@pytest.mark.django_db
def test_workflow_node(run, organization, env_jt, production):
    wfjt = WorkflowJobTemplate.objects.create(organization=organization, name='wfjt')
    params = {
        'identifier': 'deploy',
        'workflow_job_template': wfjt.name,
        'organization': organization.name,
        'unified_job_template': env_jt.name,
        'project_environment': 'production',
    }
    run('workflow_job_template_node', params)
    assert wfjt.workflow_nodes.get().project_environment == production
    run('workflow_job_template_node', params, changed=False)


@pytest.mark.django_db
def test_workflow_with_nodes(run, organization, env_jt, production):
    node = {
        'identifier': 'deploy',
        'unified_job_template': {'name': env_jt.name, 'type': 'job_template', 'organization': {'name': organization.name}},
        'project_environment': {'name': 'production'},
    }
    run('workflow_job_template', {'name': 'wfjt', 'organization': organization.name, 'workflow_nodes': [node]})
    assert WorkflowJobTemplate.objects.get(name='wfjt').workflow_nodes.get().project_environment == production


@pytest.mark.django_db
def test_export(run_module, env_jt, staging, inventory, machine_credential, admin_user):
    staging.inventory = inventory
    staging.save()
    staging.credentials.add(machine_credential)
    result = run_module('export', {'all': True}, admin_user)
    assert not result.get('failed', False), result.get('msg', result)
    natural_key = {'type': 'project_environment', 'name': 'staging'}

    (environment,) = result['assets']['project_environments']
    assert environment['scm_branch'] == 'develop'
    assert environment['project']['name'] == env_jt.project.name
    assert environment['inventory']['name'] == inventory.name
    assert [cred['name'] for cred in environment['related']['credentials']] == [machine_credential.name]
    assert natural_key.items() <= environment['natural_key'].items()

    (jt,) = result['assets']['job_templates']
    assert jt['project_environment'] == environment['natural_key']
