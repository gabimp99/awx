from contextlib import suppress

from awxkit.api.mixins import DSAdapter, HasCreate, HasStatus
from awxkit.api.pages import Inventory, Project
from awxkit.api.resources import resources
from awxkit.utils import random_title, set_payload_foreign_key_args, update_payload, PseudoNamespace
import awxkit.exceptions as exc

from . import base
from . import page


class ProjectEnvironment(HasCreate, HasStatus, base.Base):
    dependencies = [Project]
    optional_dependencies = [Inventory]
    NATURAL_KEY = ('project', 'name')

    def payload(self, project, name='', description='', scm_branch='', **kwargs):
        payload = PseudoNamespace(
            name=name or 'ProjectEnvironment - {}'.format(random_title()),
            description=description or random_title(10),
            project=project.id,
            scm_branch=scm_branch or 'main',
        )
        update_payload(payload, ('extra_vars', 'missing_resources', 'locked', 'requires_approval'), kwargs)
        return set_payload_foreign_key_args(payload, ('inventory',), kwargs)

    def create_payload(self, name='', description='', project=Project, scm_branch='', **kwargs):
        self.create_and_update_dependencies(project)
        payload = self.payload(project=self.ds.project, name=name, description=description, scm_branch=scm_branch, **kwargs)
        payload.ds = DSAdapter(self.__class__.__name__, self._dependency_store)
        return payload

    def create(self, name='', description='', project=Project, scm_branch='', **kwargs):
        payload = self.create_payload(name=name, description=description, project=project, scm_branch=scm_branch, **kwargs)
        return self.update_identity(ProjectEnvironments(self.connection).post(payload))

    def add_credential(self, credential):
        with suppress(exc.NoContent):
            self.related.credentials.post(dict(id=credential.id))

    def remove_credential(self, credential):
        with suppress(exc.NoContent):
            self.related.credentials.post(dict(id=credential.id, disassociate=True))

    def change_version(self, scm_branch, description=''):
        return self.related.versions.post(dict(scm_branch=scm_branch, description=description))

    def promote_from(self, environment, description=''):
        return self.related.versions.post(dict(source_environment=environment.id, description=description))

    def rollback_to(self, version, description=''):
        return self.related.versions.post(dict(rollback_to=version.id, description=description))


page.register_page(
    [resources.project_environment, (resources.project_environments, 'post'), (resources.project_related_environments, 'post')], ProjectEnvironment
)


class ProjectEnvironments(page.PageList, ProjectEnvironment):
    pass


page.register_page([resources.project_environments, resources.project_related_environments], ProjectEnvironments)


class ProjectEnvironmentVersion(base.Base):
    def approve(self):
        return self.related.approve.post()

    def deny(self):
        return self.related.deny.post()

    def cancel(self):
        return self.related.cancel.post()


page.register_page([resources.project_environment_version, (resources.project_environment_related_versions, 'post')], ProjectEnvironmentVersion)


class ProjectEnvironmentVersions(page.PageList, ProjectEnvironmentVersion):
    pass


page.register_page([resources.project_environment_versions, resources.project_environment_related_versions], ProjectEnvironmentVersions)


class ProjectEnvironmentDeployments(page.PageList, base.Base):
    pass


page.register_page(resources.project_environment_deployments, ProjectEnvironmentDeployments)
