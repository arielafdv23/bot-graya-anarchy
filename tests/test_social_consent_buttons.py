from __future__ import annotations

import asyncio
from types import SimpleNamespace

from stella.bot import (
    CONSENT_REQUIRED_SOCIAL_ACTIONS,
    SOCIAL_ACTION_COMMANDS,
    SOCIAL_COUNTER_ACTIONS,
    SOCIAL_INTERACTION_TTL_SECONDS,
    StellaBot,
)


class FakePlatform:
    def __init__(self):
        self.sent = []
        self.edited = []

    async def send_message(self, room_id, content, **kwargs):
        self.sent.append((room_id, content, kwargs))
        if kwargs.get("return_message_id"):
            return "prompt-1"
        return True

    async def edit_message(self, room_id, message_id, *, remove_buttons=True):
        self.edited.append((room_id, message_id, remove_buttons))
        return True


class FakeStore:
    def __init__(self):
        self.affinity = []

    def add_affinity(self, sender_uid, target_uid, amount):
        self.affinity.append((sender_uid, target_uid, amount))


def make_bot():
    bot = object.__new__(StellaBot)
    bot.settings = SimpleNamespace(command_prefix="!", sinner_uid="sinner-uid")
    bot.platform = FakePlatform()
    bot.store = FakeStore()
    bot._social_interactions = {}
    bot._social_counter_interactions = {}
    bot._mentioned_user = lambda _message: ("target-uid", "Destino")
    return bot


def test_consent_catalogue_is_limited_to_intimate_interactions():
    assert CONSENT_REQUIRED_SOCIAL_ACTIONS == {"beso", "abrazo"}
    assert "morder" not in CONSENT_REQUIRED_SOCIAL_ACTIONS
    assert "saludar" not in CONSENT_REQUIRED_SOCIAL_ACTIONS
    assert "patada" not in CONSENT_REQUIRED_SOCIAL_ACTIONS
    assert SOCIAL_ACTION_COMMANDS["besar"] == "beso"
    assert SOCIAL_ACTION_COMMANDS["lamer"] == "lamer"
    assert SOCIAL_ACTION_COMMANDS["nalguear"] == "nalgada"
    assert "lamer" not in CONSENT_REQUIRED_SOCIAL_ACTIONS
    assert "nalgada" not in CONSENT_REQUIRED_SOCIAL_ACTIONS
    assert "nalgada" in SOCIAL_COUNTER_ACTIONS


def test_social_action_posts_buttons_and_binds_only_the_real_recipient():
    bot = make_bot()
    message = {
        "_stella_social_action": "beso",
        "messageId": "source-message",
    }

    asyncio.run(bot._social_action("room-1", "sender-uid", "Sinner", "@Destino", message))

    assert len(bot.platform.sent) == 1
    room_id, content, kwargs = bot.platform.sent[0]
    assert room_id == "room-1"
    assert "Sinner" in content
    assert kwargs["reply_id"] == "source-message"
    assert kwargs["buttons"] == [
        {"id": "social_accept", "label": "ACEPTAR"},
        {"id": "social_reject", "label": "RECHAZAR"},
    ]
    session = bot._social_interactions[("room-1", "prompt-1")]
    assert session["target_uid"] == "target-uid"
    assert session["sender_uid"] == "sender-uid"
    assert session["action"] == "beso"
    assert abs((session["expires_at"] - session["created_at"]) - SOCIAL_INTERACTION_TTL_SECONDS) < 1e-6


def test_consent_button_from_another_member_is_ignored():
    bot = make_bot()
    bot._social_interactions[("room-1", "prompt-1")] = {
        "target_uid": "target-uid",
        "sender_uid": "sender-uid",
        "sender_name": "Sinner",
        "target_name": "Destino",
        "response": "Sinner besa a Destino.",
        "created_at": 1,
        "expires_at": 10**12,
    }

    handled = asyncio.run(bot._handle_social_interaction(
        "room-1",
        {"messageId": "prompt-1", "buttonId": "social_accept", "user": {"uid": "intruder"}},
    ))

    assert handled is True
    assert ("room-1", "prompt-1") in bot._social_interactions
    assert bot.platform.sent == []
    assert bot.platform.edited == []


def test_generic_interaction_user_id_cannot_authorize_consent():
    bot = make_bot()
    bot._social_interactions[("room-1", "prompt-1")] = {
        "target_uid": "target-uid",
        "sender_uid": "sender-uid",
        "sender_name": "Sinner",
        "target_name": "Destino",
        "response": "Sinner besa a @Destino.",
        "created_at": 1,
        "expires_at": 10**12,
    }

    handled = asyncio.run(bot._handle_social_interaction(
        "room-1",
        {"messageId": "prompt-1", "buttonId": "social_accept",
         "user": {"id": "target-uid", "nickname": "Destino"}},
    ))

    assert handled is True
    assert ("room-1", "prompt-1") in bot._social_interactions
    assert bot.platform.sent == []
    assert bot.platform.edited == []


def test_message_author_is_not_used_as_interaction_clicker():
    bot = make_bot()
    bot._social_interactions[("room-1", "prompt-1")] = {
        "target_uid": "target-uid",
        "sender_uid": "sender-uid",
        "sender_name": "Sinner",
        "target_name": "Destino",
        "response": "Sinner besa a @Destino.",
        "created_at": 1,
        "expires_at": 10**12,
    }

    handled = asyncio.run(bot._handle_social_interaction(
        "room-1",
        {"messageId": "prompt-1", "buttonId": "social_accept",
         "author": {"uid": "target-uid", "nickname": "Destino"}},
    ))

    assert handled is True
    assert ("room-1", "prompt-1") in bot._social_interactions
    assert bot.platform.sent == []


def test_nested_interaction_user_uid_is_extracted_from_signed_envelope():
    bot = make_bot()
    assert bot._interaction_actor_identity({
        "type": "wrapper",
        "data": {
            "type": "interaction",
            "user": {"uid": "target-uid", "nickname": "Destino"},
        },
    }) == {"uid": "target-uid", "name": "Destino"}


def test_generic_nested_interaction_user_id_is_not_an_actor_uid():
    bot = make_bot()
    assert bot._interaction_actor_identity({
        "type": "wrapper",
        "data": {
            "type": "interaction",
            "user": {"id": "not-a-uid", "nickname": "Destino"},
        },
    }) is None


def test_handle_event_normalizes_wrapped_interaction_fields_before_dispatch():
    bot = make_bot()
    received = []

    async def not_silenced():
        return False

    async def capture_interaction(event):
        received.append(event)

    bot._global_chat_silenced = not_silenced
    bot.voice = SimpleNamespace(handle_interaction=capture_interaction)
    event = {
        "type": "webhook",
        "data": {
            "type": "interaction",
            "thread_id": "room-1",
            "message_id": "prompt-1",
            "button_id": "play_1",
            "event_id": "event-1",
            "user": {"uid": "target-uid", "nickname": "Destino"},
        },
    }

    asyncio.run(bot.handle_event(event))

    assert len(received) == 1
    assert received[0]["type"] == "interaction"
    assert received[0]["threadId"] == "room-1"
    assert received[0]["messageId"] == "prompt-1"
    assert received[0]["buttonId"] == "play_1"
    assert received[0]["eventId"] == "event-1"
    assert received[0]["user"] == {
        "uid": "target-uid",
        "nickname": "Destino",
    }


def test_recipient_accepts_once_and_buttons_are_removed():
    bot = make_bot()
    bot._social_interactions[("room-1", "prompt-1")] = {
        "target_uid": "target-uid",
        "sender_uid": "sender-uid",
        "sender_name": "Sinner",
        "target_name": "Destino",
        "response": "Sinner besa a @Destino.",
        "created_at": 1,
        "expires_at": 10**12,
    }

    handled = asyncio.run(bot._handle_social_interaction(
        "room-1",
        {"messageId": "prompt-1", "buttonId": "social_accept", "user": {"uid": "target-uid"}},
    ))

    assert handled is True
    assert ("room-1", "prompt-1") not in bot._social_interactions
    assert bot.platform.edited == [("room-1", "prompt-1", True)]
    assert len(bot.platform.sent) == 1
    assert "Sinner besa a @Destino." in bot.platform.sent[0][1]
    assert bot.store.affinity == [("sender-uid", "target-uid", 1)]


def test_recipient_rejects_without_executing_action():
    bot = make_bot()
    bot._social_interactions[("room-1", "prompt-1")] = {
        "target_uid": "target-uid",
        "sender_uid": "sender-uid",
        "sender_name": "Sinner",
        "target_name": "Destino",
        "response": "Sinner besa a @Destino.",
        "created_at": 1,
        "expires_at": 10**12,
    }

    asyncio.run(bot._handle_social_interaction(
        "room-1",
        {"messageId": "prompt-1", "buttonId": "social_reject", "user": {"uid": "target-uid"}},
    ))

    assert ("room-1", "prompt-1") not in bot._social_interactions
    assert len(bot.platform.sent) == 1
    assert "rechazó" in bot.platform.sent[0][1]
    assert bot.store.affinity == []


def test_expired_consent_prompt_cannot_be_used():
    bot = make_bot()
    bot._social_interactions[("room-1", "prompt-1")] = {
        "target_uid": "target-uid",
        "sender_uid": "sender-uid",
        "sender_name": "Sinner",
        "target_name": "Destino",
        "response": "Sinner besa a @Destino.",
        "created_at": 1,
        "expires_at": 0,
    }

    handled = asyncio.run(bot._handle_social_interaction(
        "room-1",
        {"messageId": "prompt-1", "buttonId": "social_accept", "user": {"uid": "target-uid"}},
    ))

    assert handled is True
    assert ("room-1", "prompt-1") not in bot._social_interactions
    assert bot.platform.edited == [("room-1", "prompt-1", True)]
    assert bot.platform.sent == []



def test_counterattack_button_is_created_for_hit_actions():
    bot = make_bot()
    message = {"_stella_social_action": "golpe", "messageId": "source-message"}

    asyncio.run(bot._social_action("room-1", "sender-uid", "Sinner", "@Destino", message))

    room_id, content, kwargs = bot.platform.sent[0]
    assert room_id == "room-1"
    assert "Sinner" in content
    assert kwargs["buttons"] == [{"id": "social_counter", "label": "DEVOLVER GOLPE"}]
    assert bot._social_counter_interactions[("room-1", "prompt-1")]["target_uid"] == "target-uid"


def test_nalgada_uses_its_own_counter_button():
    bot = make_bot()
    message = {"_stella_social_action": "nalgada", "messageId": "source-message"}

    asyncio.run(bot._social_action("room-1", "sender-uid", "Miembro", "@Destino", message))

    _, content, kwargs = bot.platform.sent[0]
    assert "nalgada" in content.casefold()
    assert kwargs["buttons"] == [{"id": "social_counter", "label": "DEVOLVER NALGADA"}]
    assert bot._social_counter_interactions[("room-1", "prompt-1")]["action"] == "nalgada"


def test_only_recipient_can_return_a_hit_once():
    bot = make_bot()
    bot._social_counter_interactions = {
        ("room-1", "prompt-1"): {
            "target_uid": "target-uid",
            "sender_uid": "sender-uid",
            "sender_name": "Sinner",
            "target_name": "Destino",
            "action": "golpe",
            "created_at": 1,
            "expires_at": 10**12,
        }
    }

    handled = asyncio.run(bot._handle_social_interaction(
        "room-1",
        {"messageId": "prompt-1", "buttonId": "social_counter", "user": {"uid": "intruder"}},
    ))
    assert handled is True
    assert ("room-1", "prompt-1") in bot._social_counter_interactions
    assert bot.platform.sent == []

    handled = asyncio.run(bot._handle_social_interaction(
        "room-1",
        {"messageId": "prompt-1", "buttonId": "social_counter", "user": {"uid": "target-uid"}},
    ))
    assert handled is True
    assert ("room-1", "prompt-1") not in bot._social_counter_interactions
    assert bot.platform.edited == [("room-1", "prompt-1", True)]
    assert len(bot.platform.sent) == 1
    assert "devuelve el golpe" in bot.platform.sent[0][1]


def test_nalgada_counter_button_returns_a_nalgada_not_a_generic_hit():
    bot = make_bot()
    bot._social_counter_interactions = {
        ("room-1", "prompt-1"): {
            "target_uid": "target-uid",
            "sender_uid": "sender-uid",
            "sender_name": "Remitente",
            "target_name": "Destino",
            "action": "nalgada",
            "created_at": 1,
            "expires_at": 10**12,
        }
    }

    handled = asyncio.run(bot._handle_social_interaction(
        "room-1",
        {"messageId": "prompt-1", "buttonId": "social_counter", "user": {"uid": "target-uid"}},
    ))

    assert handled is True
    assert len(bot.platform.sent) == 1
    assert "devuelve la nalgada" in bot.platform.sent[0][1]


def test_sinner_owner_bypasses_consent_prompt_for_intimate_actions():
    bot = make_bot()
    message = {"_stella_social_action": "beso", "messageId": "source-message"}

    asyncio.run(bot._social_action("room-1", "sinner-uid", "SINNER", "@Destino", message))

    assert len(bot.platform.sent) == 1
    _, content, kwargs = bot.platform.sent[0]
    assert "SINNER" in content
    assert "@Destino" in content
    assert "¿Aceptas?" not in content
    assert "buttons" not in kwargs
    assert bot._social_interactions == {}


def test_non_owner_still_requires_consent_for_intimate_actions():
    bot = make_bot()
    message = {"_stella_social_action": "abrazo", "messageId": "source-message"}

    asyncio.run(bot._social_action("room-1", "ordinary-user", "Miembro", "@Destino", message))

    assert len(bot.platform.sent) == 1
    _, content, kwargs = bot.platform.sent[0]
    assert "¿Aceptas?" in content
    assert kwargs["buttons"] == [
        {"id": "social_accept", "label": "ACEPTAR"},
        {"id": "social_reject", "label": "RECHAZAR"},
    ]
    assert ("room-1", "prompt-1") in bot._social_interactions


def test_sinner_cannot_bypass_consent_using_display_name_only():
    bot = make_bot()
    bot._mentioned_user = lambda _message: None
    message = {
        "_stella_social_action": "beso",
        "_stella_command": "besar",
        "messageId": "source-message",
    }

    asyncio.run(bot._social_action("room-1", "not-the-owner", "SINNER", "@Destino", message))

    assert len(bot.platform.sent) == 1
    assert "No pude verificar la identidad" in bot.platform.sent[0][1]
    assert "quiere realizar la interacción" not in bot.platform.sent[0][1]
    assert "buttons" not in bot.platform.sent[0][2]
    assert bot._social_interactions == {}



def test_counter_action_reports_unverified_mention_instead_of_silently_returning():
    bot = make_bot()
    bot._mentioned_user = lambda _message: None
    message = {
        "_stella_social_action": "golpe",
        "_stella_command": "golpear",
        "messageId": "source-message",
    }

    asyncio.run(bot._social_action(
        "room-1", "sender-uid", "Remitente", "@CuentaSinUID", message
    ))

    assert len(bot.platform.sent) == 1
    content = bot.platform.sent[0][1]
    assert "No pude verificar la identidad de esa mención" in content
    assert "DEVOLVER GOLPE" not in str(bot.platform.sent[0][2].get("buttons"))
    assert bot._social_counter_interactions == {}


def test_counter_action_reports_unresolved_reply_instead_of_silently_returning():
    bot = make_bot()
    bot._mentioned_user = lambda _message: None
    message = {
        "_stella_social_action": "golpe",
        "_stella_command": "golpear",
        "_stella_reply_target_unresolved": True,
        "replyMessageId": "quoted-message-ref",
        "messageId": "source-message",
    }

    asyncio.run(bot._social_action(
        "room-1", "sender-uid", "Remitente", "", message
    ))

    assert len(bot.platform.sent) == 1
    assert "No pude recuperar a quién pertenece el mensaje original" in bot.platform.sent[0][1]
    assert bot._social_counter_interactions == {}


def test_counter_action_without_target_shows_usage_instead_of_silently_returning():
    bot = make_bot()
    bot._mentioned_user = lambda _message: None
    message = {
        "_stella_social_action": "golpe",
        "_stella_command": "golpear",
        "messageId": "source-message",
    }

    asyncio.run(bot._social_action(
        "room-1", "sender-uid", "Remitente", "", message
    ))

    assert len(bot.platform.sent) == 1
    assert "Uso:" in bot.platform.sent[0][1]
    assert "Uso: !golpear." in bot.platform.sent[0][1]
    assert "sugerencias de menciones de Anarchy" in bot.platform.sent[0][1]
    assert bot._social_counter_interactions == {}

def test_social_counter_message_sanitizes_sender_and_target_names():
    bot = make_bot()
    target_name = f"Target{chr(96)}Name"
    sender_name = f"Sender{chr(96)}Name"
    bot._mentioned_user = lambda _message: ("target-uid", target_name)
    message = {
        "_stella_social_action": "golpe",
        "messageId": "source-message",
    }

    asyncio.run(bot._social_action(
        "room-1", "sender-uid", sender_name, "@Target", message
    ))

    assert len(bot.platform.sent) == 1
    sent_content = bot.platform.sent[0][1]
    assert "SenderˋName" in sent_content
    assert "@TargetˋName" in sent_content
    assert chr(96) not in sent_content
