from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Barrier, Event, local
from unittest.mock import patch

from django.db import OperationalError, connection, connections, transaction
from psycopg2.errors import LockNotAvailable

from zerver.actions.message_forward import forward_messages
from zerver.actions.message_send import SentMessageResult, check_send_message, do_send_messages
from zerver.lib.addressee import Addressee
from zerver.lib.message import SendMessageRequest
from zerver.lib.streams import notify_stream_is_recently_active_update
from zerver.lib.test_classes import ZulipTransactionTestCase
from zerver.models import (
    Client,
    Message,
    Realm,
    Recipient,
    Stream,
    Subscription,
    UserMessage,
    UserProfile,
    UserTopic,
)
from zerver.models.streams import get_stream_by_id_in_realm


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
        assert stream.recipient_id is not None
        messages = Message.objects.filter(recipient_id=stream.recipient_id, subject=topic)
        topics = UserTopic.objects.filter(stream=stream, topic_name=topic)
        self.assertFalse(messages.exists())
        self.assertFalse(topics.exists())
        client, created = Client.objects.get_or_create(name="test suite")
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
            if created:
                client.delete()
            stream.save(update_fields=["first_message_id", "is_recently_active"])

    def test_two_batches(self) -> None:
        with ExitStack() as stack:
            self.run_race(stack, mixed=False)

    def test_reproduce_known_mixed_send_metadata_race(self) -> None:
        # Passing reproduces the known first-message overwrite and duplicate activation.
        with ExitStack() as stack:
            self.run_race(stack, mixed=True)

    def run_race(self, stack: ExitStack, *, mixed: bool) -> None:
        sender = self.example_user("hamlet")
        client, created = Client.objects.get_or_create(name="test suite")
        if created:
            stack.callback(client.delete)
        # Copy the permission settings only into a separate, empty destination.
        stream = Stream.objects.get(realm=sender.realm, name="Verona")
        stream.id = None
        stream.name = "Forward race"
        stream.recipient = None
        stream.first_message_id = None
        stream.is_recently_active = False
        stream.save(force_insert=True)
        stack.callback(stream.delete)
        recipient = Recipient.objects.create(type=Recipient.STREAM, type_id=stream.id)
        stack.callback(recipient.delete)
        stream.recipient = recipient
        stream.save(update_fields=["recipient"])
        Subscription.objects.create(user_profile=sender, recipient=recipient, is_user_active=True)
        self.assertFalse(Message.objects.filter(recipient=recipient).exists())
        stack.callback(Message.objects.filter(recipient=recipient).delete)
        self.assertFalse(
            UserTopic.objects.filter(user_profile=sender, topic_name="Forward race source").exists()
        )
        ids = [
            self.send_stream_message(sender, "Verona", body, "Forward race source")
            for body in ("one", "two")
        ]
        stack.callback(Message.objects.filter(id__in=ids).delete)
        stack.callback(
            UserTopic.objects.filter(user_profile=sender, topic_name="Forward race source").delete
        )
        barrier = Barrier(2, timeout=10)
        committed = Event()
        writing = Event()
        probed = Event()

        def write(
            requests: list[SendMessageRequest], *, mark_as_read: list[int]
        ) -> list[SentMessageResult]:
            if not state.second and not mixed:
                writing.set()
                self.assertTrue(probed.wait(10))
            return do_send_messages(requests, mark_as_read=mark_as_read)

        state = local()

        def prepare(stream_id: int, realm: Realm) -> Stream:
            result = get_stream_by_id_in_realm(stream_id, realm)
            self.assertIsNone(result.first_message_id)
            self.assertFalse(result.is_recently_active)
            barrier.wait()
            if state.second:
                if not mixed:
                    self.assertTrue(writing.wait(10))
                    try:
                        with self.assertRaises(OperationalError) as error, transaction.atomic():
                            Stream.objects.select_for_update(nowait=True, no_key=True).get(
                                pk=stream.id
                            )
                        self.assertIsInstance(error.exception.__cause__, LockNotAvailable)
                    finally:
                        probed.set()
                self.assertTrue(committed.wait(10))
            return result

        def send(second: bool) -> tuple[int, list[int]]:
            state.second = second
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = 10000")
                    cursor.execute("SELECT pg_backend_pid()")
                    pid = int(cursor.fetchone()[0])
                user = UserProfile.objects.get(pk=sender.id)
                user.automatically_follow_topics_policy = (
                    UserProfile.AUTOMATICALLY_CHANGE_VISIBILITY_POLICY_NEVER
                )
                if mixed and second:
                    result = check_send_message(
                        user, client, "stream", [stream.id], "race", "ordinary"
                    )
                    new = [result.message_id]
                else:
                    pairs = forward_messages(
                        user, client, ids, Addressee.for_stream_id(stream.id, "race")
                    )
                    new = [mid for _, mid in pairs]
                self.assertTrue(connection.get_autocommit())
                if not second:
                    committed.set()
                return pid, new
            finally:
                connections.close_all()

        with (
            patch("zerver.actions.message_forward.do_send_messages", side_effect=write),
            patch("zerver.actions.message_send.get_stream_by_id_in_realm", side_effect=prepare),
            patch(
                "zerver.actions.message_send.notify_stream_is_recently_active_update",
                wraps=notify_stream_is_recently_active_update,
            ) as notify,
            ThreadPoolExecutor(2) as pool,
        ):
            a, b = [pool.submit(send, second) for second in (False, True)]
            pid1, first = a.result(timeout=30)
            pid2, second_ids = b.result(timeout=30)
        self.assertNotEqual(pid1, pid2)
        self.assertEqual(len(first), 2)
        self.assertEqual(len(second_ids), 1 if mixed else 2)
        self.assertEqual(
            list(
                Message.objects.filter(recipient=recipient)
                .order_by("id")
                .values_list("id", flat=True)
            ),
            first + second_ids,
        )
        self.assertEqual(
            UserMessage.objects.filter(message_id__in=first + second_ids).count(),
            len(first + second_ids),
        )
        stream.refresh_from_db()
        self.assertTrue(stream.is_recently_active)
        self.assertEqual(stream.first_message_id, second_ids[0] if mixed else first[0])
        self.assertEqual(notify.call_count, 2 if mixed else 1)
