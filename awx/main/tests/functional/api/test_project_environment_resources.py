import json
from unittest import mock

import pytest

from ansible_base.rbac.models import RoleDefinition

from awx.api.generics import CopyAPIView
from awx.api.versioning import reverse
from awx.api.views import ProjectCopy
from awx.main.models import (
    Credential,
    Job,
    JobLaunchConfig,
    JobTemplate,
    Project,
    ProjectEnvironment,
    Schedule,
    WorkflowJob,
    WorkflowJobNode,
    WorkflowJobTemplate,
)
from awx.main.tasks.jobs import RunJob
from awx.main.tasks.system import deep_copy_model_obj

RRULE = 'DTSTART:20301202T000000Z RRULE:FREQ=DAILY;INTERVAL=1'


@pytest.fixture(autouse=True)
def known_playbooks():
    """The environments of the tests have the same playbooks as the project"""

    def update_playbooks(self):
        self._set_playbooks('successful', ['helloworld.yml', 'alt-helloworld.yml'])

    with mock.patch.object(ProjectEnvironment, 'update_playbooks', update_playbooks):
        yield


@pytest.fixture
def prod_inventory(inventory_factory):
    return inventory_factory('prod-inv')


@pytest.fixture
def prod_credential(credentialtype_ssh):
    return Credential.objects.create(credential_type=credentialtype_ssh, name='prod-ssh', inputs={'username': 'deploy'})


@pytest.fixture
def production(project, prod_inventory, prod_credential):
    env = project.environments.create(name='production', scm_branch='v1', inventory=prod_inventory, extra_vars='region: eu\nreplicas: 5')
    env.credentials.add(prod_credential)
    return env


@pytest.fixture
def staging(project):
    """Only has a branch, so the rest comes from the job template"""
    return project.environments.create(name='staging', scm_branch='develop')


@pytest.fixture
def jt(project, inventory, machine_credential, credential):
    """The values of the job template are the ones for staging. Has a machine and a cloud credential."""
    jt = JobTemplate.objects.create(
        name='deploy',
        project=project,
        inventory=inventory,
        playbook='helloworld.yml',
        extra_vars='app: shop\nreplicas: 1',
        ask_project_environment_on_launch=True,
    )
    jt.credentials.add(machine_credential, credential)
    return jt


@pytest.fixture
def ask_all(jt):
    jt.ask_inventory_on_launch = jt.ask_credential_on_launch = jt.ask_variables_on_launch = True
    jt.save()


@pytest.fixture
def launch(post):
    def rf(jt, user, data=None, expect=201):
        with mock.patch('awx.main.models.unified_jobs.UnifiedJob.signal_start', return_value=True):
            r = post(reverse('api:job_template_launch', kwargs={'pk': jt.pk}), data or {}, user, expect=expect)
        return Job.objects.get(pk=r.data['id']) if expect == 201 else r

    return rf


def used(job):
    return job.inventory.name, {cred.name for cred in job.credentials.all()}, job.extra_vars_dict


IN_STAGING = ('test-inv', {'machine-cred', 'test-cred'}, {'app': 'shop', 'replicas': 1})
IN_PRODUCTION = ('prod-inv', {'prod-ssh', 'test-cred'}, {'app': 'shop', 'replicas': 5, 'region': 'eu'})


def detail_url(env):
    return reverse('api:project_environment_detail', kwargs={'pk': env.pk})


def credentials_url(env):
    return reverse('api:project_environment_credentials_list', kwargs={'pk': env.pk})


@pytest.mark.django_db
class TestCRUD:
    def test_fields(self, get, post, project, prod_inventory, prod_credential, admin_user):
        url = reverse('api:project_environments_list', kwargs={'pk': project.pk})
        data = {'name': 'production', 'scm_branch': 'v1', 'inventory': prod_inventory.pk, 'extra_vars': 'region: "{{ x }}"'}
        r = post(url, data, admin_user, expect=201)
        env = ProjectEnvironment.objects.get(pk=r.data['id'])
        post(credentials_url(env), {'id': prod_credential.pk}, admin_user, expect=204)
        r = get(detail_url(env), admin_user, expect=200)
        assert (r.data['inventory'], r.data['extra_vars'], r.data['missing_resources']) == (prod_inventory.pk, 'region: "{{ x }}"', False)
        assert r.data['summary_fields']['inventory']['name'] == 'prod-inv'
        assert [cred['name'] for cred in r.data['summary_fields']['credentials']] == ['prod-ssh']
        assert r.data['related']['credentials'] == credentials_url(env)
        post(credentials_url(env), {'id': prod_credential.pk, 'disassociate': True}, admin_user, expect=204)
        assert not env.credentials.exists()

    def test_invalid_vars(self, patch, production, admin_user):
        assert 'extra_vars' in patch(detail_url(production), {'extra_vars': '- a list'}, admin_user, expect=400).data

    def test_invalid_credentials(self, post, production, machine_credential, scm_credential, credentialtype_aws, credentialtype_vault, admin_user):
        ask = Credential.objects.create(credential_type=credentialtype_vault, name='ask', inputs={'vault_password': 'ASK'})
        for cred, error in ((machine_credential, 'multiple'), (scm_credential, 'kind'), (ask, 'prompts for passwords')):
            assert error in post(credentials_url(production), {'id': cred.pk}, admin_user, expect=400).data['error']

    def test_needs_use_permission(self, post, patch, project, staging, prod_inventory, prod_credential, rando):
        project.admin_role.members.add(rando)
        patch(detail_url(staging), {'inventory': prod_inventory.pk}, rando, expect=403)
        post(credentials_url(staging), {'id': prod_credential.pk}, rando, expect=403)
        prod_inventory.use_role.members.add(rando)
        prod_credential.use_role.members.add(rando)
        patch(detail_url(staging), {'inventory': prod_inventory.pk}, rando, expect=200)
        post(credentials_url(staging), {'id': prod_credential.pk}, rando, expect=204)

    def test_needs_project_admin(self, post, project, staging, prod_credential, rando):
        project.use_role.members.add(rando)
        prod_credential.use_role.members.add(rando)
        post(credentials_url(staging), {'id': prod_credential.pk}, rando, expect=403)

    @pytest.mark.parametrize('can_use', [True, False])
    def test_copy_project(self, project, production, prod_inventory, prod_credential, rando, can_use):
        if can_use:
            prod_inventory.use_role.members.add(rando)
            prod_credential.use_role.members.add(rando)
        new_project, _ = CopyAPIView.copy_model_obj(None, None, Project, project, rando, copy_name='copied', create_kwargs={'scm_type': 'git'})
        func = (ProjectCopy.__module__, 'ProjectCopy', 'deep_copy_permission_check_func')
        deep_copy_model_obj('awx.main.models', 'Project', project.pk, new_project.pk, rando.pk, permission_check_func=func)
        copied = new_project.environments.get()
        assert copied.extra_vars == production.extra_vars
        assert (copied.inventory, list(copied.credentials.all())) == ((prod_inventory, [prod_credential]) if can_use else (None, []))
        assert copied.missing_resources is not can_use
        assert rando.has_obj_perm(copied, 'change')


@pytest.mark.django_db
class TestLaunch:
    def test_prompted_environment(self, jt, production, staging, admin_user, launch):
        assert used(launch(jt, admin_user)) == IN_STAGING
        assert used(launch(jt, admin_user, {'project_environment': staging.pk})) == IN_STAGING
        job = launch(jt, admin_user, {'project_environment': production.pk})
        assert used(job) == IN_PRODUCTION
        # only what the user provided is a prompt
        assert JobLaunchConfig.objects.get(job=job).prompts_dict() == {'project_environment': production}
        assert used(job.copy_unified_job()) == IN_PRODUCTION

    def test_default_environment(self, jt, production, staging, admin_user, launch):
        jt.project_environment = production
        jt.save()
        job = launch(jt, admin_user)
        assert used(job) == IN_PRODUCTION
        assert JobLaunchConfig.objects.get(job=job).prompts_dict() == {}
        assert used(launch(jt, admin_user, {'project_environment': staging.pk})) == IN_STAGING

    @pytest.mark.usefixtures('ask_all')
    def test_prompts_replace_environment(self, jt, production, inventory, machine_credential, credential, admin_user, launch):
        """Also if they are the ones of the job template, because that is not what would be used otherwise"""
        data = {
            'project_environment': production.pk,
            'inventory': inventory.pk,
            'credentials': [machine_credential.pk, credential.pk],
            'extra_vars': {'replicas': 9},
        }
        job = launch(jt, admin_user, data)
        expect = ('test-inv', {'machine-cred', 'test-cred'}, {'app': 'shop', 'replicas': 9, 'region': 'eu'})
        assert used(job) == expect
        assert used(job.copy_unified_job()) == expect

    @pytest.mark.usefixtures('ask_all')
    def test_prompts_same_as_environment(self, jt, production, prod_inventory, prod_credential, credential, admin_user, launch):
        data = {'project_environment': production.pk, 'inventory': prod_inventory.pk, 'credentials': [prod_credential.pk, credential.pk]}
        job = launch(jt, admin_user, data)
        assert used(job) == IN_PRODUCTION
        assert JobLaunchConfig.objects.get(job=job).prompts_dict() == {'project_environment': production}

    @pytest.mark.usefixtures('ask_all')
    def test_cannot_remove_credential_of_environment(self, jt, production, credential, admin_user, launch):
        r = launch(jt, admin_user, {'project_environment': production.pk, 'credentials': [credential.pk]}, expect=400)
        assert 'prod-ssh' in str(r.data['credentials'])

    def test_ignored_environment(self, jt, production, inventory, admin_user, launch):
        """If the environment is not accepted then its values can not be used either"""
        jt.ask_project_environment_on_launch = False
        jt.save()
        assert used(launch(jt, admin_user, {'project_environment': production.pk})) == IN_STAGING

    def test_launch_info(self, get, jt, production, admin_user):
        url = reverse('api:job_template_launch', kwargs={'pk': jt.pk})
        assert get(url, admin_user, expect=200).data['defaults']['inventory']['name'] == 'test-inv'
        jt.project_environment = production
        jt.save()
        defaults = get(url, admin_user, expect=200).data['defaults']
        assert defaults['inventory']['name'] == 'prod-inv'
        assert {cred['name'] for cred in defaults['credentials']} == {'prod-ssh', 'test-cred'}
        assert json.loads(defaults['extra_vars']) == IN_PRODUCTION[2]

    def test_job_template_without_inventory(self, post, patch, project, production, staging, admin_user, launch):
        data = {'name': 'x', 'project': project.pk, 'playbook': 'helloworld.yml'}
        url = reverse('api:job_template_list')
        assert 'inventory' in post(url, data, admin_user, expect=400).data
        r = post(url, dict(data, ask_project_environment_on_launch=True), admin_user, expect=201)
        jt = JobTemplate.objects.get(pk=r.data['id'])
        assert 'resources_needed_to_start' in launch(jt, admin_user, {'project_environment': staging.pk}, expect=400).data
        assert launch(jt, admin_user, {'project_environment': production.pk}).inventory.name == 'prod-inv'
        patch(r.data['url'], {'ask_project_environment_on_launch': False, 'project_environment': production.pk}, admin_user, expect=200)
        jt.refresh_from_db()
        assert launch(jt, admin_user).inventory.name == 'prod-inv'

    def test_inventory_pending_deletion(self, jt, production, prod_inventory, admin_user, launch):
        prod_inventory.pending_deletion = True
        prod_inventory.save()
        assert 'inventory' in launch(jt, admin_user, {'project_environment': production.pk}, expect=400).data

    def test_password_prompt_of_replaced_credential(self, jt, production, machine_credential, admin_user, launch):
        machine_credential.inputs['password'] = 'ASK'
        machine_credential.save()
        assert 'passwords_needed_to_start' in launch(jt, admin_user, expect=400).data
        assert used(launch(jt, admin_user, {'project_environment': production.pk})) == IN_PRODUCTION

    def test_provisioning_callback(self, get, jt, production, prod_inventory, admin_user):
        jt.project_environment = production
        jt.host_config_key = 'key'
        jt.save()
        prod_inventory.hosts.create(name='127.0.0.1')
        with mock.patch('awx.api.views.get_remote_hosts', return_value=['127.0.0.1']):
            r = get(reverse('api:job_template_callback', kwargs={'pk': jt.pk}), admin_user, expect=200)
        assert r.data['matching_hosts'] == ['127.0.0.1']


@pytest.mark.django_db
class TestSavedPrompts:
    def test_schedule(self, post, jt, production, admin_user):
        url = reverse('api:job_template_schedules_list', kwargs={'pk': jt.pk})
        r = post(url, {'name': 'a', 'rrule': RRULE, 'project_environment': production.pk}, admin_user, expect=201)
        assert used(jt.create_unified_job(**Schedule.objects.get(pk=r.data['id']).get_job_kwargs())) == IN_PRODUCTION

    @pytest.mark.parametrize('prompted', (True, False))
    def test_schedule_inventory(self, get, jt, production, prod_inventory, inventory, staging, admin_user, prompted):
        """The summary has the inventory that the jobs will use, the UI starts the edit form with it"""
        schedule = Schedule.objects.create(name='nightly', rrule=RRULE, unified_job_template=jt)
        target = schedule if prompted else jt
        for environment, expected in ((None, inventory), (staging, inventory), (production, prod_inventory)):
            target.project_environment = environment
            target.save()
            r = get(reverse('api:schedule_detail', kwargs={'pk': schedule.pk}), admin_user, expect=200)
            assert r.data['inventory'] is None
            assert r.data['summary_fields']['inventory']['id'] == expected.pk

    @pytest.mark.usefixtures('ask_all')
    def test_workflow_node(self, jt, production, inventory):
        """What the workflow provides is a prompt too"""
        for wf_fields, expect in (({}, IN_PRODUCTION), ({'inventory': inventory}, ('test-inv', *IN_PRODUCTION[1:]))):
            wfj = WorkflowJob.objects.create(name='wf', **wf_fields)
            node = WorkflowJobNode.objects.create(workflow_job=wfj, unified_job_template=jt, project_environment=production)
            assert used(jt.create_unified_job(**node.get_job_kwargs())) == expect

    @pytest.mark.parametrize('ask', [True, False])
    def test_sliced(self, jt, production, prod_inventory, ask):
        jt.ask_inventory_on_launch = jt.ask_credential_on_launch = jt.ask_variables_on_launch = ask
        jt.job_slice_count = 2
        jt.save()
        # the job template inventory has no hosts, so this also checks which one is used to slice
        for i in range(2):
            prod_inventory.hosts.create(name=f'host{i}')
        assert isinstance(jt.create_unified_job(), Job)
        wfj = jt.create_unified_job(project_environment=production)
        assert (type(wfj), wfj.inventory) == (WorkflowJob, prod_inventory)
        nodes = list(wfj.workflow_job_nodes.all())
        assert [used(jt.create_unified_job(**node.get_job_kwargs())) for node in nodes] == [IN_PRODUCTION] * 2


@pytest.mark.django_db
class TestPermissions:
    """Choosing an environment can not be a way to use an inventory or credential without permission"""

    @pytest.fixture(autouse=True)
    def environment_roles(self, setup_managed_roles, production, staging, rando):
        """The use role of an environment does not give access to what it has"""
        for env in (production, staging):
            RoleDefinition.objects.get(name='ProjectEnvironment Use').give_permission(rando, env)

    @pytest.fixture
    def grant(self, prod_inventory, prod_credential, rando):
        def rf():
            prod_inventory.use_role.members.add(rando)
            prod_credential.use_role.members.add(rando)

        return rf

    def test_launch(self, jt, production, staging, rando, launch, grant, prod_inventory):
        jt.execute_role.members.add(rando)
        launch(jt, rando, {'project_environment': staging.pk})
        launch(jt, rando, {'project_environment': production.pk}, expect=403)
        prod_inventory.use_role.members.add(rando)
        launch(jt, rando, {'project_environment': production.pk}, expect=403)
        grant()
        launch(jt, rando, {'project_environment': production.pk})

    def test_launch_with_what_the_job_template_uses(self, jt, production, prod_inventory, prod_credential, machine_credential, rando, launch):
        jt.execute_role.members.add(rando)
        jt.inventory = prod_inventory
        jt.save()
        jt.credentials.remove(machine_credential)
        jt.credentials.add(prod_credential)
        launch(jt, rando, {'project_environment': production.pk})

    def test_default_environment_is_delegated(self, jt, production, rando, launch):
        jt.project_environment = production
        jt.save()
        jt.execute_role.members.add(rando)
        assert used(launch(jt, rando)) == IN_PRODUCTION
        assert used(launch(jt, rando, {'project_environment': production.pk})) == IN_PRODUCTION

    def test_job_template(self, post, patch, jt, project, inventory, production, staging, rando, grant):
        jt.admin_role.members.add(rando)
        project.use_role.members.add(rando)
        inventory.use_role.members.add(rando)
        url = reverse('api:job_template_detail', kwargs={'pk': jt.pk})
        data = {'name': 'new', 'project': project.pk, 'inventory': inventory.pk, 'playbook': 'helloworld.yml', 'project_environment': production.pk}
        patch(url, {'project_environment': staging.pk}, rando, expect=200)
        patch(url, {'project_environment': production.pk}, rando, expect=403)
        post(reverse('api:job_template_list'), data, rando, expect=403)
        grant()
        patch(url, {'project_environment': production.pk}, rando, expect=200)
        post(reverse('api:job_template_list'), data, rando, expect=201)

    def test_relaunch(self, post, jt, production, admin_user, rando, launch, grant):
        jt.execute_role.members.add(rando)
        job = launch(jt, admin_user, {'project_environment': production.pk})
        url = reverse('api:job_relaunch', kwargs={'pk': job.pk})
        with mock.patch('awx.main.models.unified_jobs.UnifiedJob.signal_start', return_value=True):
            post(url, {}, rando, expect=403)
            grant()
            post(url, {}, rando, expect=201)

    def test_schedule(self, post, patch, jt, production, staging, rando, grant):
        jt.admin_role.members.add(rando)
        url = reverse('api:job_template_schedules_list', kwargs={'pk': jt.pk})
        post(url, {'name': 'a', 'rrule': RRULE, 'project_environment': production.pk}, rando, expect=403)
        schedule_url = post(url, {'name': 'a', 'rrule': RRULE, 'project_environment': staging.pk}, rando, expect=201).data['url']
        patch(schedule_url, {'project_environment': production.pk}, rando, expect=403)
        grant()
        patch(schedule_url, {'project_environment': production.pk}, rando, expect=200)

    def test_workflow_node(self, post, patch, jt, production, staging, rando, grant):
        jt.execute_role.members.add(rando)
        wfjt = WorkflowJobTemplate.objects.create(name='wf')
        wfjt.admin_role.members.add(rando)
        url = reverse('api:workflow_job_template_workflow_nodes_list', kwargs={'pk': wfjt.pk})
        post(url, {'unified_job_template': jt.pk, 'project_environment': production.pk}, rando, expect=403)
        node_url = post(url, {'unified_job_template': jt.pk, 'project_environment': staging.pk}, rando, expect=201).data['url']
        patch(node_url, {'project_environment': production.pk}, rando, expect=403)
        grant()
        patch(node_url, {'project_environment': production.pk}, rando, expect=200)

    def test_bulk_launch(self, post, jt, organization, production, staging, rando, grant):
        organization.member_role.members.add(rando)
        jt.execute_role.members.add(rando)
        url = reverse('api:bulk_job_launch')

        def jobs(env):
            return {'jobs': [{'unified_job_template': jt.pk, 'project_environment': env.pk}]}

        with mock.patch('awx.main.models.unified_jobs.UnifiedJob.signal_start', return_value=True):
            post(url, jobs(staging), rando, expect=201)
            assert 'use permission' in str(post(url, jobs(production), rando, expect=400).data)
            grant()
            post(url, jobs(production), rando, expect=201)


@pytest.mark.django_db
class TestDeletedResources:
    """Production can not start using the inventory or credentials of staging because the ones it had are gone"""

    @pytest.mark.parametrize('resource', ['prod_inventory', 'prod_credential'])
    def test_launch_is_blocked(self, request, patch, jt, production, admin_user, launch, resource):
        request.getfixturevalue(resource).delete()
        production.refresh_from_db()
        assert production.missing_resources is True
        assert 'project_environment' in launch(jt, admin_user, {'project_environment': production.pk}, expect=400).data
        launch(jt, admin_user)  # does not use it

        # changing something else is not a review of what is missing
        patch(detail_url(production), {'scm_branch': 'v2'}, admin_user, expect=200)
        launch(jt, admin_user, {'project_environment': production.pk}, expect=400)
        patch(detail_url(production), {'missing_resources': False}, admin_user, expect=200)
        launch(jt, admin_user, {'project_environment': production.pk})

    def test_other_environments(self, staging, production, prod_inventory):
        prod_inventory.delete()
        staging.refresh_from_db()
        assert staging.missing_resources is False

    def test_automatic_launch_fails(self, jt, production, prod_inventory, tmp_path):
        """Schedules and others create the job, so it has to fail when it starts"""
        schedule = Schedule.objects.create(name='s', unified_job_template=jt, rrule=RRULE, project_environment=production)
        prod_inventory.delete()
        schedule = Schedule.objects.get(pk=schedule.pk)
        job = jt.create_unified_job(**schedule.get_job_kwargs())
        task = RunJob()
        task.instance = job
        with mock.patch('awx.main.tasks.jobs.BaseTask.pre_run_hook'), mock.patch.object(task, 'update_model') as update:
            with pytest.raises(RuntimeError, match='was deleted'):
                task.pre_run_hook(job, str(tmp_path))
        assert update.call_args.kwargs['status'] == 'failed'


@pytest.mark.django_db
def test_jinja_in_vars(jt, production, tmp_path):
    """Allowed for what the admins of the project define, but not for what is provided on launch"""
    production.extra_vars = json.dumps({'trusted': '{{ a }}', 'replaced': '{{ b }}'})
    production.save()
    jt.ask_variables_on_launch = True
    jt.save()
    job = jt.create_unified_job(project_environment=production, extra_vars={'replaced': '{{ evil }}'})
    task = RunJob()
    task.build_extra_vars_file(job, str(tmp_path))
    lines = (tmp_path / 'env' / 'extravars').read_text().splitlines()
    assert "trusted: '{{ a }}'" in ''.join(line for line in lines if 'trusted' in line).replace('"', "'")
    assert '!unsafe' not in next(line for line in lines if 'trusted' in line)
    assert '!unsafe' in next(line for line in lines if 'replaced' in line)


@pytest.mark.django_db
class TestLaunchPreview:
    def preview(self, get, jt, user, environment, expect=200):
        url = reverse('api:job_template_launch', kwargs={'pk': jt.pk})
        return get(f'{url}?project_environment={environment}', user, expect=expect).data

    def test_defaults_of_environment(self, get, jt, production, staging, rando, setup_managed_roles):
        jt.project_environment = staging
        jt.save()
        jt.execute_role.members.add(rando)
        self.preview(get, jt, rando, production.pk, expect=400)
        RoleDefinition.objects.get(name='ProjectEnvironment Read').give_permission(rando, production)
        data = self.preview(get, jt, rando, production.pk)
        defaults = data['defaults']
        assert defaults['inventory']['name'] == 'prod-inv'
        assert {cred['name'] for cred in defaults['credentials']} == {'prod-ssh', 'test-cred'}
        assert json.loads(defaults['extra_vars']) == IN_PRODUCTION[2]
        # still tells which one is the default, and nothing is saved
        assert defaults['project_environment']['id'] == staging.pk
        jt.refresh_from_db()
        assert jt.project_environment == staging
        assert self.preview(get, jt, rando, '')['defaults']['inventory']['name'] == 'test-inv'

    def test_can_use(self, get, jt, production, staging, prod_inventory, prod_credential, rando, setup_managed_roles):
        jt.project_environment = staging
        jt.save()
        jt.execute_role.members.add(rando)
        RoleDefinition.objects.get(name='ProjectEnvironment Read').give_permission(rando, production)
        assert self.preview(get, jt, rando, production.pk)['can_use_project_environment'] is False
        RoleDefinition.objects.get(name='ProjectEnvironment Use').give_permission(rando, production)
        assert self.preview(get, jt, rando, production.pk)['can_use_project_environment'] is False
        prod_inventory.use_role.members.add(rando)
        prod_credential.use_role.members.add(rando)
        assert self.preview(get, jt, rando, production.pk)['can_use_project_environment'] is True
        # The default one is delegated with the job template
        assert self.preview(get, jt, rando, staging.pk)['can_use_project_environment'] is True
        assert self.preview(get, jt, rando, '')['can_use_project_environment'] is True

    def test_passwords(self, get, jt, production, machine_credential, admin_user):
        machine_credential.inputs = {'username': 'me', 'password': 'ASK'}
        machine_credential.save()
        assert self.preview(get, jt, admin_user, '')['passwords_needed_to_start'] == ['ssh_password']
        assert self.preview(get, jt, admin_user, production.pk)['passwords_needed_to_start'] == []

    def test_invalid(self, get, jt, admin_user):
        other = Project.objects.create(name='other').environments.create(name='x', scm_branch='x')
        for value in (other.pk, 'x', 0):
            assert 'project_environment' in self.preview(get, jt, admin_user, value, expect=400)
