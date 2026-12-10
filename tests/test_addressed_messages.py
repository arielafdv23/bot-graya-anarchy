import pytest
from types import SimpleNamespace
import asyncio

from stella.bot import StellaBot

class Platform:
    def __init__(self):
        self.identity = {"uid":"stella-account","botId":"stella-bot"}
        self.sent = []
        self.read_messages = {}
        self.read_requests = []
        self.sent_options = []
        self.ids = {"stella-msg"}
    def has_sent_message(self, room, message_id):
        return message_id in self.ids
    async def send_message(
        self, room, content, reply_id=None, *, buttons=None, return_message_id=False
    ):
        self.sent.append((room, content, reply_id))
        self.sent_options.append({
            "buttons": buttons,
            "return_message_id": return_message_id,
        })
        if return_message_id:
            message_id = f"sent-{len(self.sent)}"
            self.ids.add(message_id)
            return message_id
        return True
    async def get_message(self, room, message_id):
        self.read_requests.append((room, message_id))
        return self.read_messages.get(str(message_id))

class Store:
    def __init__(self):
        self.settings = {}
    def touch_user(self,*a): pass
    def record_activity(self,*a): pass
    def add_warning(self,*a): return 1
    def get_setting(self, room_id, key, default):
        return self.settings.get((str(room_id), str(key)), default)
    def set_setting(self, room_id, key, value):
        self.settings[(str(room_id), str(key))] = str(value)
    def auto_reply_rules(self,*a): return []
    def get_profile(self,*a): return {"uid":a[0] if a else "u"}
    def add_affinity(self,*a): return 1

class Voice:
    def __init__(self):
        self.speech=[]
        self.enabled=False
        self.speech_stopped=False
        self.interactions=[]
    async def enqueue_speech(self,*a):
        if self.enabled: self.speech.append(a)
    async def stop_all_speech(self):
        self.speech_stopped=True
    async def handle_interaction(self,event):
        self.interactions.append(event)
    async def leave_room(self,*a,**k): pass

class SharedState:
    def __init__(self):
        self.values = {}

    async def get_setting(self, key):
        return self.values.get(key)

    async def set_setting(self, key, value):
        self.values[key] = str(value)

    async def close(self):
        return None


def bot():
    value=object.__new__(StellaBot)
    value.settings=SimpleNamespace(command_prefix="!", sinner_uid="owner", admin_uids="")
    value.platform=Platform()
    value.store=Store()
    value.voice=Voice()
    value.shared_state=SharedState()
    value._check_antispam=lambda *a,**k:(False,None)
    return value

def test_public_and_admin_help_use_reply_first_target_instructions():
    from stella.help import build_commands_help_text, build_admin_commands_help_text

    public_help = build_commands_help_text("!")
    admin_help = build_admin_commands_help_text("!")

    assert "@usuario" not in public_help.casefold()
    assert "@persona" not in public_help.casefold()
    assert "@usuario" not in admin_help.casefold()
    assert "responde al mensaje" in public_help.casefold()
    assert "responde al mensaje" in admin_help.casefold()


@pytest.mark.parametrize(
    "event_type",
    [
        "message",
        "message.created",
        "message_create",
        "chat.message",
        "chat.message.created",
        "chat.message.in",
        "message.received",
        "chat.message.received",
    ],
)
def test_inbound_webhook_author_is_saved_in_local_sqlite_for_later_replies(tmp_path, event_type):
    from stella.storage import Store

    b = bot()
    b.store = Store(tmp_path / "stella.sqlite3")
    b.store.initialize()

    event = {
        "type": event_type,
        "threadId": "room-1",
        "message": {
            "messageId": "original-message-id",
            "content": "Mensaje original de prueba",
            "author": {"uid": "verified-author-uid", "nickname": "Persona original"},
        },
    }
    assert b.capture_reply_author(event) is True
    assert b.store.find_message_author("room-1", ["original-message-id"]) == {
        "uid": "verified-author-uid",
        "name": "Persona original",
    }
    asyncio.run(b.handle_event(event))

    # The local index must work even after the in-memory hot cache is gone.
    b._reply_author_cache.clear()
    target = asyncio.run(b._resolve_reply_target(
        "room-1",
        {"messageId": "command-message-id", "replyMessageId": "original-message-id"},
        "command-sender-uid",
    ))

    assert target == {
        "uid": "verified-author-uid",
        "name": "Persona original",
    }
    assert b.platform.read_requests == []


def test_plain_chat_does_not_receive_a_chat_reply():
    b=bot()
    asyncio.run(b.handle_event({"type":"message","threadId":"r","message":{"content":"hola a todos","author":{"uid":"u","nickname":"Persona"}}}))
    assert b.platform.sent == []

def test_affection_without_address_does_not_trigger_stella():
    b=bot()
    asyncio.run(b.handle_event({"type":"message","threadId":"r","message":{"content":"te quiero","author":{"uid":"u","nickname":"Persona"}}}))
    assert b.platform.sent == []


@pytest.mark.parametrize("content", [
    "¿Alguien sabe qué base de datos conviene para un proyecto pequeño?",
    "Ayer descubrí una banda que tiene canciones buenísimas.",
    "Yo creo que Minecraft funciona mejor cuando se juega en equipo.",
])
def test_ordinary_conversation_and_invitations_never_trigger_stella(content):
    b = bot()
    ai_calls = []

    async def capture_ai(*args):
        ai_calls.append(args)

    b._schedule_ai_assist = lambda *args: ai_calls.append(args)
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {"content": content, "author": {"uid": "u", "nickname": "Persona"}},
    }))

    assert ai_calls == []
    assert b.platform.sent == []

@pytest.mark.parametrize("content", [
    "Stella", "@Stella", "Stella?", "Stella.", "Stella!", "oye Stella",
    "Hey, Stella", "Hola Stella", "Stella, hola", "Stella ¿?",
])
def test_name_only_and_short_greeting_calls_get_a_natural_presence_reply(content):
    b=bot()
    calls=[]
    async def capture_ai(*args):
        calls.append(args)
    b._schedule_ai_assist = lambda *args: calls.append(args)

    asyncio.run(b.handle_event({
        "type":"message",
        "threadId":"r",
        "message":{"content":content,"author":{"uid":"u","nickname":"Persona"}},
    }))

    assert len(b.platform.sent)==1
    assert "Aquí estoy" in b.platform.sent[0][1]
    assert calls == []

def test_reply_to_stella_is_confirmed_from_webhook_reply_author():
    b = bot()
    b.platform.ids.clear()
    assert asyncio.run(b._is_stella_reply_with_lookup(
        "r",
        {"replyMessage": {"author": {"uid": "stella-account"}}},
    )) is True
    assert b.platform.read_requests == []

def test_reply_to_non_stella_message_is_not_recognized():
    b=bot()
    assert not b._is_stella_reply("r",{"replyMessage":{"messageId":"other","author":{"uid":"other-user"}}})

def test_empty_mention_metadata_does_not_emit_false_mention_audit(monkeypatch):
    import stella.bot as bot_module

    events = []
    monkeypatch.setattr(
        bot_module,
        "audit_event",
        lambda event, **fields: events.append((event, fields)),
    )
    b = bot()

    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "191",
        "message": {
            "content": "Wow.",
            "mentions": [],
            "author": {"uid": "member-1", "nickname": "Persona"},
        },
    }))

    event_names = [event for event, _fields in events]
    assert "chat.message.in" in event_names
    assert "chat.mention.received" not in event_names
    assert "chat.name_call.received" not in event_names


def test_real_stella_mention_is_audited_with_a_positive_uid_match(monkeypatch):
    import stella.bot as bot_module

    events = []
    monkeypatch.setattr(
        bot_module,
        "audit_event",
        lambda event, **fields: events.append((event, fields)),
    )
    b = bot()

    async def capture_ai(*_args):
        return None

    b._schedule_ai_assist = lambda *_args: None
    monkeypatch.setattr(bot_module, "interpret_natural_request", lambda _value: None)
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "191",
        "message": {
            "content": "¿Qué opinas?",
            "mentions": [{"uid": "stella-account"}],
            "author": {"uid": "member-1", "nickname": "Persona"},
        },
    }))

    mention_events = [
        fields for event, fields in events if event == "chat.mention.received"
    ]
    assert len(mention_events) == 1
    assert mention_events[0]["stella_uid_match"] is True
    assert mention_events[0]["structured_target_count"] == 0


def test_structured_stella_mention_is_recognized():
    b=bot()
    assert b._is_stella_mentioned({"mentions":[{"uid":"stella-account"}]})
    assert not b._is_stella_mentioned({"mentions":[{"nickname":"other bot"}]})



def test_anarchy_string_uid_mention_arrays_are_resolved_and_named_from_store():
    b = bot()
    b.store.get_profile = lambda uid: {"uid": uid, "nickname": "Destino"}
    message = {"mentions": [{"uid": "target-uid", "nickname": "Destino"}]}

    assert b._structured_mention_targets(message, "sender-uid") == [
        {"uid": "target-uid", "name": "Destino"}
    ]
    assert b._is_stella_mentioned({
        "mentions": [{"uid": "stella-account", "nickname": "Stella"}]
    })



def test_native_anarchy_mention_uid_resolves_target_without_name_lookup():
    b = bot()
    b.store.find_user_by_normalized_nickname = lambda *_args: (_ for _ in ()).throw(
        AssertionError("must not search nickname")
    )
    message = {
        "content": "!besar @Destino",
        "author": {"uid": "sender-uid", "nickname": "Emisor"},
        "mentions": [{"uid": "target-uid", "nickname": "Destino"}],
    }
    assert b._mentioned_user(message) == ("target-uid", "Destino")


def test_visible_at_name_without_native_uid_is_not_resolved_when_unknown():
    b = bot()

    def forbidden_lookup(*_args):
        raise AssertionError("an @ label must not be resolved through a profile nickname")

    b.store.find_user_by_normalized_nickname = forbidden_lookup
    message = {
        "content": "!acariciar @Destino",
        "author": {"uid": "sender-uid", "nickname": "Emisor"},
        "mentions": [],
    }
    assert b._mentioned_user(message) is None


def test_malformed_mention_metadata_never_uses_profile_as_identity():
    b = bot()

    def forbidden_lookup(*_args):
        raise AssertionError("a nickname record is not a verified Anarchy UID")

    b.store.find_user_by_normalized_nickname = forbidden_lookup
    message = {
        "content": "!acariciar @Destino",
        "author": {"uid": "sender-uid", "nickname": "Emisor"},
        "mentions": [{"nickname": "Destino"}],
    }
    assert b._mentioned_user(message) is None

def test_invalid_zero_numeric_mention_uid_is_rejected():
    b = bot()
    assert b._structured_mention_targets({
        "mentions": [{"uid": 0, "nickname": "Destino"}]
    }, "sender-uid") == []



def test_ambiguous_or_known_visible_name_without_native_uid_is_not_resolved():
    b = bot()

    def forbidden_lookup(*_args):
        raise AssertionError("nickname uniqueness does not establish account identity")

    b.store.find_user_by_normalized_nickname = forbidden_lookup
    assert b._mentioned_user({
        "content": "!besar @Destino",
        "author": {"uid": "sender-uid", "nickname": "Emisor"},
    }) is None


def test_native_mention_uid_keeps_consent_prompt():
    b = bot()
    message = {
        "content": "!besar @Destino",
        "messageId": "source-message",
        "author": {"uid": "sender-uid", "nickname": "Emisor"},
        "mentions": [{"uid": "target-uid", "nickname": "Destino"}],
        "_stella_social_action": "beso",
    }
    asyncio.run(b._social_action("r", "sender-uid", "Emisor", "@Destino", message))
    assert len(b.platform.sent) == 1
    assert "quiere realizar la interacción" in b.platform.sent[0][1]
    session = b._social_interactions[("r", "sent-1")]
    assert session["target_uid"] == "target-uid"
    assert session["target_name"] == "Destino"


def test_owner_can_use_native_mention_without_consent_prompt():
    b = bot()
    message = {
        "content": "!besar @Destino",
        "messageId": "source-message",
        "author": {"uid": "owner", "nickname": "SINNER"},
        "mentions": [{"uid": "target-uid", "nickname": "Destino"}],
        "_stella_social_action": "beso",
    }
    asyncio.run(b._social_action("r", "owner", "SINNER", "@Destino", message))
    assert len(b.platform.sent) == 1
    assert "quiere realizar la interacción" not in b.platform.sent[0][1]
    assert b.platform.sent_options[0]["buttons"] is None


def test_ship_uses_native_mention_uid_for_target():
    b = bot()
    asyncio.run(b._ship(
        "r", "sender-uid", "Emisor", "Yo + @Destino",
        {
            "content": "!ship Yo + @Destino",
            "mentions": [{"uid": "target-uid", "nickname": "Destino"}],
        },
    ))
    assert len(b.platform.sent) == 1
    assert "Emisor" in b.platform.sent[0][1]
    assert "Destino" in b.platform.sent[0][1]

def test_author_raw_rejects_generic_author_id_as_account_uid():
    b = bot()
    uid, name = b._author_raw({
        "messageId": "message-123",
        "author": {"id": "author-record-id", "nickname": "Visible Name"},
    })
    assert uid == ""
    assert name == "Visible Name"


def test_author_raw_skips_generic_id_object_and_uses_explicit_sender_uid():
    b = bot()
    uid, name = b._author_raw({
        "author": {"id": "author-record-id", "nickname": "Wrong Object"},
        "sender": {"userId": "verified-account-uid", "nickname": "Verified Sender"},
    })
    assert uid == "verified-account-uid"
    assert name == "Verified Sender"


@pytest.mark.parametrize(
    ("payload", "expected_uid", "expected_name"),
    [
        (
            {
                "id": "image-message-id",
                "attachments": [{"type": "image", "url": "https://example.invalid/image.png"}],
                "author": {"uid": "image-author-uid", "nickname": "Imagen"},
            },
            "image-author-uid",
            "Imagen",
        ),
        (
            {
                "id": "sticker-message-id",
                "type": "sticker",
                "sticker": {"id": "sticker-asset-id"},
                "sender": {"userId": "sticker-author-uid", "nickname": "Sticker"},
            },
            "sticker-author-uid",
            "Sticker",
        ),
    ],
    ids=["flattened-image-event", "flattened-sticker-event"],
)
def test_capture_reply_author_accepts_flattened_media_payload_id(
    tmp_path, payload, expected_uid, expected_name
):
    from stella.storage import Store

    b = bot()
    b.store = Store(tmp_path / "stella.sqlite3")
    b.store.initialize()
    event = {
        "type": "message",
        "eventId": "webhook-event-unique-id",
        "data": {"threadId": "room-media", **payload},
    }

    assert b.capture_reply_author(event) is True
    assert b.store.find_message_author(
        "room-media",
        [payload["id"]],
    ) == {"uid": expected_uid, "name": expected_name}


def test_capture_reply_author_never_uses_webhook_event_id_as_media_message_id(tmp_path):
    from stella.storage import Store

    b = bot()
    b.store = Store(tmp_path / "stella.sqlite3")
    b.store.initialize()
    event = {
        "type": "message",
        "eventId": "webhook-event-unique-id",
        "id": "webhook-event-unique-id",
        "data": {
            "threadId": "room-media",
            "attachments": [{"type": "image"}],
            "author": {"uid": "image-author-uid", "nickname": "Imagen"},
        },
    }

    assert b.capture_reply_author(event) is False
    assert b.store.find_message_author(
        "room-media",
        ["webhook-event-unique-id"],
    ) is None


def test_capture_reply_author_does_not_cache_generic_author_id(tmp_path):
    from stella.storage import Store

    b = bot()
    b.store = Store(tmp_path / "stella.sqlite3")
    b.store.initialize()
    event = {
        "type": "message",
        "threadId": "room-1",
        "message": {
            "messageId": "message-123",
            "content": "Mensaje sin UID verificable",
            "author": {"id": "author-record-id", "nickname": "Visible Name"},
        },
    }

    assert b.capture_reply_author(event) is False
    assert b.store.find_message_author("room-1", ["message-123"]) is None


def test_author_resolution_accepts_sender_user_id_and_flattened_events():
    b = bot()
    calls = []

    async def capture(*args):
        calls.append(args)

    b._command = capture
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "!ping",
            "sender": {"userId": "sender-uid", "nickname": "Remitente"},
        },
    }))

    assert len(calls) == 1
    assert calls[0][1:3] == ("sender-uid", "Remitente")
    calls.clear()

    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "content": "!ping",
        "user": {"user_id": "flat-uid", "displayName": "Plano"},
    }))

    assert len(calls) == 1
    assert calls[0][1:3] == ("flat-uid", "Plano")





def test_native_mention_uid_is_used_even_with_format_controls_in_text():
    b = bot()
    target = b._mentioned_user({
        "content": "!beso \u200e@Jose Antonio\u200f",
        "author": {"uid": "sender-uid", "nickname": "SINNER"},
        "mentions": [{"uid": "jose-uid", "nickname": "Jose Antonio"}],
    })
    assert target == ("jose-uid", "Jose Antonio")


def test_multiple_visible_names_without_native_uid_are_not_resolved():
    b = bot()

    def forbidden_lookup(*_args):
        raise AssertionError("ship recipients must come from native Anarchy UID metadata")

    b.store.find_user_by_normalized_nickname = forbidden_lookup
    assert b._mention_targets({
        "content": "!ship @Jose Antonio + @Maria Sol",
    }, "sender-uid") == []


def test_email_address_is_not_treated_as_a_native_mention_uid():
    b = bot()
    assert b._mention_targets({
        "content": "contacto persona@example.com",
        "mentions": [],
    }, "sender-uid") == []


def test_mention_users_uses_native_uid_instead_of_nickname_lookup():
    b = bot()
    message = {
        "content": "!mencionar @Jose Antonio ven a ver esto",
        "mentions": [{"uid": "jose-uid", "nickname": "Jose Antonio"}],
    }
    asyncio.run(b._mention_users(
        "r", "sender-uid", "SINNER", "@Jose Antonio ven a ver esto", message
    ))
    assert len(b.platform.sent) == 1
    assert "@Jose Antonio" in b.platform.sent[0][1]

def test_event_level_user_mentions_alias_is_forwarded_to_stella_detection(monkeypatch):
    import stella.bot as bot_module

    b = bot()
    calls = []

    async def capture_ai(*args):
        calls.append(args)

    b._schedule_ai_assist = lambda *args: calls.append(args)
    monkeypatch.setattr(bot_module, "interpret_natural_request", lambda _value: None)

    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "¿Qué opinas de esto?",
            "author": {"uid": "sender-uid", "nickname": "Persona"},
            "mentions": [{"uid": "stella-account", "nickname": "Stella"}],
        },
    }))

    assert len(calls) == 1
    assert calls[0][3] == "¿Qué opinas de esto?"


def test_nested_webhook_payload_preserves_stella_mention_metadata(monkeypatch):
    import stella.bot as bot_module

    b = bot()
    calls = []

    async def capture_ai(*args):
        calls.append(args)

    b._schedule_ai_assist = lambda *args: calls.append(args)
    monkeypatch.setattr(bot_module, "interpret_natural_request", lambda _value: None)

    asyncio.run(b.handle_event({
        "type": "webhook",
        "data": {
            "event": {
                "type": "message",
                "data": {
                    "threadId": "r",
                    "message": {
                        "content": "¿Qué opinas?",
                        "author": {"uid": "sender-uid", "nickname": "Persona"},
                        "mentions": [{"uid": "stella-account", "nickname": "Stella"}],
                    },
                },
            },
        },
    }))

    assert len(calls) == 1
    assert calls[0][3] == "¿Qué opinas?"


def test_common_prefix_commands_work_without_name_or_reply():
    for command in ("!ayuda", "!menu", "!ping", "-ayuda", "-menu", "-ping", "/ayuda", "/menu", "/ping"):
        b=bot()
        calls=[]
        async def capture(*args):
            calls.append(args)
        b._command=capture
        asyncio.run(b.handle_event({
            "type":"message",
            "threadId":"r",
            "message":{"content":command,"author":{"uid":"u","nickname":"Persona"}},
        }))
        assert len(calls) == 1
        assert calls[0][3] == command[1:]
        assert b.platform.sent == []


def test_calling_stella_by_name_allows_prefixed_command():
    for content in (
        "Stella !menu", "@Stella !ayuda", "oye Stella -ping",
        "Stella /menu", "@Stella /ayuda", "oye Stella /ping",
    ):
        b=bot()
        calls=[]
        async def capture(*args):
            calls.append(args)
        b._command=capture
        asyncio.run(b.handle_event({
            "type":"message",
            "threadId":"r",
            "message":{"content":content,"author":{"uid":"u","nickname":"Persona"}},
        }))
        assert len(calls) == 1
        assert calls[0][3] in {"menu", "ayuda", "ping"}


def test_reply_to_stella_allows_prefixed_command_without_name():
    b=bot()
    calls=[]
    async def capture(*args):
        calls.append(args)
    b._command=capture
    asyncio.run(b.handle_event({"type":"message","threadId":"r","message":{"content":"/menu","replyMessageId":"stella-msg","author":{"uid":"u","nickname":"Persona"}}}))
    assert len(calls) == 1
    assert calls[0][3] == "menu"

def test_help_command_sends_all_six_pages():
    b=bot()
    asyncio.run(b._help_command("r", "u", "Persona", "", {"messageId":"request"}))
    assert len(b.platform.sent) == 6
    expected_titles = (
        "1. AYUDA E INTELIGENCIA ARTIFICIAL",
        "2. SOCIAL Y PERFILES",
        "3. JUEGOS, ECONOMÍA Y COMUNIDAD",
        "4. MÚSICA, VOZ Y LECTURA",
        "5. UTILIDADES Y MULTIMEDIA",
        "6. MEMORIA, CONTEXTO Y PRIVACIDAD",
    )
    delivered = "\\n".join(message for _, message, _ in b.platform.sent)
    for title in expected_titles:
        assert title in delivered
    assert "ADMINISTRACIÓN" not in delivered
    assert "!historial" not in delivered

def test_help_lists_all_supported_prefixes_and_category_filter_keeps_default_prefix():
    from stella.help import build_commands_help_text, filter_commands_help_text

    help_text = build_commands_help_text("!")
    assert "[C] Prefijos aceptados: ! · - · /" in help_text

    filtered = filter_commands_help_text(help_text, "social")
    assert "!perfil" in filtered
    assert " ! · - · /" not in filtered


def test_unknown_command_suggests_typo_without_executing_it():
    b=bot()
    handled=[]
    async def capture_help(*args):
        handled.append(args)
    b._help_command=capture_help

    asyncio.run(b._command("r", "u", "Persona", "ayudaa", {}))

    assert handled == []
    assert len(b.platform.sent) == 1
    assert "¿Quisiste decir !ayuda?" in b.platform.sent[0][1]
    assert "No ejecutaré la sugerencia automáticamente." in b.platform.sent[0][1]


def test_autotest_command_suggestion_check_passes():
    b=bot()
    b._is_admin=lambda uid: True

    asyncio.run(b._autotest("r", "u", "Admin", "", {}))

    assert len(b.platform.sent) == 1
    assert "5/5 correctas" in b.platform.sent[0][1]
    assert "✓ sugerencia de comandos" in b.platform.sent[0][1]
    assert "✓ silencio global" in b.platform.sent[0][1]

def _message(content, uid="u"):
    return {
        "type":"message",
        "threadId":"room-a",
        "message":{"content":content,"author":{"uid":uid,"nickname":uid}},
    }


def test_owner_can_enable_global_silence_without_mentioning_stella():
    b=bot()
    asyncio.run(b.handle_event(_message("No le hables a nadie", "owner")))

    assert b.shared_state.values["chat_silence"] == "1"
    assert b.voice.speech_stopped is True
    assert b.platform.sent == []


def test_owner_can_enable_global_silence_with_direct_natural_call():
    b=bot()
    asyncio.run(b.handle_event(_message("Stella, no le hables a nadie", "owner")))

    assert b.shared_state.values["chat_silence"] == "1"
    assert b.platform.sent == []


def test_non_owner_cannot_enable_global_silence():
    b=bot()
    asyncio.run(b.handle_event(_message("Stella, no le hables a nadie", "moderator")))

    assert b.store.get_setting("__stella_global__", "chat_silence", "0") == "0"
    assert b.platform.sent == []


def test_global_silence_blocks_commands_chat_replies_and_voice():
    b=bot()
    b.voice.enabled=True
    b.shared_state.values["chat_silence"] = "1"
    b.shared_state.values["chat_silence_until"] = "4102444800"
    b.store.set_setting("__stella_global__", "chat_silence", "1")

    asyncio.run(b.handle_event(_message("!ping", "u")))
    asyncio.run(b.handle_event(_message("Stella, hola", "u")))
    asyncio.run(b.handle_event(_message("mensaje normal", "u")))

    assert b.platform.sent == []
    assert b.voice.speech == []
    assert b.voice.speech_stopped is True


def test_owner_can_restore_chat_with_natural_phrase_while_silenced():
    b=bot()
    b.shared_state.values["chat_silence"] = "1"
    b.shared_state.values["chat_silence_until"] = "4102444800"

    asyncio.run(b.handle_event(_message("Ya puedes volver a hablar", "owner")))

    assert b.shared_state.values["chat_silence"] == "0"
    assert b.platform.sent == []


def test_owner_can_restore_chat_with_reversible_command_while_silenced():
    b=bot()
    b.shared_state.values["chat_silence"] = "1"
    b.shared_state.values["chat_silence_until"] = "4102444800"

    asyncio.run(b.handle_event(_message("!hablarchat", "owner")))

    assert b.shared_state.values["chat_silence"] == "0"
    assert b.platform.sent == []


def test_owner_can_toggle_silence_with_commands():
    b=bot()

    asyncio.run(b.handle_event(_message("/silenciarchat", "owner")))
    assert b.shared_state.values["chat_silence"] == "1"

    asyncio.run(b.handle_event(_message("/despertar", "owner")))
    assert b.shared_state.values["chat_silence"] == "0"


def test_autotest_silence_phrase_recognition():
    b=bot()
    assert b._is_silence_request("No le hables a nadie")
    assert b._is_silence_request("Stella, no le hables a nadie")
    assert b._is_silence_request("por favor no le hables a nadie")
    assert b._is_resume_request("Ya puedes volver a hablar")



def test_voice_reading_queue_is_cleared_and_worker_cancelled_on_global_silence():
    from stella.music_voice import MusicVoice

    async def scenario():
        voice = object.__new__(MusicVoice)
        queue = asyncio.Queue()
        queue.put_nowait("pending speech")
        task = asyncio.create_task(asyncio.sleep(30))
        state = {"speech_queue":queue, "speech_task":task}
        voice.rooms = {"room-a":state}

        await voice.stop_all_speech()

        assert queue.empty()
        assert task.cancelled()
        assert state["speech_task"] is None

    asyncio.run(scenario())


@pytest.mark.asyncio
async def test_reply_strips_raw_urls_from_all_command_responses():
    from stella.bot import StellaBot

    sent = []

    class FakePlatform:
        async def send_message(self, room_id, content, *, reply_id=None):
            sent.append((room_id, content, reply_id))
            return True

    bot = object.__new__(StellaBot)
    bot.platform = FakePlatform()
    await bot._reply(
        "room-1",
        "Fuente: Wikimedia Commons https://commons.wikimedia.org/wiki/File:Music.ogg",
        {"messageId": "msg-1"},
    )

    assert len(sent) == 1
    assert "https://" not in sent[0][1]
    assert "[enlace omitido]" in sent[0][1]
    assert "Wikimedia Commons" in sent[0][1]
    assert sent[0][2] == "msg-1"



def test_name_only_vocative_removes_question_and_exclamation_punctuation():
    from stella.identity import extract_stella_call

    for content in ("Stella?", "Stella.", "Stella!", "@Stella?", "oye Stella..."):
        assert extract_stella_call(content) == ""


def test_real_question_after_name_is_preserved():
    from stella.identity import extract_stella_call

    assert extract_stella_call("Stella, ¿cómo estás?") == "¿cómo estás?"
    assert extract_stella_call("Oye Stella, explícame esto") == "explícame esto"


def test_unmentioned_followup_stays_silent_after_a_direct_stella_call():
    b = bot()
    calls = []

    async def capture_ai(*args):
        calls.append(args)

    b._schedule_ai_assist = lambda *args: calls.append(args)
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {"content": "Stella", "author": {"uid": "u", "nickname": "Persona"}},
    }))
    b.platform.sent.clear()

    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {"content": "Me siento cansado hoy", "author": {"uid": "u", "nickname": "Persona"}},
    }))

    assert calls == []
    assert b.platform.sent == []


def test_structured_mention_allows_a_natural_response(monkeypatch):
    import stella.bot as bot_module

    b = bot()
    calls = []

    async def capture_ai(*args):
        calls.append(args)

    b._schedule_ai_assist = lambda *args: calls.append(args)
    monkeypatch.setattr(bot_module, "interpret_natural_request", lambda _value: None)

    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "¿Qué opinas de esto?",
            "mentions": [{"uid": "stella-account"}],
            "author": {"uid": "u", "nickname": "Persona"},
        },
    }))

    assert len(calls) == 1
    assert calls[0][3] == "¿Qué opinas de esto?"


def test_reply_to_stella_allows_a_natural_followup(monkeypatch):
    import stella.bot as bot_module

    b = bot()
    calls = []

    async def capture_ai(*args):
        calls.append(args)

    b._schedule_ai_assist = lambda *args: calls.append(args)
    monkeypatch.setattr(bot_module, "interpret_natural_request", lambda _value: None)

    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "¿Y qué piensas?",
            "replyMessageId": "stella-msg",
            "author": {"uid": "u", "nickname": "Persona"},
        },
    }))

    assert len(calls) == 1
    assert calls[0][3] == "¿Y qué piensas?"


def test_unaddressed_messages_are_not_read_aloud_even_when_voice_reading_is_enabled():
    b = bot()
    b.voice.enabled = True

    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {"content": "Hola a todos", "author": {"uid": "u", "nickname": "Persona"}},
    }))

    assert b.platform.sent == []
    assert b.voice.speech == []


@pytest.mark.parametrize("content", [
    "Stella, eres una idiota",
    "Stella, qué tonta eres jajaja",
    "Stella, cállate payasa",
    "Stella, no sirves para nada XD",
])
def test_playful_insults_are_routed_to_ai_generation(content):
    b = bot()
    calls = []

    async def capture_ai(*args):
        calls.append(args)

    b._schedule_ai_assist = lambda *args: calls.append(args)
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {"content": content, "author": {"uid": "u", "nickname": "Persona"}},
    }))

    assert len(calls) == 1
    assert calls[0][3] == content.removeprefix("Stella, ")
    assert calls[0][5] == "insult"
    assert b.platform.sent == []


@pytest.mark.parametrize("content", [
    "Stella, era broma jajaja",
    "Stella, te gané XD",
    "Stella, no te piques, te estoy molestando",
])
def test_teasing_is_routed_to_ai_generated_playful_reply(content):
    b = bot()
    calls = []

    async def capture_ai(*args):
        calls.append(args)

    b._schedule_ai_assist = lambda *args: calls.append(args)
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {"content": content, "author": {"uid": "u", "nickname": "Persona"}},
    }))

    assert len(calls) == 1
    assert calls[0][3] == content.removeprefix("Stella, ")
    assert calls[0][5] == "teasing"
    assert b.platform.sent == []


@pytest.mark.parametrize("content", [
    "Stella, no es gracioso, me hiciste sentir mal",
    "Stella, estoy llorando y necesito ayuda",
    "Stella, para de bromear, eso me dolió",
])
def test_distress_or_real_complaints_do_not_trigger_playful_comebacks(content):
    b = bot()
    calls = []

    async def capture_ai(*args):
        calls.append(args)

    b._schedule_ai_assist = lambda *args: calls.append(args)
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {"content": content, "author": {"uid": "u", "nickname": "Persona"}},
    }))

    assert len(calls) == 1
    assert "contraataque ingenioso" not in calls[0][3]


def test_reply_formatter_converts_visible_escaped_newlines_to_real_lines():
    from stella.text import format_stella_text

    sample = r"En la penumbra del día, la noche se abre al sol,\nun susurro de estrellas en la bruma del farol."
    formatted = format_stella_text(sample)

    assert r"\n" not in formatted
    assert len(formatted.splitlines()) == 2



def test_reply_to_another_member_does_not_block_a_command():
    b = bot()
    calls = []

    async def capture(*args):
        calls.append(args)

    b._command = capture
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "!ping",
            "replyMessageId": "other-user-message",
            "replyMessage": {
                "messageId": "other-user-message",
                "author": {"uid": "other-user", "nickname": "Otra persona"},
                "content": "mensaje anterior",
            },
            "author": {"uid": "u", "nickname": "Persona"},
        },
    }))
    assert len(calls) == 1
    assert calls[0][3] == "ping"


def test_reply_command_after_leading_user_mention_is_executed():
    b = bot()
    calls = []

    async def capture(*args):
        calls.append(args)

    b._command = capture
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "@OtraPersona !ping",
            "replyMessage": {
                "messageId": "other-user-message",
                "author": {"uid": "other-user", "nickname": "OtraPersona"},
                "content": "mensaje anterior",
            },
            "author": {"uid": "u", "nickname": "Persona"},
        },
    }))
    assert len(calls) == 1
    assert calls[0][3] == "ping"


def test_mention_command_targets_replied_to_author():
    b = bot()
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "!mencionar ven a ver esto",
            "replyMessage": {
                "messageId": "target-message",
                "author": {"uid": "target-uid", "nickname": "OtraPersona"},
                "content": "¿alguien vio esto?",
            },
            "author": {"uid": "sender-uid", "nickname": "Persona"},
        },
    }))
    assert len(b.platform.sent) == 1
    sent = b.platform.sent[0]
    assert sent[1].endswith("@OtraPersona ven a ver esto")


def test_social_command_reply_resolves_sticker_author_from_webhook_reply_author():
    b = bot()
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "/acariciar",
            "replyMessage": {
                "messageId": "90210",
                "author": {"uid": "target-uid", "nickname": "Miwa"},
                "message": {"type": "sticker", "content": ""},
            },
            "author": {"uid": "sender-uid", "nickname": "SINNER"},
        },
    }))

    assert b.platform.read_requests == []
    assert len(b.platform.sent) == 1
    assert "@Miwa" in b.platform.sent[0][1]
    assert any(
        phrase in b.platform.sent[0][1].casefold()
        for phrase in ("acaricia suavemente", "pasa una mano", "caricia tranquila")
    )

@pytest.mark.parametrize(
    ("original_type", "original_content", "message_id"),
    [
        ("text", "Mensaje normal de prueba", "normal-message-id"),
        ("sticker", "", "sticker-message-id"),
    ],
    ids=["normal-message", "textless-sticker"],
)
def test_social_command_reply_uses_recent_webhook_author_cache(
    original_type, original_content, message_id
):
    b = bot()

    # Capture the author when the original inbound event arrives. This works
    # for normal messages and textless stickers, even if Anarchy's read route
    # later returns 404 for that exact message ID.
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "messageId": message_id,
            "type": original_type,
            "content": original_content,
            "author": {"uid": "original-author-uid", "nickname": "PersonaOriginal"},
        },
    }))

    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "messageId": "interaction-command-id",
            "content": "!acariciar",
            "replyMessageId": message_id,
            "author": {"uid": "command-author-uid", "nickname": "Remitente"},
        },
    }))

    assert b.platform.read_requests == []
    assert len(b.platform.sent) == 1
    assert "@PersonaOriginal" in b.platform.sent[0][1]
    assert any(
        phrase in b.platform.sent[0][1].casefold()
        for phrase in ("acaricia suavemente", "pasa una mano", "caricia tranquila")
    )


def test_recent_reply_author_cache_is_scoped_to_its_room():
    b = bot()
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "other-room",
        "message": {
            "messageId": "same-message-id",
            "type": "sticker",
            "content": "",
            "author": {"uid": "other-room-author", "nickname": "NoDebeUsarse"},
        },
    }))
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "!acariciar",
            "replyMessageId": "same-message-id",
            "author": {"uid": "command-author-uid", "nickname": "Remitente"},
        },
    }))

    assert len(b.platform.sent) == 1
    assert "NoDebeUsarse" not in b.platform.sent[0][1]
    assert "No pude recuperar a quién pertenece" in b.platform.sent[0][1]


def test_mention_command_uses_verified_reply_author_without_native_mentions():
    b = bot()
    b.platform.read_messages["90212"] = {
        "messageId": "90212",
        "content": "hola",
        "author": {"uid": "target-uid", "nickname": "Target"},
    }
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "!mention",
            "replyMessage": {
                "messageId": "90212",
                "author": {"uid": "target-uid", "nickname": "Target"},
            },
            "mentions": [],
            "author": {"uid": "sender-uid", "nickname": "Sender"},
        },
    }))
    assert b.platform.read_requests == []
    assert len(b.platform.sent) == 1
    assert b.platform.sent[0][1].endswith("@Target")



def test_social_command_reply_automatically_targets_quoted_author():
    b = bot()
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "trigger": None,
        "message": {
            "content": "!besar",
            "replyMessage": {
                "messageId": "90210",
                "author": {"uid": "target-uid", "nickname": "Persona X"},
                "message": {"content": "hola"},
            },
            "author": {"uid": "sender-uid", "nickname": "Persona"},
        },
    }))

    assert b.platform.read_requests == []
    assert len(b.platform.sent) == 1
    response = b.platform.sent[0][1]
    assert "quiere realizar la interacción" in response
    assert "¿Aceptas?" in response
    session = b._social_interactions[("r", "sent-1")]
    assert session["target_uid"] == "target-uid"
    assert session["target_name"] == "Persona X"
    assert b.platform.sent_options[0]["buttons"] == [
        {"id": "social_accept", "label": "ACEPTAR"},
        {"id": "social_reject", "label": "RECHAZAR"},
    ]

def test_social_command_reply_uses_embedded_quoted_author_without_extra_api_call():
    b = bot()
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "trigger": None,
        "message": {
            "content": "!besar",
            "replyMessage": {
                "messageId": "90211",
                "content": "hola",
                "author": {"uid": "target-uid", "nickname": "Persona Y"},
            },
            "author": {"uid": "sender-uid", "nickname": "Persona"},
        },
    }))

    assert b.platform.read_requests == []
    assert len(b.platform.sent) == 1
    assert "quiere realizar la interacción" in b.platform.sent[0][1]
    session = b._social_interactions[("r", "sent-1")]
    assert session["target_uid"] == "target-uid"
    assert session["target_name"] == "Persona Y"
    assert b.platform.sent_options[0]["return_message_id"] is True


def test_safe_display_name_normalizes_unicode_and_removes_decorative_marks():
    import unicodedata
    from stella.text import safe_display_name

    decorated = "🪭̸ֱؓ : 茶 𝗥̸꯭ؒ𝗜ֱֱ𝕶̸̸⵿ٟ̀ؒؓ𝗬⵿𝖀⵿ ڄֱٜڅ"
    cleaned = safe_display_name(decorated)

    assert "🪭" in cleaned
    assert "茶" in cleaned
    assert "𝗥" in cleaned
    assert "𝕶" in cleaned
    assert "\u0338" not in cleaned
    assert "\u05b1" not in cleaned
    assert "\u0613" not in cleaned
    assert not any(
        unicodedata.category(char) in {"Mn", "Me"}
        and ord(char) != 0x20E3
        and not (0xFE00 <= ord(char) <= 0xFE0F)
        and not (0xE0100 <= ord(char) <= 0xE01EF)
        for char in cleaned
    )

    # A normal decomposed Spanish accent is composed, not discarded.
    assert safe_display_name("Cafe\u0301") == "Café"
    # Emoji selectors and keycap sequences remain intact.
    assert safe_display_name("❤️ 1️⃣") == "❤️ 1️⃣"


def test_social_action_sends_unicode_decorated_target_with_safe_display_label():
    from stella.text import safe_display_name

    b = bot()
    decorated = "🪭̸ֱؓ : 茶 𝗥̸꯭ؒ𝗜ֱֱ𝕶̸̸⵿ٟ̀ؒؓ𝗬⵿𝖀⵿ ڄֱٜڅ"
    message = {
        "_stella_social_action": "acariciar",
        "author": {"uid": "sender-uid", "nickname": "Emisor"},
        "mentions": [{"uid": "target-uid", "nickname": decorated}],
        "messageId": "source-message",
    }

    asyncio.run(b._social_action(
        "room-1", "sender-uid", "Emisor", "@destinatario", message
    ))

    assert len(b.platform.sent) == 1
    outbound = b.platform.sent[0][1]
    assert "@" + safe_display_name(decorated) in outbound
    assert "\u0338" not in outbound
    assert "\u05b1" not in outbound
    assert "\u0613" not in outbound

def test_unresolvable_explicit_target_never_reuses_verified_replied_author():
    b = bot()
    b._social_interactions = {}
    message = {
        "_stella_social_action": "beso",
        "messageId": "source-message",
        "_stella_reply_target": {
            "uid": "reply-uid",
            "name": "Persona del reply",
        },
    }

    asyncio.run(b._social_action(
        "r", "sender-uid", "Persona", "@OtraPersona", message
    ))

    assert b._social_interactions == {}
    assert "No pude verificar la identidad de esa mención" in b.platform.sent[-1][1]



def test_native_mention_uid_takes_priority_over_reply_author():
    b = bot()
    b._social_interactions = {}
    message = {
        "_stella_social_action": "beso",
        "messageId": "source-message",
        "_stella_reply_target": {"uid": "reply-uid", "name": "Persona del reply"},
        "mentions": [{"uid": "mentioned-uid", "nickname": "OtraPersona"}],
    }
    asyncio.run(b._social_action("r", "sender-uid", "Persona", "", message))
    session = b._social_interactions[("r", "sent-1")]
    assert session["target_uid"] == "mentioned-uid"
    assert session["target_name"] == "OtraPersona"

def test_affinity_and_duel_can_use_the_replied_to_author():
    b = bot()
    b.store.get_affinity = lambda *args: 7
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "!afinidad",
            "replyMessage": {
                "messageId": "90213",
                "author": {"uid": "target-uid", "nickname": "Persona X"},
            },
            "author": {"uid": "sender-uid", "nickname": "Persona"},
        },
    }))
    assert "Afinidad con Persona X" in b.platform.sent[-1][1]
    assert b.platform.read_requests == []

def test_prefixed_command_executes_when_replying_to_another_member():
    b = bot()
    calls = []

    async def capture(*args):
        calls.append(args)

    b._command = capture
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "trigger": None,
        "message": {
            "content": "!ping",
            "replyMessageId": "90220",
            "author": {"uid": "sender-uid", "nickname": "Persona"},
        },
    }))
    assert len(calls) == 1
    assert calls[0][3] == "ping"
    assert b.platform.sent == []


def test_owner_can_activate_and_resume_global_silence_with_natural_language():
    b = bot()

    asyncio.run(
        b.handle_event(
            _message("Stella, activa el silencio global.", "owner")
        )
    )
    assert b.shared_state.values["chat_silence"] == "1"

    asyncio.run(
        b.handle_event(
            _message("Stella, desactiva el silencio global.", "owner")
        )
    )
    assert b.shared_state.values["chat_silence"] == "0"



def test_global_silence_blocks_voice_button_interactions():
    b = bot()
    b.shared_state.values["chat_silence"] = "1"
    b.shared_state.values["chat_silence_until"] = "4102444800"

    asyncio.run(
        b.handle_event({
            "type": "interaction",
            "threadId": "room-a",
            "user": {"uid": "member"},
            "buttonId": "voice-action",
        })
    )

    assert b.voice.interactions == []
    assert b.voice.speech_stopped is True




def test_sleep_social_action_does_not_assume_the_sender_gender():
    b = bot()
    message = {
        "_stella_social_action": "dormir",
        "mentions": [{"uid": "persona-uid", "nickname": "Persona"}],
    }
    asyncio.run(b._social_action("room-a", "owner", "Alex", "@Persona", message))
    first_response = b.platform.sent[-1][1]
    asyncio.run(b._social_action("room-a", "owner", "Alex", "@Persona", message))
    second_response = b.platform.sent[-1][1]
    assert first_response != second_response
    assert "Alex" in first_response and "Persona" in first_response
    assert "Alex" in second_response and "Persona" in second_response
    assert "dormido" not in first_response + second_response
    assert "dormida" not in first_response + second_response

    async def remote_enabled(room_id, uid):
        return True

    b.ai_memory = SimpleNamespace(is_enabled=remote_enabled)
    b.store.set_setting("room-a", "ai_memory_opt_out:member", "1")
    assert asyncio.run(b._ai_memory_enabled("room-a", "member")) is False
    b.store.set_setting("room-a", "ai_memory_opt_out:member", "0")
    assert asyncio.run(b._ai_memory_enabled("room-a", "member")) is True

@pytest.mark.parametrize(("content", "expected"), [
    ("Necesito ayuda, Stella", "Necesito ayuda"),
    ("Oye, Stella, mira esto", "mira esto"),
    ("Tengo una duda, Stella: ¿puedes revisarla?", "Tengo una duda ¿puedes revisarla?"),
    ("¿Puedes ayudarme, Stella?", "¿Puedes ayudarme?"),
    ("Mira esto, Stella", "Mira esto"),
])
def test_stella_call_is_recognized_at_the_start_middle_and_end(content, expected):
    from stella.identity import extract_stella_call

    assert extract_stella_call(content) == expected


def test_plain_name_reference_is_not_a_stella_call():
    from stella.identity import extract_stella_call

    assert extract_stella_call("Hoy hablé con Stella en el chat") is None
    assert extract_stella_call("¿Qué opinas de Stella?") is None


def test_bare_help_in_reply_to_stella_is_not_the_help_command(monkeypatch):
    import stella.bot as bot_module

    b = bot()
    ai_calls = []
    command_calls = []

    async def capture_ai(*args):
        ai_calls.append(args)

    async def capture_command(*args):
        command_calls.append(args)

    b._schedule_ai_assist = lambda *args: ai_calls.append(args)
    b._command = capture_command
    monkeypatch.setattr(bot_module, "interpret_natural_request", lambda _value: None)

    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "Ayuda",
            "replyMessageId": "stella-msg",
            "author": {"uid": "u", "nickname": "Persona"},
        },
    }))

    assert ai_calls == []
    assert command_calls == []
    assert len(b.platform.sent) == 1
    assert "¿Con qué necesitas ayuda?" in b.platform.sent[0][1]


def test_explicit_help_command_still_works_when_replying_to_stella():
    b = bot()
    calls = []

    async def capture_command(*args):
        calls.append(args)

    b._command = capture_command
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "!ayuda",
            "replyMessageId": "stella-msg",
            "author": {"uid": "u", "nickname": "Persona"},
        },
    }))

    assert len(calls) == 1
    assert calls[0][3] == "ayuda"


def test_single_word_insult_in_reply_to_stella_uses_ai_generation(monkeypatch):
    b = bot()
    calls = []

    async def capture_ai(*args):
        calls.append(args)

    b._schedule_ai_assist = lambda *args: calls.append(args)
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "putita",
            "replyMessageId": "stella-msg",
            "author": {"uid": "u", "nickname": "Persona"},
        },
    }))

    assert len(calls) == 1
    assert calls[0][3] == "putita"
    assert calls[0][5] == "insult"
    assert b.platform.sent == []



def test_reply_to_stella_can_be_confirmed_from_webhook_author():
    b = bot()
    b.platform.ids.clear()
    assert asyncio.run(b._is_stella_reply_with_lookup(
        "r", {"replyMessage": {"author": {"uid": "stella-account"}}}
    )) is True
    assert b.platform.read_requests == []

def test_reply_to_another_member_is_not_confirmed_as_stella():
    b = bot()
    b.platform.ids.clear()
    b.platform.read_messages["123457"] = {
        "messageId": "123457",
        "author": {"uid": "other-member"},
    }
    assert asyncio.run(b._is_stella_reply_with_lookup(
        "r", {"replyMessageId": "123457"}
    )) is False


def test_direct_insult_is_forwarded_to_ai_instead_of_local_phrase_bank():
    b = bot()
    ai_calls = []

    async def capture_ai(*args):
        ai_calls.append(args)

    b._schedule_ai_assist = lambda *args: ai_calls.append(args)
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "Stella, putita",
            "author": {"uid": "u", "nickname": "Persona"},
        },
    }))

    assert len(ai_calls) == 1
    assert ai_calls[0][5] == "insult"
    assert b.platform.sent == []


def test_insult_reply_to_stella_uses_ai_from_webhook_reply_author():
    b = bot()
    b.platform.ids.clear()
    ai_calls = []

    async def capture_ai(*args):
        ai_calls.append(args)

    b._schedule_ai_assist = lambda *args: ai_calls.append(args)
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "putita",
            "replyMessage": {
                "messageId": "123458",
                "author": {"uid": "stella-account"},
            },
            "author": {"uid": "u", "nickname": "Persona"},
        },
    }))

    assert len(ai_calls) == 1
    assert ai_calls[0][5] == "insult"
    assert b.platform.sent == []
    assert b.platform.read_requests == []

def test_ai_generated_playful_reply_is_sent_and_saved_to_short_term_history():
    b = bot()

    class FakeAI:
        def __init__(self, answer=None, error=None):
            self.answer = answer
            self.error = error
            self.saved = []
            self.calls = []

        def _history(self, key):
            return []

        def _append_history(self, key, role, content):
            self.saved.append((key, role, content))

        async def generate_playful_response(self, prompt, **kwargs):
            self.calls.append((prompt, kwargs))
            if self.error:
                raise self.error
            return self.answer

    fake = FakeAI(answer="Tu intento de insulto fue bastante triste, imbécil.")
    b.ai_core = fake
    b.ai_memory = None
    b.services = SimpleNamespace(ai_request=object())

    asyncio.run(b._ai_assist(
        "r", "u", "Persona", "Stella, eres una idiota",
        {"messageId": "original"}, "insult",
    ))

    assert len(b.platform.sent) == 1
    assert b.platform.sent[0][1].removeprefix("[C] ") == "Tu intento de insulto fue bastante triste, imbécil."
    assert fake.calls[0][1]["kind"] == "insult"
    assert fake.calls[0][1]["rate_key"] == "u"
    assert fake.saved == []


def test_local_comeback_is_used_only_when_ai_generation_fails():
    from stella.bot import _STELLA_INSULT_COMEBACKS

    b = bot()

    class FailedAI:
        def __init__(self):
            self.saved = []

        def _history(self, key):
            return []

        def _append_history(self, key, role, content):
            self.saved.append((role, content))

        async def generate_playful_response(self, *args, **kwargs):
            raise RuntimeError("Gemini y Groq no están disponibles")

    fake = FailedAI()
    b.ai_core = fake
    b.ai_memory = None
    b.services = SimpleNamespace(ai_request=object())

    asyncio.run(b._ai_assist(
        "r", "u", "Persona", "Stella, putita",
        {"messageId": "original"}, "insult",
    ))

    assert len(b.platform.sent) == 1
    assert b.platform.sent[0][1].removeprefix("[C] ") in _STELLA_INSULT_COMEBACKS
    assert fake.saved[0] == ("user", "Stella, putita")
    assert fake.saved[1][0] == "assistant"

@pytest.mark.parametrize("content", [
    "-jalarlo de la correa-",
    "-darle papitas-",
    "-darle un gansito-",
    "/tomar su taza de té con calma",
])
def test_roleplay_emotes_starting_with_command_symbols_are_not_commands(content):
    b = bot()
    ai_calls = []

    async def capture_ai(*args):
        ai_calls.append(args)

    b._schedule_ai_assist = lambda *args: ai_calls.append(args)
    asyncio.run(b.handle_event(_message(content)))

    assert b.platform.sent == []
    assert ai_calls == []


def test_valid_command_name_with_trailing_punctuation_is_normalized():
    b = bot()
    asyncio.run(b.handle_event(_message("/pasear.")))

    assert len(b.platform.sent) == 1
    assert "Uso: !pasear." in b.platform.sent[0][1]
    assert "Responde al mensaje" in b.platform.sent[0][1]
    assert "@usuario" not in b.platform.sent[0][1]
    assert "No reconozco" not in b.platform.sent[0][1]



def test_stella_account_mention_requires_structured_anarchy_identity():
    b = bot()
    assert b._is_stella_mentioned({
        "mentions": [{"uid": "stella-account", "nickname": "Stella"}]
    })
    assert b._is_stella_mentioned({
        "mentions": [{"uid": "stella-bot", "nickname": "Stella"}]
    })
    assert not b._is_stella_mentioned({
        "mentions": [{"uid": "some-other-account", "nickname": "Other"}]
    })
    assert not b._is_stella_mentioned({"content": "Hola @stella-account"})


def test_documented_message_mention_triggers_the_community_bot(monkeypatch):
    import stella.bot as bot_module

    calls = []
    monkeypatch.setattr(bot_module, "interpret_natural_request", lambda _value: None)
    b = bot()
    async def capture_ai(*args):
        calls.append(args)
    b._schedule_ai_assist = lambda *args: calls.append(args)

    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "r",
        "message": {
            "content": "¿Qué opinas?",
            "mentions": [{"uid": "stella-account", "nickname": "Stella"}],
            "author": {"uid": "sender-uid", "nickname": "Persona"},
        },
    }))

    assert len(calls) == 1
    assert calls[0][3] == "¿Qué opinas?"


def test_structured_mention_parser_uses_only_documented_uid_and_nickname():
    b = bot()
    message = {
        "mentions": [
            {"uid": "target-one", "nickname": "Uno"},
            {"uid": "target-two", "nickname": "Dos"},
        ]
    }
    targets = b._structured_mention_targets(message, "sender-uid")
    assert targets == [
        {"uid": "target-one", "name": "Uno"},
        {"uid": "target-two", "name": "Dos"},
    ]
    assert b._structured_mention_targets({
        "mentions": [{"targetUid": "target-three", "displayName": "Tres"}]
    }, "sender-uid") == []


@pytest.mark.parametrize("uid", [123456789, "123456789"])
def test_anarchy_numeric_and_string_mention_uids_are_parsed_as_command_targets(uid):
    b = bot()
    message = {
        "author": {"uid": "sender-uid"},
        "mentions": [{"uid": uid, "nickname": "Destino"}],
    }

    assert b._structured_mention_targets(message, "sender-uid") == [
        {"uid": "123456789", "name": "Destino"}
    ]
    assert b._mentioned_user(
        message,
        content="!acariciar @Destino",
    ) == ("123456789", "Destino")

def test_boolean_and_empty_numeric_mention_uids_are_rejected():
    b = bot()
    assert b._structured_mention_targets({
        "mentions": [{"uid": True, "nickname": "Destino"}, {"uid": 0, "nickname": "Otro"}]
    }, "sender-uid") == []


def test_nested_anarchy_mention_collections_resolve_command_target():
    b = bot()
    message = {
        "author": {"uid": "sender-uid"},
        "mentions": {"users": [{"uid": 123456789, "nickname": "Destino"}]},
    }

    assert b._structured_mention_targets(message, "sender-uid") == [
        {"uid": "123456789", "name": "Destino"}
    ]
    assert b._mentioned_user(
        message,
        content="!acariciar @Destino",
    ) == ("123456789", "Destino")

def test_numeric_anarchy_mention_from_outer_webhook_is_a_recipient_uid():
    b = bot()
    event = {
        "type": "message",
        "threadId": "room-1",
        "mentions": [{"uid": 123456789, "nickname": "Destino"}],
        "message": {
            "content": "!acariciar @Destino",
            "author": {"uid": "sender-uid", "nickname": "Remitente de prueba"},
        },
    }

    asyncio.run(b.handle_event(event))

    assert len(b.platform.sent) == 1
    assert "Uso:" not in b.platform.sent[0][1]
    assert "@Destino" in b.platform.sent[0][1]


def test_scalar_native_uid_from_outer_webhook_executes_social_command():
    b = bot()
    b.store.get_profile = lambda _uid: (_ for _ in ()).throw(
        AssertionError("profile lookup is not part of recipient resolution")
    )
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "room-1",
        "mentions": ["123456789"],
        "message": {
            "messageId": "command-message",
            "content": "!acariciar @Quimera",
            "author": {"uid": "owner", "nickname": "SINNER"},
        },
    }))
    assert len(b.platform.sent) == 1
    assert "Uso:" not in b.platform.sent[0][1]

def test_multiple_scalar_native_uids_are_preserved_in_anarchy_order():
    b = bot()
    message = {
        "author": {"uid": "sender-uid", "nickname": "SINNER"},
        "mentions": ["111111", "222222"],
    }
    assert b._command_recipients(message, "sender-uid") == [
        {"uid": "111111", "name": "usuario"},
        {"uid": "222222", "name": "usuario"},
    ]

def test_recipient_audit_includes_safe_raw_mention_shape(monkeypatch):
    import stella.bot as bot_module

    events = []
    monkeypatch.setattr(
        bot_module, "audit_event",
        lambda event, **fields: events.append((event, fields)),
    )
    b = bot()
    b.store.get_profile = lambda uid: {"uid": uid}

    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "room-1",
        "message": {
            "messageId": "command-message",
            "content": "!acariciar @Quimera",
            "mentions": [{"account": {"uid": "native-quimera-uid"}}],
            "author": {"uid": "owner", "nickname": "SINNER"},
        },
    }))

    resolutions = [
        fields for event, fields in events
        if event == "chat.recipient.resolution"
    ]
    assert len(resolutions) == 1
    assert resolutions[0]["mention_raw_entry_count"] == 1
    assert "account" in resolutions[0]["mention_raw_entry_keys"]
    assert resolutions[0]["mention_raw_entry_types"] == "dict"
    assert resolutions[0]["resolved_target_uids"] == ["native-quimera-uid"]
    assert resolutions[0]["message_reference"] == "command-message"


def test_bare_mention_name_and_unrelated_metadata_never_become_account_uids():
    b = bot()
    b.store.get_profile = lambda _uid: None
    assert b._structured_mention_targets(
        {"mentions": ["Stella", "Nombre visible"], "nickname": "No es UID"},
        "sender-uid",
    ) == []



def test_mention_command_does_not_duplicate_an_already_visible_native_target():
    b = bot()
    asyncio.run(b._mention_users(
        "r",
        "sender-uid",
        "SINNER",
        "@Jose Antonio ven a ver esto",
        {
            "content": "!mencionar @Jose Antonio",
            "mentions": [{"uid": "target-uid", "nickname": "Jose Antonio"}],
        },
    ))
    assert len(b.platform.sent) == 1
    text = b.platform.sent[0][1]
    assert text.count("@Jose Antonio") == 1
    assert text.endswith("@Jose Antonio ven a ver esto")

def test_mentioned_user_returns_first_native_uid_without_text_matching():
    b = bot()
    message = {
        "author": {"uid": "sender-uid", "nickname": "SINNER"},
        "mentions": [
            {"uid": "first-uid", "nickname": "Jose Antonio"},
            {"uid": "second-uid", "nickname": "Maria"},
        ],
    }
    assert b._mentioned_user(message, content="1000 @Maria") == (
        "first-uid", "Jose Antonio"
    )
    assert b._mentioned_user(message, content="1000") == (
        "first-uid", "Jose Antonio"
    )

def test_mentioned_user_uses_native_uid_without_profile_lookup():
    b = bot()
    b.store.get_profile = lambda _uid: None
    message = {
        "author": {"uid": "sender-uid", "nickname": "SINNER"},
        "mentions": [{"uid": "native-target-uid", "nickname": "José Antonio"}],
    }

    assert b._mentioned_user(
        {**message, "_stella_command": "acariciar"},
        content="!acariciar @Jose Antonio",
    ) == ("native-target-uid", "José Antonio")


def test_native_mention_uid_remains_authoritative_over_visible_name():
    b = bot()
    def forbidden_lookup(*_args):
        raise AssertionError("native Anarchy UID must be the sole identity source")

    b.store.find_user_by_normalized_nickname = forbidden_lookup
    message = {
        "author": {"uid": "sender-uid", "nickname": "SINNER"},
        "_stella_command": "beso",
        "mentions": [{"uid": "native-uid", "nickname": "OtraPersona"}],
    }
    assert b._mentioned_user(message, content="!beso @Destino") == (
        "native-uid", "OtraPersona"
    )

def test_mention_command_includes_the_verified_reply_target_without_reply_wrapper():
    b = bot()

    def forbidden_lookup(*_args):
        raise AssertionError("reply author resolution must not search nicknames")

    b.store.find_user_by_normalized_nickname = forbidden_lookup
    message = {
        "_stella_reply_target": {"uid": "quoted-uid", "name": "Persona citada"}
    }

    targets = b._mention_targets({**message, "content": "hola"}, "sender-uid")
    assert targets == [{"uid": "quoted-uid", "name": "Persona citada"}]



def test_social_action_uses_target_uid_from_the_incoming_mention_event():
    b = bot()
    b._social_interactions = {}
    message = {
        "_stella_social_action": "beso",
        "author": {"uid": "sender-uid", "nickname": "SINNER"},
        "mentions": [{"uid": "native-target-uid", "nickname": "Destino"}],
    }

    asyncio.run(b._social_action(
        "r", "sender-uid", "SINNER", "@Destino", message
    ))

    assert len(b.platform.sent) == 1
    assert "quiere realizar la interacción" in b.platform.sent[0][1]
    session = b._social_interactions[("r", "sent-1")]
    assert session["target_uid"] == "native-target-uid"

@pytest.mark.parametrize("command", ["roast", "acariciar", "ship"])
def test_native_anarchy_mention_uid_is_used_as_command_recipient(command):
    b = bot()
    decorated_name = "𓆩 ! 𝑼𝒔𝒖𝒂𝒓𝒊𝒐_42 ✦"
    message = {
        "messageId": "command-message",
        "content": f"!{command} @{decorated_name}",
        "_stella_command": command,
        "author": {"uid": "sender-uid", "nickname": "Remitente de prueba"},
        "mentions": [{"uid": "real-target-uid", "nickname": decorated_name}],
    }
    from stella.text import safe_display_name
    assert b._command_recipients(message, "sender-uid") == [
        {"uid": "real-target-uid", "name": safe_display_name(decorated_name)}
    ]

def test_reply_target_falls_back_to_exact_room_archive_message_id():
    b = bot()

    class RoomArchive:
        def __init__(self):
            self.calls = []

        async def find_message(self, room_id, message_id):
            self.calls.append((room_id, message_id))
            return {
                "message_id": message_id,
                "event_type": "chat.message.in",
                "actor_uid": "quoted-uid",
                "actor_name": "Persona citada",
            }

    b.room_archive = RoomArchive()
    target = asyncio.run(b._resolve_reply_target(
        "room-1",
        {"replyMessageId": "quoted-message-id"},
        "sender-uid",
    ))

    assert target is None
    assert b.room_archive.calls == []
    assert b.platform.read_requests == []



def test_social_action_uses_archived_reply_author_without_requesting_at_name():
    b = bot()
    class RoomArchive:
        async def find_message(self, room_id, message_id):
            return {
                "message_id": message_id,
                "event_type": "chat.message.in",
                "actor_uid": "quoted-uid",
                "actor_name": "Persona citada",
            }
    b.room_archive = RoomArchive()
    message = {
        "content": "!acariciar",
        "messageId": "command-message-id",
        "replyMessageId": "quoted-message-id",
        "author": {"uid": "sender-uid", "nickname": "Remitente"},
        "_stella_social_action": "acariciar",
    }
    target = asyncio.run(b._resolve_reply_target("room-1", message, "sender-uid"))
    message["_stella_reply_target"] = target
    asyncio.run(b._social_action(
        "room-1", "sender-uid", "Remitente", "", message
    ))
    assert len(b.platform.sent) == 1
    assert "mensaje original" in b.platform.sent[0][1]
    assert b.platform.read_requests == []


def test_unresolved_reply_social_action_does_not_ask_for_visible_at_mention():
    b = bot()
    message = {
        "_stella_social_action": "acariciar",
        "_stella_reply_target_unresolved": True,
        "replyMessageId": "missing-parent",
    }
    asyncio.run(b._social_action(
        "room-1", "sender-uid", "Remitente", "", message
    ))
    assert len(b.platform.sent) == 1
    assert "@usuario" not in b.platform.sent[0][1]
    assert "Escribe el @nombre" not in b.platform.sent[0][1]
    assert "mensaje original" in b.platform.sent[0][1]

def test_reply_target_is_resolved_from_reply_event_without_duplicate_cache():
    b = bot()
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "room-1",
        "message": {
            "messageId": "90211",
            "replyMessage": {
                "messageId": "90210",
                "author": {"uid": "quoted-uid", "nickname": "Persona citada"},
            },
            "content": "!acariciar",
            "author": {"uid": "sender-uid", "nickname": "Remitente de prueba"},
        },
    }))
    cached = getattr(b, "_reply_author_cache", {})
    assert cached[("room-1", "90211")][1] == "sender-uid"
    assert b.platform.read_requests == []
    assert any("@Persona citada" in sent[1] for sent in b.platform.sent)
    assert "Uso:" not in b.platform.sent[-1][1]

@pytest.mark.parametrize(
    "reply_field",
    ["reply", "parentMessage", "replyContext", "messageReply", "referenceMessage"],
)
def test_reply_author_in_outer_webhook_envelope_is_resolved_without_lookup(reply_field):
    b = bot()
    event = {
        "type": "message",
        "threadId": "room-1",
        reply_field: {
            "messageId": "quoted-message",
            "author": {"uid": "quoted-uid", "nickname": "Persona citada"},
        },
        "message": {
            "messageId": "command-message",
            "content": "!acariciar",
            "author": {"uid": "sender-uid", "nickname": "Remitente de prueba"},
        },
    }

    asyncio.run(b.handle_event(event))

    assert b.platform.read_requests == []
    assert any("@Persona citada" in sent[1] for sent in b.platform.sent)
    assert "Uso:" not in b.platform.sent[-1][1]



def test_native_mention_uid_is_used_even_if_visible_label_differs():
    b = bot()
    message = {
        "author": {"uid": "sender-uid", "nickname": "Remitente"},
        "mentions": [{"uid": "native-uid", "nickname": "Native Name"}],
        "content": "!acariciar @Unregistered Name",
    }
    assert b._mentioned_user(message) == ("native-uid", "Native Name")


def test_structured_mention_uid_is_the_target_even_when_label_differs():
    b = bot()
    message = {
        "author": {"uid": "sender-uid"},
        "mentions": [{"uid": "native-uid", "nickname": "Native Name"}],
        "content": "!acariciar @Different Name",
    }
    assert b._mentioned_user(message) == ("native-uid", "Native Name")

def test_native_mention_uid_takes_priority_over_reply_target_for_mencionar():
    b = bot()
    message = {
        "messageId": "command-message",
        "content": "!mencionar",
        "author": {"uid": "sender-uid", "nickname": "Sender"},
        "_stella_reply_target": {"uid": "quoted-uid", "name": "Quoted Author"},
        "mentions": [{"uid": "mentioned-uid", "nickname": "Mentioned"}],
    }
    asyncio.run(b._mention_users("room-1", "sender-uid", "Sender", "", message))
    assert len(b.platform.sent) == 1
    assert "@Mentioned" in b.platform.sent[0][1]
    assert "@Quoted Author" not in b.platform.sent[0][1]

def test_webhook_cannot_inject_internal_reply_target_uid():
    b = bot()

    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "room-1",
        "message": {
            "messageId": "command-message",
            "content": "!acariciar",
            "author": {"uid": "sender-uid", "nickname": "Sender"},
            "_stella_reply_target": {
                "uid": "spoofed-target-uid",
                "name": "Spoofed Target",
            },
        },
    }))

    assert len(b.platform.sent) == 1
    assert "Spoofed Target" not in b.platform.sent[0][1]



def test_native_uid_without_nickname_is_kept_without_profile_lookup():
    b = bot()
    b.store.get_profile = lambda _uid: None
    message = {
        "_stella_command": "acariciar",
        "author": {"uid": "sender-uid", "nickname": "SINNER"},
        "mentions": [{"uid": "real-target-uid"}],
    }
    assert b._mentioned_user(
        message,
        content="!acariciar @𐙚 𝑼𝒔𝒖𝒂𝒓𝒊𝒐_42 ✦",
    ) == ("real-target-uid", "usuario")


def test_ship_receives_both_native_uids_in_anarchy_order():
    b = bot()
    message = {
        "_stella_command": "ship",
        "author": {"uid": "sender-uid", "nickname": "SINNER"},
        "mentions": [
            {"uid": "native-first-uid", "nickname": "Nombre guardado uno"},
            {"uid": "native-second-uid", "nickname": "Nombre guardado dos"},
        ],
    }
    assert b._mention_targets(message, "sender-uid") == [
        {"uid": "native-first-uid", "name": "Nombre guardado uno"},
        {"uid": "native-second-uid", "name": "Nombre guardado dos"},
    ]

def test_pr137_resolver_does_not_promote_unverified_string_mentions_to_uids():
    b = bot()
    b.store.get_profile = lambda _uid: None
    message = {
        "_stella_command": "acariciar",
        "author": {"uid": "sender-uid"},
        "mentions": ["Nombre visible"],
    }

    assert b._mentioned_user(
        message,
        content="!acariciar @Nombre visible",
    ) is None



def test_reply_author_cache_is_short_lived_bounded_and_process_local():
    from stella.bot import _REPLY_AUTHOR_CACHE_MAX_ENTRIES, _REPLY_AUTHOR_CACHE_TTL_SECONDS

    b = bot()
    assert not getattr(b, "_reply_author_cache", {})
    assert callable(getattr(b, "_remember_reply_author", None))
    assert 0 < _REPLY_AUTHOR_CACHE_TTL_SECONDS <= 900
    assert 1 <= _REPLY_AUTHOR_CACHE_MAX_ENTRIES <= 5000


def test_reply_resolution_audit_logs_sender_and_quoted_author_uids(caplog):
    import json
    import logging

    b = bot()
    with caplog.at_level(logging.INFO, logger="stella.audit"):
        target = asyncio.run(b._resolve_reply_target(
            "room-audit",
            {
                "messageId": "command-message-id",
                "replyMessage": {
                    "messageId": "quoted-message-id",
                    "author": {"uid": "quoted-target-uid", "nickname": "Persona citada"},
                },
            },
            "command-sender-uid",
        ))

    assert target == {"uid": "quoted-target-uid", "name": "Persona citada"}
    events = [
        json.loads(record.message)
        for record in caplog.records
        if record.name == "stella.audit" and '"event":"chat.reply_target.resolution"' in record.message
    ]
    assert events
    assert events[-1]["sender_uid"] == "command-sender-uid"
    assert events[-1]["target_uid"] == "quoted-target-uid"
    assert events[-1]["target_uid_available"] is True


def test_native_at_command_audit_logs_sender_and_recipient_uids(caplog):
    import json
    import logging

    b = bot()
    with caplog.at_level(logging.INFO, logger="stella.audit"):
        asyncio.run(b.handle_event({
            "type": "message",
            "threadId": "room-audit",
            "message": {
                "messageId": "mention-command-id",
                "content": "!acariciar @PersonaObjetivo",
                "author": {"uid": "mention-sender-uid", "nickname": "Remitente"},
                "mentions": [{"uid": "mention-target-uid", "nickname": "PersonaObjetivo"}],
            },
        }))

    events = [
        json.loads(record.message)
        for record in caplog.records
        if record.name == "stella.audit" and '"event":"chat.recipient.resolution"' in record.message
    ]
    assert events
    assert events[-1]["sender_uid"] == "mention-sender-uid"
    assert events[-1]["resolved_target_uids"] == ["mention-target-uid"]
    assert events[-1]["native_mention_uids"] == ["mention-target-uid"]


def test_unresolved_reply_audit_logs_sender_and_marks_target_missing(caplog):
    import json
    import logging

    b = bot()
    with caplog.at_level(logging.INFO, logger="stella.audit"):
        asyncio.run(b.handle_event({
            "type": "message",
            "threadId": "room-audit",
            "message": {
                "messageId": "unresolved-command-id",
                "content": "!acariciar",
                "replyMessageId": "missing-parent-reference",
                "author": {"uid": "unresolved-sender-uid", "nickname": "Remitente"},
            },
        }))

    events = [
        json.loads(record.message)
        for record in caplog.records
        if record.name == "stella.audit" and record.message.startswith('{"event":')
    ]
    reply_events = [e for e in events if e.get("event") == "chat.reply_target.resolution"]
    recipient_events = [e for e in events if e.get("event") == "chat.recipient.resolution"]
    assert reply_events and recipient_events
    assert reply_events[-1]["sender_uid"] == "unresolved-sender-uid"
    assert reply_events[-1].get("target_uid") is None
    assert reply_events[-1]["target_uid_available"] is False
    assert recipient_events[-1]["sender_uid"] == "unresolved-sender-uid"
    assert recipient_events[-1]["outcome"] == "unresolved"
    assert recipient_events[-1]["target_count"] == 0


def test_typed_at_command_audit_logs_unresolved_without_profile_lookup(caplog):
    import json
    import logging

    b = bot()

    def forbidden_lookup(*_args):
        raise AssertionError("recipient audit must not resolve a UID from a nickname")

    b.store.find_user_by_normalized_nickname = forbidden_lookup
    with caplog.at_level(logging.INFO, logger="stella.audit"):
        asyncio.run(b.handle_event({
            "type": "message",
            "threadId": "room-audit",
            "message": {
                "messageId": "typed-mention-command-id",
                "content": "!acariciar @PersonaObjetivo",
                "author": {"uid": "typed-sender-uid", "nickname": "Remitente"},
                "mentions": [{"nickname": "PersonaObjetivo"}],
            },
        }))

    events = [
        json.loads(record.message)
        for record in caplog.records
        if record.name == "stella.audit" and '"event":"chat.recipient.resolution"' in record.message
    ]
    assert events
    assert events[-1]["sender_uid"] == "typed-sender-uid"
    assert events[-1]["outcome"] == "unresolved"
    assert events[-1]["source"] == "explicit_mention_unresolved"
    assert events[-1]["target_count"] == 0
    assert "exact_nickname_uids" not in events[-1]




def test_profile_does_not_fall_back_to_requester_for_unresolved_explicit_at():
    b = bot()
    profile_reads = []
    b.store.get_profile = lambda target_uid: profile_reads.append(target_uid) or {
        "uid": target_uid, "nickname": "Profile", "custom_title": "",
        "bio": "", "status": "", "points": 0,
    }
    message = {
        "content": "!perfil @Destino",
        "mentions": [],
        "author": {"uid": "owner", "nickname": "Owner"},
    }

    asyncio.run(b._profile("room", "owner", "Owner", "@Destino", message))

    assert profile_reads == []
    assert "No pude identificar esa cuenta" in b.platform.sent[-1][1]


def test_warnings_does_not_show_global_register_for_unresolved_explicit_at():
    b = bot()
    warning_reads = []
    b.store.warnings = lambda *args: warning_reads.append(args) or []
    message = {
        "content": "!warnings @Destino",
        "mentions": [],
        "author": {"uid": "owner", "nickname": "Owner"},
    }

    asyncio.run(b._warnings("room", "owner", "Owner", "@Destino", message))

    assert warning_reads == []
    assert "No pude verificar esa cuenta" in b.platform.sent[-1][1]

def test_reply_author_alias_fields_are_read_directly_from_the_reply_object():
    b = bot()
    target = asyncio.run(b._resolve_reply_target(
        "room-alias-fields",
        {
            "replyMessage": {
                "author": {
                    "userId": "quoted-user-id",
                    "displayName": "Nombre visible",
                }
            }
        },
        "sender-uid",
    ))
    assert target == {"uid": "quoted-user-id", "name": "Nombre visible"}
    assert not getattr(b, "_reply_author_cache", {})


def test_outer_webhook_reply_author_is_forwarded_to_the_command_message():
    b = bot()
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "room-1",
        "replyMessage": {
            "messageId": "quoted-message-90210",
            "author": {"uid": "quoted-uid", "nickname": "Persona citada"},
        },
        "message": {
            "messageId": "command-message-id",
            "content": "!acariciar",
            "author": {"uid": "sender-uid", "nickname": "Remitente"},
        },
    }))
    assert b.platform.sent
    assert "Uso:" not in b.platform.sent[-1][1]
    cached = getattr(b, "_reply_author_cache", {})
    assert cached[("room-1", "command-message-id")][1] == "sender-uid"

@pytest.mark.parametrize(
    ("native_mentions", "expected_uid", "expected_name"),
    [
        ([{"uid": "native-target-uid", "nickname": "Quimera"}], "native-target-uid", "Quimera"),
        ([{"user": {"userId": "nested-target-uid", "displayName": "Quimera"}}], "nested-target-uid", "Quimera"),
        (["123456789"], "123456789", "Quimera"),
    ],
    ids=["native-object", "nested-user-object", "numeric-scalar-uid"],
)
def test_social_command_end_to_end_uses_verified_anarchy_mention_uid(
    native_mentions, expected_uid, expected_name
):
    b = bot()
    resolved_targets = []
    original_social_action = b._social_action

    async def capture_social_action(room_id, sender_uid, sender_name, args, message):
        resolved_targets.append(b._mentioned_user({**message, "content": args}, content=args))
        await original_social_action(room_id, sender_uid, sender_name, args, message)

    b._social_action = capture_social_action
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "mention-contract-room",
        "message": {
            "messageId": "mention-contract-command",
            "content": "!acariciar @Quimera",
            "author": {"uid": "sender-uid", "nickname": "Remitente"},
            "mentions": native_mentions,
        },
    }))
    assert resolved_targets == [(expected_uid, expected_name)]
    assert len(b.platform.sent) == 1
    assert "Uso:" not in b.platform.sent[0][1]

def test_message_and_reply_ids_never_become_social_command_recipient_uids():
    b = bot()
    message = {
        "messageId": "this-is-a-message-id",
        "replyMessageId": "this-is-a-reply-message-id",
        "author": {"uid": "sender-uid", "nickname": "Remitente"},
        "mentions": [],
    }

    assert b._mentioned_user(
        {**message, "_stella_command": "acariciar"},
        content="!acariciar @Nombre sin verificar",
    ) is None




def test_social_command_uses_opaque_uid_from_anarchy_users_list_without_profile_lookup():
    b = bot()
    b.store.get_profile = lambda _uid: (_ for _ in ()).throw(
        AssertionError("native mention UID must not require profile lookup")
    )
    message = {
        "author": {"uid": "sender-uid", "nickname": "Remitente"},
        "mentions": {"users": ["opaque-target-uid"]},
    }
    assert b._mentioned_user(message) == ("opaque-target-uid", "usuario")


def test_opaque_uid_inside_anarchy_users_list_is_used_as_the_account_uid():
    b = bot()
    b.store.get_profile = lambda _uid: None
    message = {
        "author": {"uid": "sender-uid", "nickname": "Remitente"},
        "mentions": {"users": ["opaque-target-uid"]},
    }
    assert b._mentioned_user(message) == ("opaque-target-uid", "usuario")


def test_webhook_keeps_opaque_scalar_mention_uid_before_command_dispatch():
    b = bot()
    resolved_targets = []

    def forbidden_nickname_lookup(_label):
        raise AssertionError("a native mention UID must not fall back to nickname lookup")

    b.store.find_user_by_normalized_nickname = forbidden_nickname_lookup
    original_social_action = b._social_action

    async def capture_social_action(room_id, sender_uid, sender_name, args, message):
        resolved_targets.append(
            b._mentioned_user({**message, "content": args}, content=args)
        )
        await original_social_action(
            room_id, sender_uid, sender_name, args, message
        )

    b._social_action = capture_social_action
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "mention-contract-room",
        "message": {
            "messageId": "mention-contract-command",
            "content": "!acariciar @Quimera",
            "author": {"uid": "sender-uid", "nickname": "Remitente"},
            # This Anarchy webhook variant sends the native UID as a bare
            # string, rather than an object or a users[] wrapper.
            "mentions": ["opaque-native-target-uid"],
        },
    }))

    assert resolved_targets == [("opaque-native-target-uid", "Quimera")]
    assert len(b.platform.sent) == 1
    assert "Uso:" not in b.platform.sent[0][1]


@pytest.mark.parametrize(
    ("author_fields", "expected_uid"),
    [
        (
            {"author": {"userID": "synthetic-author-user-id", "displayName": "Persona de prueba"}},
            "synthetic-author-user-id",
        ),
        (
            {"uid": "synthetic-top-level-uid", "nickname": "Persona de prueba"},
            "synthetic-top-level-uid",
        ),
    ],
)
def test_inbound_reply_author_cache_uses_the_same_uid_parser_as_commands(author_fields, expected_uid):
    b = bot()

    class RoomArchive:
        def __init__(self):
            self.events = []

        async def enqueue_event(self, room_id, event_type, **fields):
            self.events.append({"room_id": room_id, "event_type": event_type, **fields})
            return True

    b.room_archive = RoomArchive()
    asyncio.run(b.handle_event({
        "type": "message",
        "threadId": "room-1",
        "message": {
            "messageId": "synthetic-original-message-id",
            "content": "Mensaje original de prueba",
            **author_fields,
        },
    }))

    archived = b.room_archive.events[0]
    assert "actor_uid" not in archived

    target = asyncio.run(b._resolve_reply_target(
        "room-1",
        {"replyMessageId": "synthetic-original-message-id"},
        "different-sender-uid",
    ))
    assert target == {"uid": expected_uid, "name": "Persona de prueba"}
    assert "actor_uid" not in archived



def test_unaddressed_clear_hate_statement_gets_one_room_warning_without_ai_activation():
    b = bot()
    scheduled = []
    b._schedule_background = lambda coroutine, label: scheduled.append((coroutine, label))

    async def scenario():
        await b.handle_event({
            "type": "message",
            "threadId": "room-sensitive",
            "message": {
                "messageId": "sensitive-first-message",
                "content": "Odio a todos los gays.",
                "author": {"uid": "member-a", "nickname": "Ana"},
            },
        })
        assert len(scheduled) == 1
        assert scheduled[0][1] == "topic-filter-warning"
        await scheduled[0][0]

    asyncio.run(scenario())
    assert len(b.platform.sent) == 1
    assert b.platform.sent[0][1] == (
        "[C] Advertencia: este mensaje infringe las normas de convivencia. "
        "No continúen con amenazas, ataques discriminatorios ni solicitudes "
        "de contenido sexual explícito."
    )
    assert b.platform.sent[0][2] == "sensitive-first-message"


def test_sensitive_topic_filter_ignores_clear_jokes_in_plain_chat():
    b = bot()
    scheduled = []
    b._schedule_background = lambda coroutine, label: scheduled.append((coroutine, label))

    async def scenario():
        await b.handle_event(_message("JAJAJA, hablemos de religión."))
        await b.handle_event(_message("XD, la orientación sexual, puro meme."))
        assert scheduled == []
        assert b.platform.sent == []

    asyncio.run(scenario())


def test_topic_filter_control_command_is_room_scoped_and_admin_only():
    b = bot()

    asyncio.run(b._command("room-a", "owner", "SINNER", "filtros desactivar", {}))
    assert b.store.get_setting("room-a", "sensitive_topic_filters_enabled", "1") == "0"
    assert "desactivados" in b.platform.sent[-1][1]

    asyncio.run(b._command("room-b", "owner", "SINNER", "filtros activar", {}))
    assert b.store.get_setting("room-b", "sensitive_topic_filters_enabled", "1") == "1"
    assert "activados" in b.platform.sent[-1][1]



def test_sensitive_topic_filter_warns_on_a_clear_threat_in_a_prefixed_plain_message():
    b = bot()
    scheduled = []
    b._schedule_background = lambda coroutine, label: scheduled.append((coroutine, label))

    async def scenario():
        await b.handle_event(_message("-Te voy a matar.-"))
        assert len(scheduled) == 1
        assert scheduled[0][1] == "topic-filter-warning"
        await scheduled[0][0]

    asyncio.run(scenario())
    assert len(b.platform.sent) == 1
    assert b.platform.sent[0][1] == (
        "[C] Advertencia: este mensaje infringe las normas de convivencia. "
        "No continúen con amenazas, ataques discriminatorios ni solicitudes "
        "de contenido sexual explícito."
    )
