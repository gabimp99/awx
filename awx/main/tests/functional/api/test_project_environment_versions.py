"""
History of the versions of project environments, promotion, approval, and what is deployed in them
"""

from unittest import mock

import pytest

from ansible_base.rbac.models import RoleDefinition

from awx.api.versioning import reverse
from awx.main.migrations._project_environments import add_versions_and_deployments
from awx.main.models import (
    ActivityStream,
    Job,
    JobTemplate,
    Project,
    ProjectEnvironment,
    ProjectEnvironmentDeployment,
    ProjectEnvironmentVersion,
    ProjectUpdate,
    WorkflowJob,
    WorkflowJobNode,
)

A, B, C = 'a' * 40, 'b' * 40, 'c' * 40


@pytest.fixture(autouse=True)
def no_dispatcher(setup_managed_roles):
    with mock.patch('awx.main.models.unified_jobs.UnifiedJob.signal_start', return_value=True):
        yield


@pytest.fixture
def staging(project):
    return project.environments.create(name='staging', scm_branch='develop')


@pytest.fixture
def production(project):
    environment = project.environments.create(name='production', scm_branch=A, requires_approval=True)
    environment.record_update(['helloworld.yml'], A)
    return environment


@pytest.fixture
def jt(project, inventory):
    return JobTemplate.objects.create(
        name='deploy',
        project=project,
        inventory=inventory,
        playbook='helloworld.yml',
        ask_project_environment_on_launch=True,
        ask_scm_branch_on_launch=True,
        ask_inventory_on_launch=True,
    )


@pytest.fixture
def run_job(jt):
    def rf(environment, scm_revision, status='successful', template=None, **kwargs):
        job = (template or jt).create_unified_job(project_environment=environment)
        for name, value in dict(kwargs, scm_revision=scm_revision).items():
            setattr(job, name, value)
        job.save()
        job.status = 'running'
        job.save()
        job.status = status
        job.save(update_fields=['status'])
        return job

    return rf


@pytest.fixture
def people(alice, bob, production):
    """alice asks and bob approves"""
    give('ProjectEnvironment Edit', alice, production)
    give('ProjectEnvironment Approve', bob, production)
    return alice, bob


def give(name, user, obj):
    RoleDefinition.objects.get(name=name).give_permission(user, obj)


def url_for(environment, name='detail'):
    return reverse(f'api:project_environment_{name}', kwargs={'pk': environment.pk})


def version_url(version_id, name):
    return reverse(f'api:project_environment_version_{name}', kwargs={'pk': version_id})


@pytest.fixture
def request_version(post):
    def rf(environment, data, user, expect=201):
        data = {key: getattr(value, 'pk', value) for key, value in data.items()}
        return post(url_for(environment, 'versions_list'), data, user, expect=expect).data

    return rf


def history(environment):
    fields = ('kind', 'status', 'is_current', 'scm_branch', 'scm_revision')
    return list(environment.versions.order_by('id').values_list(*fields))


@pytest.mark.django_db
class TestDeployments:
    def test_last_successful_job_of_each_template(self, get, staging, jt, run_job, project, inventory, admin_user):
        assert 'last_deployment' not in get(url_for(staging), admin_user, expect=200).data['summary_fields']
        other = JobTemplate.objects.create(name='migrate', project=project, inventory=inventory, playbook='x.yml', ask_project_environment_on_launch=True)
        staging.record_update(['helloworld.yml', 'x.yml'], B)
        run_job(staging, A, template=other)
        run_job(staging, A)
        last = run_job(staging, B)
        for status in ('failed', 'canceled', 'error'):
            run_job(staging, C, status=status)
        run_job(staging, C, job_type='check')
        run_job(None, C)

        rows = get(url_for(staging, 'deployments_list'), admin_user, expect=200).data['results']
        assert [(row['job_template'], row['scm_revision'], row['is_current']) for row in rows] == [(jt.pk, B, True), (other.pk, A, False)]
        assert (rows[0]['job'], rows[0]['scm_branch']) == (last.pk, 'develop')
        summary = get(url_for(staging), admin_user, expect=200).data['summary_fields']['last_deployment']
        assert (summary['job'], summary['scm_revision'], summary['job_template']['name'], summary['is_current']) == (last.pk, B, 'deploy', True)

        # The branch has new commits that were not deployed
        staging.record_update(['helloworld.yml'], C)
        assert get(url_for(staging), admin_user, expect=200).data['summary_fields']['last_deployment']['is_current'] is False

    def test_is_current_before_the_update(self, get, staging, run_job, admin_user):
        """A commit is known without updating the project, but not the one of a branch"""
        run_job(staging, B)
        for scm_branch, expected in (('main', None), (B, True), (C, False)):
            ProjectEnvironment.objects.filter(pk=staging.pk).update(scm_branch=scm_branch, scm_revision='', status='pending')
            assert get(url_for(staging), admin_user, expect=200).data['summary_fields']['last_deployment']['is_current'] is expected

    def test_kept_when_the_job_is_deleted(self, get, staging, run_job, admin_user):
        Job.objects.filter(pk=run_job(staging, A).pk).delete()  # same as the clean up of old jobs
        (row,) = get(url_for(staging, 'deployments_list'), admin_user, expect=200).data['results']
        assert (row['job'], row['scm_revision']) == (None, A)

    def test_older_job_that_is_saved_later(self, staging, run_job):
        old = run_job(staging, A)
        run_job(staging, B)
        old.save()
        assert staging.deployments.get().scm_revision == B

    def test_slices(self, staging, jt, run_job):
        """It is not deployed until all of the slices are"""
        workflow_job = WorkflowJob.objects.create(job_template=jt, is_sliced_job=True)
        jobs = [run_job(staging, A, status='failed', job_slice_count=2, job_slice_number=number) for number in (1, 2)]
        for job in jobs:
            WorkflowJobNode.objects.create(workflow_job=workflow_job, job=job)
        for job, expected in zip(jobs, (0, 1)):
            job = Job.objects.get(pk=job.pk)
            job.status = 'successful'
            job.save()
            assert staging.deployments.count() == expected

    def test_error_does_not_affect_the_job(self, staging, run_job):
        with mock.patch.object(ProjectEnvironmentDeployment.objects, 'update_or_create', side_effect=RuntimeError):
            assert Job.objects.get(pk=run_job(staging, A).pk).status == 'successful'

    def test_permissions(self, get, post, staging, run_job, rando):
        run_job(staging, A)
        get(url_for(staging, 'deployments_list'), rando, expect=403)
        give('ProjectEnvironment Read', rando, staging)
        assert get(url_for(staging, 'deployments_list'), rando, expect=200).data['count'] == 1
        post(url_for(staging, 'deployments_list'), {}, rando, expect=405)


@pytest.mark.django_db
class TestVersions:
    def test_direct_changes(self, get, patch, staging, admin_user):
        patch(url_for(staging), {'scm_branch': 'release'}, admin_user, expect=200)
        patch(url_for(staging), {'description': 'x'}, admin_user, expect=200)
        assert history(staging) == [('initial', 'applied', False, 'develop', ''), ('edit', 'applied', True, 'release', '')]
        staging.refresh_from_db()
        staging.record_update([], B)
        r = get(url_for(staging), admin_user, expect=200)
        assert r.data['summary_fields']['current_version']['scm_revision'] == B
        # Following updates of the same branch are not versions
        staging.record_update([], C)
        assert staging.versions.count() == 2
        assert (staging.scm_revision, staging.current_version.scm_revision) == (C, B)

    def test_promote(self, get, staging, project, run_job, request_version, admin_user):
        qa = project.environments.create(name='qa', scm_branch='main')
        run_job(staging, B)
        r = request_version(qa, {'source_environment': staging, 'description': 'Sprint 12'}, admin_user)
        assert (r['kind'], r['status'], r['is_current'], r['pinned']) == ('promotion', 'applied', True, True)
        assert (r['scm_branch'], r['scm_revision'], r['previous_branch'], r['description']) == ('develop', B, 'main', 'Sprint 12')
        assert r['summary_fields']['source_environment']['name'] == 'staging'
        assert r['summary_fields']['finished_by']['username'] == admin_user.username
        qa.refresh_from_db()
        assert (qa.scm_branch, qa.status) == (B, 'pending')
        assert ActivityStream.objects.filter(project_environment=qa, operation='update').count() == 1

        # The name of the branch is kept in the next promotion
        run_job(qa, B)
        uat = project.environments.create(name='uat', scm_branch='main')
        assert request_version(uat, {'source_environment': qa}, admin_user)['scm_branch'] == 'develop'
        rows = get(url_for(uat, 'versions_list'), admin_user, expect=200).data['results']
        assert [row['kind'] for row in rows] == ['promotion', 'initial']

    def test_promote_errors(self, staging, project, organization, run_job, request_version, alice, admin_user):
        qa = project.environments.create(name='qa', scm_branch=A)
        assert 'No job' in str(request_version(qa, {'source_environment': staging}, admin_user, expect=400))
        run_job(staging, A)
        assert 'already uses' in str(request_version(qa, {'source_environment': staging}, admin_user, expect=400))
        run_job(staging, B)
        # Someone deployed another version after the user looked at it
        assert 'scm_revision' in request_version(qa, {'source_environment': staging, 'scm_revision': A}, admin_user, expect=400)
        assert 'source_environment' in request_version(staging, {'source_environment': staging}, admin_user, expect=400)
        foreign = Project.objects.create(name='other', organization=organization, scm_type='git').environments.create(name='x', scm_branch='x')
        assert 'source_environment' in request_version(foreign, {'source_environment': staging}, admin_user, expect=400)
        for data in ({}, {'scm_branch': 'x', 'source_environment': staging}, {'scm_branch': 'x', 'scm_revision': A}, {'scm_revision': A}):
            request_version(qa, data, admin_user, expect=400)
        give('ProjectEnvironment Edit', alice, qa)
        request_version(qa, {'source_environment': staging}, alice, expect=403)
        give('ProjectEnvironment Read', alice, staging)
        request_version(qa, {'source_environment': staging, 'scm_revision': B}, alice)

    def test_rollback(self, staging, project, run_job, request_version, admin_user):
        qa = project.environments.create(name='qa', scm_branch='main')
        first = qa.versions.get()
        assert 'already uses' in str(request_version(qa, {'rollback_to': first}, admin_user, expect=400))
        for revision in (A, B):
            run_job(staging, revision)
            request_version(qa, {'source_environment': staging}, admin_user)
        r = request_version(qa, {'rollback_to': qa.versions.get(scm_revision=A)}, admin_user)
        assert (r['kind'], r['scm_branch'], r['scm_revision'], r['pinned']) == ('rollback', 'develop', A, True)
        qa.refresh_from_db()
        assert qa.scm_branch == A
        # The first one was following a branch, so it does it again
        request_version(qa, {'rollback_to': first}, admin_user)
        qa.refresh_from_db()
        assert qa.scm_branch == 'main'
        assert [version.is_current for version in qa.versions.order_by('id')] == [False] * 4 + [True]
        assert 'rollback_to' in request_version(qa, {'rollback_to': staging.versions.get()}, admin_user, expect=400)

    def test_history_is_read_only(self, get, patch, delete, staging, admin_user):
        url = version_url(staging.versions.get().pk, 'detail')
        get(url, admin_user, expect=200)
        patch(url, {'description': 'x'}, admin_user, expect=405)
        delete(url, admin_user, expect=405)

    @pytest.mark.parametrize(
        'role, locked, expect',
        [
            ('ProjectEnvironment Use', False, 403),
            ('ProjectEnvironment Approve', False, 403),
            ('ProjectEnvironment Edit', False, 201),
            ('ProjectEnvironment Edit', True, 403),
            ('ProjectEnvironment Admin', True, 201),
        ],
    )
    def test_permissions(self, get, staging, inventory, request_version, rando, role, locked, expect):
        get(url_for(staging, 'versions_list'), rando, expect=403)
        assert get(reverse('api:project_environment_version_list'), rando, expect=200).data['count'] == 0
        staging.inventory, staging.locked = inventory, locked
        staging.save()
        give(role, rando, staging)
        request_version(staging, {'scm_branch': 'x'}, rando, expect=expect)
        assert get(reverse('api:project_environment_version_list'), rando, expect=200).data['count'] == (2 if expect == 201 else 1)

    def test_queries_of_list(self, get, project, admin_user, run_job, django_assert_max_num_queries):
        url = reverse('api:project_environment_list')
        project.environments.create(name='x0', scm_branch='x')
        get(url, admin_user, expect=200)

        def count():
            from django.db import connection
            from django.test.utils import CaptureQueriesContext

            with CaptureQueriesContext(connection) as context:
                get(url, admin_user, expect=200)
            return len(context)

        before = count()
        for number in range(1, 6):
            run_job(project.environments.create(name=f'x{number}', scm_branch='x'), A)
        assert count() - before <= 5 + 3  # the credentials of each one, and the relations of the ones prefetched


@pytest.mark.django_db
class TestApproval:
    def test_promote(self, get, post, staging, production, run_job, request_version, people):
        alice, bob = people
        give('ProjectEnvironment Read', alice, staging)
        run_job(staging, B)
        r = request_version(production, {'source_environment': staging}, alice)
        assert (r['status'], r['is_current'], r['scm_revision']) == ('pending', False, B)
        assert r['summary_fields']['user_capabilities'] == {'approve': False, 'cancel': True}
        production.refresh_from_db()
        assert production.scm_branch == A  # nothing changes yet

        pending = get(reverse('api:project_environment_version_list') + '?status=pending', bob, expect=200).data['results']
        assert [(row['id'], row['summary_fields']['user_capabilities']) for row in pending] == [(r['id'], {'approve': True, 'cancel': False})]
        assert get(url_for(production), bob, expect=200).data['summary_fields']['pending_version']['id'] == r['id']

        assert 'Another person' in str(post(version_url(r['id'], 'approve'), {}, alice, expect=403).data)
        r = post(version_url(r['id'], 'approve'), {}, bob, expect=200).data
        assert (r['status'], r['is_current']) == ('applied', True)
        assert (r['summary_fields']['created_by']['username'], r['summary_fields']['finished_by']['username']) == ('alice', 'bob')
        production.refresh_from_db()
        assert production.scm_branch == B
        assert 'pending_version' not in get(url_for(production), bob, expect=200).data['summary_fields']
        post(version_url(r['id'], 'approve'), {}, bob, expect=400)

    def test_nobody_approves_their_own(self, post, production, request_version, admin_user, alice):
        """This includes superusers and the admins of the environment"""
        give('ProjectEnvironment Admin', alice, production)
        for user in (admin_user, alice):
            version = request_version(production, {'scm_branch': B}, user)
            ProjectEnvironmentVersion.objects.update(scm_revision=B)
            post(version_url(version['id'], 'approve'), {}, user, expect=403)
            post(version_url(version['id'], 'deny'), {}, user, expect=403)
            post(version_url(version['id'], 'cancel'), {}, user, expect=200)

    @pytest.mark.parametrize('role', [None, 'Read', 'Use', 'Edit'])
    def test_approve_permission(self, post, production, request_version, admin_user, rando, role):
        version = request_version(production, {'scm_branch': B}, admin_user)
        if role:
            give(f'ProjectEnvironment {role}', rando, production)
        for action in ('approve', 'deny', 'cancel'):
            post(version_url(version['id'], action), {}, rando, expect=403)

    def test_project_admin_does_not_approve(self, post, project, production, request_version, admin_user, rando):
        give('Project Admin', rando, project)
        version = request_version(production, {'scm_branch': B}, admin_user)
        post(version_url(version['id'], 'approve'), {}, rando, expect=403)
        post(version_url(version['id'], 'cancel'), {}, admin_user, expect=200)
        request_version(production, {'scm_branch': C}, rando)

    @pytest.mark.parametrize('action, status', [('deny', 'denied'), ('cancel', 'canceled')])
    def test_deny_and_cancel(self, post, production, request_version, people, action, status):
        alice, bob = people
        version = request_version(production, {'scm_branch': B}, alice)
        assert 'already has' in str(request_version(production, {'scm_branch': C}, alice, expect=400))
        user = bob if action == 'deny' else alice
        assert post(version_url(version['id'], action), {}, user, expect=200).data['status'] == status
        for name in ('approve', 'deny'):
            post(version_url(version['id'], name), {}, bob, expect=400)
        production.refresh_from_db()
        assert production.scm_branch == A
        assert 'rollback_to' in request_version(production, {'rollback_to': version['id']}, alice, expect=400)
        request_version(production, {'scm_branch': C}, alice)

    def test_rollback_needs_approval(self, post, production, request_version, people):
        alice, bob = people
        first = production.versions.get()
        version = request_version(production, {'scm_branch': 'v2'}, alice)
        ProjectEnvironmentVersion.record_update(production.project, 'v2', B)
        post(version_url(version['id'], 'approve'), {}, bob, expect=200)
        assert request_version(production, {'rollback_to': first}, alice)['status'] == 'pending'

    def test_branch_is_resolved_before_approval(self, post, production, request_version, people):
        """What is approved is a commit, not whatever the tag has later"""
        alice, bob = people
        version = request_version(production, {'scm_branch': 'v2'}, alice)
        assert version['scm_revision'] == ''
        assert ProjectUpdate.objects.latest('id').scm_branch == 'v2'
        assert 'not known yet' in str(post(version_url(version['id'], 'approve'), {}, bob, expect=400).data)
        ProjectEnvironmentVersion.record_update(production.project, 'v2', B)
        ProjectEnvironmentVersion.record_update(production.project, 'v2', C)  # the tag was moved
        post(version_url(version['id'], 'approve'), {}, bob, expect=200)
        production.refresh_from_db()
        assert (production.scm_branch, production.current_version.scm_branch) == (B, 'v2')

    def test_branch_that_does_not_exist(self, production, request_version, people):
        request_version(production, {'scm_branch': 'typo'}, people[0])
        ProjectEnvironmentVersion.record_update(production.project, 'typo', None)
        assert production.versions.latest('created').status == 'failed'
        request_version(production, {'scm_branch': 'v2'}, people[0])

    def test_default_branch_of_project(self, project, production, request_version, people):
        Project.objects.filter(pk=project.pk).update(scm_branch='main')
        assert request_version(production, {'scm_branch': 'main'}, people[0])['scm_revision'] == project.scm_revision

    def test_environment_changed_in_the_meantime(self, post, patch, production, request_version, people, admin_user):
        version = request_version(production, {'scm_branch': B}, people[0])
        ProjectEnvironmentVersion.objects.filter(pk=version['id']).update(scm_revision=B)
        patch(url_for(production), {'requires_approval': False}, admin_user, expect=200)
        patch(url_for(production), {'scm_branch': C}, admin_user, expect=200)
        assert 'has changed' in str(post(version_url(version['id'], 'approve'), {}, people[1], expect=400).data)

    def test_branch_can_not_be_edited(self, patch, production, admin_user, alice):
        give('ProjectEnvironment Edit', alice, production)
        for user in (admin_user, alice):
            assert 'need approval' in str(patch(url_for(production), {'scm_branch': B}, user, expect=400).data['scm_branch'])
            patch(url_for(production), {'scm_branch': A, 'description': 'x'}, user, expect=200)
        # Both at the same time neither
        patch(url_for(production), {'scm_branch': B, 'requires_approval': False}, admin_user, expect=400)
        r = patch(url_for(production), {'requires_approval': False}, alice, expect=403)
        assert 'requires_approval' in str(r.data)

    def test_enable_in_environment_with_branch(self, post, patch, staging, jt, admin_user):
        """It uses the commit, since the content of a branch can change without approval"""
        r = patch(url_for(staging), {'requires_approval': True}, admin_user, expect=200)
        assert (r.data['protected'], r.data['status'], r.data['scm_branch']) == (True, 'pending', 'develop')
        launch_url = reverse('api:job_template_launch', kwargs={'pk': jt.pk})
        assert 'not known yet' in str(post(launch_url, {'project_environment': staging.pk}, admin_user, expect=400).data)
        staging.refresh_from_db()
        staging.record_update(['helloworld.yml'], B)
        staging.refresh_from_db()
        assert (staging.scm_branch, staging.scm_revision, staging.status) == (B, B, 'successful')
        assert history(staging) == [('initial', 'applied', True, 'develop', B)]
        post(launch_url, {'project_environment': staging.pk}, admin_user, expect=201)

    def test_enable_with_default_branch_of_project(self, patch, project, admin_user):
        Project.objects.filter(pk=project.pk).update(scm_branch='main')
        project.refresh_from_db()
        environment = project.environments.create(name='x', scm_branch='main')
        patch(url_for(environment), {'requires_approval': True}, admin_user, expect=200)
        environment.refresh_from_db()
        assert environment.scm_branch == project.scm_revision

    def test_other_branch_on_launch(self, get, post, project, jt, production, inventory_factory, admin_user):
        project.allow_override = True
        project.save()
        url = reverse('api:job_template_launch', kwargs={'pk': jt.pk})
        r = get(f'{url}?project_environment={production.pk}', admin_user, expect=200)
        assert (r.data['ask_scm_branch_on_launch'], r.data['ask_inventory_on_launch']) == (False, True)
        data = {'project_environment': production.pk, 'inventory': inventory_factory('other').pk}
        assert 'need approval' in str(post(url, dict(data, scm_branch='fix'), admin_user, expect=400).data['scm_branch'])
        job = Job.objects.get(pk=post(url, data, admin_user, expect=201).data['id'])
        assert (job.scm_branch, job.inventory_id) == (A, data['inventory'])

    def test_simultaneous_requests(self, production):
        with pytest.raises(Exception, match='(?i)unique'):
            for reference in (B, C):
                ProjectEnvironmentVersion.objects.create(environment=production, scm_branch=reference)


@pytest.mark.django_db
def test_migration(project, jt, run_job, admin_user):
    from django.apps import apps

    environment = project.environments.create(name='production', scm_branch='v1')
    run_job(environment, A)
    last = run_job(environment, B)
    ProjectEnvironmentVersion.objects.all().delete()
    ProjectEnvironmentDeployment.objects.all().delete()
    add_versions_and_deployments(apps, None)
    environment = ProjectEnvironment.objects.get(pk=environment.pk)
    assert (environment.current_version.scm_branch, environment.current_version.kind) == ('v1', 'initial')
    deployment = environment.last_deployment
    assert (deployment.job, deployment.job_template, deployment.scm_revision, deployment.scm_branch) == (last, jt, B, 'v1')
