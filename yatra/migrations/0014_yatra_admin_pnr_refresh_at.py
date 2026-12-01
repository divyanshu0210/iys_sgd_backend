from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("yatra", "0013_yatrajourney_train_number"),
    ]

    operations = [
        migrations.AddField(
            model_name="yatra",
            name="admin_pnr_refresh_at",
            field=models.DateTimeField(
                blank=True,
                help_text="Last common Bulk Edit refresh window for unlocked PNRs.",
                null=True,
            ),
        ),
    ]
