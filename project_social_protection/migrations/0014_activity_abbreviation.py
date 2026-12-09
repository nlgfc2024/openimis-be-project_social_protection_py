from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('project_social_protection', '0013_live_activity_name')]

    operations = [
        migrations.AddField(
            model_name='activity',
            name='abbreviation',
            field=models.CharField(blank=True, db_index=True, default='', max_length=16),
        ),
        migrations.AddField(
            model_name='historicalactivity',
            name='abbreviation',
            field=models.CharField(blank=True, db_index=True, default='', max_length=16),
        ),
    ]
