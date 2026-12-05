from django.db import migrations
from django.db.models import F


def copy_created(apps, schema_editor):
    # Rows from before 0002 happened when they were written. Retracted rows too:
    # the base manager, never a soft-delete manager.
    for model_name in ("Report", "Vote"):
        model = apps.get_model("reporting", model_name)
        model._base_manager.using(schema_editor.connection.alias).filter(
            occurred_at__isnull=True
        ).update(occurred_at=F("created"))


class Migration(migrations.Migration):
    # Its own migration, so its own transaction: Postgres refuses the
    # ALTER ... SET NOT NULL of 0004 on a table with pending trigger events.
    dependencies = [
        ("reporting", "0002_asset_fault_tracking"),
    ]

    operations = [
        migrations.RunPython(copy_created, migrations.RunPython.noop),
    ]
