from unittest import mock

import pytest

from awx.api.versioning import reverse
from awx.main.models import Inventory, Job, JobTemplate, ProjectEnvironment, Schedule, WorkflowJobTemplate
from awx.main.tasks.jobs import RunJob

RRULE = 'DTSTART:20301202T000000Z RRULE:FREQ=DAILY;INTERVAL=1'


@pytest.fixture(autouse=True)
def no_dispatcher():
    with mock.patch('awx.main.models.unified_jobs.UnifiedJob.signal_start', return_value=True):
        yield


@pytest.fixture
def environments(project):
    project.allow_override = True
    project.save()
    ret = {name: project.environments.create(name=name, scm_branch=branch) for name, branch in (('production', 'v1'), ('staging', 'develop'))}
    ProjectEnvironment.objects.update(status='successful', playbook_files=['helloworld.yml'])
    for env in ret.values():
        env.refresh_from_db()
    return ret


@pytest.fixture
def production(environments):
    return environments['production']


@pytest.fixture
def staging(environments):
    return environments['staging']


@pytest.fixture
def prod_inventory(inventory_factory, production):
    inv = inventory_factory('prod-inv')
    inv.locked = True
    inv.save()
    inv.hosts.create(name='prod1')
    inv.allowed_environments.add(production)
    return inv


@pytest.fixture
def jt(project, inventory, execution_environment):
    return JobTemplate.objects.create(
        execution_environment=execution_environment,
        name='deploy',
        project=project,
        inventory=inventory,
        playbook='helloworld.yml',
        ask_project_environment_on_launch=True,
        ask_inventory_on_launch=True,
        ask_scm_branch_on_launch=True,
    )


def jt_url(jt, name='launch'):
    return reverse(f'api:job_template_{name}', kwargs={'pk': jt.pk})


@pytest.mark.django_db
class TestConfiguration:
    def url(self, inventory):
        return reverse('api:inventory_allowed_environments_list', kwargs={'pk': inventory.pk})

    @pytest.mark.parametrize('view', ['inventory_detail', 'constructed_inventory_detail'])
    def test_fields(self, get, patch, inventory, constructed_inventory, admin_user, view):
        inv = constructed_inventory if view.startswith('constructed') else inventory
        url = reverse(f'api:{view}', kwargs={'pk': inv.pk})
        r = get(url, admin_user, expect=200)
        assert r.data['locked'] is False
        assert r.data['related']['allowed_environments'] == self.url(inv)
        assert patch(url, {'locked': True}, admin_user, expect=200).data['locked'] is True

    def test_environments(self, get, post, inventory, production, admin_user):
        post(self.url(inventory), {'id': production.pk}, admin_user, expect=204)
        assert [env['name'] for env in get(self.url(inventory), admin_user, expect=200).data['results']] == ['production']
        post(self.url(inventory), {'id': production.pk, 'disassociate': True}, admin_user, expect=204)
        assert not inventory.allowed_environments.exists()

    def test_permissions(self, patch, post, prod_inventory, project, staging, alice):
        """Neither using the inventory nor managing the project are enough"""
        prod_inventory.use_role.members.add(alice)
        project.admin_role.members.add(alice)
        detail = reverse('api:inventory_detail', kwargs={'pk': prod_inventory.pk})
        patch(detail, {'locked': False}, alice, expect=403)
        post(self.url(prod_inventory), {'id': staging.pk}, alice, expect=403)
        prod_inventory.admin_role.members.add(alice)
        post(self.url(prod_inventory), {'id': staging.pk}, alice, expect=204)
        patch(detail, {'locked': False}, alice, expect=200)

    def test_environment_that_can_not_be_seen(self, post, prod_inventory, staging, alice):
        prod_inventory.admin_role.members.add(alice)
        post(self.url(prod_inventory), {'id': staging.pk}, alice, expect=403)

    def test_deleting_the_environment_does_not_unlock(self, prod_inventory, production):
        production.delete()
        prod_inventory.refresh_from_db()
        assert prod_inventory.locked and not prod_inventory.allowed_environments.exists()
        assert 'is locked' in prod_inventory.get_environment_error(None, '')

    def test_copy(self, post, prod_inventory, production, admin_user):
        with mock.patch('awx.api.generics.trigger_delayed_deep_copy'):
            r = post(reverse('api:inventory_copy', kwargs={'pk': prod_inventory.pk}), {'name': 'copy'}, admin_user, expect=201)
        copy = Inventory.objects.get(pk=r.data['id'])
        assert copy.locked and list(copy.allowed_environments.all()) == [production]


@pytest.mark.django_db
class TestLaunch:
    def test_launch(self, post, jt, prod_inventory, production, staging, admin_user):
        def launch(expect, **data):
            r = post(jt_url(jt), {key: getattr(value, 'pk', value) for key, value in data.items()}, admin_user, expect=expect)
            return str(r.data.get('inventory')) if expect == 400 else Job.objects.get(pk=r.data['id'])

        assert 'can only be used by jobs of its allowed environments' in launch(400, inventory=prod_inventory)
        assert 'staging is not one of its allowed' in launch(400, inventory=prod_inventory, project_environment=staging)
        assert 'with its own branch' in launch(400, inventory=prod_inventory, project_environment=production, scm_branch='develop')
        job = launch(201, inventory=prod_inventory, project_environment=production)
        assert (job.inventory, job.scm_branch) == (prod_inventory, 'v1')
        launch(201, project_environment=staging)

    def test_default_values(self, post, jt, prod_inventory, production, staging, admin_user):
        jt.inventory = prod_inventory
        jt.save()
        assert 'inventory' in post(jt_url(jt), {}, admin_user, expect=400).data
        jt.project_environment = production
        jt.save()
        post(jt_url(jt), {}, admin_user, expect=201)
        assert 'inventory' in post(jt_url(jt), {'project_environment': staging.pk}, admin_user, expect=400).data
        staging.inventory = prod_inventory
        staging.save()
        assert 'inventory' in post(jt_url(jt), {'project_environment': staging.pk}, admin_user, expect=400).data

    def test_unlocked(self, post, jt, prod_inventory, staging, admin_user):
        """The list has no effect until the inventory is locked"""
        Inventory.objects.update(locked=False)
        post(jt_url(jt), {'inventory': prod_inventory.pk, 'project_environment': staging.pk}, admin_user, expect=201)

    def test_locked_environment(self, jt, prod_inventory, inventory, production):
        """What a locked environment ignores is not considered"""
        production.inventory, production.locked = prod_inventory, True
        production.save()
        assert jt.get_locked_inventory_error({'project_environment': production, 'inventory': inventory, 'scm_branch': 'develop'}) is None

    def test_schedule(self, post, patch, jt, prod_inventory, production, staging, admin_user):
        data = {'name': 's', 'rrule': RRULE, 'inventory': prod_inventory.pk}
        url = jt_url(jt, 'schedules_list')
        assert 'inventory' in post(url, dict(data, project_environment=staging.pk), admin_user, expect=400).data
        r = post(url, dict(data, project_environment=production.pk), admin_user, expect=201)
        # Editing only one of the prompts also takes the other ones into account
        detail = reverse('api:schedule_detail', kwargs={'pk': r.data['id']})
        assert 'inventory' in patch(detail, {'project_environment': staging.pk}, admin_user, expect=400).data
        assert 'inventory' in patch(detail, {'scm_branch': 'develop'}, admin_user, expect=400).data
        patch(detail, {'name': 'renamed'}, admin_user, expect=200)
        assert Schedule.objects.get().project_environment == production

    def test_node(self, post, jt, prod_inventory, production, staging, organization, admin_user):
        wfjt = WorkflowJobTemplate.objects.create(name='wf', organization=organization)
        url = reverse('api:workflow_job_template_workflow_nodes_list', kwargs={'pk': wfjt.pk})
        data = {'unified_job_template': jt.pk, 'inventory': prod_inventory.pk}
        assert 'inventory' in post(url, dict(data, project_environment=staging.pk), admin_user, expect=400).data
        post(url, dict(data, project_environment=production.pk), admin_user, expect=201)
        # The workflow can replace the default inventory, but only if there is a prompt for it
        JobTemplate.objects.update(inventory=prod_inventory)
        post(url, {'unified_job_template': jt.pk, 'project_environment': staging.pk}, admin_user, expect=201)
        JobTemplate.objects.update(ask_inventory_on_launch=False)
        assert 'inventory' in post(url, {'unified_job_template': jt.pk, 'project_environment': staging.pk}, admin_user, expect=400).data

    def test_bulk(self, post, jt, inventory, prod_inventory, production, staging, admin_user):
        def launch(expect, job, **data):
            job = dict(job, unified_job_template=jt.pk, identifier='a')
            return post(reverse('api:bulk_job_launch'), dict(data, jobs=[job]), admin_user, expect=expect).data

        assert 'inventory' in launch(400, {'inventory': prod_inventory.pk})['jobs']['a']
        assert 'inventory' in launch(400, {'project_environment': staging.pk}, inventory=prod_inventory.pk)['jobs']['a']
        launch(201, {'project_environment': production.pk}, inventory=prod_inventory.pk)
        launch(201, {'inventory': prod_inventory.pk}, inventory=inventory.pk)

    def test_relaunch(self, post, jt, prod_inventory, production, staging, admin_user):
        Inventory.objects.update(locked=False)
        jobs = {}
        for env in (production, staging):
            r = post(jt_url(jt), {'inventory': prod_inventory.pk, 'project_environment': env.pk}, admin_user, expect=201)
            jobs[env.name] = reverse('api:job_relaunch', kwargs={'pk': r.data['id']})
        Inventory.objects.filter(pk=prod_inventory.pk).update(locked=True)
        post(jobs['production'], {}, admin_user, expect=201)
        assert 'is locked' in str(post(jobs['staging'], {}, admin_user, expect=400).data)
        jt.delete()
        assert 'is locked' in str(post(jobs['staging'], {}, admin_user, expect=400).data)


@pytest.mark.django_db
class TestHostsOfOtherInventories:
    def test_smart(self, post, jt, organization, prod_inventory, inventory, production, staging, admin_user):
        smart = Inventory.objects.create(name='smart', kind='smart', organization=organization, host_filter='name__startswith=prod')
        inventory.hosts.create(name='test1')
        data = {'inventory': smart.pk, 'project_environment': staging.pk}
        assert 'Inventory prod-inv is locked' in str(post(jt_url(jt), data, admin_user, expect=400).data['inventory'])
        post(jt_url(jt), dict(data, project_environment=production.pk), admin_user, expect=201)
        smart.host_filter = 'name__startswith=test'
        smart.save()
        post(jt_url(jt), data, admin_user, expect=201)

    def test_constructed(self, post, jt, constructed_inventory, prod_inventory, inventory, production, staging, admin_user):
        data = {'inventory': constructed_inventory.pk, 'project_environment': staging.pk}
        constructed_inventory.input_inventories.add(inventory)
        post(jt_url(jt), data, admin_user, expect=201)
        constructed_inventory.input_inventories.add(prod_inventory)
        assert 'Inventory prod-inv is locked' in str(post(jt_url(jt), data, admin_user, expect=400).data['inventory'])
        post(jt_url(jt), dict(data, project_environment=production.pk), admin_user, expect=201)

    def test_all_of_them_have_to_allow_it(self, constructed_inventory, prod_inventory, production, staging):
        constructed_inventory.input_inventories.add(prod_inventory)
        constructed_inventory.locked = True
        constructed_inventory.save()
        constructed_inventory.allowed_environments.add(staging)
        for env in (production, staging):
            assert 'is locked' in constructed_inventory.get_environment_error(env, env.scm_branch)
        constructed_inventory.allowed_environments.add(production)
        assert constructed_inventory.get_environment_error(production, 'v1') is None


@pytest.mark.django_db
class TestJobStart:
    """Workflows, callbacks and webhooks do not validate the inventory, so the job fails before running anything"""

    def start(self, job, tmp_path):
        task = RunJob()
        with mock.patch('awx.main.tasks.jobs.BaseTask.pre_run_hook'), mock.patch.object(task, 'update_model') as update:
            with pytest.raises(RuntimeError):
                task.pre_run_hook(job, str(tmp_path))
        assert update.call_args.kwargs['status'] == 'failed'
        return str(update.call_args.kwargs['job_explanation'])

    def test_locked_while_waiting(self, jt, prod_inventory, staging, tmp_path):
        job = jt.create_unified_job(inventory=prod_inventory, project_environment=staging)
        assert 'Inventory prod-inv is locked' in self.start(job, tmp_path)

    def test_inventory_of_workflow(self, jt, prod_inventory, staging, organization, tmp_path):
        wfjt = WorkflowJobTemplate.objects.create(name='wf', organization=organization, inventory=prod_inventory)
        wfjt.workflow_job_template_nodes.create(unified_job_template=jt, project_environment=staging)
        node = wfjt.create_unified_job().workflow_job_nodes.get()
        job = jt.create_unified_job(**node.get_job_kwargs())
        assert job.inventory == prod_inventory
        assert 'staging is not one of its allowed' in self.start(job, tmp_path)

    def test_slices(self, jt, prod_inventory, production, staging):
        prod_inventory.hosts.create(name='prod2')
        jt.job_slice_count = 2
        jt.save()
        for env, allowed in ((production, True), (staging, False)):
            workflow_job = jt.create_unified_job(inventory=prod_inventory, project_environment=env)
            node = workflow_job.workflow_job_nodes.first()
            job = jt.create_unified_job(**node.get_job_kwargs())
            assert (job.project_environment, job.inventory) == (env, prod_inventory)
            assert (job.inventory.get_environment_error(job.project_environment, job.scm_branch) is None) is allowed

    def test_allowed(self, jt, prod_inventory, production, tmp_path):
        job = jt.create_unified_job(inventory=prod_inventory, project_environment=production)
        task = RunJob()
        task.instance = job
        with mock.patch('awx.main.tasks.jobs.BaseTask.pre_run_hook'):
            task.pre_run_hook(job, str(tmp_path))
