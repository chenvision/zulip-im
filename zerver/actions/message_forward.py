from collections.abc import Sequence

from django.db import transaction
from django.utils.translation import gettext as _

from zerver.actions.message_send import check_message, do_send_messages
from zerver.lib.addressee import Addressee
from zerver.lib.exceptions import JsonableError
from zerver.lib.markdown.fenced_code import get_unused_fence
from zerver.lib.message import SendMessageRequest, access_message, normalize_body
from zerver.models import Client, Message, Stream, UserProfile

MAX_FORWARD_MESSAGES = 100


def _plain_text_quote(source: Message) -> str:
    if (
        source.type != Message.MessageType.NORMAL
        or source.has_attachment
        or source.has_image
        or source.has_link
        or "user_uploads/" in source.content.lower()
    ):
        raise JsonableError(
            _("Only plain text messages without links or attachments can be forwarded.")
        )

    # Keep even the author's name inside the literal block. A Markdown
    # quote would re-interpret mentions in the original message.
    text = f"{source.sender.full_name}:\n{source.content}"
    fence = get_unused_fence(text)
    body = f"{fence}text\n{text}\n{fence}"
    if normalize_body(body) != body:
        raise JsonableError(_("Forwarded message is too long."))
    return body


@transaction.atomic
def forward_messages(
    sender: UserProfile,
    client: Client,
    source_message_ids: Sequence[int],
    target: Addressee,
) -> list[tuple[int, int]]:
    """Return (source ID, new ID) pairs in selection order for one destination."""
    if not 1 <= len(source_message_ids) <= MAX_FORWARD_MESSAGES:
        raise JsonableError(_("Select between 1 and 100 messages."))
    ids = list(source_message_ids)
    if any(type(mid) is not int or not 0 < mid <= 2**31 - 1 for mid in ids):
        raise JsonableError(_("Invalid message(s)"))
    if len(set(ids)) != len(ids):
        raise JsonableError(_("Duplicate message IDs are not allowed."))

    # Resolve even a supplied model in the sender's realm. Never mutate an
    # instance owned by the caller if this transaction later rolls back.
    if target.is_stream():
        supplied = target.stream()
        if supplied is not None:
            target = Addressee.for_stream_id(supplied.id, target.topic_name())

    requests: list[SendMessageRequest] = []
    for mid in ids:
        source = access_message(sender, mid, is_modifying_message=False)
        request = check_message(
            sender,
            client,
            target,
            _plain_text_quote(source),
            forwarder_user_profile=sender,
        )
        # Fail closed if the renderer ever interprets the literal block as
        # active Markdown. Attachment claims happen later in do_send_messages.
        rendered = request.rendering_result
        if (
            rendered.mentions_user_ids
            or rendered.mentions_user_group_ids
            or rendered.mentions_stream_wildcard
            or rendered.mentions_topic_wildcard
            or rendered.potential_attachment_path_ids
            or rendered.has_link
            or rendered.has_image
        ):
            raise JsonableError(_("Cannot safely forward this message."))
        if not requests and request.stream is not None:
            # do_send_messages mutates first_message_id and is_recently_active
            # in place. Keep one instance, still validating every message.
            target = Addressee.for_stream(request.stream, target.topic_name())
        requests.append(request)

    stream = requests[0].stream
    if stream is not None and (stream.first_message_id is None or not stream.is_recently_active):
        # Another batch may have initialized this channel during validation.
        # Re-read after acquiring the row lock, before allocating message IDs.
        stream.refresh_from_db(
            fields=["first_message_id", "is_recently_active"],
            from_queryset=Stream.objects.filter(realm_id=sender.realm_id).select_for_update(
                no_key=True
            ),
        )

    results = do_send_messages(
        requests, mark_as_read=[sender.id] if client.default_read_by_sender() else []
    )
    return [(mid, result.message_id) for mid, result in zip(ids, results, strict=True)]
