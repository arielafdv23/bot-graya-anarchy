from __future__ import annotations

import asyncio

import httpx

from stella.platform import AnarchyClient


def test_get_request_retries_transient_server_error(monkeypatch):
    async def scenario():
        calls = []
        sleeps = []

        async def handler(request):
            calls.append(request.method)
            if len(calls) == 1:
                return httpx.Response(503, json={"error": {"code": "temporarily_unavailable"}})
            return httpx.Response(200, json={"bot": {"uid": "stella"}})

        async def fake_sleep(delay):
            sleeps.append(delay)

        monkeypatch.setattr("stella.platform.asyncio.sleep", fake_sleep)
        client = AnarchyClient("https://api.example.test", "token")
        await client._client.aclose()
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            result = await client.request("GET", "/me")
            assert result["ok"] is True
            assert result["data"]["bot"]["uid"] == "stella"
            assert calls == ["GET", "GET"]
            assert sleeps == [0.5]
        finally:
            await client.close()

    asyncio.run(scenario())


def test_get_request_retries_one_transient_transport_error(monkeypatch):
    async def scenario():
        calls = []
        sleeps = []

        async def handler(request):
            calls.append(request.method)
            if len(calls) == 1:
                raise httpx.ConnectError("temporary connection reset", request=request)
            return httpx.Response(200, json={"ok": True})

        async def fake_sleep(delay):
            sleeps.append(delay)

        monkeypatch.setattr("stella.platform.asyncio.sleep", fake_sleep)
        client = AnarchyClient("https://api.example.test", "token")
        await client._client.aclose()
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            result = await client.request("GET", "/health")
            assert result["ok"] is True
            assert len(calls) == 2
            assert sleeps == [0.5]
        finally:
            await client.close()

    asyncio.run(scenario())


def test_mutating_request_is_not_retried_after_server_error(monkeypatch):
    async def scenario():
        calls = []

        async def handler(request):
            calls.append(request.method)
            return httpx.Response(503, json={"error": {"code": "temporarily_unavailable"}})

        client = AnarchyClient("https://api.example.test", "token")
        await client._client.aclose()
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            result = await client.request("POST", "/threads/1/messages", json_body={"content": "hello"})
            assert result["ok"] is False
            assert result["status"] == 503
            assert calls == ["POST"]
        finally:
            await client.close()

    asyncio.run(scenario())
