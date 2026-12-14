from django.db import migrations


def initiate_saved_trainings(apps, schema_editor):
    project = apps.get_model('project_social_protection', 'Project')
    project.objects.using(schema_editor.connection.alias).filter(
        project_type='TRAINING', status='PREPARATION', is_deleted=False,
    ).update(status='INITIATED')


class Migration(migrations.Migration):
    dependencies = [('project_social_protection', '0013_live_activity_name')]
    operations = [migrations.RunPython(initiate_saved_trainings, migrations.RunPython.noop)]
