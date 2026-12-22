from awxkit.api.mixins import DSAdapter, HasCreate
from awxkit.api.pages import Project
from awxkit.api.resources import resources
from awxkit.utils import random_title, PseudoNamespace

from . import base
from . import page


class ProjectEnvironment(HasCreate, base.Base):
    dependencies = [Project]
    NATURAL_KEY = ('project', 'name')

    def payload(self, project, name='', description='', scm_branch='', **kwargs):
        return PseudoNamespace(
            name=name or 'ProjectEnvironment - {}'.format(random_title()),
            description=description or random_title(10),
            project=project.id,
            scm_branch=scm_branch or 'main',
            **kwargs,
        )

    def create_payload(self, name='', description='', project=Project, scm_branch='', **kwargs):
        self.create_and_update_dependencies(project)
        payload = self.payload(project=self.ds.project, name=name, description=description, scm_branch=scm_branch, **kwargs)
        payload.ds = DSAdapter(self.__class__.__name__, self._dependency_store)
        return payload

    def create(self, name='', description='', project=Project, scm_branch='', **kwargs):
        payload = self.create_payload(name=name, description=description, project=project, scm_branch=scm_branch, **kwargs)
        return self.update_identity(ProjectEnvironments(self.connection).post(payload))


page.register_page(
    [resources.project_environment, (resources.project_environments, 'post'), (resources.project_related_environments, 'post')], ProjectEnvironment
)


class ProjectEnvironments(page.PageList, ProjectEnvironment):
    pass


page.register_page([resources.project_environments, resources.project_related_environments], ProjectEnvironments)
