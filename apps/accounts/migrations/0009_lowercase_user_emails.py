# Lowercases existing user emails so login can match them regardless of capitalisation.
# Two accounts that differ only by capitals (e.g. John@x.com and john@x.com) are left untouched
# and printed, because merging them needs a human decision.
from django.db import migrations
from django.db.models import Count
from django.db.models.functions import Lower


def lowercase_emails(apps, schema_editor):
    User = apps.get_model('accounts', 'User')
    clashing = set(
        User.objects.annotate(lower_email=Lower('email'))
        .values('lower_email').annotate(n=Count('id')).filter(n__gt=1)
        .values_list('lower_email', flat=True)
    )
    for user in User.objects.exclude(email=Lower('email')):
        if user.email.lower() in clashing:
            continue
        user.email = user.email.strip().lower()
        user.save(update_fields=['email'])
    if clashing:
        print('\n  Not lowercased (accounts differ only by capitals): ' + ', '.join(sorted(clashing)))


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0008_role_display_names'),
    ]

    operations = [
        migrations.RunPython(lowercase_emails, migrations.RunPython.noop),
    ]
