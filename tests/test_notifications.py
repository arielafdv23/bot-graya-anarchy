from __future__ import annotations

import asyncio
import time

from stella.bot import StellaBot
from stella.storage import Store


def test_notification_inbox_is_private_to_user_and_room(tmp_path):
    store = Store(tmp_path / "stella.sqlite3")
    store.initialize()
    assert store.create_notification("room-a", "u1", "payment", "Transferencia", "Recibiste 50 puntos", dedupe_key="p1")
    assert not store.create_notification("room-a", "u1", "payment", "Duplicado", "No debe duplicarse", dedupe_key="p1")
    assert store.list_notifications("room-a", "u1")[0]["body"] == "Recibiste 50 puntos"
    assert store.list_notifications("room-a", "u2") == []
    assert store.list_notifications("room-b", "u1") == []


def test_marking_notifications_read_only_affects_own_room_and_user(tmp_path):
    store = Store(tmp_path / "stella.sqlite3")
    store.initialize()
    store.create_notification("room", "u1", "a", "Uno", "Aviso uno", dedupe_key="one")
    store.create_notification("room", "u1", "b", "Dos", "Aviso dos", dedupe_key="two")
    store.create_notification("room", "u2", "a", "Otro", "Aviso de otra persona", dedupe_key="other")
    rows = store.list_notifications("room", "u1")
    assert store.mark_notifications_read("room", "u1", [rows[0]["id"]]) == 1
    assert len(store.list_notifications("room", "u1")) == 1
    assert len(store.list_notifications("room", "u2")) == 1


def test_event_rsvp_notifies_creator_only_on_first_attendance(tmp_path):
    store = Store(tmp_path / "stella.sqlite3")
    store.initialize()
    event_id = store.create_event("room", "creator", "Reunión", time.time() + 3600)
    assert store.rsvp_event("room", event_id, "guest", "Invitado") == "ok"
    assert store.rsvp_event("room", event_id, "guest", "Invitado") == "ok"
    alerts = store.list_notifications("room", "creator")
    assert len(alerts) == 1
    assert "Invitado" in alerts[0]["body"]
    assert store.list_notifications("room", "guest") == []


def test_notification_handler_lists_marks_and_clears_only_callers_items():
    class FakeStore:
        def __init__(self):
            self.rows = [{"id": 7, "kind": "payment", "title": "Transferencia", "body": "Recibiste 10 puntos", "created_at": time.time(), "read_at": None}]
            self.marked = None
            self.cleared = None
        def list_notifications(self, room, uid, *, unread_only=True, limit=10):
            assert (room, uid, unread_only, limit) == ("room", "user", True, 10)
            return self.rows
        def mark_notifications_read(self, room, uid, ids):
            self.marked = (room, uid, ids)
            return 1
        def clear_notifications(self, room, uid):
            self.cleared = (room, uid)
            return 1

    bot = object.__new__(StellaBot)
    bot.store = FakeStore()
    bot.settings = type("Settings", (), {"command_prefix": "!"})()
    replies = []
    async def reply(room, text, message):
        replies.append(text)
    bot._reply = reply

    asyncio.run(bot._notifications("room", "user", "Persona", "", {}))
    assert "TU BANDEJA" in replies[-1]
    assert "\\nRecibiste" not in replies[-1]
    assert "\nRecibiste 10 puntos" in replies[-1]
    asyncio.run(bot._notifications("room", "user", "Persona", "marcar 7", {}))
    assert bot.store.marked == ("room", "user", [7])
    asyncio.run(bot._notifications("room", "user", "Persona", "borrar", {}))
    assert bot.store.cleared == ("room", "user")


def test_notifications_expire_after_thirty_days(tmp_path):
    store = Store(tmp_path / "stella.sqlite3")
    store.initialize()
    store.create_notification("room", "user", "payment", "Old", "Expired", dedupe_key="old", now=100)
    store.create_notification("room", "user", "payment", "New", "Kept", dedupe_key="new", now=40 * 86400)
    result = store.cleanup_expired(now=70 * 86400)
    assert result["notifications_expired"] == 1
    rows = store.list_notifications("room", "user")
    assert [row["title"] for row in rows] == ["New"]


def test_successful_payment_creates_recipient_notification():
    class PaymentStore:
        def __init__(self):
            self.notification = None
        def transfer_points(self, sender, target, amount, *, operation_id=None):
            return "ok"
        def points_balance(self, uid):
            return 75
        def create_notification(self, room, uid, kind, title, body, *, dedupe_key=None):
            self.notification = (room, uid, kind, title, body, dedupe_key)
            return True

    bot = object.__new__(StellaBot)
    bot.store = PaymentStore()
    bot.settings = type("Settings", (), {"command_prefix": "!"})()
    replies = []
    async def reply(room, text, message):
        replies.append(text)
    bot._reply = reply
    bot._mentioned_user = lambda message: ("recipient", "Destino")
    asyncio.run(bot._pay("room", "sender", "Emisor", "25", {"_stella_event_id": "payment-event"}))
    assert bot.store.notification[:5] == (
        "room", "recipient", "payment", "Recibiste una transferencia",
        "Emisor te transfirió 25 puntos.",
    )
    assert bot.store.notification[5] == "payment:payment-event"
