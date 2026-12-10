import asyncio
import random

from stella.bot import StellaBot
from stella.storage import Store


def make_store(tmp_path, balances=(("owner", "Dueño", 0), ("challenger", "Reto", 500), ("target", "Objetivo", 500))):
    store = Store(tmp_path / "economy.sqlite3")
    store.initialize()
    for uid, name, points in balances:
        store.touch_user(uid, name)
        with store._session(store.connect()) as db:
            Store._write_points(db, uid, points)
    return store


def make_bot(store, owner_uid="owner"):
    bot = object.__new__(StellaBot)
    bot.store = store
    bot.settings = type("Settings", (), {"command_prefix": "!", "sinner_uid": owner_uid})()
    bot.replies = []

    async def reply(room_id, content, message):
        bot.replies.append(content)

    bot._reply = reply
    bot._mentioned_user = lambda message: message.get("target") or StellaBot._mentioned_user(bot, message)
    return bot


def test_claim_reward_is_atomic_and_obeys_cooldown(tmp_path):
    store = make_store(tmp_path, (("member", "Miembro", 0),))
    ok, balance = store.claim_reward("member", "daily", 100, 86400)
    assert (ok, balance) == (True, 100)
    ok, remaining = store.claim_reward("member", "daily", 100, 86400)
    assert ok is False
    assert 0 < remaining <= 86400
    assert store.points_balance("member") == 100


def test_claim_reward_missing_profile_does_not_consume_claim(tmp_path):
    store = make_store(tmp_path, ())
    ok, status = store.claim_reward("missing", "daily", 100, 86400)
    assert (ok, status) == (False, -1)
    store.touch_user("missing", "Miembro")
    ok, balance = store.claim_reward("missing", "daily", 100, 86400)
    assert (ok, balance) == (True, 100)


def test_daily_and_work_handlers_deliver_points_and_report_cooldown(tmp_path, monkeypatch):
    store = make_store(tmp_path, (("member", "Miembro", 0),))
    bot = make_bot(store)
    monkeypatch.setattr(random, "randint", lambda low, high: 30)

    asyncio.run(bot._daily("room", "member", "Miembro", "", {"_stella_event_id": "daily-1"}))
    assert store.points_balance("member") == 5000
    assert "+5.000 puntos" in bot.replies[-1]
    asyncio.run(bot._daily("room", "member", "Miembro", "", {}))
    assert "Ya reclamaste" in bot.replies[-1]
    asyncio.run(bot._daily("room", "member", "Miembro", "", {"_stella_event_id": "daily-1"}))
    assert store.points_balance("member") == 5000

    asyncio.run(bot._work("room", "member", "Miembro", "", {"_stella_event_id": "work-1"}))
    assert store.points_balance("member") == 15000
    assert "+10000 puntos" in bot.replies[-1].replace(".", "")
    asyncio.run(bot._work("room", "member", "Miembro", "", {"_stella_event_id": "work-1"}))
    assert store.points_balance("member") == 15000
    assert "ya fue procesado" in bot.replies[-1]
    asyncio.run(bot._work("room", "member", "Miembro", "", {}))
    assert "esperar" in bot.replies[-1]


def test_bet_challenge_parses_stake_and_reserves_it(tmp_path):
    store = make_store(tmp_path)
    bot = make_bot(store)
    message = {"target": ("target", "Objetivo")}
    asyncio.run(bot._bet_challenge("room", "challenger", "Reto", " @Objetivo 125", message))
    assert store.points_balance("challenger") == 375
    row = store.point_wager_history("challenger")[0]
    assert row["stake"] == 125
    assert row["status"] == "pending"
    assert "\\n" not in bot.replies[-1]
    assert "10 rondas" in bot.replies[-1]


def test_bet_accept_runs_ten_rounds_and_settles_tie(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    bot = make_bot(store)
    status, wager_id, _ = store.create_point_wager("room", "challenger", "Reto", "target", "Objetivo", 100)
    assert status == "ok"
    rolls = []

    def fixed_die(low, high):
        rolls.append((low, high))
        return 6

    monkeypatch.setattr(random, "randint", fixed_die)
    asyncio.run(bot._accept_bet("room", "target", "Objetivo", str(wager_id), {}))
    assert len(rolls) == 40
    assert store.points_balance("challenger") == 500
    assert store.points_balance("target") == 500
    assert "/120" in bot.replies[-1]
    assert "EMPATE" in bot.replies[-1]


def test_owner_can_grant_arbitrary_points_and_create_target_profile(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 0),))
    bot = make_bot(store)
    message = {"target": ("new-member", "Nuevo")}
    asyncio.run(bot._give_points("room", "owner", "Dueño", "@Nuevo 900000000", message))
    assert store.points_balance("new-member") == 900000000
    assert "900000000 puntos" in bot.replies[-1]


def test_non_owner_cannot_grant_points(tmp_path):
    store = make_store(tmp_path)
    bot = make_bot(store)
    asyncio.run(bot._give_points("room", "challenger", "Reto", "@Objetivo 5000", {"target": ("target", "Objetivo")}))
    assert store.points_balance("target") == 500
    assert "reservado al propietario" in bot.replies[-1]


def test_owner_grant_rejects_invalid_amount_without_changing_balance(tmp_path):
    store = make_store(tmp_path)
    bot = make_bot(store)
    asyncio.run(bot._give_points("room", "owner", "Dueño", "@Objetivo 0", {"target": ("target", "Objetivo")}))
    assert store.points_balance("target") == 500
    assert "mayor que cero" in bot.replies[-1]


def test_owner_can_grant_points_to_replied_message_target(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 0),))
    bot = make_bot(store)

    async def resolve_reply_target(room_id, message, requester_uid):
        assert room_id == "room"
        assert requester_uid == "owner"
        return {"uid": "reply-target", "name": "Persona citada"}

    bot._resolve_reply_target = resolve_reply_target
    message = {"replyMessageId": "message-123"}
    asyncio.run(
        bot._command(
            "room", "owner", "Dueño", "regalarpuntos 900000000", message
        )
    )

    assert store.points_balance("reply-target") == 900000000
    assert "900000000 puntos" in bot.replies[-1]



def test_owner_grant_is_idempotent_for_retried_anarchy_event(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 0),))
    first = store.grant_points("member", "Miembro", 5000, operation_id="anarchy-event-123")
    retry = store.grant_points("member", "Miembro", 5000, operation_id="anarchy-event-123")

    assert first == ("ok", 5000)
    assert retry == ("ok", 5000)
    assert store.points_balance("member") == 5000



def test_mentioned_user_accepts_single_object_and_nested_native_variants(tmp_path):
    bot = make_bot(make_store(tmp_path, (("owner", "Dueño", 0),)))
    assert StellaBot._mentioned_user(bot, {
        "author": {"uid": "owner"},
        "mentions": {"uid": "target-1", "nickname": "Destino"},
    }) == ("target-1", "Destino")
    assert StellaBot._mentioned_user(bot, {
        "author": {"uid": "owner"},
        "mentions": [{"user": {"userId": "target-2", "displayName": "Otro"}}],
    }) == ("target-2", "Otro")

def test_owner_grant_command_does_not_duplicate_on_webhook_retry(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 0),))
    bot = make_bot(store)
    message = {
        "target": ("member", "Miembro"),
        "_stella_event_id": "delivery-unique-42",
    }
    asyncio.run(bot._give_points("room", "owner", "Dueño", "@Miembro 777", message))
    asyncio.run(bot._give_points("room", "owner", "Dueño", "@Miembro 777", message))

    assert store.points_balance("member") == 777
    assert "777 puntos" in bot.replies[-1]

    
def test_owner_can_grant_points_by_reply_with_thousands_separator(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 0),))
    bot = make_bot(store)

    async def resolve_reply_target(room_id, message, requester_uid):
        assert room_id == "room"
        assert requester_uid == "owner"
        return {"uid": "reply-target", "name": "Persona citada"}

    bot._resolve_reply_target = resolve_reply_target
    message = {"replyMessageId": "quoted-message"}
    asyncio.run(
        bot._command("room", "owner", "Dueño", "regalarpuntos 10,000", message)
    )

    assert store.points_balance("reply-target") == 10000
    assert "10000 puntos" in bot.replies[-1]


def test_owner_grant_accepts_dot_thousands_separator(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 0),))
    bot = make_bot(store)
    message = {"target": ("member", "Miembro")}
    asyncio.run(bot._give_points("room", "owner", "Dueño", "@Miembro 10.000", message))

    assert store.points_balance("member") == 10000
    assert "10000 puntos" in bot.replies[-1]



def test_owner_grant_uses_native_anarchy_mention_uid_even_without_visible_at_text(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 0),))
    bot = make_bot(store)
    message = {
        "author": {"uid": "owner"},
        "mentions": [{"uid": "target-uid", "nickname": "hawks"}],
    }
    asyncio.run(
        bot._command("room", "owner", "Dueño", "regalar puntos 10.000", message)
    )
    assert store.points_balance("target-uid") == 10000


def test_owner_grant_uses_nested_native_anarchy_mention_uid(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 0),))
    bot = make_bot(store)
    message = {
        "author": {"uid": "owner"},
        "mentions": [{"user": {"uid": "target-nested", "nickname": "Destino"}}],
    }
    asyncio.run(
        bot._command("room", "owner", "Dueño", "regalarpuntos 2500", message)
    )
    assert store.points_balance("target-nested") == 2500

def test_owner_grant_uses_native_mention_uid_without_reply(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 0), ("member-uid", "UsuarioDestino_123", 0)))
    bot = make_bot(store)
    message = {
        "content": "!regalarpuntos 1000",
        "mentions": [{"uid": "member-uid", "nickname": "UsuarioDestino_123"}],
    }
    asyncio.run(bot._give_points("room", "owner", "Dueño", "‎‏@UsuarioDestino_123 ‌‬‭1000", message))

    assert store.points_balance("member-uid") == 1000
    assert "Uso:" not in bot.replies[-1]


def test_owner_grant_ignores_invisible_unicode_in_amount(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 0),))
    bot = make_bot(store)
    message = {"target": ("member", "Miembro")}
    asyncio.run(bot._give_points("room", "owner", "Dueño", "‎‏1,000 ‌‬‭", message))

    assert store.points_balance("member") == 1000
    assert store.points_ranking()[0]["points"] == 1000


def test_owner_grant_rejects_formatted_at_label_without_native_uid(tmp_path):
    store = make_store(
        tmp_path,
        (("owner", "Dueño", 0), ("member-uid", "UsuarioDestino_123", 0)),
    )
    bot = make_bot(store)
    message = {
        "content": "!regalarpuntos ‎‏@UsuarioDestino_123 ‌‬‭10,000",
        "mentions": [],
        "_stella_event_id": "explicit-mention-event-100",
    }

    asyncio.run(
        bot._command(
            "room",
            "owner",
            "Dueño",
            "regalarpuntos ‎‏@UsuarioDestino_123 ‌‬‭10,000",
            message,
        )
    )

    assert store.points_balance("member-uid") == 0
    assert store.points_ranking()[0]["points"] == 0
    assert "Uso:" in bot.replies[-1]


def test_owner_can_grant_points_to_self(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 25),))
    bot = make_bot(store)
    asyncio.run(bot._give_self_points("room", "owner", "Dueño", "10,000", {}))
    assert store.points_balance("owner") == 10025
    assert store.points_ranking()[0]["points"] == 10025
    assert "10025" in bot.replies[-1]


def test_non_owner_cannot_grant_points_to_self(tmp_path):
    store = make_store(tmp_path, (("member", "Miembro", 25),))
    bot = make_bot(store)
    asyncio.run(bot._give_self_points("room", "member", "Miembro", "1000", {}))
    assert store.points_balance("member") == 25
    assert "reservado al propietario" in bot.replies[-1]


def test_owner_can_remove_points_from_one_user(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 0), ("target", "Objetivo", 500)))
    bot = make_bot(store)
    bot._mentioned_user = lambda message: ("target", "Objetivo")
    asyncio.run(bot._remove_points("room", "owner", "Dueño", "500", {}))
    assert store.points_balance("target") == 0
    assert store.points_ranking()[0]["points"] == 0


def test_owner_can_clear_all_points_only_with_confirmation(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 100), ("target", "Objetivo", 500)))
    bot = make_bot(store)
    asyncio.run(bot._remove_points("room", "owner", "Dueño", "todos", {}))
    assert store.points_balance("owner") == 100
    assert store.points_balance("target") == 500
    asyncio.run(bot._remove_points("room", "owner", "Dueño", "todos CONFIRMAR", {}))
    assert store.points_balance("owner") == 0
    assert store.points_balance("target") == 0


def test_point_wager_accepts_stake_above_old_limit(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 10_000_000), ("target", "Objetivo", 10_000_000)))
    status, wager_id, balance = store.create_point_wager(
        "room", "owner", "Dueño", "target", "Objetivo", 5_000_000
    )
    assert status == "ok"
    assert wager_id > 0
    assert balance == 5_000_000


def test_roulette_accepts_stake_above_old_limit(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 10_000_000),))
    status, balance = store.settle_roulette("owner", 5_000_000, 10_000_000)
    assert status == "ok"
    assert balance == 15_000_000


def test_roulette_accepts_entire_very_large_balance(tmp_path):
    huge = 10**30
    store = make_store(tmp_path, (("owner", "Dueño", huge),))
    status, balance = store.settle_roulette("owner", huge, huge * 2)
    assert status == "ok"
    assert balance == huge * 2


def test_point_wager_accepts_entire_balance_above_previous_cap(tmp_path):
    huge = 10**30
    store = make_store(tmp_path, (("owner", "Dueño", huge), ("target", "Objetivo", huge)))
    status, wager_id, balance = store.create_point_wager("room", "owner", "Dueño", "target", "Objetivo", huge)
    assert status == "ok"
    assert wager_id > 0
    assert balance == 0


def test_transfer_can_send_entire_balance_above_previous_cap(tmp_path):
    huge = 10**30
    store = make_store(tmp_path, (("owner", "Dueño", huge), ("target", "Objetivo", 5)))
    result = store.transfer_points("owner", "target", huge)
    assert result == "ok"
    assert store.points_balance("owner") == 0
    assert store.points_balance("target") == huge + 5



def test_work_salary_is_10000_every_30_seconds_and_limited_to_50000_per_24h(tmp_path):
    store = make_store(tmp_path, (("member", "Miembro", 0),))
    bot = make_bot(store)
    asyncio.run(bot._work("room", "member", "Miembro", "", {}))
    assert store.points_balance("member") == 10000
    assert "+10000 puntos" in bot.replies[-1]
    status, balance, paid, earned, wait = store.claim_work_reward(
        "member", 10_000, 30, 50_000
    )
    assert status == "cooldown"
    assert balance == 10_000
    assert paid == 0
    assert 0 < wait <= 30

def test_work_daily_cap_pays_only_the_remaining_amount_and_resets(tmp_path, monkeypatch):
    from stella import storage as storage_module

    store = make_store(tmp_path, (("member", "Miembro", 0),))
    clock = [1_800_000_000.0]
    monkeypatch.setattr(storage_module.time, "time", lambda: clock[0])
    for _ in range(142):
        status, _, paid, earned, _ = store.claim_work_reward("member", 350, 60, 50_000)
        assert status == "ok"
        assert paid == 350
        clock[0] += 60
    assert earned == 49_700
    status, balance, paid, earned, _ = store.claim_work_reward("member", 350, 60, 50_000)
    assert status == "ok"
    assert paid == 300
    assert earned == 50_000
    assert balance == 50_000
    clock[0] += 60
    assert store.claim_work_reward("member", 350, 60, 50_000)[0] == "capped"
    clock[0] = 1_800_000_000.0 + 86401
    status, _, paid, earned, _ = store.claim_work_reward("member", 350, 60, 50_000)
    assert status == "ok"
    assert paid == 350
    assert earned == 350


def test_huge_all_in_wager_is_stored_without_sqlite_integer_overflow(tmp_path):
    huge = 10**30
    store = make_store(tmp_path, (("owner", "Dueño", huge), ("target", "Objetivo", huge)))
    status, wager_id, balance = store.create_point_wager("room", "owner", "Dueño", "target", "Objetivo", huge)
    assert status == "ok"
    assert wager_id > 0
    assert balance == 0
    row = store.point_wager_history("owner")[0]
    assert row["stake"] == huge


def test_bank_deposit_and_withdraw_move_points_between_wallet_and_bank(tmp_path):
    store = make_store(tmp_path, (("member", "Miembro", 1000),))
    assert store.deposit_points("member", 400) == ("ok", 600, 400)
    assert store.points_balance("member") == 600
    assert store.bank_balance("member") == 400
    assert store.total_points_balance("member") == 1000
    assert store.withdraw_points("member", 150) == ("ok", 750, 250)
    assert store.total_points_balance("member") == 1000


def test_bank_all_deposit_and_withdraw_and_reject_invalid_values(tmp_path):
    store = make_store(tmp_path, (("member", "Miembro", 250),))
    assert store.deposit_points("member", None) == ("ok", 0, 250)
    # The wallet is empty after depositing everything.
    assert store.deposit_points("member", 1)[0] == "insufficient"
    assert store.deposit_points("member", 0)[0] == "invalid"

    assert store.withdraw_points("member", None) == ("ok", 250, 0)
    # The bank is empty after withdrawing everything.
    assert store.withdraw_points("member", 1)[0] == "insufficient"
    assert store.withdraw_points("member", -1)[0] == "invalid"


def test_bank_operations_are_idempotent_by_anarchy_event_id(tmp_path):
    store = make_store(tmp_path, (("member", "Miembro", 100),))
    first = store.deposit_points("member", 30, operation_id="deposit-event")
    retry = store.deposit_points("member", 30, operation_id="deposit-event")
    assert first == ("ok", 70, 30)
    assert retry == ("ok", 70, 30)
    assert store.total_points_balance("member") == 100
    assert store.withdraw_points("member", 10, operation_id="withdraw-event")[0] == "ok"
    assert store.withdraw_points("member", 10, operation_id="withdraw-event")[0] == "ok"
    assert store.total_points_balance("member") == 100


def test_transfer_is_idempotent_and_preserves_total_wealth(tmp_path):
    store = make_store(tmp_path, (("sender", "Emisor", 100), ("target", "Destino", 20)))
    assert store.transfer_points("sender", "target", 30, operation_id="pay-event") == "ok"
    assert store.transfer_points("sender", "target", 30, operation_id="pay-event") == "ok"
    assert store.points_balance("sender") == 70
    assert store.points_balance("target") == 50


def test_bank_snapshot_and_ranking_include_saved_points(tmp_path):
    store = make_store(tmp_path, (("member", "Miembro", 100), ("other", "Otro", 80)))
    assert store.deposit_points("member", 90)[0] == "ok"
    assert store.points_ranking()[0] == {"nickname": "Miembro", "points": 100}
    profile = store.get_profile("member")
    assert profile["points"] == 10
    assert profile["bank_points"] == 90


def test_remove_bank_points_changes_only_bank_and_is_idempotent(tmp_path):
    store = make_store(tmp_path, (("target", "Objetivo", 500),))
    assert store.deposit_points("target", 350) == ("ok", 150, 350)

    first = store.remove_bank_points("target", 200, operation_id="bank-remove-1")
    second = store.remove_bank_points("target", 200, operation_id="bank-remove-1")

    assert first == ("ok", 150, 150, 200)
    assert second == first
    assert store.points_balance("target") == 150
    assert store.bank_balance("target") == 150
    assert store.total_points_balance("target") == 300


def test_owner_can_remove_everything_from_a_members_bank_without_touching_wallet(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 0), ("target", "Objetivo", 500)))
    assert store.deposit_points("target", 350) == ("ok", 150, 350)
    bot = make_bot(store)
    bot._mentioned_user = lambda message: ("target", "Objetivo")
    message = {"_stella_event_id": "owner-bank-clear-1"}

    asyncio.run(bot._remove_bank_points("room", "owner", "Dueño", "todo", message))

    assert store.bank_balance("target") == 0
    assert store.points_balance("target") == 150
    assert "350 puntos" in bot.replies[-1]
    assert "Cartera intacta: 150" in bot.replies[-1]


def test_non_owner_cannot_remove_points_from_a_members_bank(tmp_path):
    store = make_store(tmp_path, (("member", "Miembro", 500),))
    assert store.deposit_points("member", 300)[0] == "ok"
    bot = make_bot(store)
    bot._mentioned_user = lambda message: ("member", "Miembro")

    asyncio.run(bot._remove_bank_points("room", "member", "Miembro", "todo", {}))

    assert store.bank_balance("member") == 300
    assert "reservado al propietario" in bot.replies[-1]


def test_bank_commands_report_wallet_and_bank_balances(tmp_path):
    store = make_store(tmp_path, (("member", "Miembro", 500),))
    bot = make_bot(store)
    asyncio.run(bot._bank("room", "member", "Miembro", "depositar 200", {}))
    assert store.points_balance("member") == 300
    assert store.bank_balance("member") == 200
    assert "Disponible: 300" in bot.replies[-1]
    asyncio.run(bot._bank("room", "member", "Miembro", "retirar todo", {}))
    assert store.points_balance("member") == 500
    assert store.bank_balance("member") == 0


def test_payment_accepts_formatted_amount_and_is_idempotent(tmp_path):
    store = make_store(tmp_path, (("sender", "Emisor", 100), ("target", "Destino", 0)))
    bot = make_bot(store)
    message = {"target": ("target", "Destino"), "_stella_event_id": "pay-evt-1"}
    asyncio.run(bot._pay("room", "sender", "Emisor", "10.000", message))
    assert store.points_balance("sender") == 100
    assert store.points_balance("target") == 0
    assert "suficientes" in bot.replies[-1].casefold()
    store.grant_points("sender", "Emisor", 20000)
    asyncio.run(bot._pay("room", "sender", "Emisor", "10.000", message))
    asyncio.run(bot._pay("room", "sender", "Emisor", "10.000", message))
    # 100 initial points + 20,000 grant - 10,000 transfer = 10,100.
    assert store.points_balance("sender") == 10100
    assert store.points_balance("target") == 10000



def test_payment_uses_verified_reply_target_when_no_native_mention(tmp_path):
    store = make_store(tmp_path, (("sender", "Emisor", 1000), ("target", "Destino", 0)))
    bot = make_bot(store)
    message = {
        "author": {"uid": "sender"},
        "_stella_reply_target": {"uid": "target", "name": "Destino"},
    }
    asyncio.run(bot._pay("room", "sender", "Emisor", "100", message))
    assert store.points_balance("sender") == 900
    assert store.points_balance("target") == 100


def test_payment_parses_invisible_formatting_with_native_mention_uid(tmp_path):
    store = make_store(
        tmp_path,
        (("sender", "Emisor", 1000), ("member-uid", "UsuarioDestino_123", 0)),
    )
    bot = make_bot(store)
    message = {
        "author": {"uid": "sender"},
        "mentions": [{"uid": "member-uid", "nickname": "UsuarioDestino_123"}],
    }
    asyncio.run(
        bot._pay("room", "sender", "Emisor", "‎‏@UsuarioDestino_123 ‌‬‭100", message)
    )
    assert store.points_balance("sender") == 900
    assert store.points_balance("member-uid") == 100

def test_gift_transfer_wall_entry_and_affinity_are_atomic_and_idempotent(tmp_path):
    store = make_store(tmp_path, (("sender", "Emisor", 100), ("target", "Destino", 0)))
    first = store.send_gift("sender", "Emisor", "target", "Destino", "Un detalle", operation_id="gift-event-1")
    second = store.send_gift("sender", "Emisor", "target", "Destino", "Un detalle", operation_id="gift-event-1")
    assert first == ("ok", 80)
    assert second == first
    assert store.points_balance("sender") == 80
    assert store.points_balance("target") == 20
    assert store.get_affinity("sender", "target") == 2
    gifts = store.received_gifts("target")
    assert len(gifts) == 1
    assert gifts[0]["message"] == "Un detalle"


def test_user_economy_history_and_global_stats_track_wallet_and_bank(tmp_path):
    store = make_store(tmp_path, (("sender", "Emisor", 100), ("target", "Destino", 0)))
    assert store.transfer_points("sender", "target", 25, operation_id="history-pay-1") == "ok"
    assert store.deposit_points("sender", 25, operation_id="history-bank-1")[0] == "ok"
    history = store.economy_transactions_for_user("sender", 10)
    assert len(history) == 2
    assert history[0]["event_type"] == "bank_deposit"
    assert history[0]["bank_delta"] == 25
    assert history[0]["delta"] == -25
    assert history[1]["event_type"] == "transfer"
    assert history[1]["delta"] == -25
    bot = make_bot(store)
    asyncio.run(bot._movements("room", "sender", "Emisor", "", {}))
    assert "Cartera -25" in bot.replies[-1]
    stats = store.economy_stats()
    assert stats["accounts"] == 2
    assert stats["wallet_total"] == 75
    assert stats["bank_total"] == 25
    assert stats["total_wealth"] == 100
    assert stats["transactions"] >= 2


def test_economy_admin_command_is_owner_only_and_shows_global_totals(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 100), ("member", "Miembro", 50)))
    bot = make_bot(store)
    asyncio.run(bot._economy_admin("room", "owner", "Dueño", "", {}))
    assert "ECONOMÍA GLOBAL" in bot.replies[-1]
    assert "Patrimonio total: 150" in bot.replies[-1]
    asyncio.run(bot._economy_admin("room", "member", "Miembro", "", {}))
    assert "reservado al propietario" in bot.replies[-1]




def test_owner_grant_uses_native_mention_uid_before_reply_author(tmp_path):
    store = make_store(
        tmp_path,
        (("owner", "Dueño", 0), ("reply-target", "Destinatario", 0), ("user-l", "L", 0)),
    )
    bot = make_bot(store)
    async def resolve_reply_target(room_id, message, requester_uid):
        return {"uid": "reply-target", "name": "Destinatario"}
    bot._resolve_reply_target = resolve_reply_target
    message = {
        "author": {"uid": "owner"},
        "replyMessageId": "quoted-message",
        "mentions": [{"uid": "user-l", "nickname": "L"}],
    }
    asyncio.run(
        bot._command("room", "owner", "Dueño", "regalarpuntos 10.000", message)
    )
    assert store.points_balance("reply-target") == 0
    assert store.points_balance("user-l") == 10000
    assert "L" in bot.replies[-1]


def test_owner_grant_uses_mention_uid_even_when_reply_author_is_unresolved(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 0), ("user-l", "L", 0)))
    bot = make_bot(store)
    async def unresolved_reply_target(room_id, message, requester_uid):
        return None
    bot._resolve_reply_target = unresolved_reply_target
    message = {
        "author": {"uid": "owner"},
        "replyMessageId": "quoted-message",
        "mentions": [{"uid": "user-l", "nickname": "L"}],
    }
    asyncio.run(bot._command("room", "owner", "Dueño", "regalarpuntos 10", message))
    assert store.points_balance("user-l") == 10

def test_reply_target_keeps_author_from_outer_reply_wrapper(tmp_path):
    store = make_store(
        tmp_path,
        (("owner", "Dueño", 0), ("reply-target", "Destinatario", 0), ("user-l", "L", 0)),
    )
    bot = make_bot(store)
    message = {
        "replyMessage": {
            "author": {"uid": "reply-target", "nickname": "Destinatario"},
            "message": {
                "messageId": "quoted-message",
                "content": "mensaje original",
            },
        },
        "mentions": [{"uid": "user-l", "nickname": "L"}],
    }

    target = asyncio.run(bot._resolve_reply_target("room", message, "owner"))

    assert target == {"uid": "reply-target", "name": "Destinatario"}



def test_owner_grant_uses_native_mention_uid_before_nested_reply_author(tmp_path):
    store = make_store(
        tmp_path,
        (("owner", "Dueño", 0), ("reply-target", "Destinatario", 0), ("user-l", "L", 0)),
    )
    bot = make_bot(store)
    message = {
        "replyMessage": {
            "author": {"uid": "reply-target", "nickname": "Destinatario"},
            "message": {"messageId": "90214", "content": "mensaje original"},
        },
        "mentions": [{"uid": "user-l", "nickname": "L"}],
    }
    asyncio.run(bot._command("room", "owner", "Dueño", "regalarpuntos 10", message))
    assert store.points_balance("user-l") == 10
    assert store.points_balance("reply-target") == 0
    assert "L" in bot.replies[-1]

def test_owner_grant_rejects_unique_typed_at_label_without_native_uid(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 0), ("target", "Target", 0)))
    bot = make_bot(store)
    message = {"content": "!regalarpuntos @Target 500"}

    asyncio.run(bot._give_points("room", "owner", "Dueño", "@Target 500", message))

    assert store.points_balance("target") == 0
    assert "Uso:" in bot.replies[-1]


def test_owner_grant_does_not_choose_between_duplicate_visible_at_labels(tmp_path):
    store = make_store(
        tmp_path,
        (("owner", "Dueño", 0), ("target-1", "Target", 0), ("target-2", "Target", 0)),
    )
    bot = make_bot(store)
    message = {"content": "!regalarpuntos @Target 500"}

    asyncio.run(bot._give_points("room", "owner", "Dueño", "@Target 500", message))

    assert store.points_balance("target-1") == 0
    assert store.points_balance("target-2") == 0
    assert "Uso:" in bot.replies[-1]




def test_owner_grant_uses_native_uid_instead_of_visible_nickname_lookup(tmp_path):
    store = make_store(tmp_path, (("owner", "Dueño", 0), ("member", "Jose Antonio", 0)))
    bot = make_bot(store)
    asyncio.run(
        bot._give_points(
            "room",
            "owner",
            "Dueño",
            "@Jose Antonio 1500",
            {
                "author": {"uid": "owner", "nickname": "Dueño"},
                "mentions": [{"uid": "member", "nickname": "Jose Antonio"}],
            },
        )
    )
    assert store.points_balance("member") == 1500
    assert "Jose Antonio" in bot.replies[-1]


def test_owner_grant_uses_native_mention_before_reply_target(tmp_path):
    store = make_store(
        tmp_path,
        (("owner", "Dueño", 0), ("reply-target", "Persona citada", 0), ("incidental", "Incidental", 0)),
    )
    bot = make_bot(store)
    message = {
        "author": {"uid": "owner"},
        "_stella_reply_target": {"uid": "reply-target", "name": "Persona citada"},
        "mentions": [{"uid": "incidental", "nickname": "Incidental"}],
    }
    asyncio.run(bot._give_points("room", "owner", "Dueño", "250", message))
    assert store.points_balance("reply-target") == 0
    assert store.points_balance("incidental") == 250

def test_work_reward_uses_30_second_cooldown_and_caps_at_50000(tmp_path, monkeypatch):
    store = make_store(tmp_path, (("member", "Miembro", 0),))
    now = [1000.0]
    monkeypatch.setattr("stella.storage.time.time", lambda: now[0])
    for index in range(5):
        status, balance, paid, earned, wait = store.claim_work_reward(
            "member", 10_000, 30, 50_000, operation_id=f"work-{index}"
        )
        assert (status, paid, earned, wait) == ("ok", 10_000, (index + 1) * 10_000, 0)
        assert balance == (index + 1) * 10_000
        now[0] += 30
    status, balance, paid, earned, wait = store.claim_work_reward(
        "member", 10_000, 30, 50_000, operation_id="work-cap"
    )
    assert (status, paid, earned) == ("capped", 0, 50_000)
    assert balance == 50_000


def test_custom_title_shop_charges_once_and_title_is_editable(tmp_path):
    store = make_store(tmp_path, (("member", "Miembro", 1_200_000),))
    assert store.purchase_custom_title("member", 1_000_000, operation_id="shop-1") == ("ok", 200_000)
    assert store.purchase_custom_title("member", 1_000_000, operation_id="shop-1")[0] == "duplicate"
    assert store.purchase_custom_title("member", 1_000_000)[0] == "owned"
    assert store.points_balance("member") == 200_000
    assert store.set_custom_title("member", "La estrella") == ("ok", "La estrella")
    assert store.get_profile("member")["custom_title"] == "La estrella"
    assert store.set_custom_title("member", "x" * 33)[0] == "invalid"
    assert store.set_custom_title("member", "-") == ("ok", "")
    assert store.get_profile("member")["custom_title_unlocked"] == 1


def test_custom_title_purchase_requires_wallet_and_unlock_is_permanent(tmp_path):
    store = make_store(tmp_path, (("member", "Miembro", 999_999),))
    assert store.purchase_custom_title("member")[0] == "insufficient"
    assert store.points_balance("member") == 999_999
    assert store.set_custom_title("member", "Intento")[0] == "locked"


def test_bank_history_and_economy_integrity_scan(tmp_path):
    store = make_store(tmp_path, (("member", "Miembro", 1000),))
    assert store.deposit_points("member", 400, operation_id="bank-deposit-1")[0] == "ok"
    assert store.withdraw_points("member", 100, operation_id="bank-withdraw-1")[0] == "ok"
    rows = store.bank_transactions_for_user("member", 10)
    assert len(rows) == 2
    assert {row["event_type"] for row in rows} == {"bank_deposit", "bank_withdraw"}
    report = store.economy_integrity_check()
    assert report["accounts"] == 1
    assert report["negative_wallets"] == 0
    assert report["negative_banks"] == 0
    assert report["invalid_balances"] == 0
    assert report["legacy_mismatches"] == 0
    assert report["invalid_work_windows"] == 0


def test_bank_operation_id_cannot_be_reused_for_other_operation(tmp_path):
    store = make_store(tmp_path, (("member", "Miembro", 1000),))
    assert store.deposit_points("member", 300, operation_id="reused-id")[0] == "ok"
    before = (store.points_balance("member"), store.bank_balance("member"))
    assert store.withdraw_points("member", 300, operation_id="reused-id")[0] == "duplicate"
    assert (store.points_balance("member"), store.bank_balance("member")) == before


def test_profile_title_commands_and_bank_history_are_routed(tmp_path):
    store = make_store(tmp_path, (("member", "Miembro", 1_100_000),))
    bot = make_bot(store)
    asyncio.run(bot._shop("room", "member", "Miembro", "", {}))
    assert "1.000.000" in bot.replies[-1]
    asyncio.run(bot._shop("room", "member", "Miembro", "comprar titulo", {"_stella_event_id": "shop-route"}))
    assert store.points_balance("member") == 100_000
    asyncio.run(bot._custom_title("room", "member", "Miembro", "Guardiana", {}))
    asyncio.run(bot._profile("room", "member", "Miembro", "", {}))
    assert "Guardiana" in bot.replies[-1]
    asyncio.run(bot._bank("room", "member", "Miembro", "historial", {}))
    assert "movimientos bancarios" in bot.replies[-1]
