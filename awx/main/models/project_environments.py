# Python
import logging
import re

# Django
from django.db import models, transaction
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _

# django-ansible-base
from ansible_base.lib.utils.models import prevent_search

# Current user
from crum import get_current_user

# AWX
from awx.api.versioning import reverse
from awx.main.constants import ACTIVE_STATES
from awx.main.models.base import CommonModelNameNotUnique, PrimordialModel, VarsDictProperty

logger = logging.getLogger('awx.main.models.project_environments')

__all__ = ('ProjectEnvironment', 'ProjectEnvironmentVersion', 'ProjectEnvironmentDeployment')


def is_commit(scm_type, reference):
    """
    If a branch, tag or commit is a complete commit. Abbreviated ones are not, because they can become ambiguous.
    """
    return bool(re.fullmatch(r'\d+' if scm_type == 'svn' else r'[0-9a-fA-F]{40}|[0-9a-fA-F]{64}', reference))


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

    FIELDS_TO_PRESERVE_AT_COPY = [
        'name',
        'description',
        'project',
        'scm_branch',
        'inventory',
        'credentials',
        'extra_vars',
        'missing_resources',
        'locked',
        'requires_approval',
    ]

    # Only these source control types have the concept of a branch or revision
    SUPPORTED_SCM_TYPES = ('git', 'svn')

    # Same kinds that job templates accept
    SUPPORTED_CREDENTIAL_KINDS = ('ssh', 'vault', 'cloud', 'net', 'kubernetes')

    # Prompts that a locked environment does not accept
    LOCKED_FIELDS = ('inventory', 'scm_branch')

    # What can only be changed by the admins of the environment, always or only while it is protected
    ADMIN_FIELDS = ('locked', 'requires_approval')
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
            ('approve_projectenvironment', 'Can approve version changes of project environment'),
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
    requires_approval = models.BooleanField(
        default=False,
        help_text=_(
            'Changes of the version need the approval of another person. The environment always uses a commit, because the content of '
            'branches and tags can change without approval, and another branch can not be provided on launch.'
        ),
    )
    status = models.CharField(
        max_length=32,
        choices=STATUS_CHOICES,
        default='never updated',
        editable=False,
        help_text=_('Result of the last time that the branch, tag or commit of this environment was updated.'),
    )
    scm_revision = models.CharField(
        max_length=1024,
        blank=True,
        default='',
        editable=False,
        verbose_name=_('SCM Revision'),
        help_text=_('Commit that the branch, tag or commit of this environment had the last time it was updated.'),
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
        # The version that is being applied, or else it is a direct change of the branch
        version = kwargs.pop('version', None)
        update_fields = kwargs.get('update_fields')
        old = ProjectEnvironment.objects.filter(pk=self.pk).values('scm_branch', 'requires_approval').first() if self.pk else None
        branch_changed = (update_fields is None or 'scm_branch' in update_fields) and (old is None or old['scm_branch'] != self.scm_branch)
        # Saving again is also a way to retry
        needs_update = branch_changed or (self.status == 'failed' and (update_fields is None or 'scm_branch' in update_fields))
        if old and self.requires_approval and not old['requires_approval'] and not self.is_pinned:
            needs_update = True  # to find out the commit
        super().save(*args, **kwargs)
        if branch_changed and version is None:
            version = ProjectEnvironmentVersion(
                environment=self,
                kind='edit' if old else 'initial',
                scm_branch=self.scm_branch,
                previous_branch=old['scm_branch'] if old else '',
            )
            version.make_current(get_current_user())
        if needs_update:
            self.update_playbooks()

    @property
    def protected(self):
        """
        If it decides which code runs on certain machines, either because it is locked, because its
        versions are approved, or because a locked inventory only accepts jobs of some environments.
        """
        return self.locked or self.requires_approval or any(inventory.locked for inventory in self.allowed_inventories.all())

    @property
    def locked_fields(self):
        """
        Prompts that can not be provided on launch together with this environment.
        """
        if self.locked:
            return self.LOCKED_FIELDS
        return ('scm_branch',) if self.requires_approval else ()

    def get_locked_error(self):
        if self.locked:
            return _('Environment {} is locked, so it can only be used with its own inventory and branch.').format(self.name)
        return _('The versions of environment {} need approval, so it can only be used with its own branch.').format(self.name)

    @property
    def is_pinned(self):
        """
        If the branch is a commit, so its content never changes.
        """
        return is_commit(self.project.scm_type, self.scm_branch)

    def get_unknown_version_error(self):
        """
        Reason why jobs can not run because the version that was approved is not known, or None.
        """
        if self.requires_approval and not self.is_pinned:
            return _('The commit of environment {} is not known yet. Wait for its project update, or save it again if the update failed.').format(self.name)
        return None

    @classmethod
    def get_state_prefetch(cls):
        """
        What is needed to show the current state of a list of environments.
        """
        versions = ProjectEnvironmentVersion.objects.filter(models.Q(is_current=True) | models.Q(status='pending')).select_related('created_by', 'finished_by')
        deployments = ProjectEnvironmentDeployment.objects.select_related('job_template').order_by('-finished')
        return (models.Prefetch('versions', versions, to_attr='state_versions'), models.Prefetch('deployments', deployments, to_attr='state_deployments'))

    def _load_state(self):
        models.prefetch_related_objects([self], *self.get_state_prefetch())

    def forget_state(self):
        for name in ('state_versions', 'state_deployments'):
            self.__dict__.pop(name, None)

    def _get_state(self, name):
        if name not in self.__dict__:
            self._load_state()
        return self.__dict__[name]

    @property
    def current_version(self):
        return next((version for version in self._get_state('state_versions') if version.is_current), None)

    @property
    def pending_version(self):
        return next((version for version in self._get_state('state_versions') if version.status == 'pending'), None)

    @property
    def last_deployment(self):
        return next(iter(self._get_state('state_deployments')), None)

    def request_version(self, version, user):
        """
        Use another version, given as an unsaved object. If it needs approval then it stays as pending.
        """
        version.environment = self
        version.previous_branch = self.scm_branch
        version.created_by = user
        if self.requires_approval:
            version.pinned = True
            if not version.scm_revision and version.scm_branch == self.project.scm_branch:
                version.scm_revision = self.project.scm_revision
            version.save()
            if not version.scm_revision and version.scm_branch != self.project.scm_branch:
                self._launch_update(version.scm_branch)  # what is approved is a commit
        else:
            version.apply(user)
        self.forget_state()

    def update_playbooks(self):
        """
        Find out which playbooks are in the branch. This launches an update of only this branch,
        because updating the project would also change the revision that other jobs are using.
        """
        if not self.project.scm_revision:
            # The first update of the project also includes its environments
            self._set_playbooks('never updated', [])
        elif self.scm_branch == self.project.scm_branch:
            self.record_update(self.project.playbook_files, self.project.scm_revision)
        else:
            self._set_playbooks('pending', [])
            self._launch_update(self.scm_branch)

    def _launch_update(self, scm_branch):
        project_update = self.project.create_project_update(
            _eager_fields={'job_type': 'run', 'job_tags': f'update_{self.project.scm_type}', 'scm_branch': scm_branch, 'scm_clean': True}
        )
        project_update.signal_start()

    def record_update(self, playbooks, scm_revision=''):
        """
        Save the playbooks and the commit that were found by a project update. The playbooks are None
        if it could not get the branch.
        """
        if playbooks is None:
            self._set_playbooks('failed', [])
        elif self._set_playbooks('successful', playbooks, scm_revision) and scm_revision:
            if self.requires_approval and not self.is_pinned:
                self._pin(scm_revision)
            else:
                self.versions.filter(is_current=True, scm_revision='').update(scm_revision=scm_revision)
        self.forget_state()

    def _pin(self, scm_revision):
        """
        Use the commit instead of the branch or tag, so that its content can not change without approval.
        """
        if ProjectEnvironment.objects.filter(pk=self.pk, scm_branch=self.scm_branch, requires_approval=True).update(scm_branch=scm_revision):
            self.scm_branch = scm_revision
            self.versions.filter(is_current=True).update(scm_revision=scm_revision, pinned=True)

    def _set_playbooks(self, status, playbook_files, scm_revision=''):
        # Does nothing if the branch was changed in the meantime, because that starts another update.
        # Not a normal save because it is not something that a user changed.
        fields = {'status': status, 'playbook_files': playbook_files, 'scm_revision': scm_revision}
        if not ProjectEnvironment.objects.filter(pk=self.pk, scm_branch=self.scm_branch).update(**fields):
            return False
        for name, value in fields.items():
            setattr(self, name, value)
        return True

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


class ProjectEnvironmentVersion(PrimordialModel):
    """
    An entry in the history of the versions of an environment. If they need approval, then it is
    created as pending and the environment does not change until another person approves it.
    """

    KIND_CHOICES = [
        ('initial', _('Initial')),
        ('edit', _('Edit')),
        ('promotion', _('Promotion')),
        ('rollback', _('Rollback')),
    ]
    STATUS_CHOICES = [
        ('pending', _('Pending')),
        ('applied', _('Applied')),
        ('denied', _('Denied')),
        ('canceled', _('Canceled')),
        ('failed', _('Failed')),
    ]

    class Meta:
        app_label = 'main'
        ordering = ('-id',)
        constraints = [
            models.UniqueConstraint(fields=['environment'], condition=models.Q(status='pending'), name='one_pending_version_per_environment'),
            models.UniqueConstraint(fields=['environment'], condition=models.Q(is_current=True), name='one_current_version_per_environment'),
        ]

    environment = models.ForeignKey(
        'ProjectEnvironment',
        related_name='versions',
        on_delete=models.CASCADE,
        help_text=_('Environment that the version is for.'),
    )
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, default='edit', editable=False, help_text=_('Where the version comes from.'))
    status = models.CharField(
        max_length=16,
        choices=STATUS_CHOICES,
        default='pending',
        editable=False,
        help_text=_('Pending versions wait for approval. A version fails if its branch, tag or commit can not be updated.'),
    )
    is_current = models.BooleanField(default=False, editable=False, help_text=_('If it is the version that the environment uses now.'))
    scm_branch = models.CharField(
        max_length=1024,
        blank=True,
        default='',
        verbose_name=_('SCM Branch'),
        help_text=_('Branch, tag or commit that was requested, or that was deployed in the environment that it was promoted from.'),
    )
    scm_revision = models.CharField(
        max_length=1024,
        blank=True,
        default='',
        verbose_name=_('SCM Revision'),
        help_text=_('Commit of the version. If it is not pinned, then it is only the one that the branch had at that time.'),
    )
    pinned = models.BooleanField(
        default=False,
        editable=False,
        help_text=_('If the environment uses the commit, instead of following the branch.'),
    )
    previous_branch = models.CharField(
        max_length=1024,
        blank=True,
        default='',
        editable=False,
        help_text=_('Branch, tag or commit that the environment had when the version was requested.'),
    )
    source_environment = models.ForeignKey(
        'ProjectEnvironment',
        related_name='promoted_versions',
        blank=True,
        null=True,
        default=None,
        on_delete=models.SET_NULL,
        help_text=_('Environment to promote from. Its last successful deployment is used, or the one of scm_revision if it is also provided.'),
    )
    rollback_to = models.ForeignKey(
        'self',
        related_name='rollbacks',
        blank=True,
        null=True,
        default=None,
        on_delete=models.SET_NULL,
        help_text=_('Previous version of the environment to go back to.'),
    )
    finished = models.DateTimeField(null=True, default=None, editable=False, help_text=_('Date and time that the version was applied, denied or canceled.'))
    finished_by = models.ForeignKey(
        'auth.User',
        related_name='+',
        null=True,
        default=None,
        editable=False,
        on_delete=models.SET_NULL,
        help_text=_('User who applied, approved, denied or canceled the version.'),
    )

    def get_absolute_url(self, request=None):
        return reverse('api:project_environment_version_detail', kwargs={'pk': self.pk}, request=request)

    @property
    def reference(self):
        """
        What the environment has as its branch when it uses this version.
        """
        return self.scm_revision if self.pinned else self.scm_branch

    def finish(self, status, user):
        self.status = status
        self.finished = now()
        self.finished_by = user if user and user.pk else None
        self.save()

    def make_current(self, user):
        with transaction.atomic():
            self.environment.versions.filter(is_current=True).exclude(pk=self.pk).update(is_current=False)
            self.is_current = True
            self.finish('applied', user)
        self.environment.forget_state()

    def apply(self, user):
        """
        Change the version of the environment to this one.
        """
        with transaction.atomic():
            self.environment.scm_branch = self.reference
            self.environment.save(update_fields=['scm_branch'], version=self)
            self.make_current(user)

    @classmethod
    def record_update(cls, project, scm_branch, scm_revision):
        """
        Save the commit of the versions that wait for approval, or None if the branch could not be updated.
        """
        versions = cls.objects.filter(environment__project=project, status='pending', scm_revision='', scm_branch=scm_branch)
        if scm_revision:
            versions.update(scm_revision=scm_revision)
        elif scm_revision is None:
            versions.update(status='failed', finished=now())


class ProjectEnvironmentDeployment(models.Model):
    """
    The last successful job of each job template in an environment, which is what tells the version
    that is deployed there. Saved apart from the jobs, because those are deleted after some time.
    """

    class Meta:
        app_label = 'main'
        ordering = ('-finished',)
        unique_together = (('environment', 'job_template'),)

    environment = models.ForeignKey('ProjectEnvironment', related_name='deployments', editable=False, on_delete=models.CASCADE)
    job_template = models.ForeignKey(
        'JobTemplate',
        related_name='environment_deployments',
        editable=False,
        on_delete=models.CASCADE,
        help_text=_('Job template that was deployed.'),
    )
    job = models.ForeignKey(
        'Job', related_name='+', null=True, editable=False, on_delete=models.SET_NULL, help_text=_('Last successful job, unless it was deleted.')
    )
    scm_branch = models.CharField(max_length=1024, blank=True, default='', editable=False, help_text=_('Branch, tag or commit that the job used.'))
    scm_revision = models.CharField(max_length=1024, editable=False, help_text=_('Commit that the job used.'))
    finished = models.DateTimeField(editable=False, help_text=_('Date and time that the job finished.'))

    @classmethod
    def record(cls, job):
        """
        Called for each job that finishes successfully.
        """
        if not (job.project_environment_id and job.job_template_id and job.scm_revision and job.finished) or job.job_type != 'run':
            return
        if job.job_slice_count > 1 and not cls._are_slices_successful(job):
            return
        key = {'environment_id': job.project_environment_id, 'job_template_id': job.job_template_id}
        values = {'job': job, 'scm_branch': job.scm_branch, 'scm_revision': job.scm_revision, 'finished': job.finished}
        try:
            with transaction.atomic():
                if not cls.objects.filter(**key, finished__gt=job.finished).exists():
                    cls.objects.update_or_create(**key, defaults=values)
        except Exception:
            # The result of the job is more important
            logger.exception(f'Failed to save the deployment of {job.log_format}')

    @staticmethod
    def _are_slices_successful(job):
        node = getattr(job, 'unified_job_node', None)
        if node is None:
            return False
        return not node.workflow_job.workflow_nodes.exclude(job__status='successful').exclude(job=job).exists()

    def is_current(self):
        """
        If it is the current version of the environment, or None if the commit of the environment is not known.
        """
        environment = self.environment
        current = environment.scm_revision
        if not current and environment.project.scm_type == 'git' and environment.is_pinned:
            current = environment.scm_branch.lower()  # It is already known before updating it
        return self.scm_revision == current if current else None
