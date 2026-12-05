from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("notifications", "0016_delivery_region_revision"),
        ("plants", "0017_method_issue_stages"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="notificationdelivery",
            name="today_issue",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="plants.methodissue",
            ),
        ),
    ]
