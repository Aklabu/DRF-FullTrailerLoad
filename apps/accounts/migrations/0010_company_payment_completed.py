# Adds payment tracking to companies. Paid plans were only ever verified after payment,
# so companies already verified on a paid plan are marked paid as of their review date.
from django.db import migrations, models
from django.db.models.functions import Coalesce


def mark_verified_paid_plans_as_paid(apps, schema_editor):
    Company = apps.get_model('accounts', 'Company')
    Company.objects.filter(
        verification_status='verified',
        tier__in=('bulletin_plus', 'full_marketplace'),
    ).update(
        payment_completed=True,
        payment_completed_at=Coalesce('reviewed_at', 'updated_at'),
    )


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0009_lowercase_user_emails'),
    ]

    operations = [
        migrations.AddField(
            model_name='company',
            name='payment_completed',
            field=models.BooleanField(default=False, verbose_name='Payment'),
        ),
        migrations.AddField(
            model_name='company',
            name='payment_completed_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(mark_verified_paid_plans_as_paid, migrations.RunPython.noop),
    ]
