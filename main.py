from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from collections import OrderedDict
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from stella.bot import StellaBot
from stella.boot import IMPORT_STARTED_AT
from stella.config import Settings, get_gemini_api_key
from stella.platform import AnarchyClient
from stella.storage import Store
from stella.economy_memory import QdrantEconomyMemory
from stella.metrics import render_prometheus_metrics
from stella.storage_manager import verify_sqlite_database

class _LocalTimeFormatter(logging.Formatter):
    """Format Render log timestamps in the configured local timezone."""

    def __init__(self, fmt: str, timezone_name: str) -> None:
        super().__init__(fmt)
        try:
            self._timezone = ZoneInfo(timezone_name)
        except Exception:
            self._timezone = timezone.utc

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        timestamp = datetime.fromtimestamp(record.created, self._timezone)
        rendered = timestamp.strftime(datefmt or "%Y-%m-%d %H:%M:%S")
        return f"{rendered},{int(record.msecs):03d} {timestamp.strftime('%z')}"


_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format=_LOG_FORMAT,
)
_log_timezone = os.getenv(
    "STELLA_LOG_TIMEZONE",
    os.getenv("STELLA_AUDIT_TIMEZONE", "America/Santiago"),
).strip() or "UTC"
_log_formatter = _LocalTimeFormatter(_LOG_FORMAT, _log_timezone)
for _handler in logging.getLogger().handlers:
    _handler.setFormatter(_log_formatter)
for noisy_http_logger in ("httpx", "httpcore", "uvicorn.access"):
    logging.getLogger(noisy_http_logger).setLevel(logging.WARNING)

log = logging.getLogger("stella")

settings = Settings.from_env()
store = Store(settings.database_path)
platform = AnarchyClient(settings.api_base, settings.bot_token)
bot = StellaBot(settings, store, platform)

MAX_WEBHOOK_BODY_BYTES = 1024 * 1024
SIGNATURE_TOLERANCE_SECONDS = 300
SEEN_EVENTS_LIMIT = 3000
seen_events: OrderedDict[str, float] = OrderedDict()
_active_event_tasks: set[asyncio.Task[None]] = set()
_dispatch_semaphore: asyncio.Semaphore | None = None
_room_dispatch_locks: dict[str, asyncio.Lock] = {}
_room_dispatch_lock_users: dict[str, int] = {}
WEBHOOK_DISPATCH_CONCURRENCY = 4
_WEBHOOK_MESSAGE_TYPES = frozenset({
    "message", "message.created", "message_create",
    "chat.message", "chat.message.in", "chat.message.create",
    "chat.message.created", "message.received", "chat.message.received",
})
MAX_PENDING_WEBHOOK_DISPATCHES = 1000
PROCESS_STARTED_AT = IMPORT_STARTED_AT
METRICS: dict[str, float] = {
    "webhook_events": 0,
    "webhook_dispatch_completed": 0,
    "webhook_dispatch_failures": 0,
    "text_messages_received": 0,
    "commands_received": 0,
    "ai_requests": 0,
    "messages_sent": 0,
    "api_requests": 0,
}
bot.metrics = METRICS


def log_bot_identity(identity: dict[str, Any] | None) -> None:
    """Log only the authenticated bot's public identifiers, never its token."""
    if not identity:
        log.warning("Could not resolve Stella's Anarchy identity during startup.")
        return
    bot_id = str(identity.get("botId") or identity.get("bot_id") or "").strip()
    account_uid = str(identity.get("uid") or "").strip()
    bot_name = str(identity.get("name") or identity.get("nickname") or "Stella").strip()
    bot_kind = str(identity.get("kind") or "unknown").strip()
    read_all_messages = identity.get("readAllMessages")
    if not bot_id:
        log.warning("Anarchy authenticated the token but returned no botId.")
        return
    log.info(
        "Anarchy identity verified at startup: name=%s kind=%s readAllMessages=%s botId=%s uid=%s",
        bot_name[:80],
        bot_kind,
        read_all_messages if read_all_messages is not None else "unknown",
        bot_id,
        account_uid or "unavailable",
    )


async def _memory_maintenance_loop() -> None:
    """Run retention cleanup independently of incoming chat traffic."""
    interval = max(60, min(3600, int(os.getenv("MEMORY_MAINTENANCE_INTERVAL_SECONDS", "900"))))
    while True:
        try:
            await bot.cleanup_memory()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Automatic memory maintenance failed (%s).", type(exc).__name__)
        await asyncio.sleep(interval)


async def _economy_restore_loop(economy_memory: QdrantEconomyMemory) -> None:
    """Retry the durable economy restore without taking the chat service offline."""
    while not economy_memory.ready:
        await asyncio.sleep(60)
        try:
            result = await asyncio.to_thread(economy_memory.restore_or_bootstrap, store)
            log.info("Permanent economy storage recovered: mode=%s", result.get("mode", "unknown"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning(
                "Economy storage remains unavailable; chat service stays online (%s).",
                type(exc).__name__,
            )


def _webhook_shutdown_drain_timeout_seconds() -> float:
    """Return a safe, bounded grace period for accepted webhook work."""
    try:
        configured = float(os.getenv("WEBHOOK_SHUTDOWN_DRAIN_SECONDS", "8"))
    except (TypeError, ValueError, OverflowError):
        configured = 8.0
    if configured != configured or configured in (float("inf"), float("-inf")):
        configured = 8.0
    return max(0.0, min(20.0, configured))


async def _drain_pending_webhook_dispatches(
    timeout_seconds: float | None = None,
) -> None:
    """Let acknowledged webhook events finish before cancelling work at shutdown."""
    pending = {
        task for task in _active_event_tasks
        if not task.done()
    }
    if not pending:
        return

    timeout = (
        _webhook_shutdown_drain_timeout_seconds()
        if timeout_seconds is None
        else max(0.0, min(20.0, float(timeout_seconds)))
    )
    completed, unfinished = await asyncio.wait(pending, timeout=timeout)
    for task in completed:
        _active_event_tasks.discard(task)

    if completed:
        log.info(
            "Graceful shutdown completed %s accepted webhook dispatch(es).",
            len(completed),
        )
    if unfinished:
        log.warning(
            "Graceful shutdown grace period expired; cancelling %s webhook dispatch(es) after %.1f seconds.",
            len(unfinished),
            timeout,
        )
        for task in unfinished:
            task.cancel()
        await asyncio.gather(*unfinished, return_exceptions=True)
        for task in unfinished:
            _active_event_tasks.discard(task)


@asynccontextmanager
async def lifespan(_: FastAPI):
    store.initialize()
    store.cleanup_expired()
    economy_memory = QdrantEconomyMemory()
    # Attach the store before connecting so economy writes fail closed while the
    # remote ledger is unavailable instead of silently committing unreplicated balances.
    store.economy_memory = economy_memory
    try:
        result = await asyncio.to_thread(economy_memory.restore_or_bootstrap, store)
        log.info(
            "Permanent economy storage ready: mode=%s status=%s",
            result.get("mode", "unknown"),
            economy_memory.status,
        )
    except Exception as exc:
        # Qdrant is not a prerequisite for receiving messages, commands or AI replies.
        # Economy mutations remain protected by Store._persist_economy until restore succeeds.
        log.error(
            "Economy storage unavailable at startup; Stella will continue in degraded mode (%s).",
            type(exc).__name__,
        )

    maintenance_task = asyncio.create_task(
        _memory_maintenance_loop(),
        name="stella-memory-maintenance",
    )
    economy_recovery_task = asyncio.create_task(
        _economy_restore_loop(economy_memory),
        name="stella-economy-recovery",
    )
    archive = getattr(bot, "room_archive", None)
    start_archive_worker = getattr(archive, "start_worker", None)
    if callable(start_archive_worker):
        start_archive_worker()
    try:
        # Resolve the bot ID before it joins any room; no chat command is required.
        identity = await platform.get_bot_identity()
        log_bot_identity(identity)
        yield
    finally:
        maintenance_task.cancel()
        economy_recovery_task.cancel()
        try:
            await asyncio.gather(
                maintenance_task,
                economy_recovery_task,
                return_exceptions=True,
            )
            # Do not discard events that already received a 2xx webhook ACK.
            # Give in-flight work a short bounded grace period before forced cancellation.
            await _drain_pending_webhook_dispatches()
        finally:
            await bot.close()
            economy_memory.close()


docs_enabled = os.getenv("API_DOCS_ENABLED", "").strip().casefold() in {"1", "true", "yes", "on"}
# FastAPI 0.165.x still calls the legacy OpenTelemetry logger API with
# positional provider arguments. OpenTelemetry API 1.46 made these keyword-only,
# which raises TypeError inside fastapi/telemetry/_asgi.py on every request.
# Keep FastAPI's optional OTel log export disabled; Stella's application logs and
# Uvicorn's exception logging remain active. Tracing and metrics stay enabled.
app = FastAPI(
    title="Stella · Anarchy Community Bot",
    lifespan=lifespan,
    docs_url="/docs" if docs_enabled else None,
    redoc_url="/redoc" if docs_enabled else None,
    openapi_url="/openapi.json" if docs_enabled else None,
    telemetry={"logs": False},
)


def verify_signature(raw: bytes, timestamp: str, signature: str, secret: str) -> bool:
    if not raw or not timestamp or not signature or not secret:
        return False
    if not timestamp.isascii() or not timestamp.isdigit():
        return False
    try:
        stamp = int(timestamp)
    except (TypeError, ValueError, OverflowError):
        return False
    if abs(time.time() - stamp) > SIGNATURE_TOLERANCE_SECONDS:
        return False
    supplied = signature.strip()
    if not supplied.startswith("v1="):
        return False
    supplied = supplied[3:]
    if not re.fullmatch(r"[0-9a-fA-F]{64}", supplied):
        return False
    expected = hmac.new(
        secret.encode("utf-8"),
        timestamp.encode("ascii") + b"." + raw,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, supplied.lower())


def _event_key(event: dict[str, Any], raw: bytes) -> str:
    value = event.get("eventId") or event.get("id")
    return str(value).strip() if value else hashlib.sha256(raw).hexdigest()


def _prune_seen_events(now: float) -> None:
    while seen_events and now - next(iter(seen_events.values())) > 900:
        seen_events.popitem(last=False)


def _webhook_room_id(event: dict[str, Any]) -> str:
    """Extract the room key before dispatch so messages from one room stay ordered."""
    for container in bot._event_payload_containers(event):
        value = (
            container.get("threadId") or container.get("thread_id")
            or container.get("roomId") or container.get("room_id")
        )
        if value is not None and str(value).strip():
            return str(value).strip()[:160]
    return ""


async def _dispatch_verified_event(event: dict[str, Any], event_key: str) -> None:
    """Process verified webhooks in arrival order within each room."""
    global _dispatch_semaphore
    if _dispatch_semaphore is None:
        _dispatch_semaphore = asyncio.Semaphore(WEBHOOK_DISPATCH_CONCURRENCY)
    room_id = _webhook_room_id(event)
    # Lock acquisition is FIFO. The lock is acquired before the global
    # semaphore, preserving same-room arrival order without serializing other rooms.
    lock_key = room_id or f"unknown-room:{event_key}"
    room_lock = _room_dispatch_locks.setdefault(lock_key, asyncio.Lock())
    _room_dispatch_lock_users[lock_key] = _room_dispatch_lock_users.get(lock_key, 0) + 1
    try:
        try:
            async with room_lock:
                async with _dispatch_semaphore:
                    await bot.handle_event(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            METRICS["webhook_dispatch_failures"] += 1
            log.exception(
                "Background event processing failed after webhook acknowledgement; event id=%s",
                event_key[:80],
            )
        else:
            METRICS["webhook_dispatch_completed"] += 1
    finally:
        remaining = _room_dispatch_lock_users.get(lock_key, 1) - 1
        if remaining <= 0:
            _room_dispatch_lock_users.pop(lock_key, None)
            _room_dispatch_locks.pop(lock_key, None)
        else:
            _room_dispatch_lock_users[lock_key] = remaining


async def receive_webhook(request: Request) -> dict[str, bool]:
    if not settings.webhook_secret:
        raise HTTPException(status_code=503, detail="Webhook secret is not configured.")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_WEBHOOK_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Webhook payload too large.")
        chunks.append(chunk)
    raw = b"".join(chunks)
    timestamp = request.headers.get("X-Anarchy-Bot-Timestamp", "")
    signature = request.headers.get("X-Anarchy-Bot-Signature", "")
    if not verify_signature(raw, timestamp, signature, settings.webhook_secret):
        raise HTTPException(status_code=401, detail="Invalid webhook signature.")
    try:
        event = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")
    if not isinstance(event, dict):
        raise HTTPException(status_code=400, detail="Webhook payload must be an object.")

    key = _event_key(event, raw)
    now = time.monotonic()
    _prune_seen_events(now)
    if key in seen_events:
        return {"ok": True, "duplicate": True}

    # Persist the exact author mapping before acknowledging the webhook. The
    # reply resolver must not wait for background command/Qdrant processing.
    try:
        bot.capture_reply_author(event)
    except Exception:
        log.exception(
            "Could not capture the verified message author before webhook acknowledgement; event id=%s",
            key[:80],
        )

    if len(_active_event_tasks) >= MAX_PENDING_WEBHOOK_DISPATCHES:
        raise HTTPException(status_code=503, detail="Webhook processing queue is full.")

    METRICS["webhook_events"] += 1
    event_type = str(event.get("type") or "").casefold()
    message = event.get("message")
    message = message if isinstance(message, dict) else {}
    command = event.get("command")
    if event_type in _WEBHOOK_MESSAGE_TYPES:
        METRICS["text_messages_received"] += 1
        content = str(message.get("content") or message.get("text") or "")
        prefixes = tuple(dict.fromkeys((settings.command_prefix, "!", "-", "/")))
        detected_prefix = next(
            (prefix for prefix in prefixes if prefix and content.startswith(prefix)),
            None,
        )
        command_name = str(command.get("name") or "").strip().casefold() if isinstance(command, dict) else ""
        if detected_prefix:
            METRICS["commands_received"] += 1
            command_name = content.split(maxsplit=1)[0][len(detected_prefix):].casefold()
        elif command_name:
            METRICS["commands_received"] += 1
        if command_name in {"ia", "asistente"}:
            METRICS["ai_requests"] += 1

    # eventId in the signed request body is the deduplication source.
    seen_events[key] = now
    while len(seen_events) > SEEN_EVENTS_LIMIT:
        seen_events.popitem(last=False)
    try:
        task = asyncio.create_task(
            _dispatch_verified_event(event, key),
            name=f"anarchy-event-{key[:16]}",
        )
    except Exception:
        seen_events.pop(key, None)
        raise
    _active_event_tasks.add(task)
    task.add_done_callback(_active_event_tasks.discard)
    # Anarchy requires a 2xx acknowledgement in under five seconds.
    return {"ok": True}


@app.get("/")
async def root() -> dict[str, str]:
    return {"name": "Stella", "status": "online"}


@app.head("/")
async def root_head() -> Response:
    """Allow HTTP monitors configured to use HEAD instead of GET."""
    return Response(status_code=200)


@app.head("/health")
async def health_head() -> Response:
    """HEAD-compatible liveness endpoint for HTTP monitoring services."""
    response = await health()
    return Response(status_code=response.status_code)


@app.get("/health")
async def health() -> JSONResponse:
    """Liveness and privacy-safe component diagnostics for Render and operators."""
    database = verify_sqlite_database(settings.database_path)
    database_ok = bool(database.get("ok"))
    economy_memory = getattr(store, "economy_memory", None)
    economy_ok = bool(economy_memory is not None and getattr(economy_memory, "ready", False))
    # Liveness must reflect the chat process and local database, not optional Qdrant.
    # Qdrant degradation is reported separately and must not trigger Render restarts.
    service_ok = database_ok
    service_status = "healthy" if economy_ok else "degraded"
    vector_memory = getattr(bot, "vector_memory", None)
    vector_status = (
        str(getattr(vector_memory, "status", "no inicializada"))
        if vector_memory is not None else "no inicializada"
    )
    room_archive = getattr(bot, "room_archive", None)
    room_archive_status = (
        str(getattr(room_archive, "status", "no inicializado"))
        if room_archive is not None else "no inicializado"
    )
    vector_diagnostics = (
        getattr(vector_memory, "diagnostics", {})
        if vector_memory is not None else {}
    )
    voice = getattr(bot, "voice", None)
    voice_diagnostics: dict[str, Any] = {}
    try:
        value = getattr(voice, "diagnostics", {}) if voice is not None else {}
        voice_diagnostics = value if isinstance(value, dict) else {}
    except Exception as exc:
        log.warning("Voice diagnostics failed (%s).", type(exc).__name__)
        voice_diagnostics = {"status": "diagnostics_unavailable"}
    ai_configured = bool(
        (
            os.getenv("CLOUDFLARE_AI_GATEWAY_TOKEN", "").strip()
            and (
                os.getenv("CLOUDFLARE_AI_GATEWAY_URL")
                or "https://anarchy-worker.jeanblanco774.workers.dev/internal/infer"
            ).strip()
        )
        or get_gemini_api_key()
        or os.getenv("GROQ_API_KEY", "").strip()
        or os.getenv("ZAI_API_KEY", "").strip()
    )
    ai_core = getattr(bot, "ai_core", None)
    ai_diagnostics = {}
    diagnostics_func = getattr(ai_core, "provider_diagnostics", None)
    if callable(diagnostics_func):
        try:
            ai_diagnostics = diagnostics_func()
        except Exception as exc:
            log.warning("AI provider diagnostics failed (%s).", type(exc).__name__)
            ai_diagnostics = {"status": "diagnostics_unavailable"}
    payload = {
        "ok": service_ok,
        "status": service_status if service_ok else "unhealthy",
        "bot": "Stella",
        "version": settings.version,
        "uptime_seconds": max(0, int(time.monotonic() - PROCESS_STARTED_AT)),
        "checks": {
            "database": str(database.get("integrity", "unknown")),
            "anarchy_token_configured": bool(settings.bot_token),
            "webhook_secret_configured": bool(settings.webhook_secret),
            "webhook_dispatch": {
                "active": sum(1 for task in _active_event_tasks if not task.done()),
                "max_pending": MAX_PENDING_WEBHOOK_DISPATCHES,
                "concurrency": WEBHOOK_DISPATCH_CONCURRENCY,
            },
            "ai_provider_configured": ai_configured,
            "ai_providers": ai_diagnostics,
            "vector_memory": vector_status,
            "vector_memory_diagnostics": vector_diagnostics,
            "economy_storage": getattr(economy_memory, "status", "not restored"),
            "economy_storage_ready": economy_ok,
            "economy_storage_diagnostics": getattr(economy_memory, "diagnostics", {}),
            "room_archive": room_archive_status,
            "room_archive_diagnostics": (
                getattr(room_archive, "diagnostics", {})
                if room_archive is not None else {}
            ),
            "voice": voice_diagnostics,
        },
    }
    # Render and other HTTP monitors must receive a failing status when the
    # database is unhealthy; a JSON field alone is not enough for health checks.
    return JSONResponse(status_code=200 if service_ok else 503, content=payload)


@app.get("/ready")
async def readiness():
    """Readiness check: required Anarchy credentials and SQLite must be available."""
    database = verify_sqlite_database(settings.database_path)
    missing: list[str] = []
    if not settings.bot_token:
        missing.append("ANARCHY_BOT_TOKEN")
    if not settings.webhook_secret:
        missing.append("ANARCHY_WEBHOOK_SECRET")
    if not database.get("ok"):
        missing.append("database")
    # Qdrant backs durable economy data but is not required for chat readiness.
    # Economy commands fail closed until its exact ledger has been restored.
    ready = not missing
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"ready": ready, "missing": missing},
    )


@app.get("/metrics")
async def metrics_endpoint(request: Request):
    expected = os.getenv("PROMETHEUS_METRICS_TOKEN", "").strip()
    if expected:
        supplied = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(expected, supplied):
            raise HTTPException(status_code=401, detail="Unauthorized")
    ai_core = getattr(bot, "ai_core", None)
    provider_usage = []
    metric_values = dict(METRICS)
    metric_values["webhook_dispatch_active"] = sum(
        1 for task in _active_event_tasks if not task.done()
    )
    metric_values["webhook_dispatch_capacity"] = MAX_PENDING_WEBHOOK_DISPATCHES
    if ai_core is not None:
        core_metrics = getattr(ai_core, "metrics", {})
        if isinstance(core_metrics, dict):
            metric_values.update(core_metrics)
        try:
            provider_usage = ai_core.provider_usage_snapshot()
        except Exception as exc:
            log.warning("AI provider usage metrics failed (%s).", type(exc).__name__)
    body, content_type = render_prometheus_metrics(
        metric_values,
        uptime_seconds=time.monotonic() - PROCESS_STARTED_AT,
        provider_usage=provider_usage,
    )
    return Response(content=body, media_type=content_type)


@app.post("/webhook")
async def webhook(request: Request) -> dict[str, bool]:
    return await receive_webhook(request)


@app.post("/")
async def webhook_root(request: Request) -> dict[str, bool]:
    return await receive_webhook(request)
