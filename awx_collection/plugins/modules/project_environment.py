#!/usr/bin/python
# coding: utf-8 -*-

# GNU General Public License v3.0+ (see COPYING or https://www.gnu.org/licenses/gpl-3.0.txt)

from __future__ import absolute_import, division, print_function

__metaclass__ = type


ANSIBLE_METADATA = {'metadata_version': '1.1', 'status': ['preview'], 'supported_by': 'community'}


DOCUMENTATION = '''
---
module: project_environment
author: "AWX Project Contributors (@ansible)"
short_description: create, update, or destroy environments of a project.
description:
    - Create, update, or destroy environments of a project in Automation Platform Controller.
    - An environment gives a name to a branch, tag or commit of a project, such as Staging or Production.
      It can also have the inventory, credentials and variables to use instead of the ones of the job template.
      A single job template can run on any of the environments of its project.
    - This is not related to execution environments, see M(awx.awx.execution_environment) for those.
options:
    name:
      description:
        - Name to use for the environment, unique in the project.
      required: True
      type: str
    new_name:
      description:
        - Setting this option will change the existing name (looked up via the name field.
      type: str
    description:
      description:
        - Description to use for the environment.
      type: str
    project:
      description:
        - Name, ID, or named URL of the project that the environment belongs to.
        - Only git and svn projects can have environments.
      required: True
      type: str
    scm_branch:
      description:
        - Branch, tag or commit of the project to use in the environment.
        - Required to create an environment.
      type: str
    inventory:
      description:
        - Name, ID, or named URL of the inventory to use instead of the one of the job template.
        - Use an empty string to remove it.
      type: str
    credentials:
      description:
        - List of names, IDs, or named URLs of the credentials to use instead of the ones of the job template of the same type.
        - Use an empty list to remove them.
      type: list
      elements: str
    extra_vars:
      description:
        - Variables to add to the ones of the job template. If both have the same variable, this one is used.
      type: dict
    missing_resources:
      description:
        - The controller sets this in the environments whose inventory or credentials are deleted, and then they can not be used.
        - Set it to C(false) to use the environment again. This is the default if I(inventory) or I(credentials) are specified.
      type: bool
    state:
      description:
        - Desired state of the resource.
      choices: ["present", "absent", "exists"]
      default: "present"
      type: str
extends_documentation_fragment: awx.awx.auth
'''


EXAMPLES = '''
- name: Run staging from the develop branch
  project_environment:
    name: "Staging"
    project: "Demo"
    scm_branch: "develop"

- name: Promote a release to production
  project_environment:
    name: "Production"
    project: "Demo"
    scm_branch: "v1.4.0"
    inventory: "Production servers"
    credentials:
      - "Production SSH key"
    extra_vars:
      replicas: 5
'''


import json

from ..module_utils.controller_api import ControllerAPIModule


def main():
    # Any additional arguments that are not fields of the item can be added here
    argument_spec = dict(
        name=dict(required=True),
        new_name=dict(),
        description=dict(),
        project=dict(required=True),
        scm_branch=dict(),
        inventory=dict(),
        credentials=dict(type='list', elements='str'),
        extra_vars=dict(type='dict'),
        missing_resources=dict(type='bool'),
        state=dict(choices=['present', 'absent', 'exists'], default='present'),
    )

    # Create a module for ourselves
    module = ControllerAPIModule(argument_spec=argument_spec)

    # Extract our parameters
    name = module.params.get('name')
    new_name = module.params.get('new_name')
    state = module.params.get('state')

    # Attempt to look up the project the user specified (this will fail the module if not found)
    project_id = module.resolve_name_to_id('projects', module.params.get('project'))

    # Attempt to look up an existing item based on the provided data
    existing_item = module.get_one('project_environments', name_or_id=name, check_exists=(state == 'exists'), data={'project': project_id})

    if state == 'absent':
        # If the state was absent we can let the module delete it if needed, the module will handle exiting from this
        module.delete_if_needed(existing_item)

    # Create the data that gets sent for create and update
    new_fields = {
        'name': new_name if new_name else (module.get_item_name(existing_item) if existing_item else name),
        'project': project_id,
    }
    for field_name in ('description', 'scm_branch'):
        field_val = module.params.get(field_name)
        if field_val is not None:
            new_fields[field_name] = field_val

    inventory = module.params.get('inventory')
    if inventory is not None:
        new_fields['inventory'] = module.resolve_name_to_id('inventories', inventory) if inventory else None
    extra_vars = module.params.get('extra_vars')
    if extra_vars is not None:
        new_fields['extra_vars'] = json.dumps(extra_vars)

    associations = {}
    credentials = module.params.get('credentials')
    if credentials is not None:
        associations['credentials'] = [module.resolve_name_to_id('credentials', credential) for credential in credentials]

    missing_resources = module.params.get('missing_resources')
    if missing_resources is None and (inventory is not None or credentials is not None):
        missing_resources = False
    if missing_resources is not None:
        new_fields['missing_resources'] = missing_resources

    # If the state was present and we can let the module build or update the existing item, this will return on its own
    module.create_or_update_if_needed(
        existing_item, new_fields, endpoint='project_environments', item_type='project_environment', associations=associations
    )


if __name__ == '__main__':
    main()
