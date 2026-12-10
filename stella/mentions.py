"""Small Anarchy UID extractor and reply-author parser.

Native mention metadata supplies recipient UIDs. Without a native mention,
commands use the UID of the author of the replied-to message. Visible labels
and message IDs are never interpreted as account identities.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from stella.text import safe_display_name

MAX_MENTION_TARGETS = 20
MAX_MENTION_DEPTH = 3

_UID_FIELDS = ("uid", "userId", "user_id", "userID")
_MENTION_ID_FIELDS = (*_UID_FIELDS, "id")
_NAME_FIELDS = ("nickname", "username", "displayName", "display_name", "name")
_MENTION_WRAPPERS = (
    "items", "users", "mentions", "user", "member", "account",
    "participant", "data", "targets", "recipients", "target", "recipient",
    "entities", "entity", "mentionedUsers", "mentioned_users",
    "mentionUsers", "mention_users", "mentionTargets", "mention_targets",
)
_AUTHOR_FIELDS = (
    "author", "sender", "user", "member", "from", "participant", "account",
    "replyAuthor", "reply_author", "replyUser", "reply_user",
    "replySender", "reply_sender", "replyToUser", "reply_to_user",
    "replyToAuthor", "reply_to_author", "quotedAuthor", "quoted_author",
    "quotedUser", "quoted_user", "parentAuthor", "parent_author",
    "parentUser", "parent_user",
)
_REPLY_REFERENCE_FIELDS = (
    "replyMessage", "reply_message", "replyTo", "reply_to",
    "replyToMessage", "reply_to_message", "parentMessage", "parent_message",
    "replyContext", "reply_context", "messageReply", "message_reply",
    "reference", "messageReference", "message_reference",
    "referenceMessage", "reference_message", "referencedMessage",
    "referenced_message", "quotedMessage", "quoted_message", "quoted",
    "quote", "replyInfo", "reply_info", "reply", "replyAuthor",
    "reply_author", "replyUser", "reply_user", "replySender",
    "reply_sender", "replyToUser", "reply_to_user", "replyToAuthor",
    "reply_to_author", "quotedAuthor", "quoted_author", "quotedUser",
    "quoted_user", "parentAuthor", "parent_author", "parentUser",
    "parent_user",
)
_REPLY_ID_FIELDS = (
    "replyMessageId", "reply_message_id", "replyToMessageId",
    "reply_to_message_id", "replyToId", "reply_to_id", "replyId",
    "reply_id", "parentMessageId", "parent_message_id",
    "quotedMessageId", "quoted_message_id", "referencedMessageId",
    "referenced_message_id",
)
_MESSAGE_ID_FIELDS = ("messageId", "message_id", "targetMessageId", "id")
_REPLY_NESTED_FIELDS = (
    "message", "quoted", "quotedMessage", "quoted_message",
    "replyMessage", "reply_message", "replyToMessage", "reply_to_message",
    "parentMessage", "parent_message", "replyContext", "reply_context",
    "messageReply", "message_reply", "reference", "referencedMessage",
    "referenced_message", "replyAuthor", "reply_author", "replyUser",
    "reply_user", "replySender", "reply_sender", "replyToUser",
    "reply_to_user", "replyToAuthor", "reply_to_author", "quotedAuthor",
    "quoted_author", "quotedUser", "quoted_user", "parentAuthor",
    "parent_author", "parentUser", "parent_user", "data", "result", "item",
)
_TEXT_DELIMITERS = ("+", "|", ",", ";", "\n", "<", ">")


def normalize_member_label(value: Any) -> str:
    """Normalize a display label for exact matching, never fuzzy matching."""
    normalized = unicodedata.normalize("NFKD", str(value or "")).casefold()
    normalized = "".join(
        char for char in normalized
        if unicodedata.category(char) not in {"Mn", "Cf", "Cc"}
    )
    return "".join(char for char in normalized if char.isalnum())


def _clean_name(value: Any, fallback: str = "usuario") -> str:
    return safe_display_name(value, fallback=fallback, max_length=80)


def identity_from_object(
    value: Any, *, allow_generic_id: bool = False
) -> dict[str, str] | None:
    """Read an explicit account UID; generic id is disabled unless opted into."""
    if not isinstance(value, dict):
        return None
    fields = _MENTION_ID_FIELDS if allow_generic_id else _UID_FIELDS
    raw_uid = next(
        (
            value.get(key) for key in fields
            if value.get(key) is not None and str(value.get(key)).strip()
        ),
        None,
    )
    if isinstance(raw_uid, bool) or not isinstance(raw_uid, (str, int)):
        return None
    uid = str(raw_uid).strip()
    if not uid or uid == "0" or len(uid) > 160:
        return None
    if isinstance(raw_uid, int) and raw_uid <= 0:
        return None
    raw_name = next(
        (
            value.get(key) for key in _NAME_FIELDS
            if value.get(key) is not None and str(value.get(key)).strip()
        ),
        None,
    )
    return {"uid": uid, "name": _clean_name(raw_name)}


def mention_payload_items(
    raw: Any, *, visible_labels: list[str] | tuple[str, ...] | None = None
) -> list[dict[str, Any]]:
    """Read UID objects and opaque IDs from Anarchy's native mention field.

    Some webhook variants encode each mention as a bare string. Accept an
    opaque string as a UID only when a visible @label exists and the string
    differs from every visible label; matching display text stays on the
    exact-nickname compatibility path.
    """
    items: list[dict[str, Any]] = []
    seen: set[int] = set()
    scalar_uid_fields = {
        "users", "userIds", "user_ids", "uids",
        "mentionedUsers", "mentioned_users",
        "mentionUsers", "mention_users",
    }
    visible_label_keys = {
        normalize_member_label(label)
        for label in (visible_labels or ())
        if normalize_member_label(label)
    }

    def collect(
        value: Any, depth: int = 0, *, scalar_uid_context: bool = False
    ) -> None:
        if len(items) >= MAX_MENTION_TARGETS or depth > MAX_MENTION_DEPTH:
            return
        if isinstance(value, bool):
            return
        if isinstance(value, int):
            if 0 < value and len(str(value)) <= 160:
                items.append({"uid": str(value)})
            return
        if isinstance(value, str):
            uid = value.strip()
            opaque_id = bool(re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", uid))
            is_visible_label = normalize_member_label(uid) in visible_label_keys
            # Numeric IDs are unambiguous in legacy flat payloads. Opaque
            # direct-list strings are native IDs only when the message also
            # contains a visible @label different from the string itself.
            if uid != "0" and (
                uid.isdecimal()
                or (scalar_uid_context and opaque_id)
                or (bool(visible_label_keys) and opaque_id and not is_visible_label)
            ):
                items.append({"uid": uid})
            return
        if isinstance(value, list):
            marker = id(value)
            if marker in seen:
                return
            seen.add(marker)
            for entry in value:
                collect(entry, depth + 1, scalar_uid_context=scalar_uid_context)
                if len(items) >= MAX_MENTION_TARGETS:
                    break
            return
        if not isinstance(value, dict):
            return

        marker = id(value)
        if marker in seen:
            return
        seen.add(marker)
        if identity_from_object(value, allow_generic_id=False):
            items.append(value)
            return
        nested = [
            (key, value[key]) for key in _MENTION_WRAPPERS
            if isinstance(value.get(key), (dict, list))
        ]
        if nested:
            for key, child in nested:
                collect(
                    child,
                    depth + 1,
                    scalar_uid_context=key in scalar_uid_fields,
                )
                if len(items) >= MAX_MENTION_TARGETS:
                    break
            return
        # A generic "id" may identify the mention record itself. Until the
        # Anarchy contract confirms otherwise, accept only explicit UID aliases.
        if identity_from_object(value, allow_generic_id=False):
            items.append(value)

    collect(raw)
    return items


def structured_targets(
    message: dict[str, Any],
    store: Any = None,
    *,
    sender_uid: str = "",
    excluded_uids: set[str] | None = None,
    allow_sender: bool = False,
) -> list[dict[str, str]]:
    """Return the native mention UIDs; do not search profiles or display names."""
    excluded = {
        str(uid).strip() for uid in (excluded_uids or set()) if str(uid).strip()
    }
    sender = str(sender_uid or "").strip()
    targets: list[dict[str, str]] = []
    seen: set[str] = set()
    raw = message.get("mentions") if isinstance(message, dict) else None
    content = str(
        message.get("_stella_original_content")
        or message.get("content") or message.get("text") or message.get("body") or ""
    ) if isinstance(message, dict) else ""
    visible_labels = visible_mention_labels(content)

    for item in mention_payload_items(raw, visible_labels=visible_labels):
        target = identity_from_object(item)
        if not target:
            continue
        uid = target["uid"]
        if uid in seen or uid in excluded or (not allow_sender and uid == sender):
            continue
        seen.add(uid)
        targets.append(target)
    return targets


def visible_mention_labels(content: Any) -> list[str]:
    """Extract explicit @labels while ignoring email addresses and plain text."""
    text = "".join(
        char for char in str(content or "")
        if unicodedata.category(char) not in {"Cf", "Cc"} or char.isspace()
    )
    starts: list[int] = []
    for index, char in enumerate(text):
        if char != "@":
            continue
        if index and (text[index - 1].isalnum() or text[index - 1] in {"_", "@"}):
            continue
        starts.append(index)

    labels: list[str] = []
    for position, start in enumerate(starts[:MAX_MENTION_TARGETS]):
        end = starts[position + 1] if position + 1 < len(starts) else len(text)
        segment = text[start + 1:end]
        wrapped_uid = re.match(r"^(!?)([A-Za-z0-9_.:-]{1,160})>", segment)
        if start > 0 and text[start - 1] == "<" and wrapped_uid:
            labels.append(f"<@{wrapped_uid.group(1)}{wrapped_uid.group(2)}>")
            continue
        for delimiter in _TEXT_DELIMITERS:
            if delimiter in segment:
                segment = segment.split(delimiter, 1)[0]
        label = segment.strip(" \t\r\n.,;:!?¡¿()[]{}")
        if label:
            labels.append(label)
    return labels


def targets_from_message(
    message: dict[str, Any],
    args: Any | None = None,
    store: Any = None,
    *,
    sender_uid: str = "",
    excluded_uids: set[str] | None = None,
    allow_name_lookup: bool = False,
) -> list[dict[str, str]]:
    """Return only the account UIDs contained in native Anarchy mention data."""
    return structured_targets(
        message,
        sender_uid=sender_uid,
        excluded_uids=excluded_uids,
    )


def target_from_message(
    message: dict[str, Any],
    args: Any | None = None,
    store: Any = None,
    *,
    sender_uid: str = "",
    excluded_uids: set[str] | None = None,
    allow_name_lookup: bool = False,
) -> dict[str, str] | None:
    """Return a recipient only when the event contains exactly one native UID."""
    targets = targets_from_message(
        message,
        args,
        store,
        sender_uid=sender_uid,
        excluded_uids=excluded_uids,
    )
    return targets[0] if len(targets) == 1 else None


def identity_mentioned(
    message: dict[str, Any],
    content: Any,
    identity_uids: set[str],
    identity_names: set[str],
) -> bool:
    """Detect this bot by structured UID or exact visible @name."""
    raw_mentions = message.get("mentions", []) if isinstance(message, dict) else []
    for item in mention_payload_items(
        raw_mentions, visible_labels=visible_mention_labels(content)
    ):
        target = identity_from_object(item)
        if target and target["uid"] in identity_uids:
            return True

    names = {normalize_member_label(name) for name in identity_names}
    names.discard("")
    for label in visible_mention_labels(content):
        match = re.fullmatch(r"<@!?([A-Za-z0-9_.:-]{1,160})>", label.strip())
        if match and match.group(1) in identity_uids:
            return True
        words = label.split()
        for count in range(len(words), 0, -1):
            if normalize_member_label(" ".join(words[:count])) in names:
                return True
    return False


def reply_reference_objects(*sources: dict[str, Any]) -> list[dict[str, Any]]:
    """Unwrap reply objects so an embedded quoted author can be inspected."""
    queue: list[dict[str, Any]] = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        queue.extend(
            value for key in _REPLY_REFERENCE_FIELDS
            if isinstance((value := source.get(key)), dict)
        )

    result: list[dict[str, Any]] = []
    seen: set[int] = set()
    while queue and len(result) < 32:
        item = queue.pop(0)
        if id(item) in seen:
            continue
        seen.add(id(item))
        result.append(item)
        queue.extend(
            child for key in _REPLY_NESTED_FIELDS
            if isinstance((child := item.get(key)), dict)
        )
    return result


def reply_message_ids(*sources: dict[str, Any]) -> list[str]:
    """Extract quoted message IDs for lookup; these are never recipient UIDs."""
    values: list[str] = []
    scalar_fields = (*_REPLY_ID_FIELDS, "reply", "replyTo", "reply_to")
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in scalar_fields:
            value = source.get(key)
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                candidate = str(value).strip()
                if candidate and candidate not in values:
                    values.append(candidate)

    for reference in reply_reference_objects(*sources):
        for key in (*_REPLY_ID_FIELDS, *_MESSAGE_ID_FIELDS):
            value = reference.get(key)
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                candidate = str(value).strip()
                if candidate and candidate not in values:
                    values.append(candidate)
    return values[:8]


def author_from_reply_objects(*sources: dict[str, Any]) -> dict[str, str] | None:
    """Extract the quoted author's UID, never the reply wrapper's message ID."""
    author_fields = {key.casefold() for key in _AUTHOR_FIELDS}
    for reference in reply_reference_objects(*sources):
        for key, value in reference.items():
            if key.casefold() in author_fields and isinstance(value, dict):
                # The API documents account identity as author.uid. Do not
                # treat an arbitrary author.id as a user UID.
                target = identity_from_object(value, allow_generic_id=False)
                if target:
                    return target
        # A UID on the reply object is safe; its generic "id" is not.
        target = identity_from_object(reference, allow_generic_id=False)
        if target:
            return target
    return None


def author_from_message_record(value: Any) -> dict[str, str] | None:
    """Extract an author UID from the response to Anarchy's message-read API."""
    if not isinstance(value, dict):
        return None
    queue = [value]
    seen: set[int] = set()
    while queue and len(seen) < 32:
        candidate = queue.pop(0)
        if id(candidate) in seen:
            continue
        seen.add(id(candidate))
        for key in ("author", "sender", "user", "member", "from", "participant", "account"):
            author = candidate.get(key)
            if isinstance(author, dict):
                # Message-read responses document author.uid; generic id may
                # identify another object and must never become a recipient.
                target = identity_from_object(author, allow_generic_id=False)
                if target:
                    return target
        queue.extend(
            nested for key in ("message", "item", "result", "data", "payload")
            if isinstance((nested := candidate.get(key)), dict)
        )
    return None
