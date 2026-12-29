# Payment goes from paid / not paid to a status, so a recurring payment can be recorded.
# Companies already marked paid become "Payment completed" and keep their payment date.
from django.db import migrations, models


def to_status(apps, schema_editor):
    Company = apps.get_model('accounts', 'Company')
    Company.objects.filter(payment_completed=True).update(payment_status='completed')


def to_flag(apps, schema_editor):
    Company = apps.get_model('accounts', 'Company')
    Company.objects.exclude(payment_status='awaiting').update(payment_completed=True)


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0011_user_active_session_id'),
    ]

    operations = [
        migrations.AddField(
            model_name='company',
            name='payment_status',
            field=models.CharField(
                choices=[('awaiting', 'Awaiting payment'), ('completed', 'Payment completed'), ('recurring', 'Recurring payment')],
                default='awaiting', max_length=15, verbose_name='Payment',
            ),
        ),
        migrations.RunPython(to_status, to_flag),
        migrations.RemoveField(
            model_name='company',
            name='payment_completed',
        ),
    ]
