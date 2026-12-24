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

Only `git` and `svn` projects can have environments.

These are not related to [execution environments](./execution_environments.md), which are
the container images that jobs run in.

| Endpoint                              | Use                                            |
| ------------------------------------- | ---------------------------------------------- |
| `/api/v2/projects/N/environments/`    | List and create the environments of a project  |
| `/api/v2/project_environments/`       | List and create environments                   |
| `/api/v2/project_environments/N/`     | View, edit and delete an environment           |
| `/api/v2/project_environments/N/credentials/` | List, attach and detach its credentials |
| `/api/v2/project_environments/N/playbooks/`   | List the playbooks of its branch        |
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
`defaults`. Add `?project_environment=42` to see the values of another one. The web interface
uses this to fill in the prompts when an environment is selected.

The job saves the values that it used, so editing the environment later does not change what
is shown for past jobs.

### Differences With Branch Override

[Branch override](./job_branch_override.md) lets users run any branch, which needs
`allow_override` in the project. Environments do not need it, because users can only
choose from the list that the admins of the project maintain.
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
 - Editing the environment. Project admins can still change its branch, which is how a release is promoted.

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

### Permissions

 - Admins of the project can create, edit and delete its environments.
 - Environments are visible to users who can view the project, and to users who can
   execute a Job Template that prompts for them.
 - Adding an inventory or a credential to an environment needs the `use` role on it.
 - Choosing an environment in a Job Template, on launch, in a schedule or in a workflow node
   needs the `use` role on its inventory and credentials, except for the ones that the Job
   Template already has. The `execute` role is enough to launch a Job Template with its
   default environment, the same as with its default inventory and credentials.

### Things to Consider

 - Editing an environment affects everything that uses it. This allows
   promoting a release in a single place, but it also means that project admins decide
   what runs in Job Templates they may not have access to.
 - Relaunching a job uses the values that its environment has now, not the ones it had
   when the job was first launched.
 - If the inventory or a credential of an environment is deleted, then `missing_resources`
   is set in the environment and it can not be used. Otherwise its jobs would run with the
   inventory or credentials of the Job Template, which could be the ones of another
   environment. After reviewing the environment, set `missing_resources` to `false`. Saving
   the form in the web interface also does it.
 - Credentials that prompt for a password on launch can not be added to an environment.
 - Jinja expressions in `extra_vars` are evaluated in the same cases as the ones in the
   variables of a Job Template, because project admins already control the playbooks. Do not
   put secrets in them, since everyone who can view the environment can read them.
 - An environment can not be deleted while Job Templates, schedules, workflow nodes, or
   active workflow jobs use it, and the API responds with a 409 that lists them. If the
   environment that was provided on launch for a job is deleted afterwards, then
   relaunching the job uses the default environment of the Job Template.
 - Copying a project also copies its environments, but the Job Templates that use the
   original project are not changed.
