"""Durable economy snapshots and an append-only ledger in a dedicated Qdrant collection.

The ordinary conversation collection has expiry rules. Economy records deliberately live
in a separate collection and never receive an expires_at field. Exact balances remain
payload strings; Gemini embeddings are a secondary semantic index, never an arithmetic
source of truth.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor
import uuid
from typing import Any
from urllib.parse import quote

import httpx

from stella.config import get_gemini_embedding_api_keys

log = logging.getLogger("stella.economy_memory")
_NAMESPACE = uuid.UUID("1be6fbb2-9505-4c6f-a07d-3e516e1d1a48")
MAX_SQLITE_INTEGER = 9223372036854775807


class QdrantEconomyMemory:
    """Qdrant-backed permanent store for balances, cooldowns, wagers and ledger events."""

    def __init__(self, *, client: httpx.Client | None = None) -> None:
        self.url = os.getenv("QDRANT_URL", "").strip().rstrip("/")
        self.api_key = os.getenv("QDRANT_API_KEY", "").strip()
        self.collection = os.getenv("QDRANT_ECONOMY_COLLECTION", "stella_economy_v1").strip()
        self.semantic_collection = os.getenv(
            "QDRANT_ECONOMY_SEMANTIC_COLLECTION", "stella_economy_semantic_v1"
        ).strip()
        self.gemini_key_candidates = get_gemini_embedding_api_keys()
        self.gemini_key = (
            self.gemini_key_candidates[0][1] if self.gemini_key_candidates else ""
        )
        self.embedding_model = os.getenv(
            "GEMINI_EMBEDDING_MODEL", "gemini-embedding-2"
        ).strip()
        try:
            self.embedding_dimensions = max(
                128, min(3072, int(os.getenv("GEMINI_EMBEDDING_DIMENSIONS", "768")))
            )
        except (TypeError, ValueError):
            self.embedding_dimensions = 768
        self.client = client or httpx.Client(
            timeout=httpx.Timeout(12.0, connect=4.0),
            follow_redirects=False,
            trust_env=False,
        )
        self._owns_client = client is None
        self.ready = False
        self.semantic_ready = False
        self.last_restore_mode = "not_started"
        self.last_error = ""
        self._embedding_cache: dict[str, list[float]] = {}
        self._semantic_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="stella-economy-embeddings"
        )

    @property
    def configured(self) -> bool:
        return bool(self.url and self.api_key and self.collection)

    @property
    def status(self) -> str:
        if not self.configured:
            return "Qdrant de economía sin configurar"
        if not self.ready:
            return "Qdrant de economía pendiente de restauración"
        semantic = (
            "Gemini Embedding indexado"
            if self.gemini_key and self.semantic_ready
            else "Gemini Embedding no disponible; ledger exacto activo"
        )
        return f"Qdrant persistente activo · {semantic} · sin caducidad automática"

    @property
    def diagnostics(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "ready": self.ready,
            "collection": self.collection,
            "semantic_collection": self.semantic_collection,
            "semantic_ready": self.semantic_ready,
            "embedding_model": self.embedding_model,
            "embedding_dimensions": self.embedding_dimensions,
            "restore_mode": self.last_restore_mode,
            "last_error": self.last_error[:160],
        }

    def _headers(self) -> dict[str, str]:
        return {"api-key": self.api_key, "Content-Type": "application/json"}

    def _collection_url(self) -> str:
        return f"{self.url}/collections/{quote(self.collection, safe='')}"

    def _semantic_collection_url(self) -> str:
        return f"{self.url}/collections/{quote(self.semantic_collection, safe='')}"

    @staticmethod
    def _point_id(key: str) -> str:
        return str(uuid.uuid5(_NAMESPACE, f"stella-economy:{key}"))

    def _ensure_collection(self) -> None:
        if not self.configured:
            raise RuntimeError("Qdrant economy persistence is not configured")
        response = self.client.get(self._collection_url(), headers=self._headers())
        if response.status_code == 404:
            create = self.client.put(
                self._collection_url(),
                headers=self._headers(),
                json={"vectors": {"size": 1, "distance": "Dot"}},
            )
            if create.status_code not in {200, 201, 409}:
                create.raise_for_status()
            response = self.client.get(self._collection_url(), headers=self._headers())
        response.raise_for_status()
        vectors = (
            response.json().get("result", {}).get("config", {})
            .get("params", {}).get("vectors", {})
        )
        if not isinstance(vectors, dict) or int(vectors.get("size", 0)) != 1:
            raise RuntimeError(
                f"Qdrant collection {self.collection!r} exists with an incompatible vector schema"
            )

    def _get_point(self, point_id: str) -> dict[str, Any] | None:
        response = self.client.get(
            f"{self._collection_url()}/points/{quote(point_id, safe='')}",
            headers=self._headers(),
            params={"with_payload": "true", "with_vector": "false"},
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        result = response.json().get("result")
        return result if isinstance(result, dict) else None

    def _upsert(self, records: list[dict[str, Any]]) -> None:
        if not records:
            return
        for start in range(0, len(records), 100):
            response = self.client.put(
                f"{self._collection_url()}/points",
                headers=self._headers(),
                params={"wait": "true"},
                json={"points": records[start:start + 100]},
            )
            response.raise_for_status()

    @staticmethod
    def _legacy_points(points_text: str) -> int:
        value = int(points_text or "0")
        return min(value, MAX_SQLITE_INTEGER)

    def _user_record(self, db, uid: str) -> dict[str, Any] | None:
        row = db.execute(
            "SELECT uid,nickname,points,points_text,bank_points,bank_points_text,"
            "custom_title,custom_title_unlocked,created_at,last_seen "
            "FROM users WHERE uid=?",
            (str(uid),),
        ).fetchone()
        if not row:
            return None
        claims = db.execute(
            "SELECT action,claimed_at FROM reward_claims WHERE uid=?",
            (str(uid),),
        ).fetchall()
        work_window_row = db.execute(
            "SELECT window_started_at,earned FROM work_reward_windows WHERE uid=?",
            (str(uid),),
        ).fetchone()
        work_window = (
            {
                "window_started_at": float(work_window_row["window_started_at"]),
                "earned": int(work_window_row["earned"]),
            }
            if work_window_row else None
        )
        exact = str(row["points_text"] or "0")
        if exact == "0" and int(row["points"] or 0) != 0:
            exact = str(int(row["points"]))
        bank_exact = str(row["bank_points_text"] or "0")
        if bank_exact == "0" and int(row["bank_points"] or 0) != 0:
            bank_exact = str(int(row["bank_points"]))
        payload = {
            "schema": 1,
            "kind": "user",
            "uid": str(row["uid"]),
            "nickname": str(row["nickname"] or "Usuario")[:80],
            "points_text": exact,
            "bank_points_text": bank_exact,
            "custom_title": str(row["custom_title"] or "")[:32],
            "custom_title_unlocked": bool(row["custom_title_unlocked"]),
            "created_at": float(row["created_at"]),
            "last_seen": float(row["last_seen"]),
            "reward_claims": {
                str(claim["action"]): float(claim["claimed_at"]) for claim in claims
            },
            "work_window": work_window,
            "updated_at": int(time.time()),
        }
        return {
            "id": self._point_id(f"user:{uid}"),
            "vector": [0.0],
            "payload": payload,
        }

    def _wager_record(self, db, wager_id: int) -> dict[str, Any] | None:
        row = db.execute(
            "SELECT id,room_id,challenger_uid,challenger_name,target_uid,target_name,stake,status,"
            "challenger_roll,target_roll,winner_uid,created_at,expires_at,settled_at "
            "FROM point_wagers WHERE id=?",
            (int(wager_id),),
        ).fetchone()
        if not row:
            return None
        payload = {"schema": 1, "kind": "wager", **dict(row)}
        point_key = (
            f"wager:{row['room_id']}:{row['id']}:{row['challenger_uid']}:{row['created_at']}"
        )
        return {
            "id": self._point_id(point_key),
            "vector": [0.0],
            "payload": payload,
        }

    def _operation_record(self, operation: dict[str, Any]) -> dict[str, Any]:
        operation_id = str(operation["operation_id"])
        payload = {
            "schema": 1,
            "kind": "operation",
            "operation_id": operation_id,
            "operation_type": str(operation["operation_type"]),
            "result_json": str(operation["result_json"]),
            "created_at": float(operation["created_at"]),
        }
        return {
            "id": self._point_id(f"operation:{operation_id}"),
            "vector": [0.0],
            "payload": payload,
        }

    def _transaction_record(self, event: dict[str, Any]) -> tuple[dict[str, Any], str]:
        operation_id = str(event.get("operation_id") or uuid.uuid4())
        created_at = float(event.get("created_at") or time.time())
        summary = " ".join(str(event.get("summary") or event.get("type") or "Movimiento de puntos").split())[:500]
        payload = {
            "schema": 1,
            "kind": "transaction",
            "operation_id": operation_id,
            "event_type": str(event.get("type") or "points_update")[:48],
            "summary": summary,
            "deltas": [
                {"uid": str(item.get("uid") or ""), "delta": str(int(item.get("delta", 0)))}
                for item in event.get("deltas", [])
                if isinstance(item, dict) and str(item.get("uid") or "")
            ],
            "bank_deltas": [
                {"uid": str(item.get("uid") or ""), "delta": str(int(item.get("delta", 0)))}
                for item in event.get("bank_deltas", [])
                if isinstance(item, dict) and str(item.get("uid") or "")
            ],
            "created_at": created_at,
        }
        return (
            {
                "id": self._point_id(f"transaction:{operation_id}"),
                "vector": [0.0],
                "payload": payload,
            },
            operation_id,
        )

    def persist(
        self,
        db,
        *,
        user_ids: list[str] | tuple[str, ...] = (),
        wager_ids: list[int] | tuple[int, ...] = (),
        event: dict[str, Any] | None = None,
        operation: dict[str, Any] | None = None,
    ) -> None:
        """Persist an exact snapshot and append the matching immutable transaction record."""
        if not self.ready:
            raise RuntimeError("Qdrant economy persistence has not completed startup restore")
        records: dict[str, dict[str, Any]] = {}
        for uid in dict.fromkeys(str(value) for value in user_ids if str(value)):
            record = self._user_record(db, uid)
            if record:
                records[record["id"]] = record
        for wager_id in dict.fromkeys(int(value) for value in wager_ids):
            record = self._wager_record(db, wager_id)
            if record:
                records[record["id"]] = record
        transaction_record = None
        if event is not None:
            transaction_record, _ = self._transaction_record(event)
            records[transaction_record["id"]] = transaction_record
        if operation is not None:
            record = self._operation_record(operation)
            records[record["id"]] = record

        self._upsert(list(records.values()))
        if transaction_record is not None and self.gemini_key:
            # Embedding is auxiliary: never block a confirmed ledger write on Gemini latency.
            self._semantic_executor.submit(
                self._index_semantic_event, transaction_record["payload"]
            )

    def _scroll_all(self) -> list[dict[str, Any]]:
        points: list[dict[str, Any]] = []
        offset: Any = None
        for _ in range(10000):
            body: dict[str, Any] = {
                "limit": 250,
                "with_payload": True,
                "with_vector": False,
            }
            if offset is not None:
                body["offset"] = offset
            response = self.client.post(
                f"{self._collection_url()}/points/scroll",
                headers=self._headers(),
                json=body,
            )
            response.raise_for_status()
            result = response.json().get("result", {})
            batch = result.get("points", []) if isinstance(result, dict) else []
            points.extend(point for point in batch if isinstance(point, dict))
            next_offset = result.get("next_page_offset") if isinstance(result, dict) else None
            if next_offset is None or next_offset == offset or not batch:
                break
            offset = next_offset
        else:
            raise RuntimeError("Qdrant economy scroll exceeded the safety page limit")
        return points

    def _bootstrap_from_sqlite(self, store) -> dict[str, int]:
        records: list[dict[str, Any]] = []
        users_count = wagers_count = operations_count = transactions_count = 0
        with store._session(store.connect()) as db:
            user_rows = db.execute("SELECT uid FROM users ORDER BY uid").fetchall()
            for row in user_rows:
                record = self._user_record(db, str(row["uid"]))
                if record:
                    records.append(record)
                    users_count += 1
            wager_rows = db.execute("SELECT id FROM point_wagers ORDER BY id").fetchall()
            for row in wager_rows:
                record = self._wager_record(db, int(row["id"]))
                if record:
                    records.append(record)
                    wagers_count += 1
            operation_rows = db.execute(
                "SELECT operation_id,operation_type,result_json,created_at FROM economy_operations"
            ).fetchall()
            for row in operation_rows:
                records.append(self._operation_record(dict(row)))
                operations_count += 1
            transaction_rows = db.execute(
                """SELECT operation_id,event_type,summary,deltas_json,bank_deltas_json,created_at
                   FROM economy_transactions"""
            ).fetchall()
            for row in transaction_rows:
                records.append(self._transaction_record({
                    "operation_id": str(row["operation_id"]),
                    "type": str(row["event_type"]),
                    "summary": str(row["summary"]),
                    "deltas": json.loads(str(row["deltas_json"] or "[]")),
                    "bank_deltas": json.loads(str(row["bank_deltas_json"] or "[]")),
                    "created_at": float(row["created_at"]),
                })[0])
                transactions_count += 1
        self._upsert(records)
        marker = {
            "id": self._point_id("bootstrap:v1"),
            "vector": [0.0],
            "payload": {
                "schema": 1,
                "kind": "bootstrap_marker",
                "created_at": int(time.time()),
                "users": users_count,
                "wagers": wagers_count,
                "operations": operations_count,
                "transactions": transactions_count,
            },
        }
        self._upsert([marker])
        return {
            "users": users_count,
            "wagers": wagers_count,
            "operations": operations_count,
            "transactions": transactions_count,
        }

    def _restore_to_sqlite(self, store, points: list[dict[str, Any]]) -> dict[str, int]:
        users = wagers = operations = claims = transactions = 0
        with store._session(store.connect()) as db:
            for point in points:
                payload = point.get("payload")
                if not isinstance(payload, dict) or payload.get("schema") != 1:
                    continue
                kind = payload.get("kind")
                if kind == "user":
                    uid = str(payload.get("uid") or "").strip()
                    if not uid:
                        continue
                    exact = str(payload.get("points_text") or "0")
                    bank_exact = str(payload.get("bank_points_text") or "0")
                    db.execute(
                        """INSERT INTO users(
                           uid,nickname,points,points_text,bank_points,bank_points_text,
                           custom_title,custom_title_unlocked,created_at,last_seen
                           ) VALUES(?,?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(uid) DO UPDATE SET
                             nickname=excluded.nickname,
                             points=excluded.points,
                             points_text=excluded.points_text,
                             bank_points=excluded.bank_points,
                             bank_points_text=excluded.bank_points_text,
                             custom_title=excluded.custom_title,
                             custom_title_unlocked=excluded.custom_title_unlocked,
                             created_at=excluded.created_at,
                             last_seen=excluded.last_seen""",
                        (
                            uid,
                            str(payload.get("nickname") or "Usuario")[:80],
                            self._legacy_points(exact),
                            exact,
                            self._legacy_points(bank_exact),
                            bank_exact,
                            str(payload.get("custom_title") or "")[:32],
                            int(bool(payload.get("custom_title_unlocked"))),
                            float(payload.get("created_at") or time.time()),
                            float(payload.get("last_seen") or time.time()),
                        ),
                    )
                    db.execute("DELETE FROM reward_claims WHERE uid=?", (uid,))
                    db.execute("DELETE FROM work_reward_windows WHERE uid=?", (uid,))
                    work_window = payload.get("work_window")
                    if isinstance(work_window, dict):
                        try:
                            db.execute(
                                """INSERT OR REPLACE INTO work_reward_windows(uid,window_started_at,earned)
                                   VALUES(?,?,?)""",
                                (uid, float(work_window.get("window_started_at") or time.time()),
                                 max(0, min(50_000, int(work_window.get("earned") or 0)))),
                            )
                        except (TypeError, ValueError, OverflowError):
                            pass
                    reward_claims = payload.get("reward_claims")
                    if isinstance(reward_claims, dict):
                        for action, claimed_at in reward_claims.items():
                            try:
                                stamp = float(claimed_at)
                            except (TypeError, ValueError, OverflowError):
                                continue
                            db.execute(
                                "INSERT OR REPLACE INTO reward_claims(uid,action,claimed_at) VALUES(?,?,?)",
                                (uid, str(action), stamp),
                            )
                            claims += 1
                    users += 1
                elif kind == "wager":
                    wager_id = int(payload.get("id") or 0)
                    if wager_id <= 0:
                        continue
                    db.execute(
                        """INSERT INTO point_wagers(
                           id,room_id,challenger_uid,challenger_name,target_uid,target_name,stake,status,
                           challenger_roll,target_roll,winner_uid,created_at,expires_at,settled_at
                           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(id) DO UPDATE SET
                             room_id=excluded.room_id,
                             challenger_uid=excluded.challenger_uid,
                             challenger_name=excluded.challenger_name,
                             target_uid=excluded.target_uid,
                             target_name=excluded.target_name,
                             stake=excluded.stake,
                             status=excluded.status,
                             challenger_roll=excluded.challenger_roll,
                             target_roll=excluded.target_roll,
                             winner_uid=excluded.winner_uid,
                             created_at=excluded.created_at,
                             expires_at=excluded.expires_at,
                             settled_at=excluded.settled_at""",
                        (
                            wager_id,
                            str(payload.get("room_id") or ""),
                            str(payload.get("challenger_uid") or ""),
                            str(payload.get("challenger_name") or "Usuario"),
                            str(payload.get("target_uid") or ""),
                            str(payload.get("target_name") or "Usuario"),
                            int(payload.get("stake") or 0),
                            str(payload.get("status") or "pending"),
                            payload.get("challenger_roll"),
                            payload.get("target_roll"),
                            payload.get("winner_uid"),
                            float(payload.get("created_at") or time.time()),
                            float(payload.get("expires_at") or time.time()),
                            payload.get("settled_at"),
                        ),
                    )
                    wagers += 1
                elif kind == "operation":
                    operation_id = str(payload.get("operation_id") or "").strip()
                    if not operation_id:
                        continue
                    db.execute(
                        """INSERT OR IGNORE INTO economy_operations(
                           operation_id,operation_type,result_json,created_at
                           ) VALUES(?,?,?,?)""",
                        (
                            operation_id,
                            str(payload.get("operation_type") or "unknown"),
                            str(payload.get("result_json") or "{}"),
                            float(payload.get("created_at") or time.time()),
                        ),
                    )
                    operations += 1
                elif kind == "transaction":
                    store._restore_economy_transaction(db, payload)
                    transactions += 1
        return {
            "users": users,
            "claims": claims,
            "wagers": wagers,
            "operations": operations,
            "transactions": transactions,
        }

    def restore_or_bootstrap(self, store) -> dict[str, Any]:
        """Bootstrap once from the existing SQLite file, then restore Qdrant on every boot."""
        self.ready = False
        self.last_error = ""
        try:
            self._ensure_collection()
            marker = self._get_point(self._point_id("bootstrap:v1"))
            if marker is None:
                existing = self._scroll_all()
                has_economy_records = any(
                    isinstance(point.get("payload"), dict)
                    and point["payload"].get("schema") == 1
                    and point["payload"].get("kind") in {"user", "wager", "operation", "transaction"}
                    for point in existing
                )
                with store._session(store.connect()) as db:
                    local_users = int(db.execute("SELECT COUNT(*) FROM users").fetchone()[0])
                if has_economy_records and local_users == 0:
                    # A fresh Render filesystem can still recover an interrupted/older
                    # Qdrant bootstrap instead of overwriting remote balances with empty SQLite.
                    restored = self._restore_to_sqlite(store, existing)
                    counts = {key: restored.get(key, 0) for key in ("users", "wagers", "operations", "transactions")}
                    self.last_restore_mode = "restored_existing"
                    result: dict[str, Any] = {"mode": "restored_existing", **restored}
                else:
                    # If SQLite still has data, it wins over an incomplete first bootstrap.
                    counts = self._bootstrap_from_sqlite(store)
                    self.last_restore_mode = "bootstrap"
                    result = {"mode": "bootstrap", **counts}
                marker_payload = {
                    "id": self._point_id("bootstrap:v1"),
                    "vector": [0.0],
                    "payload": {
                        "schema": 1, "kind": "bootstrap_marker", "created_at": int(time.time()),
                        "users": counts.get("users", 0), "wagers": counts.get("wagers", 0),
                        "operations": counts.get("operations", 0),
                    },
                }
                self._upsert([marker_payload])
            else:
                restored = self._restore_to_sqlite(store, self._scroll_all())
                self.last_restore_mode = "restored"
                result = {"mode": "restored", **restored}
            self.ready = True
            return result
        except Exception as exc:
            self.last_error = type(exc).__name__
            self.last_restore_mode = "failed"
            self.ready = False
            raise

    def _ensure_semantic_collection(self) -> None:
        if self.semantic_ready:
            return
        if not self.gemini_key or not self.semantic_collection:
            return
        url = self._semantic_collection_url()
        response = self.client.get(url, headers=self._headers())
        if response.status_code == 404:
            create = self.client.put(
                url,
                headers=self._headers(),
                json={
                    "vectors": {
                        "size": self.embedding_dimensions,
                        "distance": "Cosine",
                    }
                },
            )
            if create.status_code not in {200, 201, 409}:
                create.raise_for_status()
            response = self.client.get(url, headers=self._headers())
        response.raise_for_status()
        vectors = (
            response.json().get("result", {}).get("config", {})
            .get("params", {}).get("vectors", {})
        )
        if not isinstance(vectors, dict) or int(vectors.get("size", 0)) != self.embedding_dimensions:
            raise RuntimeError("Qdrant semantic economy collection has incompatible dimensions")
        self.semantic_ready = True

    def _embed_summary(self, summary: str) -> list[float]:
        clean = " ".join(str(summary or "").split())[:1200]
        if not clean or not self.gemini_key:
            raise RuntimeError("Gemini Embedding is not configured")
        cache_key = hashlib.sha256(
            f"{self.embedding_model}:{self.embedding_dimensions}:{clean}".encode()
        ).hexdigest()
        cached = self._embedding_cache.get(cache_key)
        if cached:
            return list(cached)
        response = None
        for _source, candidate_key in self.gemini_key_candidates:
            response = self.client.post(
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{quote(self.embedding_model, safe='')}:embedContent",
                headers={"x-goog-api-key": candidate_key},
                json={
                    "content": {"parts": [{"text": f"title: none | text: {clean}"}]},
                    "output_dimensionality": self.embedding_dimensions,
                },
            )
            if response.status_code in {401, 403}:
                continue
            response.raise_for_status()
            self.gemini_key = candidate_key
            break
        if response is None or response.status_code in {401, 403}:
            if response is not None:
                response.raise_for_status()
            raise RuntimeError("No Gemini embedding credentials are configured")
        values = response.json().get("embedding", {}).get("values", [])
        if (
            not isinstance(values, list)
            or len(values) != self.embedding_dimensions
            or any(
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(float(value))
                for value in values
            )
        ):
            raise RuntimeError("Gemini returned an invalid economy embedding")
        vector = [float(value) for value in values]
        if len(self._embedding_cache) >= 128:
            self._embedding_cache.pop(next(iter(self._embedding_cache)))
        self._embedding_cache[cache_key] = vector
        return vector

    def _index_semantic_event(self, event: dict[str, Any]) -> None:
        """Best-effort semantic index; exact ledger persistence never depends on embeddings."""
        if not self.gemini_key:
            return
        try:
            vector = self._embed_summary(str(event.get("summary") or ""))
            self._ensure_semantic_collection()
            operation_id = str(event.get("operation_id") or "")
            response = self.client.put(
                f"{self._semantic_collection_url()}/points",
                headers=self._headers(),
                params={"wait": "true"},
                json={
                    "points": [{
                        "id": self._point_id(f"semantic:{operation_id}"),
                        "vector": vector,
                        "payload": {
                            "kind": "economy_event",
                            "operation_id": operation_id,
                            "event_type": str(event.get("event_type") or ""),
                            "summary": str(event.get("summary") or "")[:500],
                            "created_at": event.get("created_at"),
                            "embedding_model": self.embedding_model,
                            "embedding_dimensions": self.embedding_dimensions,
                        },
                    }]
                },
            )
            response.raise_for_status()
            self.semantic_ready = True
        except Exception as exc:
            log.warning(
                "Economy event was saved exactly, but Gemini semantic indexing failed (%s).",
                type(exc).__name__,
            )

    def close(self) -> None:
        self._semantic_executor.shutdown(wait=True, cancel_futures=False)
        if self._owns_client:
            self.client.close()
