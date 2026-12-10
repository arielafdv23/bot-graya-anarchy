import asyncio
from types import SimpleNamespace

from stella.bot import StellaBot
from stella.services import StellaServices
from stella.ai_core import StellaAICore


def test_memory_capture_skips_remote_preference_lookup_for_ordinary_message():
    class Memory:
        def extract_explicit_facts(self, value):
            return []

        async def remember_from_message(self, *args):
            raise AssertionError("ordinary messages must not reach Qdrant")

    class Store:
        def get_setting(self, *args):
            return "0"

    bot = object.__new__(StellaBot)
    bot.ai_memory = Memory()
    bot.store = Store()

    result = asyncio.run(bot._remember_ai_facts("room", "member", "Hola, ¿cómo están?"))

    assert result == []


def test_background_work_is_scheduled_without_waiting_for_completion():
    bot = object.__new__(StellaBot)
    completed = []

    async def work():
        await asyncio.sleep(0)
        completed.append(True)

    async def scenario():
        bot._schedule_background(work(), label="test")
        assert not completed
        await asyncio.gather(*bot._background_tasks)
        await asyncio.sleep(0)

    asyncio.run(scenario())
    assert completed == [True]
    assert bot._background_tasks == set()


def test_personal_context_is_restored_in_one_fast_memory_read():
    class Memory:
        def __init__(self):
            self.calls = 0

        async def load_context(self, room_id, uid):
            self.calls += 1
            return (
                [{"role": "user", "content": "Seguimos con el proyecto."}],
                [{"topic": "proyecto", "content": "Atlas"}],
            )

    class Core:
        def __init__(self):
            self.turns = []

        def _history(self, key):
            return self.turns

        def _append_history(self, key, role, content):
            self.turns.append({"role": role, "content": content})

    class Store:
        def get_setting(self, room_id, key, default="0"):
            return "0"

    bot = object.__new__(StellaBot)
    bot.ai_memory = Memory()
    bot.ai_core = Core()
    bot.store = Store()

    facts = asyncio.run(bot._load_ai_context("room", "member", "room:member"))
    assert facts == [{"topic": "proyecto", "content": "Atlas"}]
    assert bot.ai_memory.calls == 1
    assert bot.ai_core.turns == [
        {"role": "user", "content": "Seguimos con el proyecto."}
    ]


def test_gemini_request_spacing_no_longer_adds_a_three_second_floor():
    assert StellaAICore.provider_default_min_interval["Google Gemini"] == 1.0


def test_ai_provider_timeouts_are_short_for_chat_and_expand_for_complex_answers():
    timeout = StellaAICore._request_timeout_seconds

    assert timeout("Google Gemini", 192) == 4.5
    assert timeout("Cloudflare Workers AI", 192) == 4.0
    assert timeout("Groq", 480) == 5.5
    assert timeout("Google Gemini", 1200) > timeout("Google Gemini", 480)
    assert timeout("Cloudflare Workers AI", 1200) > timeout("Cloudflare Workers AI", 480)
    assert timeout("Google Gemini", 1200) <= 12.0
    assert timeout("Google Gemini", 100000) == 12.0


def test_ai_http_requests_reuse_one_keepalive_client(monkeypatch):
    created = []

    class FakeResponse:
        status_code = 200

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.is_closed = False
            self.calls = []
            created.append(self)

        async def request(self, method, url, **kwargs):
            self.calls.append((method, url, kwargs))
            return FakeResponse()

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr("stella.services.httpx.AsyncClient", FakeClient)
    services = StellaServices()

    async def scenario():
        first = await services.ai_request("POST", "https://example.test/first", json={"a": 1})
        second = await services.ai_request("POST", "https://example.test/second", json={"b": 2})
        assert first.status_code == second.status_code == 200
        assert len(created) == 1
        assert len(created[0].calls) == 2
        assert created[0].kwargs["limits"].max_keepalive_connections == 15
        await services.close()
        assert created[0].is_closed

    asyncio.run(scenario())



def test_ai_turns_do_not_block_room_dispatch_and_preserve_each_users_order():
    bot = object.__new__(StellaBot)
    bot._background_tasks = set()
    bot._ai_session_queues = {}
    started = []
    finished = []
    first_started = asyncio.Event()
    other_started = asyncio.Event()
    release_first = asyncio.Event()

    async def fake_ai(room_id, uid, name, prompt, message, playful_kind=None):
        started.append((uid, prompt))
        if prompt == "first":
            first_started.set()
            await release_first.wait()
        elif uid == "other":
            other_started.set()
        finished.append((uid, prompt))

    bot._ai_assist = fake_ai

    async def scenario():
        bot._schedule_ai_assist("room", "member", "Member", "first", {})
        bot._schedule_ai_assist("room", "member", "Member", "second", {})
        bot._schedule_ai_assist("room", "other", "Other", "parallel", {})

        await asyncio.wait_for(first_started.wait(), timeout=0.2)
        await asyncio.wait_for(other_started.wait(), timeout=0.2)
        assert ("member", "second") not in started

        release_first.set()
        await asyncio.gather(*tuple(bot._background_tasks))

        member_order = [prompt for uid, prompt in started if uid == "member"]
        assert member_order == ["first", "second"]
        assert ("member", "second") in finished
        assert ("other", "parallel") in finished
        assert bot._background_tasks == set()
        assert bot._ai_session_queues == {}

    asyncio.run(scenario())


def test_room_end_cancels_queued_ai_responses():
    from types import SimpleNamespace

    bot = object.__new__(StellaBot)
    bot._background_tasks = set()
    bot._ai_session_queues = {}
    bot.ai = SimpleNamespace(_memory={})
    bot.ai_core = SimpleNamespace(_memory={})
    bot._recent = {}
    bot._warned_until = {}
    bot._auto_reply_cooldown = {}
    started = asyncio.Event()
    never = asyncio.Event()

    async def fake_ai(*args):
        started.set()
        await never.wait()

    bot._ai_assist = fake_ai

    async def scenario():
        bot._schedule_ai_assist("room", "member", "Member", "pending", {})
        await asyncio.wait_for(started.wait(), timeout=0.2)
        bot._forget_room("room")
        await asyncio.sleep(0)
        await asyncio.gather(*tuple(bot._background_tasks), return_exceptions=True)
        assert bot._ai_session_queues == {}

    asyncio.run(scenario())


def test_ai_provider_read_timeout_opens_circuit_on_first_timeout(monkeypatch):
    import httpx
    import pytest
    import time

    core = StellaAICore()
    config = {
        "name": "Google Gemini",
        "key": "test-key",
        "url": "https://example.test/generate",
        "model": "test-model",
    }
    monkeypatch.setattr(core, "_primary_provider_config", lambda: dict(config))
    monkeypatch.setattr(core, "_fallback_provider_configs", lambda: [])

    async def timeout_request(*args, **kwargs):
        raise httpx.ReadTimeout("provider timed out")

    monkeypatch.setattr(core, "_request_json_with_provider", timeout_request)
    before = time.monotonic()

    async def scenario():
        with pytest.raises(httpx.ReadTimeout):
            await core._request_json(
                "instructions",
                [{"role": "user", "content": "hola"}],
                object(),
                max_output_tokens=180,
            )

    asyncio.run(scenario())
    state = core._provider_runtime_state["Google Gemini"]
    assert state["cooldown_until"] >= before + 89
    assert core.metrics["ai_provider_timeout_circuit_opened"] == 1

    async def second_request():
        with pytest.raises(RuntimeError, match="IA_PROVEEDORES_EN_ESPERA"):
            await core._request_json(
                "instructions",
                [{"role": "user", "content": "otra consulta"}],
                object(),
                max_output_tokens=180,
            )

    asyncio.run(second_request())
