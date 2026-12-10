from __future__ import annotations

import asyncio

from stella.ai_core import StellaAICore, _provider_error_fields


def test_cloudflare_is_second_fallback_after_gemini(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_AI_GATEWAY_TOKEN", "gateway-test-secret")
    monkeypatch.delenv("STELLA_AI_PRIMARY_PROVIDER", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "gemini-test")
    monkeypatch.setenv("GROQ_API_KEY", "groq-test")
    monkeypatch.setenv("ZAI_API_KEY", "zai-test")

    core = StellaAICore()

    assert core._primary_provider_config()["name"] == "Google Gemini"
    assert [item["name"] for item in core._fallback_provider_configs()] == [
        "Cloudflare Workers AI", "Groq", "Z.AI",
    ]
    diagnostics = core.provider_diagnostics()
    assert diagnostics["cloudflare_configured"] is True
    assert "gateway-test-secret" not in repr(diagnostics)


def test_cloudflare_gateway_can_be_selected_without_cloudflare_api_key(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_AI_GATEWAY_TOKEN", "shared-secret")
    monkeypatch.setenv("STELLA_AI_PRIMARY_PROVIDER", "cloudflare")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("ZAI_API_KEY", raising=False)

    core = StellaAICore()

    assert core.is_enabled is True
    assert core._primary_provider_config()["url"].endswith("/internal/infer")
    assert core._primary_provider_config()["model"] == "@cf/zai-org/glm-4.7-flash"


def test_cloudflare_is_not_selected_without_gateway_secret(monkeypatch):
    monkeypatch.delenv("CLOUDFLARE_AI_GATEWAY_TOKEN", raising=False)
    monkeypatch.delenv("STELLA_AI_PRIMARY_PROVIDER", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "gemini-test")

    assert StellaAICore()._primary_provider_config()["name"] == "Google Gemini"


def test_cloudflare_gateway_uses_bearer_secret_and_chat_completion_shape(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_AI_GATEWAY_TOKEN", "shared-gateway-secret")
    monkeypatch.setenv("STELLA_AI_PRIMARY_PROVIDER", "cloudflare")
    core = StellaAICore()
    captured = {}

    class FakeResponse:
        status_code = 200
        is_success = True
        headers = {}

        @staticmethod
        def json():
            return {
                "choices": [{
                    "message": {
                        "content": (
                            '{"kind":"answer","answer":"Respuesta desde Cloudflare",'
                            '"command":"","args":"","steps":[]}'
                        )
                    }
                }],
                "usage": {"prompt_tokens": 30, "completion_tokens": 8},
            }

    async def fake_request(method, url, **kwargs):
        captured.update({"method": method, "url": url, **kwargs})
        return FakeResponse()

    result = asyncio.run(
        core._request_json_with_provider(
            "Instrucciones de Stella",
            [
                {"role": "user" if index % 2 == 0 else "assistant", "content": f"Mensaje {index}"}
                for index in range(30)
            ],
            fake_request,
            response_mode="action",
            max_input_messages=100,
            max_output_tokens=256,
        )
    )

    assert result["answer"] == "Respuesta desde Cloudflare"
    assert captured["method"] == "POST"
    assert captured["url"].endswith("/internal/infer")
    assert captured["headers"]["Authorization"] == "Bearer shared-gateway-secret"
    assert captured["json"]["model"] == "@cf/zai-org/glm-4.7-flash"
    assert captured["json"]["messages"][0]["role"] == "system"
    assert captured["json"]["messages"][0]["content"].startswith("Instrucciones de Stella")
    assert "objeto JSON válido" in captured["json"]["messages"][0]["content"]
    assert captured["json"]["max_completion_tokens"] == 256
    assert captured["json"]["response_format"] == {"type": "json_object"}
    # The system prompt plus 23 history turns fit the gateway's 24-message cap.
    assert len(captured["json"]["messages"]) == 24
    assert captured["json"]["messages"][-1]["content"] == "Mensaje 29"


def test_flat_cloudflare_errors_are_extracted_for_diagnostics():
    class FakeResponse:
        @staticmethod
        def json():
            return {"error": "invalid_message_role"}

    assert _provider_error_fields(FakeResponse()) == (
        "invalid_message_role", "", "",
    )


def test_cloudflare_is_attempted_immediately_after_gemini_fails(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_AI_GATEWAY_TOKEN", "shared-secret")
    monkeypatch.setenv("GOOGLE_API_KEY", "gemini-test")
    monkeypatch.setenv("GROQ_API_KEY", "groq-test")
    monkeypatch.setenv("ZAI_API_KEY", "zai-test")
    monkeypatch.delenv("STELLA_AI_PRIMARY_PROVIDER", raising=False)
    core = StellaAICore()
    attempted = []

    async def fake_provider_request(*args, **kwargs):
        provider = core._active_provider_config()["name"]
        attempted.append(provider)
        if provider != "Cloudflare Workers AI":
            raise RuntimeError(f"simulated {provider} outage")
        return {
            "kind": "answer",
            "answer": "Respuesta desde Cloudflare",
            "command": "",
            "args": "",
            "steps": [],
        }

    core._request_json_with_provider = fake_provider_request
    result = asyncio.run(
        core._request_json(
            "Instrucciones",
            [{"role": "user", "content": "Consulta"}],
            object(),
        )
    )

    assert attempted == [
        "Google Gemini", "Cloudflare Workers AI",
    ]
    assert result["answer"] == "Respuesta desde Cloudflare"
    assert core._last_provider_summary["name"] == "Cloudflare Workers AI"
    assert core.metrics["ai_provider_failovers"] == 1
