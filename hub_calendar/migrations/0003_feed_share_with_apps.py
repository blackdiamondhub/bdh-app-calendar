from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("hub_calendar", "0002_feed_app_source"),
    ]

    operations = [
        migrations.AddField(
            model_name="feed",
            name="share_with_apps",
            field=models.BooleanField(default=False),
        ),
    ]
