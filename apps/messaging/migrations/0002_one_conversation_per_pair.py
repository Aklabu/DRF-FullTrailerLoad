# One conversation per pair of users instead of one per job. The job moves from the
# conversation onto each message, then each pair's conversations are merged into the
# oldest one: messages, read positions and notification links all move across.
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def merge_conversations_per_pair(apps, schema_editor):
    Conversation = apps.get_model('messaging', 'Conversation')
    Message = apps.get_model('messaging', 'Message')
    ConversationReadReceipt = apps.get_model('messaging', 'ConversationReadReceipt')
    Notification = apps.get_model('notifications', 'Notification')

    # every message keeps the job its conversation was about
    for conv in Conversation.objects.all():
        conv.messages.update(
            load_id=conv.load_id,
            capacity_posting_id=conv.capacity_posting_id,
            board_post_id=conv.board_post_id,
        )

    pairs = {}
    for conv in Conversation.objects.order_by('created_at'):
        key = frozenset((conv.participant_a_id, conv.participant_b_id))
        pairs.setdefault(key, []).append(conv)

    for convs in pairs.values():
        keep, merged = convs[0], convs[1:]

        # store participants in id order, as new conversations are
        if keep.participant_a_id > keep.participant_b_id:
            keep.participant_a_id, keep.participant_b_id = keep.participant_b_id, keep.participant_a_id
        if not merged:
            keep.save(update_fields=['participant_a', 'participant_b'])
            continue

        ids = [c.id for c in merged]
        Message.objects.filter(conversation_id__in=ids).update(conversation_id=keep.id)
        stamps = [c.last_message_at for c in convs if c.last_message_at]
        keep.last_message_at = max(stamps) if stamps else None
        keep.save(update_fields=['participant_a', 'participant_b', 'last_message_at'])

        # earliest read position per user, so nothing unread is hidden by the merge
        receipts = ConversationReadReceipt.objects.filter(conversation__in=convs)
        earliest = {}
        for r in receipts:
            if r.user_id not in earliest or r.last_read_at < earliest[r.user_id]:
                earliest[r.user_id] = r.last_read_at
        receipts.delete()
        for user_id, last_read_at in earliest.items():
            ConversationReadReceipt.objects.create(conversation=keep, user_id=user_id, last_read_at=last_read_at)

        # message notifications keep opening the right thread
        for n in Notification.objects.filter(target_kind='conversation', target_id__in=ids):
            n.target_id = keep.id
            n.group_key = f'conv:{keep.id}'
            if n.meta and 'conversation_id' in n.meta:
                n.meta['conversation_id'] = str(keep.id)
            n.save(update_fields=['target_id', 'group_key', 'meta'])

        Conversation.objects.filter(id__in=ids).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('marketplace', '0003_add_booking_completion_tracking'),
        ('messaging', '0001_initial'),
        ('notifications', '0002_bid_outcome_types'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name='conversation',
            name='unique_conversation_per_load',
        ),
        migrations.RemoveConstraint(
            model_name='conversation',
            name='unique_conversation_per_capacity',
        ),
        migrations.AddField(
            model_name='message',
            name='board_post_id',
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='message',
            name='capacity_posting',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='messages', to='marketplace.capacityposting'),
        ),
        migrations.AddField(
            model_name='message',
            name='load',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='messages', to='marketplace.load'),
        ),
        migrations.RunPython(merge_conversations_per_pair, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name='conversation',
            constraint=models.UniqueConstraint(fields=('participant_a', 'participant_b'), name='unique_conversation_per_pair'),
        ),
        migrations.RemoveField(
            model_name='conversation',
            name='board_post_id',
        ),
        migrations.RemoveField(
            model_name='conversation',
            name='capacity_posting',
        ),
        migrations.RemoveField(
            model_name='conversation',
            name='load',
        ),
    ]
