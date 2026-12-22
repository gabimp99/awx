# Django
from django.db import models
from django.utils.translation import gettext_lazy as _

# django-ansible-base
from ansible_base.lib.utils.models import prevent_search

# AWX
from awx.api.versioning import reverse
from awx.main.constants import ACTIVE_STATES
from awx.main.models.base import CommonModelNameNotUnique, VarsDictProperty

__all__ = ('ProjectEnvironment',)


class ProjectEnvironment(CommonModelNameNotUnique):
    """
    A named pointer to a branch, tag or commit of a project, such as
    "production" -> "v1.4.0" or "staging" -> "develop".
    It can also have the inventory, credentials and variables to use with it.

    Job templates can use one by default, or prompt for one on launch, so a
    single job template can run any environment of its project. What the
    environment provides replaces the values of the job template, and what the
    user provides on launch replaces both.
    Not to be confused with ExecutionEnvironment, which is a container image.
    """

    FIELDS_TO_PRESERVE_AT_COPY = ['name', 'description', 'project', 'scm_branch', 'inventory', 'credentials', 'extra_vars', 'missing_resources']

    # Only these source control types have the concept of a branch or revision
    SUPPORTED_SCM_TYPES = ('git', 'svn')

    # Same kinds that job templates accept
    SUPPORTED_CREDENTIAL_KINDS = ('ssh', 'vault', 'cloud', 'net', 'kubernetes')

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
    inventory = models.ForeignKey(
        'Inventory',
        related_name='%(class)ss',
        blank=True,
        null=True,
        default=None,
        on_delete=models.SET_NULL,
        help_text=_('Inventory to use in this environment, instead of the one of the job template.'),
    )
    credentials = models.ManyToManyField(
        'Credential',
        related_name='%(class)ss',
        blank=True,
        help_text=_('Credentials to use in this environment. They replace the ones of the same type of the job template.'),
    )
    extra_vars = prevent_search(
        models.TextField(
            blank=True,
            default='',
            help_text=_('Variables to use in this environment. They have precedence over the ones of the job template.'),
        )
    )
    missing_resources = models.BooleanField(
        default=False,
        help_text=_(
            'Set when the inventory or a credential of the environment is deleted. Jobs can not use the environment until this is set to false, '
            'because they would run with the inventory or credentials of the job template.'
        ),
    )

    extra_vars_dict = VarsDictProperty('extra_vars', True)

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
