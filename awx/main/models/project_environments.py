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

    FIELDS_TO_PRESERVE_AT_COPY = ['name', 'description', 'project', 'scm_branch', 'inventory', 'credentials', 'extra_vars', 'missing_resources', 'locked']

    # Only these source control types have the concept of a branch or revision
    SUPPORTED_SCM_TYPES = ('git', 'svn')

    # Same kinds that job templates accept
    SUPPORTED_CREDENTIAL_KINDS = ('ssh', 'vault', 'cloud', 'net', 'kubernetes')

    # Prompts that a locked environment does not accept
    LOCKED_FIELDS = ('inventory', 'scm_branch')

    # What can only be changed by the admins of the environment, always or only while it is protected
    ADMIN_FIELDS = ('locked',)
    PROTECTED_FIELDS = ('inventory', 'scm_branch')

    STATUS_CHOICES = [
        ('never updated', _('Never Updated')),
        ('pending', _('Pending')),
        ('successful', _('Successful')),
        ('failed', _('Failed')),
    ]

    class Meta:
        app_label = 'main'
        unique_together = (('project', 'name'),)
        ordering = ('project', 'name')
        permissions = [
            ('use_projectenvironment', 'Can use project environment in a job template'),
            # The change permission is the one of the admins, because it also allows managing who has access.
            ('edit_projectenvironment', 'Can edit project environment, except for what it protects'),
        ]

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

    locked = models.BooleanField(
        default=False,
        help_text=_(
            'Always run this environment on its inventory and with its branch. Another inventory or branch can not be provided on launch, '
            'so that each version of the code only runs on the machines it is meant for.'
        ),
    )
    status = models.CharField(
        max_length=32,
        choices=STATUS_CHOICES,
        default='never updated',
        editable=False,
        help_text=_('Result of the last time that the branch, tag or commit of this environment was updated.'),
    )
    playbook_files = models.JSONField(
        blank=True,
        default=list,
        editable=False,
        verbose_name=_('Playbook Files'),
        help_text=_('List of playbooks found in the branch, tag or commit of this environment.'),
    )

    extra_vars_dict = VarsDictProperty('extra_vars', True)

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        needs_update = False
        if update_fields is None or 'scm_branch' in update_fields:
            old_branch = ProjectEnvironment.objects.filter(pk=self.pk).values_list('scm_branch', flat=True).first() if self.pk else None
            # Saving again is also a way to retry
            needs_update = old_branch != self.scm_branch or self.status == 'failed'
        super().save(*args, **kwargs)
        if needs_update:
            self.update_playbooks()

    @property
    def protected(self):
        """
        If it decides which code runs on certain machines, either because it is
        locked or because a locked inventory only accepts jobs of some environments.
        """
        return self.locked or any(inventory.locked for inventory in self.allowed_inventories.all())

    def update_playbooks(self):
        """
        Find out which playbooks are in the branch. This launches an update of only this branch,
        because updating the project would also change the revision that other jobs are using.
        """
        if not self.project.scm_revision:
            # The first update of the project also includes its environments
            self._set_playbooks('never updated', [])
        elif self.scm_branch == self.project.scm_branch:
            self._set_playbooks('successful', self.project.playbook_files)
        else:
            self._set_playbooks('pending', [])
            project_update = self.project.create_project_update(
                _eager_fields={'job_type': 'run', 'job_tags': f'update_{self.project.scm_type}', 'scm_branch': self.scm_branch, 'scm_clean': True}
            )
            project_update.signal_start()

    def record_update(self, playbooks):
        """
        Save the playbooks that were found by a project update, or None if it could not get the branch.
        """
        if playbooks is None:
            self._set_playbooks('failed', [])
        else:
            self._set_playbooks('successful', playbooks)

    def _set_playbooks(self, status, playbook_files):
        # Does nothing if the branch was changed in the meantime, because that starts another update.
        # Not a normal save because it is not something that a user changed.
        if ProjectEnvironment.objects.filter(pk=self.pk, scm_branch=self.scm_branch).update(status=status, playbook_files=playbook_files):
            self.status = status
            self.playbook_files = playbook_files

    def get_playbook_error(self, playbook, needs_update=False):
        """
        Reason why a job template with this playbook can not use the environment, or None.

        If the branch was not updated successfully then it is only an error if needs_update is set.
        """
        names = {'playbook': playbook, 'branch': self.scm_branch, 'environment': self.name}
        if self.status == 'successful':
            if playbook in self.playbook_files:
                return None
            return _(
                'Playbook {playbook} is not in branch {branch} of environment {environment}. If it was added recently, update the project and try again.'
            ).format(**names)
        if not needs_update:
            return None
        if self.status == 'failed':
            return _(
                'The last update of environment {environment} failed, so its playbooks are not known. Check that {branch} exists and update the project.'
            ).format(**names)
        return _('The playbooks of environment {environment} are not known yet. Wait for its project update, or start one, and try again.').format(**names)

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
