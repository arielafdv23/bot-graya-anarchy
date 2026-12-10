from __future__ import annotations

import asyncio
from types import SimpleNamespace

from stella.bot import ECONOMY_COMMANDS, StellaBot, economy_command_blocked


def test_economy_gate_only_applies_to_room_191():
    for command in ECONOMY_COMMANDS:
        assert economy_command_blocked("191", command)
        assert economy_command_blocked(191, command)
        assert not economy_command_blocked("192", command)
        assert not economy_command_blocked("other-room", command)

    # The RP interaction is not a points transfer. Only its "puntos" form
    # is normalized to the restricted owner economy command.
    assert not economy_command_blocked("191", "regalar")
    assert not economy_command_blocked("191", "abrazo")


def test_economy_commands_are_rejected_before_any_handler_runs_in_room_191():
    bot = object.__new__(StellaBot)
    bot.settings = SimpleNamespace(command_prefix="!")
    replies: list[str] = []

    async def reply(room_id, content, message):
        replies.append(content)

    bot._reply = reply

    async def scenario():
        for command in sorted(ECONOMY_COMMANDS):
            await bot._command("191", "member", "Miembro", command, {})
        # The spaced owner command is normalized before the room restriction.
        await bot._command("191", "owner", "Propietario", "regalar puntos 100", {})

    asyncio.run(scenario())

    assert len(replies) == len(ECONOMY_COMMANDS) + 1
    assert all(reply == "La economía está desactivada en esta sala." for reply in replies)


def test_spaced_give_points_command_is_caught_but_rp_regalar_is_not_in_blocklist():
    assert "regalarpuntos" in ECONOMY_COMMANDS
    assert "regalar" not in ECONOMY_COMMANDS
    assert economy_command_blocked("191", "regalarpuntos")
    assert not economy_command_blocked("191", "regalar")
