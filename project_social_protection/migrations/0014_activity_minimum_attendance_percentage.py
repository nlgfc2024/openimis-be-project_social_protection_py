from decimal import Decimal

import django.core.validators
from django.db import migrations, models


def field():
    return models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal('80'),
        validators=[django.core.validators.MinValueValidator(Decimal('0.01')),
                    django.core.validators.MaxValueValidator(Decimal('100'))])


class Migration(migrations.Migration):
    dependencies = [('project_social_protection', '0013_live_activity_name')]
    operations = [
        migrations.AddField(model_name='activity', name='minimum_attendance_percentage', field=field()),
        migrations.AddField(model_name='historicalactivity', name='minimum_attendance_percentage', field=field()),
    ]
