from django.db.models import Max
from rest_framework import serializers

from apps.marketplace.models import Load

from .models import (
    CommunityMessage,
    CommunityMessageAttachment,
    Conversation,
    Message,
    MessageAttachment,
)


# attachment download info embedded inside a direct message
class MessageAttachmentSerializer(serializers.ModelSerializer):
    url = serializers.SerializerMethodField()

    def get_url(self, obj):
        request = self.context.get('request')
        if obj.file and request:
            return request.build_absolute_uri(obj.file.url)
        return obj.file.url if obj.file else None

    class Meta:
        model = MessageAttachment
        fields = ('id', 'name', 'url', 'size')


# job tag shown at the top of each message — shared by the REST serializer and the live broadcasts
def message_job_fields(message):
    return {
        'job_id': message.load.job_id if message.load_id else None,
        'load_id': str(message.load_id) if message.load_id else None,
        'capacity_id': str(message.capacity_posting_id) if message.capacity_posting_id else None,
        'board_post_id': str(message.board_post_id) if message.board_post_id else None,
    }


# full message object used in conversation thread and WS broadcast payloads
class MessageSerializer(serializers.ModelSerializer):
    sender_id = serializers.UUIDField(source='sender.id', read_only=True)
    sender_name = serializers.CharField(source='sender.company.name', read_only=True)
    attachments = MessageAttachmentSerializer(many=True, read_only=True)

    class Meta:
        model = Message
        fields = ('id', 'sender_id', 'sender_name', 'body', 'attachments', 'sent_at', 'status')

    def to_representation(self, obj):
        return {**super().to_representation(obj), **message_job_fields(obj)}


# counterparty summary shown in the inbox list and conversation header
class CounterpartySerializer(serializers.Serializer):
    id = serializers.UUIDField(source='company.id', read_only=True)
    company_name = serializers.CharField(source='company.name', read_only=True)
    role = serializers.CharField(source='company.role', read_only=True)
    verification_status = serializers.CharField(source='company.verification_status', read_only=True)


# inbox card — one entry per counterparty with the jobs discussed, unread count and last message preview
class ConversationInboxSerializer(serializers.ModelSerializer):
    counterparty = serializers.SerializerMethodField()
    jobs = serializers.SerializerMethodField()
    last_message = serializers.SerializerMethodField()
    unread_count = serializers.SerializerMethodField()

    def get_counterparty(self, obj):
        user = self.context['request'].user
        other = obj.other_participant(user)
        return CounterpartySerializer(other, context=self.context).data

    # distinct jobs in this conversation, most recently discussed first (reads the prefetched messages)
    def get_jobs(self, obj):
        jobs = {}
        for m in sorted(obj.messages.all(), key=lambda m: m.sent_at, reverse=True):
            if m.load_id and m.load_id not in jobs:
                jobs[m.load_id] = {'job_id': m.load.job_id, 'status': m.load.status}
        return list(jobs.values())

    def get_last_message(self, obj):
        last = obj.messages.order_by('-sent_at').first()
        if not last:
            return None
        return last.body[:50] if last.body else None

    def get_unread_count(self, obj):
        user = self.context['request'].user
        receipt = obj.read_receipts.filter(user=user).first()
        if not receipt:
            return obj.messages.exclude(sender=user).count()
        return obj.messages.filter(
            sent_at__gt=receipt.last_read_at
        ).exclude(sender=user).count()

    class Meta:
        model = Conversation
        fields = (
            'id', 'counterparty', 'jobs',
            'last_message', 'last_message_at', 'unread_count',
        )


# job context embedded in the conversation thread header
class ConversationJobSerializer(serializers.Serializer):
    job_id = serializers.CharField()
    origin = serializers.CharField()
    destination = serializers.CharField()
    pickup_date = serializers.DateField()
    status = serializers.CharField()
    load_id = serializers.UUIDField(source='id')


# full conversation detail for the thread view
class ConversationDetailSerializer(serializers.ModelSerializer):
    jobs = serializers.SerializerMethodField()
    counterparty = serializers.SerializerMethodField()

    # every job discussed in this conversation, most recent first — feeds the reply box's job picker
    def get_jobs(self, obj):
        loads = (
            Load.objects.filter(messages__conversation=obj)
            .annotate(last_message_at=Max('messages__sent_at'))
            .order_by('-last_message_at')
        )
        return ConversationJobSerializer(loads, many=True).data

    def get_counterparty(self, obj):
        user = self.context['request'].user
        other = obj.other_participant(user)
        return CounterpartySerializer(other, context=self.context).data

    class Meta:
        model = Conversation
        fields = ('id', 'jobs', 'counterparty')


# validates incoming direct message — supports new and existing conversations
class SendMessageSerializer(serializers.Serializer):
    conversation_id = serializers.UUIDField(required=False)
    load_id = serializers.UUIDField(required=False)
    capacity_id = serializers.UUIDField(required=False)
    board_post_id = serializers.UUIDField(required=False)
    recipient_id = serializers.UUIDField(required=False)
    # echoed in the live broadcast so the sender's screen can match its pending copy
    client_id = serializers.CharField(required=False, allow_blank=True, default='', max_length=64)
    body = serializers.CharField(required=False, allow_blank=True, default='')
    attachments = serializers.ListField(
        child=serializers.FileField(),
        required=False,
        allow_empty=True,
    )

    def validate(self, attrs):
        # must provide either conversation_id or recipient_id for a new conversation
        if not attrs.get('conversation_id') and not attrs.get('recipient_id'):
            raise serializers.ValidationError(
                'Provide conversation_id for existing or recipient_id for new conversation.'
            )
        if not attrs.get('body') and not attrs.get('attachments'):
            raise serializers.ValidationError('Message must have a body or at least one attachment.')
        return attrs


# attachment for community messages — includes type and size for render decisions
class CommunityMessageAttachmentSerializer(serializers.ModelSerializer):
    url = serializers.SerializerMethodField()

    def get_url(self, obj):
        request = self.context.get('request')
        if obj.file and request:
            return request.build_absolute_uri(obj.file.url)
        return obj.file.url if obj.file else None

    class Meta:
        model = CommunityMessageAttachment
        fields = ('id', 'name', 'url', 'size', 'type')


# full community message — includes sender role for avatar colour mapping on the frontend
class CommunityMessageSerializer(serializers.ModelSerializer):
    sender_id = serializers.UUIDField(source='sender.id', read_only=True)
    sender_name = serializers.CharField(source='sender.company.name', read_only=True)
    sender_role = serializers.CharField(source='sender.company.role', read_only=True)
    attachments = CommunityMessageAttachmentSerializer(many=True, read_only=True)
    status = serializers.SerializerMethodField()

    def get_status(self, obj):
        # server-persisted messages are always sent
        return 'sent'

    class Meta:
        model = CommunityMessage
        fields = ('id', 'sender_id', 'sender_name', 'sender_role', 'body', 'attachments', 'sent_at', 'status')


# validates a new community message submission
class SendCommunityMessageSerializer(serializers.Serializer):
    # echoed in the live broadcast so the sender's screen can match its pending copy
    client_id = serializers.CharField(required=False, allow_blank=True, default='', max_length=64)
    body = serializers.CharField(required=False, allow_blank=True, default='')
    attachments = serializers.ListField(
        child=serializers.FileField(),
        required=False,
        allow_empty=True,
    )

    def validate(self, attrs):
        if not attrs.get('body') and not attrs.get('attachments'):
            raise serializers.ValidationError('Message must have a body or at least one attachment.')
        return attrs
