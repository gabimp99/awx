## Project Environments

_Background:_ Teams often keep the content of each deployment stage in a different
branch or tag of the same project, for example `develop` for staging and `v1.4.0` for
production. A project environment gives a name to one of those branches, so that a
single Job Template can be used for all of them.

An environment has a `name`, that is unique in its project, and a `scm_branch`, which can
be a branch, a tag, a commit hash, or any other reference that the project can fetch.
Only `git` and `svn` projects can have environments.

These are not related to [execution environments](./execution_environments.md), which are
the container images that jobs run in.

| Endpoint                              | Use                                            |
| ------------------------------------- | ---------------------------------------------- |
| `/api/v2/projects/N/environments/`    | List and create the environments of a project  |
| `/api/v2/project_environments/`       | List and create environments                   |
| `/api/v2/project_environments/N/`     | View, edit and delete an environment           |

### Use in Job Templates

 - `project_environment` is the environment that the Job Template uses by default.
 - `ask_project_environment_on_launch` lets users choose another one on launch, following
   the rules in [prompting](./prompting.md). It can also be provided in schedules,
   workflow nodes, and bulk job launch.

```
POST /api/v2/job_templates/N/launch/
{"project_environment": 42}
```

The job saves both the `project_environment` and the `scm_branch` that it had at that
moment, so editing the environment later does not change what is shown for past jobs.

The environment of a job is determined in this order:

 1. the `project_environment` provided on launch
 2. none, if a non-blank `scm_branch` is provided on launch
 3. the `project_environment` of the Job Template

A `project_environment` and a `scm_branch` contradict each other, so the API rejects
requests that provide both, as well as Job Templates that have both.
If a Workflow Job Template provides a `scm_branch`, and the Job Template of a node prompts
for it, then that branch replaces the environment of the node.

### Differences With Branch Override

[Branch override](./job_branch_override.md) lets users run any branch, which needs
`allow_override` in the project. Environments do not need it, because users can only
choose from the list that the admins of the project maintain.
Both features can be used in the same project.

The rest of the document about branch override also applies to environments: the project
is updated before the job starts if the branch is not the default one, and the `playbook`
is not validated if it could be from another branch.

### Permissions

 - Admins of the project can create, edit and delete its environments.
 - Environments are visible to users who can view the project, and to users who can
   execute a Job Template that prompts for them.

### Things to Consider

 - Editing the `scm_branch` of an environment affects everything that uses it. This allows
   promoting a release in a single place, but it also means that project admins decide
   what runs in Job Templates they may not have access to.
 - Relaunching a job uses the branch that its environment has now, not the one it had
   when the job was first launched.
 - An environment can not be deleted while Job Templates, schedules, workflow nodes, or
   active workflow jobs use it, and the API responds with a 409 that lists them. If the
   environment that was provided on launch for a job is deleted afterwards, then
   relaunching the job uses the default environment of the Job Template.
 - Copying a project also copies its environments, but the Job Templates that use the
   original project are not changed.
