from __future__ import annotations

import httpx

from stella.economy_memory import QdrantEconomyMemory
from stella.storage import Store


class FakeQdrantClient:
    def __init__(self):
        self.points = {}
        self.closed = False

    def get(self, url, *, headers=None, params=None):
        request = httpx.Request("GET", url)
        if "/points/" in url:
            point_id = url.rsplit("/", 1)[-1]
            point = self.points.get(point_id)
            if point is None:
                return httpx.Response(404, request=request, json={"status": "not found"})
            return httpx.Response(200, request=request, json={"result": point})
        return httpx.Response(
            200,
            request=request,
            json={"result": {"config": {"params": {"vectors": {"size": 1}}}}},
        )

    def put(self, url, *, headers=None, params=None, json=None):
        request = httpx.Request("PUT", url)
        if url.endswith("/points"):
            for point in (json or {}).get("points", []):
                self.points[str(point["id"])] = point
        return httpx.Response(200, request=request, json={"result": {"operation_id": 1}})

    def post(self, url, *, headers=None, json=None):
        request = httpx.Request("POST", url)
        if url.endswith("/points/scroll"):
            return httpx.Response(
                200,
                request=request,
                json={"result": {"points": list(self.points.values()), "next_page_offset": None}},
            )
        return httpx.Response(200, request=request, json={"result": []})

    def close(self):
        self.closed = True


def test_qdrant_economy_bootstraps_and_restores_exact_unbounded_balances(tmp_path, monkeypatch):
    monkeypatch.setenv("QDRANT_URL", "https://qdrant.example")
    monkeypatch.setenv("QDRANT_API_KEY", "qdrant-test")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_EMBEDDING_API_KEY", raising=False)

    source = Store(tmp_path / "source.sqlite3")
    source.initialize()
    source.touch_user("member-1", "Miembro")
    huge_balance = 10**120
    assert source.grant_points("member-1", "Miembro", huge_balance) == ("ok", huge_balance)

    client = FakeQdrantClient()
    memory = QdrantEconomyMemory(client=client)
    result = memory.restore_or_bootstrap(source)

    assert result["mode"] == "bootstrap"
    assert memory.ready is True
    assert any(
        point["payload"].get("kind") == "user"
        and point["payload"].get("points_text") == str(huge_balance)
        and "expires_at" not in point["payload"]
        for point in client.points.values()
    )

    # A live mutation writes the exact snapshot and append-only transaction to Qdrant.
    source.economy_memory = memory
    updated_balance = huge_balance + 777
    assert source.grant_points(
        "member-1", "Miembro", 777, operation_id="grant-live-1"
    ) == ("ok", updated_balance)
    work_status, _, work_paid, _, _ = source.claim_work_reward("member-1", 350, 60, 50_000)
    assert (work_status, work_paid) == ("ok", 350)
    assert any(
        point["payload"].get("kind") == "transaction"
        and point["payload"].get("operation_id") == "grant-live-1"
        for point in client.points.values()
    )

    restored = Store(tmp_path / "restored.sqlite3")
    restored.initialize()
    second_memory = QdrantEconomyMemory(client=client)
    result = second_memory.restore_or_bootstrap(restored)

    assert result["mode"] == "restored"
    assert restored.points_balance("member-1") == updated_balance + 350
    assert restored.get_profile("member-1")["nickname"] == "Miembro"
    history = restored.economy_transactions_for_user("member-1", 10)
    assert any(row["event_type"] == "owner_grant" and row["delta"] == 777 for row in history)
    assert any(row["event_type"] == "work" and row["delta"] == 350 for row in history)
    with restored._session(restored.connect()) as db:
        window = db.execute("SELECT earned FROM work_reward_windows WHERE uid='member-1'").fetchone()
        assert int(window["earned"]) == 350
    assert second_memory.ready is True
    memory.close()
    second_memory.close()


class EmbeddingFallbackEconomyClient:
    def __init__(self):
        self.keys = []

    def post(self, url, *, headers=None, json=None):
        self.keys.append(headers["x-goog-api-key"])
        request = httpx.Request("POST", url)
        if len(self.keys) == 1:
            return httpx.Response(401, request=request, json={"error": {"message": "invalid key"}})
        return httpx.Response(
            200, request=request,
            json={"embedding": {"values": [0.5] * 768}},
        )


def test_economy_semantic_embedding_falls_back_to_other_google_key(monkeypatch):
    monkeypatch.setenv("QDRANT_URL", "https://qdrant.example")
    monkeypatch.setenv("QDRANT_API_KEY", "qdrant-test")
    monkeypatch.setenv("GEMINI_EMBEDDING_API_KEY", "invalid-dedicated")
    monkeypatch.setenv("GOOGLE_API_KEY", "valid-google")
    client = EmbeddingFallbackEconomyClient()
    memory = QdrantEconomyMemory(client=client)

    vector = memory._embed_summary("evento económico de prueba")

    assert vector == [0.5] * 768
    assert client.keys == ["invalid-dedicated", "valid-google"]
    assert memory.gemini_key == "valid-google"
    memory.close()


def test_qdrant_restores_custom_profile_title_and_unlock(tmp_path, monkeypatch):
    monkeypatch.setenv("QDRANT_URL", "https://qdrant.example")
    monkeypatch.setenv("QDRANT_API_KEY", "qdrant-test")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_EMBEDDING_API_KEY", raising=False)

    source = Store(tmp_path / "title-source.sqlite3")
    source.initialize()
    source.touch_user("member-title", "Miembro")
    assert source.grant_points("member-title", "Miembro", 1_100_000) == ("ok", 1_100_000)
    assert source.purchase_custom_title("member-title", 1_000_000)[0] == "ok"
    assert source.set_custom_title("member-title", "Viajera astral") == ("ok", "Viajera astral")

    client = FakeQdrantClient()
    memory = QdrantEconomyMemory(client=client)
    assert memory.restore_or_bootstrap(source)["mode"] == "bootstrap"

    restored = Store(tmp_path / "title-restored.sqlite3")
    restored.initialize()
    second = QdrantEconomyMemory(client=client)
    assert second.restore_or_bootstrap(restored)["mode"] == "restored"
    profile = restored.get_profile("member-title")
    assert profile["custom_title_unlocked"] == 1
    assert profile["custom_title"] == "Viajera astral"
    assert restored.points_balance("member-title") == 100_000

    memory.close()
    second.close()
