from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("yatra_registration", "0009_railwaytraininfo"),
    ]

    operations = [
        migrations.AddField(
            model_name="railwaypnr",
            name="status_locked",
            field=models.BooleanField(default=False),
        ),
    ]
