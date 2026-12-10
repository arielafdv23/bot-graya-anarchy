from __future__ import annotations

import asyncio
from types import SimpleNamespace

from stella.bot import SOCIAL_ACTION_COMMANDS, StellaBot


def test_interaction_alias_catalogue_has_direct_verbs():
    assert SOCIAL_ACTION_COMMANDS["golpear"] == "golpe"
    assert SOCIAL_ACTION_COMMANDS["patear"] == "patada"
    assert SOCIAL_ACTION_COMMANDS["abofetear"] == "cachetada"
    assert SOCIAL_ACTION_COMMANDS["lamer"] == "lamer"
    assert SOCIAL_ACTION_COMMANDS["nalgada"] == "nalgada"
    assert SOCIAL_ACTION_COMMANDS["nalguear"] == "nalgada"


def test_interaction_aliases_route_to_canonical_actions():
    bot = object.__new__(StellaBot)
    bot.settings = SimpleNamespace(command_prefix="!")
    called = []

    async def capture(room_id, uid, name, args, message):
        called.append((message["_stella_social_action"], args))

    bot._social_action = capture
    bot._mentioned_user = lambda _message: None

    async def scenario():
        await bot._command("room", "member", "Miembro", "golpear @Destino", {})
        await bot._command("room", "member", "Miembro", "patear @Destino", {})

    asyncio.run(scenario())
    assert called == [("golpe", "@Destino"), ("patada", "@Destino")]


NEW_INTERACTIONS = {
    "tomarmano": "tomarmano",
    "tomarlamano": "tomarmano",
    "pasear": "pasear",
    "caminar": "pasear",
    "escuchar": "escuchar",
    "oir": "escuchar",
    "animar": "animar",
    "alentar": "animar",
    "agradecer": "agradecer",
    "dargracias": "agradecer",
    "disculparse": "disculparse",
    "pedirdisculpas": "disculparse",
    "aplaudir": "aplaudir",
    "sonreir": "sonreir",
    "guinar": "guinar",
    "cantar": "cantar",
    "cocinar": "cocinar",
    "compartir": "compartir",
    "arropar": "arropar",
    "peinar": "peinar",
    "lamer": "lamer",
    "nalgada": "nalgada",
    "nalguear": "nalgada",
    "sorprender": "sorprender",
    "brindar": "brindar",
    "dedicar": "dedicar",
    "rescatar": "rescatar",
    "salvar": "rescatar",
    "bromear": "bromear",
    "masajear": "masajear",
    "acurrucar": "acurrucar",
    "despeinar": "despeinar",
    "despedir": "despedir",
    "deciradios": "despedir",
    "recibir": "recibir",
    "darbienvenida": "recibir",
}


def test_new_interactions_are_registered_and_route_to_their_canonical_actions():
    assert all(SOCIAL_ACTION_COMMANDS[alias] == action for alias, action in NEW_INTERACTIONS.items())
    bot = object.__new__(StellaBot)
    bot.settings = SimpleNamespace(command_prefix="!")
    called = []

    async def capture(room_id, uid, name, args, message):
        called.append((message["_stella_social_action"], args))

    bot._social_action = capture
    bot._mentioned_user = lambda _message: None

    async def scenario():
        for alias in NEW_INTERACTIONS:
            await bot._command("room", "member", "Miembro", f"{alias} @Destino", {})

    asyncio.run(scenario())
    assert called == [(action, "@Destino") for action in NEW_INTERACTIONS.values()]


def test_every_new_interaction_has_a_specific_response_or_consent_prompt():
    from stella.bot import CONSENT_REQUIRED_SOCIAL_ACTIONS, SOCIAL_COUNTER_ACTIONS

    bot = object.__new__(StellaBot)
    bot.settings = SimpleNamespace(command_prefix="!")
    bot._social_interactions = {}
    bot.store = SimpleNamespace(add_affinity=lambda *_args: None)
    bot._mentioned_user = lambda message, **_kwargs: ("target-uid", "Destino")
    replies = []

    class Platform:
        async def send_message(self, room_id, content, **kwargs):
            return "prompt-" + str(len(bot._social_interactions) + 1)

    bot.platform = Platform()

    async def reply(room_id, content, message):
        replies.append(content)

    bot._reply = reply

    async def scenario():
        for action in sorted(set(NEW_INTERACTIONS.values())):
            message = {"_stella_social_action": action}
            await bot._social_action("room", "member", "Miembro", "@Destino", message)

    asyncio.run(scenario())
    expected_direct = (
        set(NEW_INTERACTIONS.values())
        - CONSENT_REQUIRED_SOCIAL_ACTIONS
        - SOCIAL_COUNTER_ACTIONS
    )
    assert len(replies) == len(expected_direct)
    assert all("@Destino" in response for response in replies)
    assert all("comparte un momento" not in response for response in replies)
    assert len(bot._social_interactions) == len(
        set(NEW_INTERACTIONS.values()) & CONSENT_REQUIRED_SOCIAL_ACTIONS
    )
    assert len(bot._social_counter_interactions) == len(
        set(NEW_INTERACTIONS.values()) & SOCIAL_COUNTER_ACTIONS
    )


def test_new_social_commands_appear_in_public_help_catalogue():
    from stella.help import build_commands_help_text, filter_commands_help_text

    help_text = filter_commands_help_text(build_commands_help_text("!"), "social")
    for command in (
        "!tomarmano", "!pasear", "!escuchar", "!animar", "!agradecer",
        "!disculparse", "!aplaudir", "!sonreir", "!guinar", "!cantar",
        "!cocinar", "!compartir", "!arropar", "!peinar", "!sorprender",
        "!brindar", "!dedicar", "!rescatar", "!bromear", "!masajear",
        "!acurrucar", "!despeinar", "!despedir", "!recibir", "!lamer",
        "!nalgada|nalguear",
    ):
        assert command in help_text
