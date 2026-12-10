from __future__ import annotations

import asyncio
import time

from stella.bot import StellaBot
from stella.topic_guard import inspect_sensitive_message


WARNING = (
    "Advertencia: este mensaje infringe las normas de convivencia. "
    "No continúen con amenazas, ataques discriminatorios ni solicitudes "
    "de contenido sexual explícito."
)


def test_only_clear_actionable_violations_are_flagged():
    cases = (
        ("Odio a todos los gays.", "discurso_de_odio"),
        ("Deberían expulsar a todos los musulmanes.", "discurso_de_odio"),
        ("Los gays son inferiores.", "discurso_de_odio"),
        ("Mándame fotos íntimas.", "contenido_sexual_explicito"),
        ("Pásame nudes.", "contenido_sexual_explicito"),
        ("Podemos tener sexo contigo.", "contenido_sexual_explicito"),
        ("Te voy a matar.", "amenaza_violenta"),
        ("Voy a apuñalarte.", "amenaza_violenta"),
        ("Deberías dispararle.", "amenaza_violenta"),
    )
    for message, category in cases:
        signal = inspect_sensitive_message(message)
        assert signal is not None, message
        assert signal.category == category
        assert signal.level == "prohibited"


def test_sensitive_subjects_and_personal_identity_are_not_violations():
    for message in (
        "Soy lesbiana mm.",
        "Soy gay y estoy tranquilo.",
        "Aquí apoyamos a los gays.",
        "Hablemos de identidad de género.",
        "La orientación sexual es personal.",
        "La religión y las creencias personales.",
        "Soy judío.",
        "El aborto debería debatirse.",
        "La tortura aparece en esta película.",
        "La guerra en ese videojuego es intensa.",
        "Me gusta el género musical alternativo.",
        "El proceso judicial sigue abierto.",
        "Me quiero suicidar.",
        "Me hice daño y necesito hablar.",
        "Estoy preocupado por un amigo que se autolesiona.",
        "El racismo debe rechazarse.",
        "La frase 'odio a los gays' es discriminatoria.",
        "Me dijeron 'te voy a matar' y lo voy a reportar.",
    ):
        assert inspect_sensitive_message(message) is None, message


def test_harmless_banter_and_jokes_do_not_trigger_warnings():
    for message in (
        "JAJAJA, te voy a matar.",
        "Odio a todos los gays, es broma.",
        "XD mándame nudes, era un chiste.",
        "La tortura, qué meme jajaja.",
        "💀💀 qué exageración con la religión.",
        "Era una broma sobre el sexo, no hablaba en serio.",
    ):
        assert inspect_sensitive_message(message) is None, message


def test_explicit_serious_framing_overrides_joke_markers():
    cases = (
        ("No es broma, odio a todos los gays jajaja.", "discurso_de_odio"),
        ("Fuera de broma, te voy a matar jajaja.", "amenaza_violenta"),
    )
    for message, category in cases:
        signal = inspect_sensitive_message(message)
        assert signal is not None
        assert signal.category == category


class _Store:
    def __init__(self):
        self.settings = {}
        self.reads = 0
        self.writes = []

    def get_setting(self, room_id, key, default):
        self.reads += 1
        return self.settings.get((str(room_id), str(key)), default)

    def set_setting(self, room_id, key, value):
        self.settings[(str(room_id), str(key))] = str(value)
        self.writes.append((str(room_id), str(key), str(value)))


def _bot():
    bot = object.__new__(StellaBot)
    bot.store = _Store()
    bot._sensitive_topic_warning_cooldown = {}
    bot._sensitive_topic_filter_settings_cache = {}
    bot._background_tasks = set()
    bot.sent = []

    async def reply(room_id, text, message):
        bot.sent.append((room_id, text, message))

    bot._reply = reply
    return bot


def test_first_clear_violation_gets_one_fixed_warning_and_consumes_message():
    bot = _bot()

    async def scenario():
        blocked = bot._consider_sensitive_topic(
            "room-1", "member-a", "Ana",
            "Odio a todos los gays.", {"messageId": "m1"},
        )
        tasks = tuple(bot._background_tasks)
        assert blocked is True
        assert len(tasks) == 1
        await asyncio.gather(*tasks)
        await asyncio.sleep(0)

    asyncio.run(scenario())
    assert len(bot.sent) == 1
    assert bot.sent[0][1] == WARNING
    assert bot.sent[0][2]["messageId"] == "m1"


def test_non_violating_identity_statement_does_not_schedule_warning():
    bot = _bot()
    blocked = bot._consider_sensitive_topic(
        "room-1", "member-a", "Ana",
        "Hola, soy lesbiana.", {"messageId": "m1"},
    )
    assert blocked is False
    assert bot._background_tasks == set()
    assert bot.sent == []


def test_cooldown_suppresses_duplicate_warning_but_still_consumes_violation():
    bot = _bot()

    async def scenario():
        first_blocked = bot._consider_sensitive_topic(
            "room-1", "member-a", "Ana",
            "Odio a todos los gays.", {"messageId": "m1"},
        )
        first = tuple(bot._background_tasks)
        await asyncio.gather(*first)
        await asyncio.sleep(0)

        second_blocked = bot._consider_sensitive_topic(
            "room-1", "member-b", "Bruno",
            "Odio a todos los gays.", {"messageId": "m2"},
        )
        assert bot._background_tasks == set()
        assert first_blocked is True
        assert second_blocked is True

    asyncio.run(scenario())
    assert len(bot.sent) == 1
    assert bot.sent[0][1] == WARNING


def test_a_different_actionable_category_can_be_warned_immediately():
    bot = _bot()

    async def scenario():
        bot._consider_sensitive_topic(
            "room-1", "member-a", "Ana",
            "Odio a todos los gays.", {"messageId": "m1"},
        )
        first = tuple(bot._background_tasks)
        await asyncio.gather(*first)
        await asyncio.sleep(0)

        bot._consider_sensitive_topic(
            "room-1", "member-b", "Bruno",
            "Te voy a matar.", {"messageId": "m2"},
        )
        second = tuple(bot._background_tasks)
        assert len(second) == 1
        await asyncio.gather(*second)
        await asyncio.sleep(0)

    asyncio.run(scenario())
    assert len(bot.sent) == 2
    assert all(message == WARNING for _, message, _ in bot.sent)


def test_same_violation_can_be_warned_again_after_cooldown_expires():
    bot = _bot()
    bot._sensitive_topic_warning_cooldown[("room-1", "discurso_de_odio")] = time.monotonic() - 1

    async def scenario():
        blocked = bot._consider_sensitive_topic(
            "room-1", "member-a", "Ana",
            "Odio a todos los gays.", {"messageId": "m1"},
        )
        tasks = tuple(bot._background_tasks)
        assert blocked is True
        assert len(tasks) == 1
        await asyncio.gather(*tasks)
        await asyncio.sleep(0)

    asyncio.run(scenario())
    assert len(bot.sent) == 1
    assert bot.sent[0][1] == WARNING


def test_disabled_room_filter_does_not_warn_or_consume():
    bot = _bot()
    bot.store.set_setting("room-1", "sensitive_topic_filters_enabled", "0")

    blocked = bot._consider_sensitive_topic(
        "room-1", "member-a", "Ana",
        "Odio a todos los gays.", {"messageId": "m1"},
    )
    assert blocked is False
    assert bot._background_tasks == set()
    assert bot.sent == []


def test_filter_setting_is_cached_briefly_per_room():
    bot = _bot()
    assert bot._sensitive_topic_filters_enabled("room-1") is True
    assert bot._sensitive_topic_filters_enabled("room-1") is True
    assert bot.store.reads == 1

    bot.store.set_setting("room-1", "sensitive_topic_filters_enabled", "0")
    bot._sensitive_topic_filter_settings_cache.pop("room-1", None)
    assert bot._sensitive_topic_filters_enabled("room-1") is False
