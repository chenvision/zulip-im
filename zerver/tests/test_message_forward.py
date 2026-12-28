from unittest.mock import DEFAULT, patch

from django.db import transaction
from typing_extensions import override

from zerver.actions.create_user import do_create_user
from zerver.actions.message_forward import forward_messages
from zerver.actions.message_send import SentMessageResult, do_send_messages
from zerver.lib.addressee import Addressee
from zerver.lib.exceptions import JsonableError
from zerver.lib.message import SendMessageRequest
from zerver.lib.test_classes import ZulipTestCase
from zerver.models import (
    Client,
    DirectMessageGroup,
    Message,
    Recipient,
    Subscription,
    UserMessage,
    UserProfile,
    UserTopic,
)
from zerver.models.recipients import get_direct_message_group_user_ids
from zerver.tornado.django_api import send_event_on_commit


class ForwardMessagesTest(ZulipTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.sender = self.example_user("hamlet")
        self.author = self.example_user("othello")
        self.other = self.example_user("cordelia")
        self.client_info, _ = Client.objects.get_or_create(name="website")
        self.target = Addressee.for_user_profile(self.other)
        self.first = self.send_personal_message(self.author, self.sender, "first")
        self.skipped = self.send_personal_message(self.author, self.sender, "skipped")
        self.second = self.send_personal_message(self.author, self.sender, "second")
        self.third = self.send_personal_message(self.author, self.sender, "third")
        self.ids = [self.third, self.first, self.second]

    def counts(self) -> tuple[int, int]:
        return Message.objects.count(), UserMessage.objects.count()

    def assert_rejected(self, ids: list[int], target: Addressee) -> None:
        before = self.counts()
        with self.captureOnCommitCallbacks() as callbacks, self.assertRaises(JsonableError):
            forward_messages(self.sender, self.client_info, ids, target)
        self.assertEqual(self.counts(), before)
        self.assertEqual(callbacks, [])

    def test_non_contiguous_direct_messages(self) -> None:
        before = Message.objects.count()
        with patch(
            "zerver.actions.message_forward.do_send_messages", wraps=do_send_messages
        ) as send:
            pairs = forward_messages(self.sender, self.client_info, self.ids, self.target)
        send.assert_called_once()
        self.assertEqual(Message.objects.count(), before + 3)
        self.assertEqual([old for old, new in pairs], self.ids)
        self.assertEqual(len({new for old, new in pairs}), 3)
        for (old, new), text in zip(pairs, ["third", "first", "second"], strict=True):
            msg = Message.objects.get(id=new)
            self.assertNotIn(new, self.ids)
            self.assertEqual(msg.sender, self.sender)
            self.assertIn(self.author.full_name, msg.content)
            self.assertIn(text, msg.content)
            self.assertNotIn("skipped", msg.content)
            self.assertEqual(
                set(get_direct_message_group_user_ids(msg.recipient)),
                {self.sender.id, self.other.id},
            )

    def test_group_direct_messages(self) -> None:
        users = [self.author, self.other]
        target = Addressee.for_user_profiles(users)
        pairs = forward_messages(self.sender, self.client_info, self.ids, target)
        self.assertEqual(len(pairs), 3)
        for old, new in pairs:
            msg = Message.objects.get(id=new)
            self.assertEqual(
                set(get_direct_message_group_user_ids(msg.recipient)),
                {self.sender.id, self.author.id, self.other.id},
            )

    def test_channel_topic(self) -> None:
        stream = self.subscribe(self.sender, "Forward destination")
        target = Addressee.for_stream_id(stream.id, "Selected topic")
        pairs = forward_messages(self.sender, self.client_info, self.ids, target)
        self.assertEqual(len(pairs), 3)
        for old, new in pairs:
            msg = Message.objects.get(id=new)
            self.assertEqual(msg.recipient_id, stream.recipient_id)
            self.assertEqual(msg.topic_name(), "Selected topic")

    def test_missing_source(self) -> None:
        missing = Message.objects.latest("id").id + 1
        self.assert_rejected([missing], self.target)

    def test_inaccessible_source(self) -> None:
        private = self.send_personal_message(self.author, self.other, "private")
        self.assert_rejected([private], self.target)

    def test_inaccessible_channel(self) -> None:
        stream = self.make_stream("Private destination", invite_only=True)
        self.assert_rejected(self.ids, Addressee.for_stream_id(stream.id, "topic"))

    def test_invalid_selection(self) -> None:
        for ids in [[], [self.first, self.first], list(range(1, 102)), [0], [-1]]:
            with self.subTest(ids=ids):
                self.assert_rejected(ids, self.target)

    def test_unsupported_middle_source(self) -> None:
        for content in ["https://example.com", "[file](/user_uploads/1/ab/private.txt)"]:
            mid = self.send_personal_message(self.author, self.sender, content)
            with patch("zerver.actions.message_forward.do_send_messages") as send:
                self.assert_rejected([self.first, mid, self.third], self.target)
                send.assert_not_called()

    def test_rollback_after_writes_and_event_registration(self) -> None:
        before = self.counts()
        # Register the first event normally, then fail during the second.
        with (
            self.captureOnCommitCallbacks() as callbacks,
            patch(
                "zerver.actions.message_send.send_event_on_commit",
                wraps=send_event_on_commit,
                side_effect=[DEFAULT, RuntimeError("forced failure")],
            ) as notify,
            self.assertRaisesRegex(RuntimeError, "forced failure"),
        ):
            forward_messages(self.sender, self.client_info, self.ids, self.target)
        self.assertEqual(notify.call_count, 2)
        self.assertEqual(self.counts(), before)
        self.assertEqual(callbacks, [])

    def test_non_consecutive_result_ids(self) -> None:
        new_ids = [501, 507, 523]
        results = [SentMessageResult(mid, "", "", None) for mid in new_ids]
        with patch("zerver.actions.message_forward.do_send_messages", return_value=results):
            pairs = forward_messages(self.sender, self.client_info, self.ids, self.target)
        self.assertEqual(pairs, list(zip(self.ids, new_ids, strict=True)))

    def test_original_messages_and_read_flags_unchanged(self) -> None:
        sources = Message.objects.filter(id__in=self.ids).order_by("id")
        states = UserMessage.objects.filter(message_id__in=self.ids).order_by("id")
        original = list(sources.values())
        flags = list(states.values_list("id", "flags"))
        forward_messages(self.sender, self.client_info, self.ids, self.target)
        self.assertEqual(list(sources.values()), original)
        self.assertEqual(list(states.values_list("id", "flags")), flags)

    def test_mentions_remain_literal(self) -> None:
        stream = self.subscribe(self.sender, "Mention destination")
        self.subscribe(self.other, stream.name)
        target = Addressee.for_stream_id(stream.id, "topic")
        text = f"@**{self.other.full_name}** @**all** @**topic** @*team*\n```\n@**everyone**"
        mid = self.send_personal_message(self.author, self.sender, text)
        [(old, new)] = forward_messages(self.sender, self.client_info, [mid], target)
        self.assertEqual(old, mid)
        msg = Message.objects.get(id=new)
        self.assertIn(text, msg.content)
        self.assertNotIn("user-mention", msg.rendered_content or "")
        state = UserMessage.objects.get(message_id=new, user_profile=self.other)
        self.assertFalse(state.flags.group_mentioned)
        self.assertFalse(state.flags.mentioned)
        self.assertFalse(state.flags.stream_wildcard_mentioned)
        self.assertFalse(state.flags.topic_wildcard_mentioned)

    def test_empty_and_existing_channel(self) -> None:
        for by_name in (True, False):
            with self.subTest(by_name=by_name):
                stream = self.subscribe(self.sender, f"Forward history {by_name}")
                self.assertIsNone(stream.first_message_id)
                target = (
                    Addressee.for_stream_name(stream.name, "topic")
                    if by_name
                    else Addressee.for_stream_id(stream.id, "topic")
                )
                pairs = forward_messages(self.sender, self.client_info, self.ids, target)
                stream.refresh_from_db()
                self.assertEqual(stream.first_message_id, pairs[0][1])
                forward_messages(self.sender, self.client_info, self.ids, target)
                stream.refresh_from_db()
                self.assertEqual(stream.first_message_id, pairs[0][1])

    def test_reactivate_once(self) -> None:
        stream = self.subscribe(self.sender, "Inactive channel")
        stream.is_recently_active = False
        stream.save(update_fields=["is_recently_active"])
        target = Addressee.for_stream_id(stream.id, "topic")
        with patch("zerver.actions.message_send.notify_stream_is_recently_active_update") as notify:
            pairs = forward_messages(self.sender, self.client_info, self.ids, target)
        stream.refresh_from_db()
        notify.assert_called_once_with(stream, True)
        self.assertTrue(stream.is_recently_active)
        self.assertEqual(stream.first_message_id, pairs[0][1])

    def test_new_guest_group_notifications(self) -> None:
        self.set_up_db_for_testing_user_access()
        self.sender.realm.refresh_from_db()
        guest = do_create_user(
            "forward-guest@zulip.com",
            None,
            self.sender.realm,
            "Forward Guest",
            role=UserProfile.ROLE_GUEST,
            acting_user=None,
        )
        target = Addressee.for_user_profiles([guest, self.other])
        with (
            patch("zerver.tornado.event_queue.process_notification") as notify,
            self.captureOnCommitCallbacks(execute=True),
        ):
            pairs = forward_messages(self.sender, self.client_info, self.ids, target)
        notices = [call.args[0] for call in notify.call_args_list]
        additions = [
            n["event"]["person"]["user_id"]
            for n in notices
            if n["event"]["type"] == "realm_user"
            and n["event"]["op"] == "add"
            and guest.id in n["users"]
        ]
        self.assertCountEqual(additions, [self.sender.id, self.other.id])
        self.assertEqual(
            [n["event"]["message"] for n in notices if n["event"]["type"] == "message"],
            [new for old, new in pairs],
        )

    def test_rollback_at_each_write_boundary(self) -> None:
        target = Addressee.for_user_profiles([self.other, self.example_user("prospero")])

        def snapshot() -> tuple[int, ...]:
            return (
                *self.counts(),
                DirectMessageGroup.objects.count(),
                Recipient.objects.count(),
                Subscription.objects.count(),
            )

        before = snapshot()
        for hook, message_rows, state_rows in [
            ("do_send_messages", 0, 0),
            ("do_claim_attachments", 3, 0),
            ("do_widget_post_save_actions", 3, 9),
        ]:
            module = "message_forward" if hook == "do_send_messages" else "message_send"

            def fail(
                *args: object,
                message_rows: int = message_rows,
                state_rows: int = state_rows,
                **kwargs: object,
            ) -> None:
                self.assertEqual(
                    snapshot(),
                    (
                        before[0] + message_rows,
                        before[1] + state_rows,
                        before[2] + 1,
                        before[3] + 1,
                        before[4] + 3,
                    ),
                )
                raise RuntimeError("after write")

            with (
                self.subTest(hook=hook),
                self.captureOnCommitCallbacks() as callbacks,
                patch(f"zerver.actions.{module}.{hook}", side_effect=fail),
                self.assertRaisesRegex(RuntimeError, "after write"),
            ):
                forward_messages(self.sender, self.client_info, self.ids, target)
            self.assertEqual(snapshot(), before)
            self.assertEqual(callbacks, [])

    def test_metadata_and_result_mismatch_rollback(self) -> None:
        stream = self.subscribe(self.sender, "Rollback channel")
        stream.is_recently_active = False
        stream.save(update_fields=["is_recently_active"])
        self.sender.automatically_follow_topics_policy = (
            UserProfile.AUTOMATICALLY_CHANGE_VISIBILITY_POLICY_ON_SEND
        )
        target = Addressee.for_stream(stream, "follow")
        topics = UserTopic.objects.filter(stream=stream, user_profile=self.sender)
        self.assertFalse(topics.exists())
        before = self.counts()

        def incomplete(
            requests: list[SendMessageRequest], *, mark_as_read: list[int]
        ) -> list[SentMessageResult]:
            results = do_send_messages(requests, mark_as_read=mark_as_read)
            stream.refresh_from_db()
            self.assertEqual(stream.first_message_id, results[0].message_id)
            self.assertTrue(stream.is_recently_active)
            self.assertTrue(topics.exists())
            return results[:-1]

        with (
            self.captureOnCommitCallbacks() as callbacks,
            patch("zerver.actions.message_forward.do_send_messages", side_effect=incomplete),
            self.assertRaisesRegex(ValueError, "zip"),
        ):
            forward_messages(self.sender, self.client_info, self.ids, target)
        stream.refresh_from_db()
        self.assertIsNone(stream.first_message_id)
        self.assertFalse(stream.is_recently_active)
        self.assertFalse(topics.exists())
        self.assertEqual(self.counts(), before)
        self.assertEqual(callbacks, [])

    def test_outer_transaction_rollback(self) -> None:
        before = self.counts()
        with (
            patch("zerver.tornado.event_queue.process_notification") as notify,
            self.captureOnCommitCallbacks(execute=True) as callbacks,
            transaction.atomic(),
        ):
            forward_messages(self.sender, self.client_info, self.ids, self.target)
            notify.assert_not_called()
            transaction.set_rollback(True)
        notify.assert_not_called()
        self.assertEqual(callbacks, [])
        self.assertEqual(self.counts(), before)
