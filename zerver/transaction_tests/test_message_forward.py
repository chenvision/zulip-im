from unittest.mock import patch

from django.db import transaction

from zerver.actions.message_forward import forward_messages
from zerver.lib.addressee import Addressee
from zerver.lib.test_classes import ZulipTransactionTestCase
from zerver.models import Message, Stream, UserProfile, UserTopic
from zerver.models.clients import get_client


class ForwardCommitTest(ZulipTransactionTestCase):
    def test_outer_transaction(self) -> None:
        sender = self.example_user("hamlet")
        stream = Stream.objects.get(name="Verona", realm=sender.realm)
        topic = "Forward commit boundary"
        target = Addressee.for_stream_id(stream.id, topic)
        sender.automatically_follow_topics_policy = (
            UserProfile.AUTOMATICALLY_CHANGE_VISIBILITY_POLICY_NEVER
        )
        sender.automatically_unmute_topics_in_muted_streams_policy = (
            UserProfile.AUTOMATICALLY_CHANGE_VISIBILITY_POLICY_NEVER
        )
        messages = Message.objects.filter(recipient_id=stream.recipient_id, subject=topic)
        topics = UserTopic.objects.filter(stream=stream, topic_name=topic)
        self.assertFalse(messages.exists())
        self.assertFalse(topics.exists())
        client = get_client("website")
        try:
            ids = [
                self.send_stream_message(sender, stream.name, body, topic)
                for body in ("one", "two")
            ]
            with patch("zerver.tornado.event_queue.process_notification") as notify:
                with transaction.atomic():
                    forward_messages(sender, client, ids, target)
                    transaction.set_rollback(True)
                notify.assert_not_called()
                self.assertEqual(messages.count(), 2)
                with transaction.atomic():
                    pairs = forward_messages(sender, client, ids, target)
                    notify.assert_not_called()
                events = [call.args[0]["event"] for call in notify.call_args_list]
                self.assertEqual(
                    [event["message"] for event in events if event["type"] == "message"],
                    [new for old, new in pairs],
                )
                self.assertEqual(messages.count(), 4)
        finally:
            messages.delete()
            topics.delete()
            stream.save(update_fields=["first_message_id", "is_recently_active"])
