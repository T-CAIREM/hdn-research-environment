"""The export review permission's human-readable name is worded generally.

Its codename does not change, so nothing that was granted is affected. Django
creates a permission row only once, so the name an existing site shows is
updated here as well.
"""

from django.db import migrations

CODENAME = "review_model_exports"
OLD_NAME = "Can review model export requests"
NEW_NAME = "Can review file export requests"


def _rename(apps, name):
    Permission = apps.get_model("auth", "Permission")
    ContentType = apps.get_model("contenttypes", "ContentType")
    content_types = ContentType.objects.filter(
        app_label="environment", model="modelexportreview"
    )
    if not content_types:
        return
    Permission.objects.filter(codename=CODENAME, content_type__in=content_types).update(
        name=name
    )


def rename_forward(apps, schema_editor):
    _rename(apps, NEW_NAME)


def rename_back(apps, schema_editor):
    _rename(apps, OLD_NAME)


class Migration(migrations.Migration):
    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("environment", "0019_model_export_review"),
    ]

    operations = [
        migrations.AlterModelOptions(
            name="modelexportreview",
            options={
                "default_permissions": (),
                "managed": False,
                "permissions": [(CODENAME, NEW_NAME)],
            },
        ),
        migrations.RunPython(rename_forward, rename_back),
    ]
