from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path

import pytest

from main import verify_signature
from stella.config import Settings, _uid_set
from stella.storage import Store


def test_signature_verification_accepts_valid_payload():
    secret = "test-secret"
    raw = b'{"eventId":"evt-1"}'
    stamp = str(int(time.time()))
    digest = hmac.new(secret.encode(), stamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
    assert verify_signature(raw, stamp, f"v1={digest}", secret)


def test_signature_verification_rejects_tampering_and_old_timestamp():
    secret = "test-secret"
    raw = b'{"eventId":"evt-1"}'
    stamp = str(int(time.time()) - 600)
    digest = hmac.new(secret.encode(), stamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
    assert not verify_signature(raw + b" ", stamp, digest, secret)
    assert not verify_signature(raw, stamp, digest, secret)


def test_uid_parser_is_exact_and_deduplicated():
    assert _uid_set("one, two;three\none") == frozenset({"one", "two", "three"})


def test_warning_records_expire_after_ninety_days(tmp_path: Path):
    store = Store(tmp_path / "stella.sqlite3")
    store.initialize()
    old = time.time() - 91 * 86400
    with store._session(store.connect()) as db:
        db.execute(
            """INSERT INTO moderation_warnings
               (room_id,target_uid,target_name,moderator_uid,moderator_name,reason,created_at)
               VALUES('room','u1','User','admin','Admin','old',?)""",
            (old,),
        )
    assert store.cleanup_expired()["warnings"] == 1
    assert store.warnings("room") == []


def test_room_settings_are_isolated(tmp_path: Path):
    store = Store(tmp_path / "stella.sqlite3")
    store.initialize()
    store.set_setting("room-a", "antispam_enabled", "0")
    assert store.get_setting("room-a", "antispam_enabled", "1") == "0"
    assert store.get_setting("room-b", "antispam_enabled", "1") == "1"


def test_local_message_author_index_is_exact_room_scoped_and_expires(tmp_path: Path):
    store = Store(tmp_path / "stella.sqlite3")
    store.initialize()

    assert store.remember_message_author(
        "room-a", "message-1", "author-uid", "Persona", now=100.0
    )
    # A duplicate webhook must not overwrite the first verified author.
    assert not store.remember_message_author(
        "room-a", "message-1", "different-uid", "Impostor", now=101.0
    )
    assert store.remember_message_author(
        "room-b", "message-1", "other-room-uid", "Otra persona", now=100.0
    )

    assert store.find_message_author("room-a", ["message-1"], now=102.0) == {
        "uid": "author-uid",
        "name": "Persona",
    }
    assert store.find_message_author("room-b", ["message-1"], now=102.0) == {
        "uid": "other-room-uid",
        "name": "Otra persona",
    }
    assert store.find_message_author("room-c", ["message-1"], now=102.0) is None

    expired = store.cleanup_expired(now=100.0 + 31 * 86400)
    assert expired["message_authors_expired"] == 2
    assert store.find_message_author(
        "room-a", ["message-1"], now=100.0 + 31 * 86400
    ) is None


def test_poll_vote_changes_and_closes(tmp_path: Path):
    store = Store(tmp_path / "stella.sqlite3")
    store.initialize()
    poll_id = store.create_poll("room", "creator", "Favourite?", ["A", "B"])
    assert store.vote_poll("room", poll_id, "voter", 0) == "ok"
    assert store.vote_poll("room", poll_id, "voter", 1) == "ok"
    poll = store.get_poll("room", poll_id)
    assert poll["results"] == {1: 1}
    assert store.close_poll("room", poll_id, "creator") == "ok"
    assert store.vote_poll("room", poll_id, "voter-2", 0) == "closed"


def test_event_rsvp_and_creator_controls(tmp_path: Path):
    store = Store(tmp_path / "stella.sqlite3")
    store.initialize()
    event_id = store.create_event("room", "owner", "Meeting", time.time() + 3600)
    assert store.rsvp_event("room", event_id, "guest", "Guest") == "ok"
    assert store.close_event("room", event_id, "other") == "denied"
    assert store.close_event("room", event_id, "owner") == "ok"


def test_activity_is_aggregated_per_day_and_room(tmp_path: Path):
    store = Store(tmp_path / "stella.sqlite3")
    store.initialize()
    store.record_activity("room-a", "uid-1")
    store.record_activity("room-a", "uid-1")
    store.record_activity("room-b", "uid-1")
    assert store.activity_summary("room-a")[0]["total_messages"] == 2
    assert store.activity_summary("room-b")[0]["total_messages"] == 1



def test_log_bot_identity_reports_bot_id_and_uid(caplog):
    import logging

    from main import log_bot_identity

    with caplog.at_level(logging.INFO, logger="stella"):
        log_bot_identity({
            "name": "Stella",
            "botId": "bot-id-test",
            "uid": "account-uid-test",
        })

    assert "botId=bot-id-test" in caplog.text
    assert "uid=account-uid-test" in caplog.text
    assert "token" not in caplog.text.casefold()


def test_log_bot_identity_warns_when_bot_id_is_missing(caplog):
    import logging

    from main import log_bot_identity

    with caplog.at_level(logging.WARNING, logger="stella"):
        log_bot_identity({"uid": "account-uid-test"})

    assert "returned no botId" in caplog.text



def test_webhook_acknowledges_and_dispatches_verified_event_in_background(monkeypatch):
    import asyncio
    import main

    async def scenario():
        raw = json.dumps({
            "eventId": "background-dispatch-test",
            "type": "message",
            "threadId": "room-1",
            "message": {"messageId": "90210", "content": "!ping"},
        }).encode()
        stamp = str(int(time.time()))
        digest = hmac.new(
            b"test-secret", stamp.encode("ascii") + b"." + raw, hashlib.sha256
        ).hexdigest()

        class Request:
            headers = {
                "X-Anarchy-Bot-Timestamp": stamp,
                "X-Anarchy-Bot-Signature": f"v1={digest}",
                "X-Anarchy-Bot-Event-Id": "untrusted-header-id",
                "X-Anarchy-Bot-Attempt": "1",
            }
            async def stream(self):
                yield raw

        monkeypatch.setattr(main.settings, "webhook_secret", "test-secret", raising=False)
        calls = []
        capture_calls = []
        async def handle(event):
            calls.append(event)
        def capture(event):
            capture_calls.append(event)
            return True
        monkeypatch.setattr(main.bot, "handle_event", handle)
        monkeypatch.setattr(main.bot, "capture_reply_author", capture)

        key = main._event_key(json.loads(raw), raw)
        main.seen_events.pop(key, None)
        result = await main.receive_webhook(Request())
        assert result == {"ok": True}
        assert key in main.seen_events
        assert len(capture_calls) == 1
        assert capture_calls[0]["eventId"] == "background-dispatch-test"
        assert calls == []

        await asyncio.gather(*list(main._active_event_tasks))
        assert len(calls) == 1
        assert calls[0]["eventId"] == "background-dispatch-test"

        duplicate = await main.receive_webhook(Request())
        assert duplicate == {"ok": True, "duplicate": True}
        assert len(calls) == 1

    asyncio.run(scenario())


def test_webhook_background_dispatch_failure_is_logged_and_not_replayed(monkeypatch, caplog):
    import asyncio
    import logging
    import main

    async def scenario():
        raw = json.dumps({
            "eventId": "background-dispatch-failure-test",
            "type": "future.event",
        }).encode()
        stamp = str(int(time.time()))
        digest = hmac.new(
            b"test-secret", stamp.encode("ascii") + b"." + raw, hashlib.sha256
        ).hexdigest()

        class Request:
            headers = {
                "X-Anarchy-Bot-Timestamp": stamp,
                "X-Anarchy-Bot-Signature": f"v1={digest}",
            }

            async def stream(self):
                yield raw

        monkeypatch.setattr(main.settings, "webhook_secret", "test-secret", raising=False)
        calls = 0

        async def fail(event):
            nonlocal calls
            calls += 1
            raise RuntimeError("expected background failure")

        monkeypatch.setattr(main.bot, "handle_event", fail)
        key = main._event_key(json.loads(raw), raw)
        main.seen_events.pop(key, None)
        before = main.METRICS["webhook_dispatch_failures"]

        assert await main.receive_webhook(Request()) == {"ok": True}
        await asyncio.gather(*list(main._active_event_tasks))
        assert calls == 1
        assert key in main.seen_events
        assert main.METRICS["webhook_dispatch_failures"] == before + 1
        assert await main.receive_webhook(Request()) == {"ok": True, "duplicate": True}
        assert calls == 1

    with caplog.at_level(logging.ERROR, logger="stella"):
        asyncio.run(scenario())
    assert "Background event processing failed" in caplog.text


def test_webhook_duplicate_delivery_is_processed_once_after_acknowledgement(monkeypatch):
    import asyncio
    import main

    async def scenario():
        raw = json.dumps({
            "eventId": "duplicate-after-ack",
            "type": "future.event",
        }).encode()
        stamp = str(int(time.time()))
        digest = hmac.new(
            b"test-secret", stamp.encode("ascii") + b"." + raw, hashlib.sha256
        ).hexdigest()

        class Request:
            headers = {
                "X-Anarchy-Bot-Timestamp": stamp,
                "X-Anarchy-Bot-Signature": f"v1={digest}",
            }

            async def stream(self):
                yield raw

        monkeypatch.setattr(main.settings, "webhook_secret", "test-secret", raising=False)
        calls = 0

        async def handle(event):
            nonlocal calls
            calls += 1

        monkeypatch.setattr(main.bot, "handle_event", handle)
        key = main._event_key(json.loads(raw), raw)
        main.seen_events.pop(key, None)

        assert await main.receive_webhook(Request()) == {"ok": True}
        assert await main.receive_webhook(Request()) == {"ok": True, "duplicate": True}
        await asyncio.gather(*list(main._active_event_tasks))
        assert calls == 1

    asyncio.run(scenario())


def test_shutdown_drains_accepted_webhook_dispatches_before_cancelling(monkeypatch):
    import asyncio
    import main

    async def scenario():
        active = set()
        monkeypatch.setattr(main, "_active_event_tasks", active)
        completed = []

        async def dispatch():
            await asyncio.sleep(0.01)
            completed.append("done")

        task = asyncio.create_task(dispatch())
        active.add(task)
        await main._drain_pending_webhook_dispatches(timeout_seconds=0.2)

        assert completed == ["done"]
        assert task.done()
        assert not task.cancelled()
        assert active == set()

    asyncio.run(scenario())


def test_shutdown_cancels_only_webhook_dispatches_that_exceed_the_grace_period(monkeypatch):
    import asyncio
    import main

    async def scenario():
        active = set()
        monkeypatch.setattr(main, "_active_event_tasks", active)
        never = asyncio.Event()

        async def dispatch():
            await never.wait()

        task = asyncio.create_task(dispatch())
        active.add(task)
        await main._drain_pending_webhook_dispatches(timeout_seconds=0.01)

        assert task.done()
        assert task.cancelled()
        assert active == set()

    asyncio.run(scenario())


def test_webhook_shutdown_drain_timeout_is_bounded(monkeypatch):
    import main

    monkeypatch.setenv("WEBHOOK_SHUTDOWN_DRAIN_SECONDS", "99")
    assert main._webhook_shutdown_drain_timeout_seconds() == 20.0
    monkeypatch.setenv("WEBHOOK_SHUTDOWN_DRAIN_SECONDS", "-5")
    assert main._webhook_shutdown_drain_timeout_seconds() == 0.0
    monkeypatch.setenv("WEBHOOK_SHUTDOWN_DRAIN_SECONDS", "not-a-number")
    assert main._webhook_shutdown_drain_timeout_seconds() == 8.0


def test_webhook_dispatch_preserves_order_within_each_room(monkeypatch):
    import asyncio
    import main

    async def scenario():
        main._room_dispatch_locks.clear()
        main._room_dispatch_lock_users.clear()
        main._dispatch_semaphore = asyncio.Semaphore(4)
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        order = []

        async def handle(event):
            label = event["label"]
            order.append(f"{label}:start")
            if label == "original":
                first_started.set()
                await release_first.wait()
            order.append(f"{label}:finish")

        monkeypatch.setattr(main.bot, "handle_event", handle)

        first = asyncio.create_task(main._dispatch_verified_event(
            {"type": "message", "threadId": "room-191", "label": "original"},
            "event-original",
        ))
        await first_started.wait()

        second = asyncio.create_task(main._dispatch_verified_event(
            {"type": "message", "threadId": "room-191", "label": "reply-command"},
            "event-command",
        ))
        await asyncio.sleep(0)
        assert order == ["original:start"]

        release_first.set()
        await asyncio.gather(first, second)
        assert order == [
            "original:start",
            "original:finish",
            "reply-command:start",
            "reply-command:finish",
        ]
        assert "room-191" not in main._room_dispatch_locks
        assert "room-191" not in main._room_dispatch_lock_users

        main._room_dispatch_locks.clear()
        main._room_dispatch_lock_users.clear()
        main._dispatch_semaphore = None

    asyncio.run(scenario())
