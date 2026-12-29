from unittest.mock import DEFAULT, patch

from django.conf import settings
from django.db import transaction
from typing_extensions import override

from zerver.actions.create_user import do_create_user
from zerver.actions.message_forward import forward_messages
from zerver.actions.message_send import (
    SentMessageResult,
    check_message,
    do_send_messages,
    get_recipients_for_user_creation_events,
)
from zerver.actions.muted_users import do_mute_user
from zerver.actions.realm_settings import do_change_realm_permission_group_setting
from zerver.actions.streams import do_change_stream_group_based_setting
from zerver.actions.user_groups import check_add_user_group
from zerver.lib.addressee import Addressee
from zerver.lib.attachments import validate_attachment_request
from zerver.lib.exceptions import DirectMessageInitiationError, JsonableError
from zerver.lib.message import SendMessageRequest
from zerver.lib.streams import check_for_can_create_topic_group_violation
from zerver.lib.test_classes import ZulipTestCase
from zerver.lib.upload import upload_message_attachment
from zerver.models import (
    Attachment,
    Client,
    DirectMessageGroup,
    Message,
    NamedUserGroup,
    Recipient,
    Subscription,
    UserMessage,
    UserProfile,
    UserTopic,
)
from zerver.models.groups import SystemGroups
from zerver.models.realms import get_realm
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

    def assert_rejected(
        self, ids: list[int], target: Addressee, error: type[JsonableError] = JsonableError
    ) -> None:
        before = self.counts()
        with self.captureOnCommitCallbacks() as callbacks, self.assertRaises(error):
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
            add_initial_stream_subscriptions=False,
            acting_user=None,
        )
        target = Addressee.for_user_profiles([guest, self.other])
        self.assertEqual(
            get_recipients_for_user_creation_events(
                self.sender.realm, self.sender, [guest, self.other]
            ),
            {self.sender: {guest.id}, self.other: {guest.id}},
        )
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

    def test_limit_and_invalid_ids(self) -> None:
        invalid: list[list[int]] = [[True], [2**128]]
        for ids in invalid:
            with patch("zerver.actions.message_forward.access_message") as access:
                self.assert_rejected(ids, self.target)
                access.assert_not_called()
        ids = [self.send_personal_message(self.author, self.sender, str(i)) for i in range(100)]
        pairs = forward_messages(self.sender, self.client_info, ids, self.target)
        self.assertEqual([old for old, new in pairs], ids)
        self.assertEqual(Message.objects.filter(id__in=[new for old, new in pairs]).count(), 100)

    def test_unsupported_sources(self) -> None:
        long_id = self.send_personal_message(
            self.author, self.sender, "x" * settings.MAX_MESSAGE_LENGTH
        )
        Message.objects.filter(id=self.first).update(
            type=Message.MessageType.RESOLVE_TOPIC_NOTIFICATION
        )
        hidden = self.send_personal_message(self.author, self.other, "secret")
        for mid in [long_id, self.first, hidden]:
            with self.subTest(mid=mid):
                self.assert_rejected([self.second, mid, self.third], self.target)

    def test_restricted_destinations(self) -> None:
        nobody = NamedUserGroup.objects.get(
            realm=self.sender.realm, name=SystemGroups.NOBODY, is_system_group=True
        )
        stream = self.subscribe(self.sender, "No new topics")
        admin = self.example_user("desdemona")
        everyone = NamedUserGroup.objects.get(
            realm=self.sender.realm, name=SystemGroups.EVERYONE, is_system_group=True
        )
        target = Addressee.for_stream_id(stream.id, "new topic")
        do_change_stream_group_based_setting(
            stream, "can_create_topic_group", nobody, acting_user=admin
        )
        with patch(
            "zerver.actions.message_send.check_for_can_create_topic_group_violation",
            wraps=check_for_can_create_topic_group_violation,
        ) as check:
            self.assert_rejected(self.ids, target)
            check.assert_called_once()
        do_change_stream_group_based_setting(
            stream, "can_create_topic_group", everyone, acting_user=admin
        )
        self.assertEqual(
            len(forward_messages(self.sender, self.client_info, self.ids, target)), len(self.ids)
        )
        target = Addressee.for_user_profiles([self.other, self.example_user("prospero")])
        do_change_realm_permission_group_setting(
            self.sender.realm, "direct_message_initiator_group", nobody, acting_user=None
        )
        self.assert_rejected(self.ids, target, DirectMessageInitiationError)
        do_change_realm_permission_group_setting(
            self.sender.realm, "direct_message_initiator_group", everyone, acting_user=None
        )
        self.assertEqual(
            len(forward_messages(self.sender, self.client_info, self.ids, target)), len(self.ids)
        )

    def test_private_attachment(self) -> None:
        url, _ = upload_message_attachment("private.txt", "text/plain", b"private", self.author)
        mid = self.send_personal_message(self.author, self.sender, f"[private]({url})")
        path = url.removeprefix("/user_uploads/")
        attachment = Attachment.objects.get(path_id=path)

        def verify() -> None:
            self.assertEqual(list(attachment.messages.values_list("id", flat=True)), [mid])
            self.assertTrue(validate_attachment_request(self.sender, path)[0])
            self.assertFalse(validate_attachment_request(self.other, path)[0])

        verify()
        self.assert_rejected([self.first, mid, self.third], self.target)
        verify()

    def test_client_flags_and_muted_sender(self) -> None:
        state = UserMessage.objects.get(message_id=self.first, user_profile=self.sender)
        state.flags.read = True
        state.flags.starred = True
        state.save(update_fields=["flags"])
        api, _ = Client.objects.get_or_create(name="API")
        for client, read in [(self.client_info, True), (api, False)]:
            [(_, mid)] = forward_messages(self.sender, client, [self.first], self.target)
            own = UserMessage.objects.get(message_id=mid, user_profile=self.sender)
            other = UserMessage.objects.get(message_id=mid, user_profile=self.other)
            self.assertEqual(bool(own.flags.read), read)
            self.assertFalse(own.flags.starred)
            self.assertFalse(other.flags.read)
            self.assertFalse(other.flags.starred)
        state.refresh_from_db()
        self.assertTrue(state.flags.read)
        self.assertTrue(state.flags.starred)
        do_mute_user(self.other, self.sender)
        [(_, mid)] = forward_messages(self.sender, self.client_info, [self.first], self.target)
        self.assertTrue(UserMessage.objects.get(message_id=mid, user_profile=self.other).flags.read)

    def test_idle_channel_subscriber(self) -> None:
        stream = self.subscribe(self.sender, "Idle subscriber")
        self.subscribe(self.other, stream.name)
        self.soft_deactivate_user(self.other)
        target = Addressee.for_stream_id(stream.id, "idle")
        control = self.send_stream_message(self.sender, stream.name, "normal", "idle")
        [(_, mid)] = forward_messages(self.sender, self.client_info, [self.first], target)
        self.assertFalse(
            UserMessage.objects.filter(
                user_profile=self.other, message_id__in=[control, mid]
            ).exists()
        )

    def test_valid_mentions_and_fences(self) -> None:
        stream = self.subscribe(self.sender, "Literal mentions")
        self.subscribe(self.other, stream.name)
        self.send_stream_message(self.other, stream.name, "participating", "test")
        group = check_add_user_group(
            self.sender.realm, "forward_group", [self.other], acting_user=self.sender
        )
        target = Addressee.for_stream_id(stream.id, "test")
        for mention, flag in [
            (f"@**{self.other.full_name}**", "mentioned"),
            (f"@*{group.name}*", "mentioned"),
            ("@**all**", "stream_wildcard_mentioned"),
            ("@**topic**", "topic_wildcard_mentioned"),
        ]:
            for size in (3, 5):
                fence = "`" * size
                body = f"{fence}text\ninside\n{fence}\n{mention}"
                source = self.send_stream_message(self.sender, stream.name, body)
                original = UserMessage.objects.get(message_id=source, user_profile=self.other)
                self.assertTrue(getattr(original.flags, flag))
                [(_, mid)] = forward_messages(self.sender, self.client_info, [source], target)
                copied = UserMessage.objects.get(message_id=mid, user_profile=self.other)
                self.assertFalse(getattr(copied.flags, flag))
                self.assertIn(body, copied.message.content)

    def test_cross_realm_stream_instance(self) -> None:
        foreign = self.make_stream("Other realm", realm=get_realm("lear"))
        self.assert_rejected(self.ids, Addressee.for_stream(foreign, "test"))

    def test_upload_path_in_literal_text(self) -> None:
        mid = self.send_personal_message(self.author, self.sender, "The user_uploads/ directory")
        self.assert_rejected([mid], self.target)

    def test_reject_unexpected_renderer_output(self) -> None:
        request = check_message(self.sender, self.client_info, self.target, "literal")
        request.rendering_result.potential_attachment_path_ids.append("unexpected")
        with patch("zerver.actions.message_forward.check_message", return_value=request):
            self.assert_rejected([self.first], self.target)
