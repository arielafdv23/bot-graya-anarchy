from __future__ import annotations

from types import SimpleNamespace

from stella.bot import StellaBot


def make_bot(store=None):
    bot = object.__new__(StellaBot)
    bot.platform = SimpleNamespace(identity={"uid": "stella-bot", "botId": "stella-bot"})

    class ForbiddenStore:
        def get_profile(self, *_args):
            raise AssertionError("recipient resolution must not search profiles")

        def find_user_by_normalized_nickname(self, *_args):
            raise AssertionError("native/reply UID resolution must not perform a fallback lookup")

    bot.store = store if store is not None else ForbiddenStore()
    return bot


def test_native_mention_uid_is_the_recipient_without_profile_lookup():
    bot = make_bot()
    message = {
        "author": {"uid": "sender-uid", "nickname": "Sender"},
        "mentions": {
            "items": [{"user": {"userId": "target-uid", "displayName": "Target"}}]
        },
        "content": "!acariciar @un-texto-distinto",
    }

    assert bot._mentioned_user(message) == ("target-uid", "Target")
    assert bot._command_recipients(message) == [
        {"uid": "target-uid", "name": "Target"}
    ]
    # A handler receives the already-decided result and must not reinterpret @ text.
    assert bot._command_recipients({
        **message, "content": "!acariciar @AnotherName",
    }) == [{"uid": "target-uid", "name": "Target"}]
    assert message["_stella_recipient_resolution"] == {
        "outcome": "resolved",
        "source": "native_mentions",
        "targets": [{"uid": "target-uid", "name": "Target"}],
        "error": None,
    }


def test_reply_author_uid_is_used_when_there_is_no_native_mention():
    bot = make_bot()
    message = {
        "author": {"uid": "sender-uid", "nickname": "Sender"},
        "replyMessage": {
            "id": "quoted-message-id",
            "author": {"userId": "quoted-uid", "displayName": "Quoted"},
        },
    }

    assert bot._mentioned_user(message) == ("quoted-uid", "Quoted")
    assert message["_stella_recipient_resolution"]["source"] == "reply_author"
    assert message["_stella_recipient_resolution"]["targets"] == [
        {"uid": "quoted-uid", "name": "Quoted"}
    ]


def test_anarchy_mention_uid_has_priority_when_reply_and_mention_are_both_present():
    bot = make_bot()
    message = {
        "author": {"uid": "sender-uid"},
        "mentions": [{"uid": "mentioned-uid", "nickname": "Mentioned"}],
        "replyMessage": {
            "author": {"uid": "quoted-uid", "nickname": "Quoted"},
        },
    }

    assert bot._mentioned_user(message) == ("mentioned-uid", "Mentioned")



def test_multiple_native_mentions_are_returned_in_anarchy_order():
    bot = make_bot()
    message = {
        "author": {"uid": "sender-uid"},
        "mentions": [
            {"uid": "first-uid", "nickname": "First"},
            {"uid": "second-uid", "nickname": "Second"},
        ],
    }
    assert bot._command_recipients(message) == [
        {"uid": "first-uid", "name": "First"},
        {"uid": "second-uid", "name": "Second"},
    ]
    # Single-recipient commands use the first UID in Anarchy's mention order.
    assert bot._mentioned_user(message) == ("first-uid", "First")

def test_sender_and_stella_are_never_recipient_targets():
    bot = make_bot()
    message = {
        "author": {"uid": "sender-uid"},
        "mentions": [
            {"uid": "sender-uid", "nickname": "Sender"},
            {"uid": "stella-bot", "nickname": "Stella"},
            {"uid": "target-uid", "nickname": "Target"},
        ],
    }

    assert bot._command_recipients(message) == [
        {"uid": "target-uid", "name": "Target"}
    ]


def test_mention_to_stella_does_not_block_verified_reply_author_fallback():
    bot = make_bot()
    message = {
        "author": {"uid": "sender-uid", "nickname": "Sender"},
        "mentions": [{"uid": "stella-bot", "nickname": "Stella"}],
        "replyMessage": {"author": {"uid": "quoted-uid", "nickname": "Quoted"}},
    }

    assert bot._command_recipients(message) == [
        {"uid": "quoted-uid", "name": "Quoted"}
    ]
    assert message["_stella_recipient_resolution"]["source"] == "reply_author"


def test_malformed_member_mention_is_not_hidden_by_stella_self_mention():
    bot = make_bot()
    message = {
        "author": {"uid": "sender-uid", "nickname": "Sender"},
        "mentions": [
            {"uid": "stella-bot", "nickname": "Stella"},
            {"nickname": "Unresolved member"},
        ],
        "replyMessage": {"author": {"uid": "quoted-uid", "nickname": "Quoted"}},
    }

    assert bot._command_recipients(message) == []
    assert message["_stella_recipient_resolution"]["source"] == "native_mention_unresolved"
    assert message["_stella_recipient_resolution"]["error"] == "native_mention_missing_user_uid"


def test_visible_at_name_without_native_uid_never_uses_profile_lookup():
    class ForbiddenLookup:
        def find_user_by_normalized_nickname(self, *_args):
            raise AssertionError("recipient identity must never come from a profile nickname")

    bot = make_bot(store=ForbiddenLookup())
    message = {
        "author": {"uid": "sender-uid"},
        "mentions": [],
        "content": "!acariciar @Destino",
    }

    assert bot._command_recipients(message) == []


def test_explicit_unresolved_at_never_falls_back_to_verified_reply_author():
    bot = make_bot()
    message = {
        "author": {"uid": "sender-uid"},
        "mentions": [],
        "content": "!acariciar @Juan",
        "replyMessage": {"author": {"uid": "reply-uid", "nickname": "Pedro"}},
    }

    assert bot._command_recipients(message) == []
    resolution = message.get("_stella_recipient_resolution")
    assert resolution == {
        "outcome": "unresolved",
        "source": "explicit_mention_unresolved",
        "targets": [],
        "error": "explicit_mention_missing_native_uid",
    }


def test_malformed_native_mention_payload_never_falls_back_to_reply_author():
    bot = make_bot()
    message = {
        "author": {"uid": "sender-uid"},
        "mentions": [{"nickname": "No UID"}],
        "replyMessage": {"author": {"uid": "reply-uid", "nickname": "Pedro"}},
    }

    assert bot._command_recipients(message) == []
    assert message["_stella_recipient_resolution"]["source"] == "native_mention_unresolved"
    assert message["_stella_recipient_resolution"]["error"] == "native_mention_missing_user_uid"


def test_social_command_does_not_resolve_reply_when_explicit_at_is_unverified():
    import asyncio

    bot = make_bot()
    bot.settings = SimpleNamespace(command_prefix="!", sinner_uid="owner")
    captured = []

    async def forbidden_reply_lookup(*_args):
        raise AssertionError("an unresolved explicit @ must block reply fallback")

    async def capture_social_action(room_id, sender_uid, sender_name, args, message):
        captured.append(bot._mentioned_user(message))

    bot._resolve_reply_target = forbidden_reply_lookup
    bot._social_action = capture_social_action
    message = {
        "content": "!acariciar @Destino",
        "replyMessageId": "quoted-message-id",
        "author": {"uid": "sender-uid", "nickname": "Sender"},
        "mentions": [],
    }

    asyncio.run(bot._command(
        "room", "sender-uid", "Sender", "acariciar @Destino", message
    ))
    assert captured == [None]


def test_reply_message_id_alone_is_not_a_user_uid():
    bot = make_bot()
    message = {
        "author": {"uid": "sender-uid"},
        "replyMessageId": "quoted-message-id",
    }

    assert bot._mentioned_user(message) is None
    assert bot._command_recipients(message) == []



def test_command_prefers_native_uid_and_skips_reply_lookup():
    bot = make_bot()
    bot.settings = SimpleNamespace(command_prefix="!", sinner_uid="owner")
    captured = []

    async def forbidden_reply_lookup(*_args):
        raise AssertionError("valid Anarchy mention must skip reply lookup")

    async def capture_social_action(room_id, sender_uid, sender_name, args, message):
        captured.append(bot._mentioned_user(message))

    bot._resolve_reply_target = forbidden_reply_lookup
    bot._social_action = capture_social_action
    message = {
        "replyMessageId": "quoted-message-id",
        "mentions": [{"uid": "mentioned-uid", "nickname": "Mentioned"}],
    }

    import asyncio
    asyncio.run(bot._command(
        "room", "sender-uid", "Sender", "acariciar @Mentioned", message
    ))
    assert captured == [("mentioned-uid", "Mentioned")]


def test_reply_target_cannot_be_the_sender_or_stella():
    bot = make_bot()
    sender_reply = {
        "author": {"uid": "sender-uid"},
        "_stella_reply_target": {"uid": "sender-uid", "name": "Sender"},
    }
    stella_reply = {
        "author": {"uid": "sender-uid"},
        "_stella_reply_target": {"uid": "stella-bot", "name": "Stella"},
    }

    assert bot._mentioned_user(sender_reply) is None
    assert bot._mentioned_user(stella_reply) is None


def test_native_opaque_string_uid_beats_a_different_visible_at_label():
    bot = make_bot()
    message = {
        "author": {"uid": "sender-uid"},
        "content": "!acariciar @VisibleName",
        "mentions": ["opaque-target-uid"],
    }
    assert bot._mentioned_user(message) == ("opaque-target-uid", "VisibleName")


def test_author_display_name_is_safe_but_raw_name_remains_available_for_storage():
    raw_name = f"Name{chr(96)}*_[C]{chr(10)}Other"
    message = {
        "author": {"uid": "sender-uid", "nickname": raw_name},
    }
    assert StellaBot._author(message) == ("sender-uid", "Nameˋ＊＿［C］ Other")
    assert StellaBot._author_raw(message) == ("sender-uid", raw_name)


def test_new_social_actions_use_the_shared_native_mention_uid_resolver():
    import asyncio

    bot = make_bot()
    bot.settings = SimpleNamespace(command_prefix="!", sinner_uid="owner-uid")
    captured = []

    async def forbidden_reply_lookup(*_args):
        raise AssertionError("native Anarchy mentions must skip reply lookup")

    async def capture_social_action(room_id, sender_uid, sender_name, args, message):
        captured.append((
            message["_stella_social_action"],
            bot._mentioned_user(message),
        ))

    bot._resolve_reply_target = forbidden_reply_lookup
    bot._social_action = capture_social_action

    async def scenario():
        for command, canonical in (
            ("lamer", "lamer"),
            ("nalgada", "nalgada"),
            ("nalguear", "nalgada"),
        ):
            message = {
                "author": {"uid": "sender-uid"},
                "mentions": [{"uid": "target-uid", "nickname": "Target"}],
                "replyMessageId": "quoted-message-id",
            }
            await bot._command(
                "room", "sender-uid", "Sender", f"{command} @Target", message
            )

    asyncio.run(scenario())
    assert captured == [
        ("lamer", ("target-uid", "Target")),
        ("nalgada", ("target-uid", "Target")),
        ("nalgada", ("target-uid", "Target")),
    ]


def test_new_social_actions_use_the_shared_reply_author_uid_resolver():
    import asyncio

    bot = make_bot()
    bot.settings = SimpleNamespace(command_prefix="!", sinner_uid="owner-uid")
    captured = []

    async def resolve_reply_target(*_args):
        return {"uid": "reply-target-uid", "name": "ReplyTarget"}

    async def capture_social_action(room_id, sender_uid, sender_name, args, message):
        captured.append((
            message["_stella_social_action"],
            bot._mentioned_user(message),
        ))

    bot._resolve_reply_target = resolve_reply_target
    bot._social_action = capture_social_action

    async def scenario():
        for command, canonical in (
            ("lamer", "lamer"),
            ("nalgada", "nalgada"),
            ("nalguear", "nalgada"),
        ):
            message = {"replyMessageId": "quoted-message-id"}
            await bot._command(
                "room", "sender-uid", "Sender", command, message
            )

    asyncio.run(scenario())
    assert captured == [
        ("lamer", ("reply-target-uid", "ReplyTarget")),
        ("nalgada", ("reply-target-uid", "ReplyTarget")),
        ("nalgada", ("reply-target-uid", "ReplyTarget")),
    ]
