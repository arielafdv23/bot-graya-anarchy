from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from email.utils import parsedate_to_datetime
import re
import time
import unicodedata
from collections import defaultdict, deque
from typing import Any
from urllib.parse import quote

import httpx

from stella.text import normalize_message_text
from stella.audit import audit_event

log = logging.getLogger("stella.platform")


# Keep a safety margin below Anarchy's 2,000-character message ceiling.
MAX_MESSAGE_CHARS = 1900

_SAFE_API_CODE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_SAFE_API_FIELD = re.compile(r"^[A-Za-z0-9_.\[\]-]{1,80}$")
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")


def _diagnostic_fingerprint(value: Any, secret: Any) -> str | None:
    """Return a stable keyed fingerprint without exposing private identifiers."""
    key = str(secret or "").encode("utf-8", "replace")
    raw = str(value or "").encode("utf-8", "replace")
    if not key or not raw:
        return None
    return hmac.new(key, raw, hashlib.sha256).hexdigest()[:20]


def _message_content_profile(value: Any) -> dict[str, int | bool]:
    """Describe message syntax without retaining or logging the message itself."""
    content = str(value or "")
    return {
        "content_chars": len(content),
        "content_utf8_bytes": len(content.encode("utf-8", "replace")),
        "line_count": content.count("\n") + 1 if content else 0,
        "newline_count": content.count("\n"),
        "carriage_return_count": content.count("\r"),
        "control_char_count": sum(
            unicodedata.category(char) == "Cc" for char in content
        ),
        "format_char_count": sum(
            unicodedata.category(char) == "Cf" for char in content
        ),
        "non_ascii_count": sum(ord(char) > 127 for char in content),
        "symbol_char_count": sum(
            unicodedata.category(char).startswith("S") for char in content
        ),
        "replacement_char_count": content.count("\ufffd"),
        "at_sign_count": content.count("@"),
        "angle_bracket_count": content.count("<") + content.count(">"),
        "square_bracket_count": content.count("[") + content.count("]"),
        "backtick_count": content.count("`"),
        "asterisk_count": content.count("*"),
        "underscore_count": content.count("_"),
        "tilde_count": content.count("~"),
        "url_count": len(re.findall(r"https?://", content, flags=re.IGNORECASE)),
        "mention_token_count": len(
            re.findall(r"<@!?[^>\s]{1,160}>", content)
        ),
        "stella_format_tag_count": len(
            re.findall(r"\[(?:C|CB)\]", content, flags=re.IGNORECASE)
        ),
        "empty_content": not bool(content.strip()),
    }


def _safe_response_keys(value: Any) -> list[str]:
    if not isinstance(value, dict):
        return []
    return sorted(
        str(key) for key in value
        if re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", str(key))
    )[:24]


def _audit_send_attempt(
    *,
    token: Any,
    room_id: str,
    body: dict[str, Any],
    result: dict[str, Any],
    attempt_number: int,
    chunk_index: int,
    chunk_count: int,
    body_variant: str,
) -> None:
    """Log outbound API diagnostics without message text, button labels, or IDs."""
    content = str(body.get("content") or "")
    canonical_body = json.dumps(
        body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    reply_id = str(body.get("replyMessageId") or "")
    buttons = body.get("buttons")
    button_list = buttons if isinstance(buttons, list) else []
    error_fields = [
        field for field in result.get("error_fields", [])
        if isinstance(field, str) and _SAFE_API_FIELD.fullmatch(field)
    ][:8]
    request_id = str(result.get("request_id") or "").strip()
    if not _SAFE_REQUEST_ID.fullmatch(request_id):
        request_id = ""
    api_code = str(result.get("error_code") or "").strip()
    if not _SAFE_API_CODE.fullmatch(api_code):
        api_code = ""

    audit_event(
        "chat.message.send_attempt",
        endpoint_template="/threads/{thread_id}/messages",
        thread_fingerprint=_diagnostic_fingerprint(room_id, token),
        payload_fingerprint=_diagnostic_fingerprint(canonical_body, token),
        payload_keys=sorted(str(key) for key in body.keys()),
        payload_field_types={
            str(key): type(value).__name__ for key, value in body.items()
        },
        content_profile=_message_content_profile(content),
        reply_reference_present=bool(reply_id),
        reply_reference_fingerprint=_diagnostic_fingerprint(reply_id, token),
        reply_reference_length=len(reply_id) if reply_id else 0,
        reply_reference_numeric=reply_id.isdigit() if reply_id else False,
        button_count=len(button_list),
        button_label_lengths=[
            len(str(button.get("label") or ""))
            for button in button_list if isinstance(button, dict)
        ][:5],
        body_variant=body_variant,
        attempt_number=attempt_number,
        chunk_index=chunk_index,
        chunk_count=chunk_count,
        outcome="accepted" if result.get("ok") else "rejected",
        http_status=result.get("status") if isinstance(result.get("status"), int) else None,
        api_code=api_code or None,
        error_fields=error_fields,
        request_id=request_id or None,
        response_keys=_safe_response_keys(result.get("data")),
    )


def _extract_error_metadata(data: Any, headers: Any) -> dict[str, Any]:
    """Extract documented Anarchy error metadata without logging message content."""
    if not isinstance(data, dict):
        data = {}
    error = data.get("error")
    objects = [data]
    if isinstance(error, dict):
        objects.append(error)

    code = ""
    fields: set[str] = set()
    for item in objects:
        for value in (
            item.get("anarchy:error"),
            item.get("code"),
            item.get("errorCode"),
            item.get("error_code"),
            item.get("type"),
        ):
            candidate = str(value).strip() if isinstance(value, (str, int)) else ""
            if candidate and _SAFE_API_CODE.fullmatch(candidate):
                code = candidate
                break
        for value in (
            item.get("anarchy:field"),
            item.get("field"),
            item.get("path"),
            item.get("param"),
            item.get("parameter"),
        ):
            candidate = str(value).strip() if isinstance(value, str) else ""
            if candidate and _SAFE_API_FIELD.fullmatch(candidate):
                fields.add(candidate)
        for key in ("errors", "details", "validationErrors", "validation_errors"):
            nested = item.get(key)
            if isinstance(nested, dict):
                candidates = nested.keys()
            elif isinstance(nested, list):
                candidates = (
                    entry.get("field") or entry.get("path") or entry.get("param")
                    for entry in nested if isinstance(entry, dict)
                )
            else:
                candidates = ()
            for value in candidates:
                candidate = str(value or "").strip()
                if _SAFE_API_FIELD.fullmatch(candidate):
                    fields.add(candidate)
        if code:
            break

    request_id = ""
    for header in ("x-request-id", "request-id", "x-correlation-id", "cf-ray"):
        try:
            value = headers.get(header)
        except (AttributeError, TypeError):
            value = None
        candidate = str(value or "").strip()
        if candidate and _SAFE_REQUEST_ID.fullmatch(candidate):
            request_id = candidate
            break

    rate_limit_rule = ""
    try:
        raw_rule = headers.get("x-ratelimit-rule")
    except (AttributeError, TypeError):
        raw_rule = None
    candidate_rule = str(raw_rule or "").strip()
    if candidate_rule and _SAFE_API_CODE.fullmatch(candidate_rule):
        rate_limit_rule = candidate_rule

    metadata: dict[str, Any] = {}
    if code:
        metadata["error_code"] = code
    if fields:
        metadata["error_fields"] = sorted(fields)[:8]
    if request_id:
        metadata["request_id"] = request_id
    if rate_limit_rule:
        metadata["rate_limit_rule"] = rate_limit_rule
    return metadata


def split_message_content(content: str, max_chars: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Split normalized chat text into complete, ordered chunks without data loss.

    Prefer paragraph/word boundaries, but split long unbroken strings when needed.
    The returned chunks preserve every character from the normalized input.
    """
    if max_chars < 1:
        raise ValueError("max_chars must be positive")

    text = normalize_message_text(str(content or ""))
    if len(text) <= max_chars:
        return [text]

    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + max_chars, len(text))
        if end < len(text):
            newline_at = text.rfind("\n", start + 1, end)
            space_at = text.rfind(" ", start + 1, end)
            boundary = max(newline_at, space_at)
            # Avoid creating tiny blocks just because the next whitespace is
            # very early in the current window.
            if boundary >= start + max_chars // 2:
                end = boundary + 1

        chunks.append(text[start:end])
        start = end

    return chunks


class AnarchyClient:
    """Small client for the documented Anarchy bot API."""

    def __init__(self, api_base: str, token: str) -> None:
        self.api_base = api_base.rstrip("/")
        self.token = token
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(15.0))
        # Anarchy limits message creation per bot. Serialize sends and keep
        # enough distance between requests so multi-page replies are delivered.
        self._message_send_lock = asyncio.Lock()
        self._last_message_send_at = 0.0
        self._message_min_interval = 1.05
        self._message_thread_min_interval = 2.05
        self._message_last_sent_by_thread: dict[str, float] = {}
        self._message_max_attempts = 4
        self._message_backoff_until = 0.0
        # IDs only; message text and conversation content are never retained.
        self._sent_message_ids: dict[str, deque[tuple[float, str]]] = defaultdict(deque)
        self._sent_message_ttl = 7 * 24 * 60 * 60
        self._sent_message_limit = 500
        self.identity: dict[str, Any] = {}
        self.room_archive: Any | None = None

    async def close(self) -> None:
        await self._client.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if not self.token:
            log.error("ANARCHY_BOT_TOKEN is not configured.")
            return {"ok": False, "status": 503, "data": {}}

        normalized_method = str(method or "").strip().upper()
        # Only retry idempotent reads. Replaying POST/PATCH/DELETE after a
        # timeout could duplicate a message or repeat a destructive action.
        retryable_read = normalized_method in {"GET", "HEAD", "OPTIONS"}
        max_attempts = 2 if retryable_read else 1
        retryable_statuses = {408, 425, 429, 500, 502, 503, 504}

        for attempt in range(max_attempts):
            try:
                response = await self._client.request(
                    normalized_method,
                    f"{self.api_base}{path}",
                    headers={
                        "Authorization": f"Bot {self.token}",
                        "Accept": "application/json",
                        **(
                            {"Idempotency-Key": idempotency_key}
                            if isinstance(idempotency_key, str)
                            and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", idempotency_key)
                            else {}
                        ),
                    },
                    json=json_body,
                )
            except httpx.HTTPError as exc:
                if (
                    retryable_read
                    and attempt + 1 < max_attempts
                    and isinstance(exc, httpx.TransportError)
                ):
                    log.debug(
                        "Retrying transient Anarchy read after %s.",
                        type(exc).__name__,
                    )
                    await asyncio.sleep(0.5)
                    continue

                error_type = type(exc).__name__
                log.warning("Anarchy API request failed: %s", error_type)
                return {
                    "ok": False,
                    "status": 502,
                    "data": {},
                    "error_code": "transport_error",
                    "error_type": error_type,
                }

            try:
                data = response.json()
            except ValueError:
                data = {"message": response.text[:500]}
            result = {
                "ok": response.is_success,
                "status": response.status_code,
                "data": data,
                "retry_after": response.headers.get("retry-after"),
            }
            response_metadata = _extract_error_metadata(data, response.headers)
            if not response.is_success:
                result.update(response_metadata)
            elif response_metadata.get("request_id"):
                # Keep a provider request ID for safe correlation on successful reads too.
                result["request_id"] = response_metadata["request_id"]

            if (
                retryable_read
                and response.status_code in retryable_statuses
                and attempt + 1 < max_attempts
            ):
                delay = 0.5
                if response.status_code == 429:
                    delay = self._retry_after_seconds(
                        response.headers.get("retry-after"), delay
                    )
                    # Do not hold a webhook/read request for a long rate-limit
                    # window; return the original response so callers can
                    # surface or handle its Retry-After value.
                    if delay > 4.0:
                        return result
                log.debug(
                    "Retrying transient Anarchy read after HTTP %s.",
                    response.status_code,
                )
                await asyncio.sleep(delay)
                continue

            return result

        # The loop always returns the final response or transport failure.
        return {"ok": False, "status": 502, "data": {}, "error_code": "retry_exhausted"}

    async def upload_bytes(
        self, path: str, content: bytes, content_type: str
    ) -> dict[str, Any]:
        """Upload bounded binary data to an Anarchy bot API endpoint."""
        if not self.token:
            return {"ok": False, "status": 503, "data": {}}
        if not isinstance(content, bytes) or not content or len(content) > 512 * 1024:
            return {"ok": False, "status": 413, "data": {"error": "Invalid upload size"}}
        try:
            response = await self._client.put(
                f"{self.api_base}{path}",
                headers={
                    "Authorization": f"Bot {self.token}",
                    "Accept": "application/json",
                    "Content-Type": str(content_type),
                },
                content=content,
            )
            try:
                data = response.json()
            except ValueError:
                data = {"message": response.text[:500]}
            return {"ok": response.is_success, "status": response.status_code, "data": data}
        except httpx.HTTPError as exc:
            log.warning("Anarchy binary upload failed: %s", type(exc).__name__)
            return {"ok": False, "status": 502, "data": {}}

    async def get_message_result(self, thread_id: str, message_id: str) -> dict[str, Any]:
        """Read a message and preserve safe diagnostics when its author cannot be found."""
        room_id = str(thread_id or "").strip()
        target_id = str(message_id or "").strip()
        if not room_id or not target_id or not target_id.isdigit():
            return {
                "message": None, "status": None, "reason": "invalid_reference",
                "error_code": None, "response_keys": [], "author_field": None,
            }

        result = await self.request(
            "GET",
            f"/threads/{quote(room_id, safe='')}/messages/{quote(target_id, safe='')}",
        )
        status = result.get("status")
        error_code = str(result.get("error_code") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", error_code):
            error_code = ""
        error_fields = [
            field for field in result.get("error_fields", [])
            if isinstance(field, str) and _SAFE_API_FIELD.fullmatch(field)
        ][:8]
        request_id = str(result.get("request_id") or "").strip()
        if not _SAFE_REQUEST_ID.fullmatch(request_id):
            request_id = ""

        def record_lookup(
            outcome: str,
            response_keys: list[str] | None = None,
            author_field: str | None = None,
        ) -> None:
            audit_event(
                "chat.reply_target.api_lookup",
                endpoint_template="/threads/{thread_id}/messages/{message_id}",
                thread_fingerprint=_diagnostic_fingerprint(room_id, getattr(self, "token", "")),
                message_fingerprint=_diagnostic_fingerprint(target_id, getattr(self, "token", "")),
                message_id_length=len(target_id),
                message_id_numeric=target_id.isdigit(),
                outcome=outcome,
                http_status=status if isinstance(status, int) else None,
                api_code=error_code or None,
                error_fields=error_fields,
                request_id=request_id or None,
                response_keys=response_keys or [],
                author_field=author_field,
            )

        if not result.get("ok"):
            response_keys = _safe_response_keys(result.get("data"))
            record_lookup("http_error", response_keys)
            return {
                "message": None,
                "status": status if isinstance(status, int) else None,
                "reason": "http_error",
                "error_code": error_code or None,
                "error_fields": error_fields,
                "request_id": request_id or None,
                "response_keys": response_keys,
                "author_field": None,
            }

        data = result.get("data")
        if not isinstance(data, dict):
            record_lookup("unexpected_payload")
            return {
                "message": None, "status": status if isinstance(status, int) else None,
                "reason": "unexpected_payload", "error_code": None,
                "error_fields": [], "request_id": request_id or None,
                "response_keys": [], "author_field": None,
            }

        # Keep only field names in diagnostics. Never retain or log message text,
        # message IDs, account IDs, nicknames, or other response values.
        response_keys: set[str] = set()
        queue: list[dict[str, Any]] = [data]
        seen: set[int] = set()
        author_fields = ("author", "sender", "user", "member", "from", "participant", "account")
        while queue:
            candidate = queue.pop(0)
            marker = id(candidate)
            if marker in seen:
                continue
            seen.add(marker)
            response_keys.update(str(key) for key in candidate.keys())
            for field in author_fields:
                author = candidate.get(field)
                if isinstance(author, dict):
                    safe_keys = sorted(
                        key for key in response_keys
                        if re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", key)
                    )[:24]
                    record_lookup("author_found", safe_keys, author_field=field)
                    return {
                        "message": candidate,
                        "status": status if isinstance(status, int) else None,
                        "reason": "author_found",
                        "error_code": None,
                        "error_fields": [],
                        "request_id": request_id or None,
                        "response_keys": safe_keys,
                        "author_field": field,
                    }

            # Prefer a concrete message object before generic response wrappers.
            for key in ("message", "item", "result", "data", "payload"):
                nested = candidate.get(key)
                if isinstance(nested, dict):
                    queue.append(nested)

        safe_keys = sorted(
            key for key in response_keys
            if re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", key)
        )[:24]
        record_lookup("author_missing", safe_keys)
        return {
            "message": None,
            "status": status if isinstance(status, int) else None,
            "reason": "author_missing",
            "error_code": None,
            "error_fields": [],
            "request_id": request_id or None,
            "response_keys": safe_keys,
            "author_field": None,
        }

    async def get_message(self, thread_id: str, message_id: str) -> dict[str, Any] | None:
        """Compatibility wrapper returning the message record when its author is available."""
        result = await self.get_message_result(thread_id, message_id)
        message = result.get("message") if isinstance(result, dict) else None
        return message if isinstance(message, dict) else None

    async def get_bot_identity(self) -> dict[str, Any] | None:
        """Return the authenticated bot identity from Anarchy GET /me."""
        result = await self.request("GET", "/me")
        if not result.get("ok"):
            log.warning("Anarchy identity lookup failed with status %s", result.get("status"))
            return None
        data = result.get("data")
        if not isinstance(data, dict):
            return None
        identity = data.get("bot") or data.get("profile") or data
        if not isinstance(identity, dict):
            return None
        self.identity = dict(identity)
        return self.identity

    @staticmethod
    def _extract_message_id(payload: Any) -> str | None:
        if not isinstance(payload, dict):
            return None
        for key in ("messageId", "message_id", "id"):
            value = payload.get(key)
            if isinstance(value, (str, int)) and str(value).strip():
                return str(value).strip()
        for key in ("message", "data", "result", "item"):
            found = AnarchyClient._extract_message_id(payload.get(key))
            if found:
                return found
        return None

    def _remember_sent_message(self, thread_id: str, message_id: str) -> None:
        now = time.time()
        history = self._sent_message_ids[str(thread_id)]
        cutoff = now - self._sent_message_ttl
        while history and history[0][0] < cutoff:
            history.popleft()
        if not any(existing_id == message_id for _, existing_id in history):
            history.append((now, message_id))
        while len(history) > self._sent_message_limit:
            history.popleft()
        if not history:
            self._sent_message_ids.pop(str(thread_id), None)

    def has_sent_message(self, thread_id: str, message_id: str) -> bool:
        """Check a referenced message against the bounded, content-free send ledger."""
        room_id = str(thread_id or "").strip()
        target_id = str(message_id or "").strip()
        history = self._sent_message_ids.get(room_id) if room_id and target_id else None
        if not history:
            return False
        cutoff = time.time() - self._sent_message_ttl
        while history and history[0][0] < cutoff:
            history.popleft()
        found = any(item_id == target_id for _, item_id in history)
        if not history:
            self._sent_message_ids.pop(room_id, None)
        return found

    async def delete_tracked_messages(self, thread_id: str) -> dict[str, int]:
        """Delete only recent IDs returned by this client's successful sends."""
        room_id = str(thread_id or "").strip()
        history = self._sent_message_ids.get(room_id)
        if not room_id or not history:
            return {"attempted": 0, "deleted": 0, "failed": 0}
        cutoff = time.time() - self._sent_message_ttl
        active = [(stamp, item_id) for stamp, item_id in history if stamp >= cutoff]
        deleted = failed = 0
        remaining: deque[tuple[float, str]] = deque()
        for stamp, message_id in active:
            result = await self.request(
                "DELETE",
                f"/threads/{quote(room_id, safe='')}/messages/{quote(message_id, safe='')}",
            )
            if result.get("ok") or result.get("status") == 404:
                deleted += 1
            else:
                failed += 1
                remaining.append((stamp, message_id))
        if remaining:
            self._sent_message_ids[room_id] = remaining
        else:
            self._sent_message_ids.pop(room_id, None)
        return {"attempted": len(active), "deleted": deleted, "failed": failed}

    @staticmethod
    def _retry_after_seconds(value: Any, fallback: float) -> float:
        raw = str(value or "").strip()
        try:
            delay = float(raw)
        except (TypeError, ValueError):
            try:
                parsed = parsedate_to_datetime(raw)
                delay = parsed.timestamp() - time.time()
            except (TypeError, ValueError, OverflowError):
                delay = fallback
        # Respect server Retry-After values up to five minutes; never retry early.
        return min(300.0, max(0.5, delay))

    async def send_message(
        self,
        thread_id: str,
        content: str,
        *,
        reply_id: str | None = None,
        buttons: list[dict[str, str]] | None = None,
        return_message_id: bool = False,
        idempotency_key: str | None = None,
    ) -> bool | str:
        """Send one message or split long text into ordered, rate-limited blocks."""
        room_id = str(thread_id or "").strip()
        chunks = split_message_content(content)
        if not room_id or not chunks or any(not chunk.strip() for chunk in chunks):
            log.warning("Refusing an empty Anarchy message or room identifier.")
            return False
        if buttons is not None:
            if len(buttons) > 5 or any(
                not isinstance(button, dict)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", str(button.get("id") or ""))
                or not 1 <= len(str(button.get("label") or "")) <= 40
                for button in buttons
            ):
                log.warning("Refusing invalid Anarchy button payload.")
                return False
            normalized_buttons = [
                {"id": str(button["id"]), "label": str(button["label"])}
                for button in buttons
            ]
        else:
            normalized_buttons = None

        async def send_chunk(index: int, chunk: str) -> tuple[bool, str | None]:
            chunk_reply_id = reply_id if index == 0 else None
            body: dict[str, Any] = {"content": chunk}
            if chunk_reply_id is not None:
                normalized_reply_id = str(chunk_reply_id).strip()
                # The message-read route only accepts numeric Anarchy message
                # IDs. Never let an opaque/malformed webhook value invalidate
                # an otherwise valid send; simply post it without a reply link.
                if normalized_reply_id.isdigit():
                    chunk_reply_id = normalized_reply_id
                    body["replyMessageId"] = normalized_reply_id
                else:
                    log.warning("Skipping invalid Anarchy reply reference (non-numeric message ID).")
                    chunk_reply_id = None
            # Buttons belong to the final block so their message ID points to
            # the completed response, not to an intermediate fragment.
            if normalized_buttons is not None and index == len(chunks) - 1:
                body["buttons"] = normalized_buttons

            for attempt in range(self._message_max_attempts):
                now = time.monotonic()
                room_sends = getattr(self, "_message_last_sent_by_thread", None)
                if not isinstance(room_sends, dict):
                    room_sends = {}
                    self._message_last_sent_by_thread = room_sends
                cooldown = max(
                    0.0,
                    float(getattr(self, "_message_backoff_until", 0.0)) - now,
                )
                global_wait = float(getattr(self, "_message_min_interval", 1.05)) - (
                    now - float(getattr(self, "_last_message_send_at", 0.0))
                )
                thread_wait = float(getattr(self, "_message_thread_min_interval", 2.05)) - (
                    now - float(room_sends.get(room_id, 0.0))
                )
                wait_for_slot = max(cooldown, global_wait, thread_wait, 0.0)
                if wait_for_slot > 0:
                    await asyncio.sleep(wait_for_slot)

                sent_at = time.monotonic()
                self._last_message_send_at = sent_at
                room_sends[room_id] = sent_at
                if len(room_sends) > 1000:
                    cutoff = sent_at - 600.0
                    self._message_last_sent_by_thread = {
                        key: stamp for key, stamp in room_sends.items()
                        if stamp >= cutoff
                    }
                request_kwargs: dict[str, Any] = {"json_body": body}
                if idempotency_key:
                    request_kwargs["idempotency_key"] = hashlib.sha256(
                        f"{idempotency_key}:{index + 1}".encode("utf-8", "replace")
                    ).hexdigest()[:48]
                result = await self.request(
                    "POST", f"/threads/{quote(room_id, safe='')}/messages",
                    **request_kwargs,
                )
                _audit_send_attempt(
                    token=getattr(self, "token", ""),
                    room_id=room_id,
                    body=body,
                    result=result,
                    attempt_number=attempt + 1,
                    chunk_index=index + 1,
                    chunk_count=len(chunks),
                    body_variant=(
                        "with_reply_reference"
                        if body.get("replyMessageId") else "plain"
                    ),
                )

                # Anarchy can reject an otherwise valid message when its reply
                # reference is stale or unsupported. A 400 is a definitive
                # rejection, so retry the same content once without the optional
                # reply link. Never retry ambiguous timeouts or server failures.
                if (
                    not result.get("ok")
                    and int(result.get("status") or 0) == 400
                    and str(result.get("error_code") or "").casefold() == "invalid_content"
                    and body.get("replyMessageId")
                ):
                    fallback_body = dict(body)
                    fallback_body.pop("replyMessageId", None)
                    fallback_kwargs: dict[str, Any] = {"json_body": fallback_body}
                    if idempotency_key:
                        fallback_kwargs["idempotency_key"] = hashlib.sha256(
                            f"{idempotency_key}:{index + 1}:without-reply-reference".encode("utf-8", "replace")
                        ).hexdigest()[:48]
                    log.warning(
                        "Anarchy rejected a reply-linked message as invalid_content; "
                        "retrying the same content without replyMessageId."
                    )
                    fallback_result = await self.request(
                        "POST", f"/threads/{quote(room_id, safe='')}/messages",
                        **fallback_kwargs,
                    )
                    _audit_send_attempt(
                        token=getattr(self, "token", ""),
                        room_id=room_id,
                        body=fallback_body,
                        result=fallback_result,
                        attempt_number=attempt + 1,
                        chunk_index=index + 1,
                        chunk_count=len(chunks),
                        body_variant="without_reply_reference",
                    )
                    if fallback_result.get("ok"):
                        result = fallback_result
                        body = fallback_body
                        chunk_reply_id = None
                        log.info(
                            "Anarchy accepted the message after removing replyMessageId."
                        )
                    else:
                        result = fallback_result
                        body = fallback_body
                        chunk_reply_id = None
                        log.warning(
                            "Anarchy also rejected the message without replyMessageId "
                            "(HTTP %s, api_code=%s).",
                            result.get("status"),
                            result.get("error_code", "-"),
                        )

                if result.get("ok"):
                    message_id = self._extract_message_id(result.get("data"))
                    identity = getattr(self, "identity", {}) or {}
                    audit_event(
                        "chat.message.out",
                        room_id=room_id,
                        message_id=message_id,
                        actor_uid=(
                            identity.get("uid") or identity.get("userId")
                            or identity.get("botId")
                        ),
                        actor_name=(
                            identity.get("nickname") or identity.get("displayName")
                            or identity.get("name") or "Stella"
                        ),
                        reply_to_message_id=chunk_reply_id,
                        content=body.get("content", ""),
                    )
                    if message_id:
                        self._remember_sent_message(room_id, message_id)
                    archive = getattr(self, "room_archive", None)
                    enqueue_archive_event = getattr(archive, "enqueue_event", None)
                    record_archive_event = getattr(archive, "record_event", None)
                    archive_writer = enqueue_archive_event if callable(enqueue_archive_event) else record_archive_event
                    if callable(archive_writer):
                        await archive_writer(
                            room_id,
                            "chat.message.out",
                            actor_uid=(
                                str(self.identity.get("uid") or self.identity.get("botId") or "")
                                or None
                            ),
                            actor_name=str(
                                self.identity.get("nickname")
                                or self.identity.get("displayName")
                                or self.identity.get("name")
                                or "Stella"
                            ),
                            message_id=message_id,
                            reply_to_message_id=chunk_reply_id,
                            content=body.get("content", ""),
                            metadata={
                                "origin": "anarchy.send_message",
                                "buttons": body.get("buttons") or [],
                                "chunk_index": index + 1,
                                "chunk_count": len(chunks),
                            },
                        )
                    return True, message_id

                if int(result.get("status") or 0) != 429:
                    log.error(
                        "Anarchy rejected message block %s/%s (HTTP %s); "
                        "api_code=%s api_fields=%s request_id=%s rate_limit_rule=%s. "
                        "reply_ref=%s buttons=%s content_chars=%s. "
                        "Remaining blocks were not sent; non-429 POSTs are not "
                        "retried unless an idempotency key was supplied by the caller.",
                        index + 1,
                        len(chunks),
                        result.get("status"),
                        result.get("error_code", "-"),
                        ",".join(result.get("error_fields") or []) or "-",
                        result.get("request_id", "-"),
                        result.get("rate_limit_rule", "-"),
                        bool(body.get("replyMessageId")),
                        len(body.get("buttons") or []),
                        len(chunk),
                    )
                    return False, None

                if attempt + 1 >= self._message_max_attempts:
                    log.error(
                        "Anarchy rejected message block %s/%s after %s attempts "
                        "(HTTP 429); remaining blocks were not sent.",
                        index + 1,
                        len(chunks),
                        self._message_max_attempts,
                    )
                    return False, None

                fallback = 2.0 * (2 ** attempt)
                retry_delay = self._retry_after_seconds(
                    result.get("retry_after"), fallback
                )
                self._message_backoff_until = max(
                    self._message_backoff_until,
                    time.monotonic() + retry_delay,
                )
                log.warning(
                    "Anarchy message rate limit reached; retrying block %s/%s "
                    "in %.2f seconds (attempt %s/%s).",
                    index + 1,
                    len(chunks),
                    retry_delay,
                    attempt + 1,
                    self._message_max_attempts,
                )
                await asyncio.sleep(retry_delay)

            return False, None

        last_message_id: str | None = None
        async with self._message_send_lock:
            for index, chunk in enumerate(chunks):
                sent, message_id = await send_chunk(index, chunk)
                if not sent:
                    return False
                if message_id:
                    last_message_id = message_id

        if return_message_id:
            return last_message_id or False
        return True

    async def edit_message(
        self, thread_id: str, message_id: str, *, remove_buttons: bool = True
    ) -> bool:
        """Remove native buttons from one of this bot's messages."""
        room_id = str(thread_id or "").strip()
        target_id = str(message_id or "").strip()
        if not room_id or not target_id:
            return False
        result = await self.request(
            "PATCH",
            f"/threads/{quote(room_id, safe='')}/messages/{quote(target_id, safe='')}",
            json_body={"removeButtons": True} if remove_buttons else {},
        )
        return bool(result.get("ok"))
