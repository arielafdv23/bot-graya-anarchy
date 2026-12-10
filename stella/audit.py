from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

log = logging.getLogger("stella.audit")

_SECRET_REPLACEMENTS = (
    (
        re.compile(r"(?i)\bauthorization\s*[:=]\s*(?:bot|bearer)\s+[^\s,;]+"),
        "Authorization=[REDACTED]",
    ),
    (
        re.compile(r"(?i)\b(api[_ -]?key|access[_ -]?token|refresh[_ -]?token|password|contraseña|authorization|client_secret|webhook_secret)\s*[:=]\s*([^\s,;]+)"),
        r"\1=[REDACTED]",
    ),
    (
        re.compile(r"(?i)([?&](?:access_token|api_key|token|secret|password)=)[^&#\s]+"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"\b(?:anb_[A-Za-z0-9_-]{12,}|gsk_[A-Za-z0-9_-]{12,}|"
            r"ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
            r"xox[baprs]-[A-Za-z0-9-]{10,}|sk-[A-Za-z0-9_-]{16,}|"
            r"AQ\.[A-Za-z0-9_-]{20,})\b"
        ),
        "[REDACTED_SECRET]",
    ),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "[REDACTED_SECRET]",
    ),
    (
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----[\s\S]*?-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b"),
        "[EMAIL_OMITIDO]",
    ),
)

_PRIVATE_FIELDS = frozenset({
    "uid", "user_id", "userid", "author_id", "authorid",
    "nickname", "display_name", "displayname",
    "message_id", "messageid", "event_id", "eventid",
    "actor_uid", "actor_name",
})

_MAX_AUDIT_CONTENT_CHARS = 10000


def _local_event_time(value: Any) -> tuple[str | None, str | None]:
    """Return a local-time rendering and timezone name for an event timestamp."""
    zone_name = os.getenv("STELLA_AUDIT_TIMEZONE", "America/Santiago").strip() or "UTC"
    try:
        zone = ZoneInfo(zone_name)
    except Exception:
        zone_name = "UTC"
        zone = timezone.utc

    try:
        if isinstance(value, (int, float)):
            stamp = float(value)
            if abs(stamp) > 10_000_000_000:
                stamp /= 1000.0
            parsed = datetime.fromtimestamp(stamp, tz=timezone.utc)
        else:
            raw = str(value or "").strip()
            if not raw:
                return None, None
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(zone).isoformat(), zone_name
    except (TypeError, ValueError, OverflowError, OSError):
        return None, None


def redact_secrets(value: Any) -> str:
    """Mask credentials and direct contact details before optional audit logging."""
    text = str(value or "")
    for pattern, replacement in _SECRET_REPLACEMENTS:
        text = pattern.sub(replacement, text)
    return text


def _one_line(value: Any, *, limit: int) -> str:
    """Make a safe, compact value suitable for a single transcript log line."""
    text = redact_secrets(value).replace("\r\n", "\n").replace("\r", "\n")
    text = " ↵ ".join(part.strip() for part in text.split("\n"))
    text = re.sub(r"[ \t]+", " ", text).strip()
    return text[:limit]


def _log_chat_message(event: str, fields: dict[str, Any]) -> None:
    """Render chat activity as a concise, searchable one-line transcript."""
    room_name = _one_line(fields.get("room_name") or "", limit=80)
    room_id = _one_line(fields.get("room_id") or "", limit=80)
    if room_name:
        room = f"{room_name} ({room_id})" if room_id else room_name
    else:
        room = f"Sala {room_id}" if room_id else "Sala desconocida"

    if event == "chat.message.out":
        author = "Stella"
    else:
        # Display names keep transcripts readable; the exact account UID is
        # included separately below for operational message tracing.
        author = _one_line(
            fields.get("actor_name") or fields.get("nickname") or "Usuario",
            limit=80,
        )

    raw_content = str(fields.get("content") or fields.get("text") or "")
    safe_content = redact_secrets(raw_content)
    content = _one_line(safe_content, limit=_MAX_AUDIT_CONTENT_CHARS)
    if not content:
        content = "[mensaje sin texto o adjunto]"
    if len(safe_content) > _MAX_AUDIT_CONTENT_CHARS:
        content += " … [recortado]"

    if any(fields.get(key) for key in (
        "reply_message_id", "reply_to_message_id",
        "reply_id", "replymessageid", "replytomessageid",
    )):
        author += " ↪"

    prefix = {
        "chat.message.in": "[CHAT IN]",
        "chat.message.out": "[CHAT OUT]",
        "chat.message.edited": "[CHAT EDIT]",
    }.get(event, "[CHAT]")
    # Render operational identifiers beside the transcript. These are
    # account/message references (not credentials) and let maintainers trace
    # a reply from its webhook to the archived author without guessing.
    identity_parts: list[str] = []
    identity_values = (
        ("uid", fields.get("actor_uid") or fields.get("uid")),
        ("message_id", fields.get("message_id") or fields.get("messageid")),
        (
            "reply_to",
            fields.get("reply_message_id")
            or fields.get("reply_to_message_id")
            or fields.get("reply_id")
            or fields.get("replymessageid")
            or fields.get("replytomessageid"),
        ),
    )
    for label, value in identity_values:
        safe_value = _one_line(value, limit=160)
        if safe_value:
            identity_parts.append(f"{label}={safe_value}")
    identity_suffix = f" | {' | '.join(identity_parts)}" if identity_parts else ""
    # Keep the established transcript shape (author: message) intact; append
    # searchable operational identifiers after the message text.
    log.info("%s | %s | %s: %s%s", prefix, room, author, content, identity_suffix)

def audit_event(event: str, **fields: Any) -> None:
    """Log chat transcripts and structured operational events with secrets redacted."""
    payload: dict[str, Any] = {
        "event": str(event),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    received_local, received_zone = _local_event_time(payload["timestamp"])
    if received_local:
        payload["timestamp_local"] = received_local
        payload["timestamp_timezone"] = received_zone
    never_log = {
        "authorization", "headers", "api_key", "gemini_api_key",
        "google_api_key", "groq_api_key", "anarchy_bot_token",
        "anarchy_webhook_secret", "qdrant_api_key", "webhook_secret",
        "token", "secret", "password",
    }
    if str(event) in {"chat.message.in", "chat.message.out", "chat.message.edited"}:
        _log_chat_message(str(event), fields)
        return
    for key, value in fields.items():
        if value is None:
            continue
        field = str(key)
        normalized = field.casefold()
        if normalized in never_log:
            continue
        if normalized in {"actor_uid", "actor_name", "message_id", "messageid"}:
            if normalized in {"message_id", "messageid"}:
                payload["message_reference_present"] = bool(value)
            continue
        if normalized in _PRIVATE_FIELDS:
            continue
        if normalized in {"content", "text"}:
            raw_text = str(value or "")
            payload["content_length"] = len(raw_text)
            # Non-chat operational events retain metadata only. Full text is
            # reserved for the dedicated chat transcript path above.
            payload["content_logged"] = False
            continue
        if normalized in {
            "reply_message_id", "replymessageid",
            "reply_to_message_id", "replytomessageid", "reply_id",
        }:
            payload["has_reply"] = bool(value)
            continue
        if normalized == "mentions":
            try:
                payload["mention_count"] = len(value)
            except TypeError:
                payload["mention_count"] = int(bool(value))
            continue
        if normalized in {"event_time", "occurred_at", "sent_at"}:
            payload[field] = redact_secrets(value)[:100]
            local_time, local_zone = _local_event_time(value)
            if local_time:
                payload["event_time_local"] = local_time
                payload["event_timezone"] = local_zone
            continue
        if isinstance(value, str):
            payload[field] = redact_secrets(value)
        else:
            payload[field] = value
    log.info("%s", json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str))
