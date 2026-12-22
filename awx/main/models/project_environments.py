# Django
from django.db import models
from django.utils.translation import gettext_lazy as _

# AWX
from awx.api.versioning import reverse
from awx.main.constants import ACTIVE_STATES
from awx.main.models.base import CommonModelNameNotUnique

__all__ = ('ProjectEnvironment',)


class ProjectEnvironment(CommonModelNameNotUnique):
    """
    A named pointer to a branch, tag or commit of a project, such as
    "production" -> "v1.4.0" or "staging" -> "develop".

    Job templates can use one by default, or prompt for one on launch, so a
    single job template can run any environment of its project.
    Not to be confused with ExecutionEnvironment, which is a container image.
    """

    FIELDS_TO_PRESERVE_AT_COPY = ['name', 'description', 'project', 'scm_branch']

    # Only these source control types have the concept of a branch or revision
    SUPPORTED_SCM_TYPES = ('git', 'svn')

    class Meta:
        app_label = 'main'
        unique_together = (('project', 'name'),)
        ordering = ('project', 'name')

    project = models.ForeignKey(
        'Project',
        related_name='environments',
        on_delete=models.CASCADE,
        help_text=_('The project this environment belongs to.'),
    )
    scm_branch = models.CharField(
        max_length=1024,
        verbose_name=_('SCM Branch'),
        help_text=_('Specific branch, tag or commit of the project to use in this environment.'),
    )

    def get_absolute_url(self, request=None):
        return reverse('api:project_environment_detail', kwargs={'pk': self.pk}, request=request)

    def get_dependent_resources(self):
        """
        Resources that would silently start using another branch if this
        environment was deleted, as a mapping of resource type to list of ids.
        """
        dependents = {
            'job_templates': self.jobtemplates.all(),
            'schedules': self.schedules.all(),
            'workflow_job_template_nodes': self.workflowjobtemplatenodes.all(),
            # Nodes of a running workflow resolve the environment when the job is spawned
            'workflow_jobs': self.workflowjobs.filter(status__in=ACTIVE_STATES),
            'workflow_job_nodes': self.workflowjobnodes.filter(workflow_job__status__in=ACTIVE_STATES, job__isnull=True, do_not_run=False),
        }
        ret = {}
        for name, qs in dependents.items():
            pks = list(qs.order_by('pk').values_list('pk', flat=True))
            if pks:
                ret[name] = pks
        return ret
