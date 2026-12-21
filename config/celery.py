import os
from celery import Celery
from celery.schedules import crontab

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

app = Celery('config')

app.config_from_object('django.conf:settings', namespace='CELERY')

# prefork workers crash with PermissionError on Windows, so run tasks in one process there
if os.name == 'nt':
    app.conf.worker_pool = 'solo'

app.autodiscover_tasks()

# scheduled tasks
app.conf.beat_schedule = {
    'prune-old-notifications-daily': {
        'task': 'apps.notifications.tasks.prune_old_notifications',
        'schedule': crontab(hour=2, minute=0),
    },
}

app.conf.timezone = 'UTC'
