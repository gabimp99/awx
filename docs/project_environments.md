## Project Environments

_Background:_ Teams often deploy the same content to several places, such as staging and
production. What changes between them is the branch or tag of the project, for example
`develop` for staging and `v1.4.0` for production, and also the hosts, the credentials and
some variables. A project environment puts all of that under a name, so that a single
Job Template can be used for all of them.

An environment has the following fields. Only the first two are required.

| Field         | Use                                                                             |
| ------------- | ------------------------------------------------------------------------------- |
| `name`        | Unique in its project                                                           |
| `scm_branch`  | Branch, tag, commit hash, or any other reference that the project can fetch     |
| `inventory`   | Replaces the inventory of the Job Template                                      |
| `credentials` | Replace the credentials of the Job Template of the same type, and add to the rest |
| `extra_vars`  | Added to the variables of the Job Template, and win if both have the same one   |
| `locked`      | Do not allow another inventory or branch, see [below](#locked-environments)     |
| `requires_approval` | Another person has to approve each new version, see [below](#approval)    |

Only `git` and `svn` projects can have environments. Each one has its own [roles](#roles).

These are not related to [execution environments](./execution_environments.md), which are
the container images that jobs run in.

| Endpoint                              | Use                                            |
| ------------------------------------- | ---------------------------------------------- |
| `/api/v2/projects/N/environments/`    | List and create the environments of a project  |
| `/api/v2/project_environments/`       | List and create environments                   |
| `/api/v2/project_environments/N/`     | View, edit and delete an environment           |
| `/api/v2/project_environments/N/credentials/` | List, attach and detach its credentials |
| `/api/v2/project_environments/N/playbooks/`   | List the playbooks of its branch        |
| `/api/v2/project_environments/N/deployments/` | List [what is deployed](#what-is-deployed) in it |
| `/api/v2/project_environments/N/versions/`    | List the [versions](#versions) that it had, change it, promote and go back |
| `/api/v2/project_environment_versions/`       | List the versions of all the environments, for example `?status=pending` |
| `/api/v2/project_environment_versions/N/approve/`, `deny/`, `cancel/` | Decide on a version that waits for approval |
| `/api/v2/inventories/N/allowed_environments/` | List, attach and detach the environments that a [locked inventory](#locked-inventories) accepts |

### Use in Job Templates

 - `project_environment` is the environment that the Job Template uses by default.
 - `ask_project_environment_on_launch` lets users choose another one on launch, following
   the rules in [prompting](./prompting.md). It can also be provided in schedules,
   workflow nodes, and bulk job launch.

```
POST /api/v2/job_templates/N/launch/
{"project_environment": 42}
```

A Job Template needs an inventory, unless it prompts for the inventory or the environment, or
its default environment has one.

### What Jobs Use

The environment of a job is the one provided on launch, or else the default one of the Job
Template. The branch, inventory, credentials and variables are then determined in this order:

 1. what is provided on launch, or saved in the schedule or workflow node
 2. what the environment has
 3. what the Job Template has

For example, launching with an `inventory` and a `project_environment` uses that inventory,
and everything else from the environment. Credentials are replaced by type, and variables are
replaced one by one.

A `scm_branch` provided on launch replaces only the branch of the environment. The other
values of the environment are still used, so a fix can be tested in staging before it is
merged. If the `scm_branch` is blank or is the one of the Job Template, then the branch of
the environment is used. A Job Template can not have both a `project_environment` and a
`scm_branch`, because the branch would never be used.

`GET /api/v2/job_templates/N/launch/` includes the values of the default environment in its
`defaults`. Add `?project_environment=42` to see the values of another one, and in
`can_use_project_environment` whether you are allowed to provide it. The web interface
uses this to fill in the prompts when an environment is selected.

The job saves the values that it used, so editing the environment later does not change what
is shown for past jobs. To list the jobs of an environment, use
`GET /api/v2/unified_jobs/?job__project_environment__name=production`, or the filter in the list of
jobs of the web interface.

Playbooks can know where they run with these variables. They are only defined if the job has an environment,
and there is also a copy of each one that starts with `tower_`:

| Variable                       | Example      |
| ------------------------------ | ------------ |
| `awx_project_environment_id`   | `42`         |
| `awx_project_environment_name` | `production` |

```yaml
- name: Notify the release
  when: awx_project_environment_name | default('') == 'production'
```

### Differences With Branch Override

[Branch override](./job_branch_override.md) lets users run any branch, which needs
`allow_override` in the project. Environments do not need it, because users can only
choose from the ones that they have the `use` role on.
Both features can be used in the same project.

The rest of the document about branch override also applies to environments: the branch
is updated before the job starts if it is not the default one of the project. The difference
is that the playbooks of the environments are known, so the `playbook` is validated.

### Locked Environments

By default an environment only provides values, and a Job Template that prompts for the
inventory or the branch lets users replace them. Set `locked` to prevent it, so that a version
of the code only runs on the machines it is meant for. A locked environment needs an `inventory`.

 - Providing another `inventory` or `scm_branch` on launch, in a schedule, in a workflow node,
   or in a bulk job launch is rejected.
 - The ones that cannot be rejected are ignored, and the job uses the values of the environment.
   This applies to the inventory of a workflow, to schedules and nodes that were saved before
   the environment was locked, and to relaunching older jobs.
 - `ask_inventory_on_launch` and `ask_scm_branch_on_launch` are `false` in the response of
   `GET /api/v2/job_templates/N/launch/?project_environment=42`.
 - The environment is [protected](#protected-environments), so only its admins can unlock it or change its
   inventory and its branch.

This limits what can run in the environment, but it does not reserve the inventory. A Job
Template that does not use the environment can still use the same inventory, if the user has
the `use` role on it. Lock the inventory to prevent that.

### Locked Inventories

Set `locked` in an inventory to choose which versions of the code can run on its hosts. It then
only accepts jobs of the environments in its list, which can be from several projects:

```
PATCH /api/v2/inventories/7/
{"locked": true}
POST /api/v2/inventories/7/allowed_environments/
{"id": 42}
```

 - Jobs without an environment, of an environment that is not in the list, or with a `scm_branch`
   that is not the one of the environment are rejected on launch and relaunch, in schedules, in
   workflow nodes and in bulk job launch.
 - It is checked again when the job starts. What can not be validated before fails then, without
   running anything. This applies to the inventory of a workflow, webhooks, provisioning callbacks,
   and to schedules, nodes and jobs that already existed when the inventory was locked.
 - It also protects the hosts of the inventory when they are used through a smart or constructed
   inventory. If these have hosts of several locked inventories, then all of them have to allow the environment.
 - Only the admins of the inventory can lock it or change the list, and they need to be able to see the
   environment. The `use` role on the inventory or being an admin of the project is not enough.
 - A locked inventory with an empty list does not accept any job. This is also what happens when its
   environments are deleted.
 - Copies of the inventory are also locked, with the same list.

The usual configuration for production is to lock both: the environment, so that it does not run
anywhere else, and the inventory, so that nothing else runs on it.

It does not apply to:

 - Ad hoc commands, because they do not run code of a project. They need the `adhoc` role on the inventory.
 - Inventory updates.
 - Hosts with the same name that were added by hand to another inventory.
 - Editing the environment. Its admins can still change its branch, unless its versions need [approval](#approval).

### What Is Deployed

The branch of an environment is what jobs will use, which can be different from what they already
deployed. `GET /api/v2/project_environments/N/deployments/` has the last successful job of each Job
Template in the environment, with its commit and its date. The most recent one is also in
`last_deployment`, in the `summary_fields` of the environment.

 - `is_current` tells if it is the commit that the environment has now. It is `false` after changing the
   version until the Job Template runs again, and also if the branch has new commits since then. The commit
   of a branch is known when it is updated, and is in the `scm_revision` of the environment.
 - Jobs of type `check` do not count, and a sliced job only counts if all of its slices are successful.
   Jobs that use a `limit` or tags do count, although they may not deploy everything.
 - It is kept when old jobs are cleaned up, but then `job` is `null`.

### Versions

Each change of the branch of an environment is saved in its history, with who did it and when. Besides
editing the branch, the version can be changed with `POST /api/v2/project_environments/N/versions/`,
which takes one of these, and an optional `description`:

| Field                | Use                                                                           |
| -------------------- | ----------------------------------------------------------------------------- |
| `source_environment` | **Promote** the last deployment of another environment of the project          |
| `rollback_to`        | **Go back** to a version of the history                                         |
| `scm_branch`         | Use this branch, tag or commit                                                  |

```
POST /api/v2/project_environments/42/versions/
{"source_environment": 41, "description": "Sprint 12"}
```

 - What is promoted is the commit that the last successful job used in the other environment, even if its branch
   has newer ones. The target then uses that commit, and does not follow the branch. Job Templates
   can have deployed different commits, so add the `scm_revision` of one of its deployments to choose
   it. It is an error if that is no longer what is deployed there.
 - Only the version is promoted. The inventory, credentials and variables of each environment stay the same.
 - Changing the version does not run anything. Launch the Job Templates to deploy it. Schedules use it the next time that they run.
 - Going back to a version that was following a branch follows the branch again, with the commits that it has now.

### Approval

Set `requires_approval` so that nobody decides alone which version runs in an environment. This approves the
version once, and not each job: when it is approved, users and schedules can run it as many times as they need.

 1. Someone promotes, goes back or asks for another version, which stays as `pending`. The environment keeps the
    version that it had, and jobs can still use it.
 2. Someone else approves or denies it, with `POST /api/v2/project_environment_versions/N/approve/` or `deny/`.
    Who asked for it can also `cancel` it.
 3. After the approval, the environment uses the new version.

 - Approving needs the `ProjectEnvironment Approve` role, or being an admin of the environment. Nobody can
   approve what they asked for, not even superusers.
 - Asking for a version needs the `Edit` role, even if the environment is locked, because the change is reviewed.
 - What is approved is a commit. If the request has a branch or a tag, its commit is found first by updating the
   project, and it can not be approved until then. Moving the tag later does not change what was approved.
 - For the same reason the environment always has a commit. If it had a branch when this was enabled, it is
   replaced by its commit when the project update finishes, and jobs can not start until then.
 - Going back also needs approval.
 - There can be only one pending version in each environment.
 - Another `scm_branch` can not be provided on launch. The inventory can, unless the environment is also locked.
 - The environment is [protected](#protected-environments).

This prevents mistakes and changes without review, but the admins of the environment can disable it, and
that is saved in the activity stream. Do not give them that role if they should not. Changes of the variables, the credentials or the
inventory do not need approval.

### Playbooks and Project Updates

The playbooks in the branch of each environment are saved when its project is updated. An
environment can only be the default one of a Job Template if its branch has the `playbook` of
the Job Template, even if the project has `allow_override`. The same applies to choosing it on
launch, in a schedule or in a workflow node, unless another `scm_branch` is also provided. If
a Job Template prompts for the environment and does not have a default one, then its `playbook`
has to be in the default branch or in the branch of one of the environments.

The `status` of an environment is the result of the last update of its branch:

| Status          | Meaning                                                                    |
| --------------- | -------------------------------------------------------------------------- |
| `never updated` | The project was not updated since the environment exists                    |
| `pending`       | The branch is being updated, which happens after changing it               |
| `successful`    | The playbooks are known                                                    |
| `failed`        | The branch could not be updated, for example because it does not exist     |

Job Templates can only be saved with an environment that is `successful`. The other ones can
still be provided on launch, because the job updates the branch again.

What happens after a failure depends on what was being updated:

 - **The project**, which gets its default branch: it affects all of its environments. If the
   project is updated on launch, then the jobs that were waiting for that update fail. Otherwise
   new jobs can not start until the project is updated successfully. This is the same as
   without environments. The `status` of the environments does not change.
 - **The branch of an environment**, either when the project is updated, after saving the
   environment, or when a job starts: only that environment fails, and the job if there is one.
   The status of the project does not change, and the other environments can still be used.

Saving an environment updates only its branch, so the revision that the project is using does
not change. Saving again an environment that failed is a way to retry.

In `git` projects, the content of submodules is not known without checking out the branch, so
their playbooks are the ones of the default branch if the environment was updated together with
the project. Updating the project does not update again the environments of `svn` projects, nor the
ones that use a reference that is not a branch or a tag, such as `refs/pull/62/head`. Their playbooks
are updated when a job runs in them.

### Roles

Environments have roles like the other resources. They can be assigned to users and teams.

| Role                         | View | Use | Edit | Approve | Unlock, change what is protected, manage access | Delete |
| ---------------------------- | ---- | --- | ---- | ------- | ----------------------------------------------- | ------ |
| `ProjectEnvironment Read`    | yes  |     |      |         |                                                 |        |
| `ProjectEnvironment Use`     | yes  | yes |      |         |                                                 |        |
| `ProjectEnvironment Edit`    | yes  | yes | yes  |         |                                                 |        |
| `ProjectEnvironment Approve` | yes  |     |      | yes     |                                                 |        |
| `ProjectEnvironment Admin`   | yes  | yes | yes  | yes     | yes                                             | yes    |

`Organization ProjectEnvironment Admin` gives the last one in all the projects of an organization, and also
allows creating environments and viewing the projects. Organization admins have it too.

The user who creates an environment is its admin. This includes the environments that are created by
copying a project.

 - **Use** is needed to choose an environment in a Job Template, on launch, in a schedule, or in a workflow
   node. The default environment of a Job Template is the exception: the `execute` role on the Job Template
   is enough, the same as with its default inventory and credentials.
 - **Edit** allows changing the name, the description, the branch, the inventory, the credentials and the
   variables, but not `locked` or `requires_approval`. Only admins can add variables with Jinja expressions, because those run code.

For example, to let a team launch a Job Template in staging but not in production, give it the `execute`
role on the Job Template and the `use` role on the staging environment only. Do not set production as the
default environment of the Job Template, because then it could be launched there.

#### Protected Environments

An environment is `protected` if it is locked, if its versions need approval, or if it is in the list of a
locked inventory. Then only its admins can change its `scm_branch` and `inventory`. If it needs approval nobody can edit
the `scm_branch`, but who can edit the environment can ask for a version. Changing `locked` and `requires_approval`
always needs the admin role.

#### Relation to Other Roles

| Role                                         | What it allows in the environments of the project                                 |
| -------------------------------------------- | --------------------------------------------------------------------------------- |
| Project `use`, `update`                      | View                                                                              |
| Project `admin`                              | Create, use, and edit, and delete the ones that are not protected                 |
| Job Template `execute`, `admin`              | View the default environment of the Job Template, and launch it there             |
| Inventory or credential, any role            | Nothing                                                                           |

 - The admins of a project can not unlock an environment or change what it protects, unless they are also its
   admins. They can still change the URL of the project or delete it, so do not give the `admin` role of the
   project to users who should not decide what runs in production.
 - The roles to approve workflows, such as `Organization Approval`, do not allow approving versions.
 - The roles of an environment never give access to its inventory and credentials. Adding them to the
   environment needs the `use` role on them. Using the environment also needs it, except for the ones that
   the Job Template already has.
 - The roles of an environment do not give access to its project. Users who also need to find it in the
   web interface need a role on the project, for example `use`.
 - Nothing can be launched with the roles of an environment alone. The `execute` role on the Job Template is
   always needed.

The roles only apply to choosing an environment. Schedules and workflow nodes that already have one keep
working if the user who runs them can not use it, the same as with their inventory.

When upgrading from a version without these roles, nobody is made the admin of the environments that already
existed. Organization admins can assign the roles.

### Things to Consider

 - Editing an environment affects everything that uses it. This allows
   promoting a release in a single place, but it also means that the users who can edit it
   decide what runs in Job Templates they may not have access to. Lock it if that is not wanted, or
   require [approval](#approval) for its versions.
 - After upgrading, the history of the environments that already existed starts with the version that they
   have, and their deployments with the last successful jobs that still exist.
 - Relaunching a job uses the values that its environment has now, not the ones it had
   when the job was first launched.
 - If the inventory or a credential of an environment is deleted, then `missing_resources`
   is set in the environment and it can not be used. Otherwise its jobs would run with the
   inventory or credentials of the Job Template, which could be the ones of another
   environment. After reviewing the environment, set `missing_resources` to `false`. Saving
   the form in the web interface also does it.
 - Credentials that prompt for a password on launch can not be added to an environment.
 - Jinja expressions in `extra_vars` are evaluated in the same cases as the ones in the
   variables of a Job Template, because only the admins of the project or the environment can add them. Do not
   put secrets in them, since everyone who can view the environment can read them.
 - An environment can not be deleted while Job Templates, schedules, workflow nodes, or
   active workflow jobs use it, and the API responds with a 409 that lists them. If the
   environment that was provided on launch for a job is deleted afterwards, then
   relaunching the job uses the default environment of the Job Template.
 - Copying a project also copies its environments, but the Job Templates that use the
   original project are not changed.
