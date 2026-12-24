"""
The roles of project environments, and how they relate to the ones of what they are used with
"""

from unittest import mock

import pytest

from django.urls import reverse as django_reverse

from ansible_base.rbac.models import RoleDefinition, RoleUserAssignment

from awx.api.versioning import reverse
from awx.main.access import ProjectAccess
from awx.main.models import ActivityStream, Job, JobTemplate, Project, ProjectEnvironment
from awx.main.models.rbac import get_role_codenames


@pytest.fixture(autouse=True)
def known_playbooks(setup_managed_roles):
    with mock.patch.object(ProjectEnvironment, 'update_playbooks', lambda self: self._set_playbooks('successful', ['helloworld.yml'])):
        yield


@pytest.fixture
def environment(project):
    return project.environments.create(name='staging', scm_branch='develop')


@pytest.fixture
def protected(project, inventory):
    return project.environments.create(name='production', scm_branch='v1', inventory=inventory, locked=True)


@pytest.fixture
def jt(project, inventory):
    return JobTemplate.objects.create(name='deploy', project=project, inventory=inventory, playbook='helloworld.yml', ask_project_environment_on_launch=True)


@pytest.fixture
def launch(post):
    def rf(jt, user, environment=None, expect=201):
        with mock.patch('awx.main.models.unified_jobs.UnifiedJob.signal_start', return_value=True):
            data = {'project_environment': environment.pk} if environment else {}
            return post(reverse('api:job_template_launch', kwargs={'pk': jt.pk}), data, user, expect=expect)

    return rf


def give(name, actor, obj):
    return RoleDefinition.objects.get(name=name).give_permission(actor, obj)


def url_for(environment):
    return reverse('api:project_environment_detail', kwargs={'pk': environment.pk})


def assign_url(actor='user'):
    return django_reverse(f'role{actor}assignment-list')


# read, use, edit, admin, delete
MATRIX = [
    (None, '-----'),
    ('ProjectEnvironment Read', 'r----'),
    ('ProjectEnvironment Use', 'ru---'),
    ('ProjectEnvironment Edit', 'rue--'),
    ('ProjectEnvironment Approve', 'r----'),
    ('ProjectEnvironment Admin', 'ruead'),
    ('Project Use', 'r----'),
    ('Project Update', 'r----'),
    ('Project Admin', 'rue-d'),
    ('JobTemplate Execute', '-----'),
    ('JobTemplate Admin', '-----'),
    ('Inventory Use', '-----'),
    ('Inventory Admin', '-----'),
    ('Organization Member', '-----'),
    ('Organization Execute', '-----'),
    ('Organization JobTemplate Admin', '-----'),
    ('Organization Inventory Admin', '-----'),
    ('Organization Audit', 'r----'),
    ('Organization Project Admin', 'rue-d'),
    ('Organization ProjectEnvironment Admin', 'ruead'),
    ('Organization Admin', 'ruead'),
]


@pytest.mark.django_db
class TestMatrix:
    @pytest.fixture
    def give_role(self, organization, project, inventory, jt, rando):
        def rf(role, environment):
            targets = {'ProjectEnvironment': environment, 'Project': project, 'JobTemplate': jt, 'Inventory': inventory, 'Organization': organization}
            if role:
                give(role, rando, targets[role.split()[0]])

        return rf

    @pytest.mark.parametrize('role, expected', MATRIX)
    @pytest.mark.parametrize('is_protected', [False, True])
    def test_actions(self, get, patch, delete, post, environment, protected, inventory, jt, rando, alice, launch, give_role, role, expected, is_protected):
        environment = protected if is_protected else environment
        give_role(role, environment)
        can = {action: letter != '-' for action, letter in zip(('read', 'use', 'edit', 'admin', 'delete'), expected)}
        if is_protected:
            can['delete'] = can['admin']
        can_change_branch = can['admin'] if is_protected else can['edit']
        # What it has always needs its own permission
        has_inventory = is_protected
        can_use_inventory = rando in inventory.use_role
        url = url_for(environment)

        r = get(url, rando, expect=200 if can['read'] else 403)
        assert get(reverse('api:project_environment_list'), rando, expect=200).data['count'] >= int(can['read'])
        if can['read']:
            expected_capabilities = {**can, 'use': can['use'] and (can_use_inventory or not has_inventory)}
            expected_capabilities['change_version'] = can_change_branch
            expected_capabilities['approve'] = can['admin'] or role == 'ProjectEnvironment Approve'
            assert r.data['summary_fields']['user_capabilities'] == {k: v for k, v in expected_capabilities.items() if k != 'read'}
            assert r.data['protected'] is is_protected

        patch(url, {'extra_vars': 'a: 1'}, rando, expect=200 if can['edit'] else 403)
        patch(url, {'scm_branch': 'other'}, rando, expect=200 if can_change_branch else 403)
        patch(url, {'locked': not is_protected, 'inventory': inventory.pk}, rando, expect=200 if can['admin'] and (can_use_inventory or has_inventory) else 403)
        environment.refresh_from_db()
        assert environment.scm_branch == ('other' if can_change_branch else ('v1' if is_protected else 'develop'))

        role_definition = RoleDefinition.objects.get(name='ProjectEnvironment Use')
        response = post(assign_url(), {'role_definition': role_definition.pk, 'user': rando.pk, 'object_id': str(environment.pk)}, rando)
        # 400 if the environment is not visible
        assert (response.status_code == 201) is can['admin'], response.data
        delete(url, rando, expect=204 if can['delete'] else 403)

    @pytest.mark.parametrize('role, expected', MATRIX)
    def test_launch(self, environment, jt, rando, launch, give_role, role, expected):
        """Execute is needed in addition to the use of the environment"""
        give_role(role, environment)
        can_execute = rando in jt.execute_role
        launch(jt, rando, environment, expect=201 if can_execute and expected[1] == 'u' else 403)
        jt.execute_role.members.add(rando)
        launch(jt, rando, environment, expect=201 if expected[1] == 'u' else 403)

    @pytest.mark.parametrize('role', [role for role, _ in MATRIX if role and role.startswith('ProjectEnvironment')])
    def test_no_access_to_anything_else(self, protected, project, inventory, jt, organization, rando, role):
        give(role, rando, protected)
        for obj in (project, inventory, jt, organization):
            assert not rando.has_obj_perm(obj, 'view')
        assert not ProjectAccess(rando).can_read(project)

    @pytest.mark.parametrize('field', ['admin_role', 'auditor_role'])
    def test_old_organization_roles(self, organization, environment, rando, field):
        getattr(organization, field).members.add(rando)
        assert not RoleDefinition.objects.filter(name__endswith='Compat').exists()
        assert rando.has_obj_perm(environment, 'view')
        assert rando.has_obj_perm(environment, 'change') is (field == 'admin_role')

    def test_old_project_admin_role(self, project, environment, rando):
        project.admin_role.members.add(rando)
        assert RoleUserAssignment.objects.get(user=rando).role_definition.name == 'Project Admin'
        assert not any('environment' in codename for codename in get_role_codenames(project.admin_role))


@pytest.mark.django_db
class TestProtected:
    def test_by_locked_inventory(self, get, patch, environment, inventory, rando):
        """Changing the branch would change what can run in the inventory, which the admins of the project do not decide"""
        give('ProjectEnvironment Edit', rando, environment)
        inventory.allowed_environments.add(environment)
        patch(url_for(environment), {'scm_branch': 'a'}, rando, expect=200)
        inventory.locked = True
        inventory.save()
        assert get(url_for(environment), rando, expect=200).data['protected'] is True
        r = patch(url_for(environment), {'scm_branch': 'b'}, rando, expect=403)
        assert 'scm_branch' in str(r.data['detail'])
        give('ProjectEnvironment Admin', rando, environment)
        patch(url_for(environment), {'scm_branch': 'b'}, rando, expect=200)

    def test_can_send_unchanged_values(self, get, put, protected, rando, inventory):
        """The web interface always sends all the fields"""
        give('ProjectEnvironment Edit', rando, protected)
        data = get(url_for(protected), rando, expect=200).data
        put(url_for(protected), {**data, 'description': 'new'}, rando, expect=200)
        put(url_for(protected), {**data, 'locked': False}, rando, expect=403)
        put(url_for(protected), {**data, 'inventory': None, 'locked': False}, rando, expect=403)

    @pytest.mark.parametrize('value', [False, 'false', 'no', '0', 0, 'off'])
    def test_any_way_of_unlocking(self, patch, protected, rando, value):
        give('ProjectEnvironment Edit', rando, protected)
        patch(url_for(protected), {'locked': value}, rando, expect=403)
        protected.refresh_from_db()
        assert protected.locked

    def test_editor_cannot_lock(self, patch, environment, inventory, rando):
        """Would not be able to undo it"""
        give('ProjectEnvironment Edit', rando, environment)
        give('Inventory Use', rando, inventory)
        patch(url_for(environment), {'inventory': inventory.pk}, rando, expect=200)
        patch(url_for(environment), {'locked': True}, rando, expect=403)

    @pytest.mark.parametrize(
        'role, is_protected, expected',
        [
            ('ProjectEnvironment Edit', False, 403),
            ('ProjectEnvironment Edit', True, 403),
            ('Project Admin', False, 200),
            ('Project Admin', True, 403),
            ('ProjectEnvironment Admin', True, 200),
        ],
    )
    def test_jinja(self, patch, environment, protected, project, rando, role, is_protected, expected):
        """It runs code, so it can not be used to get around the protection"""
        environment = protected if is_protected else environment
        give(role, rando, project if role == 'Project Admin' else environment)
        url = url_for(environment)
        for extra_vars in ('a: "{{ lookup(\'pipe\', \'id\') }}"', 'a: "\\x7b\\x7b x }}"', '{"a": [{"b": "{% if x %}{% endif %}"}]}', '"{{ x }}": 1'):
            patch(url, {'extra_vars': extra_vars}, rando, expect=expected)
            # What an admin added can be saved again, as the web interface does
            ProjectEnvironment.objects.filter(pk=environment.pk).update(extra_vars=extra_vars)
            patch(url, {'extra_vars': extra_vars, 'description': 'new'}, rando, expect=200)
            patch(url, {'extra_vars': 'a: 1'}, rando, expect=200)


@pytest.mark.django_db
class TestCreator:
    def test_creator_is_admin(self, post, patch, project, inventory, rando):
        give('Project Admin', rando, project)
        give('Inventory Use', rando, inventory)
        data = {'name': 'production', 'scm_branch': 'v1', 'inventory': inventory.pk, 'locked': True}
        r = post(reverse('api:project_environments_list', kwargs={'pk': project.pk}), data, rando, expect=201)
        assert r.data['summary_fields']['user_capabilities'] == dict.fromkeys(('edit', 'delete', 'use', 'admin', 'change_version', 'approve'), True)
        patch(r.data['url'], {'locked': False}, rando, expect=200)
        assert RoleUserAssignment.objects.get(user=rando, content_type__model='projectenvironment').role_definition.name == 'ProjectEnvironment Admin'

    def test_creator_of_project(self, post, organization, rando):
        """Is not the admin of the environments of others, and has the same roles as before environments existed"""
        content_type = RoleDefinition.objects.get(name='Organization Admin').content_type
        permissions = ['view_organization', 'add_project']
        rd = RoleDefinition.objects.create_from_permissions(name='Project creator', permissions=permissions, content_type=content_type)
        rd.give_permission(rando, organization)
        data = {'name': 'new', 'organization': organization.pk, 'scm_type': 'git', 'scm_url': 'https://foo.invalid'}
        with mock.patch.object(Project, 'update'):
            project = Project.objects.get(pk=post(reverse('api:project_list'), data, rando, expect=201).data['id'])
        assert rando in project.admin_role.members.all()
        assert RoleUserAssignment.objects.get(user=rando, content_type__model='project').role_definition.name == 'Project Admin'
        environment = project.environments.create(name='production', scm_branch='v1')
        assert not rando.has_obj_perm(environment, 'change')

    def test_no_redundant_role_for_project(self, post, organization, rando):
        organization.project_admin_role.members.add(rando)
        data = {'name': 'new', 'organization': organization.pk, 'scm_type': 'git', 'scm_url': 'https://foo.invalid'}
        with mock.patch.object(Project, 'update'):
            post(reverse('api:project_list'), data, rando, expect=201)
        assert not RoleUserAssignment.objects.filter(user=rando, content_type__model='project').exists()

    @pytest.mark.parametrize('role, project_role', [('Organization ProjectEnvironment Admin', None), ('ProjectEnvironment Admin', 'Project Use')])
    def test_create(self, post, organization, project, environment, rando, role, project_role):
        """Being an admin of all the environments allows creating more, being an admin of one does not"""
        give(role, rando, organization if role.startswith('Organization') else environment)
        if project_role:
            give(project_role, rando, project)
        url = reverse('api:project_environments_list', kwargs={'pk': project.pk})
        post(url, {'name': 'x', 'scm_branch': 'x'}, rando, expect=403 if project_role else 201)

    def test_custom_role_to_create(self, post, project, rando):
        permissions = ['view_project', 'add_projectenvironment']
        rd = RoleDefinition.objects.create_from_permissions(name='Environment creator', permissions=permissions, content_type=project_ct(project))
        rd.give_permission(rando, project)
        post(reverse('api:project_environment_list'), {'name': 'x', 'scm_branch': 'x', 'project': project.pk}, rando, expect=201)


def project_ct(project):
    return RoleDefinition.objects.get(name='Project Admin').content_type


@pytest.mark.django_db
class TestAssignment:
    def test_same_job_template_other_environment(self, project, jt, environment, protected, team, rando, launch):
        """A team can launch in staging but not in production"""
        team.member_role.members.add(rando)
        give('JobTemplate Execute', team, jt)
        give('ProjectEnvironment Use', team, environment)
        assert Job.objects.get(pk=launch(jt, rando, environment).data['id']).scm_branch == 'develop'
        launch(jt, rando, protected, expect=403)

    def test_from_api(self, post, get, delete, environment, team, rando, admin_user, alice):
        """Only the admins of the environment manage who has access"""
        read = RoleDefinition.objects.get(name='ProjectEnvironment Read')
        data = {'role_definition': read.pk, 'team': team.pk, 'object_id': str(environment.pk)}
        given = post(assign_url('team'), data, admin_user, expect=201).data
        team.member_role.members.add(rando)
        assert get(url_for(environment), rando, expect=200)

        # Can not get more access for themselves, or remove the one of others
        edit = give('ProjectEnvironment Edit', alice, environment)
        admin = RoleDefinition.objects.get(name='ProjectEnvironment Admin')
        post(assign_url(), {'role_definition': admin.pk, 'user': alice.pk, 'object_id': str(environment.pk)}, alice, expect=403)
        delete(given['url'], alice, expect=403)
        assert not alice.has_obj_perm(environment, 'change')

        entry = ActivityStream.objects.filter(object1='project_environment', operation='associate', user=alice).get()
        assert list(entry.project_environment.all()) == [environment]
        edit.delete()

        give('ProjectEnvironment Admin', alice, environment)
        delete(given['url'], alice, expect=204)
        get(url_for(environment), rando, expect=403)

    def test_access_list(self, get, project, environment, rando, alice, admin_user):
        give('ProjectEnvironment Use', rando, environment)
        give('Organization Admin', alice, project.organization)
        url = django_reverse('role-user-access', kwargs={'model_name': 'awx.projectenvironment', 'pk': environment.pk})
        users = {u['username']: u['object_role_assignments'] for u in get(f'{url}?order_by=username', admin_user, expect=200).data['results']}
        assert [a['role_definition']['name'] for a in users[rando.username]] == ['ProjectEnvironment Use']
        assert [a['type'] for a in users[alice.username]] == ['indirect']

    def test_deleting_removes_assignments(self, delete, environment, rando, admin_user):
        give('ProjectEnvironment Use', rando, environment)
        delete(url_for(environment), admin_user, expect=204)
        assert not RoleUserAssignment.objects.filter(user=rando).exists()

    def test_moving_the_project(self, project, environment, organization_factory, rando):
        other = organization_factory('other').organization
        give('Organization ProjectEnvironment Admin', rando, other)
        assert not rando.has_obj_perm(environment, 'change')
        project.organization = other
        project.save()
        assert rando.has_obj_perm(environment, 'change')
