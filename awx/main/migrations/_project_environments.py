def add_versions_and_deployments(apps, schema_editor):
    """
    Start the history of the environments that already exist, and find out what is deployed in them.
    """
    ProjectEnvironment = apps.get_model('main', 'ProjectEnvironment')
    ProjectEnvironmentVersion = apps.get_model('main', 'ProjectEnvironmentVersion')
    ProjectEnvironmentDeployment = apps.get_model('main', 'ProjectEnvironmentDeployment')
    Job = apps.get_model('main', 'Job')

    for environment in ProjectEnvironment.objects.all():
        # When the current branch was set, and by whom, is not known
        ProjectEnvironmentVersion.objects.create(
            environment=environment,
            kind='initial',
            status='applied',
            is_current=True,
            scm_branch=environment.scm_branch,
            created=environment.modified,
            modified=environment.modified,
            finished=environment.modified,
        )
        jobs = Job.objects.filter(project_environment=environment, status='successful', job_type='run', finished__isnull=False, job_slice_count__lte=1)
        jobs = jobs.exclude(scm_revision='').order_by('-finished')
        for job_template_id in set(jobs.order_by().exclude(job_template=None).values_list('job_template_id', flat=True)):
            job = jobs.filter(job_template_id=job_template_id).first()
            ProjectEnvironmentDeployment.objects.create(
                environment=environment,
                job_template_id=job_template_id,
                job=job,
                scm_branch=job.scm_branch,
                scm_revision=job.scm_revision,
                finished=job.finished,
            )
