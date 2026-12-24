from django.db import migrations

from awx.main.migrations._dab_rbac import add_project_environment_roles, create_permissions_as_operation, remove_project_environment_roles


class Migration(migrations.Migration):
    dependencies = [
        ("main", "0219_inventory_lock"),
        # Permissions are created with the content types of this app
        ("dab_rbac", "0008_remote_permissions_cleanup"),
    ]

    operations = [
        migrations.AlterModelOptions(
            name="projectenvironment",
            options={
                "ordering": ("project", "name"),
                "permissions": [
                    ("use_projectenvironment", "Can use project environment in a job template"),
                    ("edit_projectenvironment", "Can edit project environment, except for what it protects"),
                ],
            },
        ),
        # Permissions are created in a post_migrate signal, but the roles need them now
        migrations.RunPython(create_permissions_as_operation, migrations.RunPython.noop),
        migrations.RunPython(add_project_environment_roles, remove_project_environment_roles),
    ]
