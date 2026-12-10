from __future__ import annotations

import sqlite3
import json
import sys
import time
import unicodedata
import uuid
from datetime import date
from pathlib import Path
from typing import Any

WARNING_RETENTION_DAYS = 90
MAX_SQLITE_INTEGER = 9223372036854775807

if hasattr(sys, "set_int_max_str_digits"):
    sys.set_int_max_str_digits(0)


class Store:
    """Persist only moderation/configuration data needed to operate the bot."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.economy_memory = None

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=WAL")
        return db

    @staticmethod
    def _session(connection: sqlite3.Connection):
        class Session:
            def __enter__(self):
                return connection.__enter__()
            def __exit__(self, exc_type, exc, traceback):
                try:
                    return connection.__exit__(exc_type, exc, traceback)
                finally:
                    connection.close()
        return Session()

    def initialize(self) -> None:
        with self._session(self.connect()) as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    uid TEXT PRIMARY KEY,
                    nickname TEXT NOT NULL,
                    bio TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    custom_title TEXT NOT NULL DEFAULT '',
                    custom_title_unlocked INTEGER NOT NULL DEFAULT 0,
                    points INTEGER NOT NULL DEFAULT 0,
                    points_text TEXT NOT NULL DEFAULT '0',
                    bank_points INTEGER NOT NULL DEFAULT 0,
                    bank_points_text TEXT NOT NULL DEFAULT '0',
                    created_at REAL NOT NULL,
                    last_seen REAL NOT NULL,
                    profile_updated_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_users_last_seen ON users(last_seen);
                CREATE INDEX IF NOT EXISTS idx_users_points ON users(points DESC);

                -- Exact, room-scoped authorship index captured only from signed
                -- Anarchy webhooks. This is operational SQLite data, never Qdrant.
                CREATE TABLE IF NOT EXISTS message_authors (
                    room_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    author_uid TEXT NOT NULL,
                    author_name TEXT NOT NULL DEFAULT 'usuario',
                    created_at REAL NOT NULL,
                    PRIMARY KEY(room_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS idx_message_authors_created
                    ON message_authors(created_at);
                CREATE TABLE IF NOT EXISTS affinities (
                    uid TEXT NOT NULL,
                    target_uid TEXT NOT NULL,
                    score INTEGER NOT NULL DEFAULT 0,
                    last_at REAL NOT NULL,
                    PRIMARY KEY(uid,target_uid)
                );
                CREATE TABLE IF NOT EXISTS gifts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sender_uid TEXT NOT NULL,
                    sender_name TEXT NOT NULL,
                    target_uid TEXT NOT NULL,
                    target_name TEXT NOT NULL,
                    message TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_gifts_target ON gifts(target_uid,id DESC);
                CREATE TABLE IF NOT EXISTS reward_claims (
                    uid TEXT NOT NULL,
                    action TEXT NOT NULL,
                    claimed_at REAL NOT NULL,
                    PRIMARY KEY(uid,action)
                );
                CREATE TABLE IF NOT EXISTS dj_playlists (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
                    owner_uid TEXT NOT NULL,
                    name TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE(room_id,owner_uid,name)
                );
                CREATE TABLE IF NOT EXISTS dj_playlist_tracks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    playlist_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    creator TEXT NOT NULL,
                    license TEXT NOT NULL,
                    source TEXT NOT NULL,
                    url TEXT NOT NULL,
                    item_url TEXT NOT NULL,
                    identifier TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    FOREIGN KEY(playlist_id) REFERENCES dj_playlists(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_dj_playlists_owner ON dj_playlists(room_id,owner_uid);
                CREATE INDEX IF NOT EXISTS idx_dj_tracks_playlist ON dj_playlist_tracks(playlist_id,id);
                CREATE TABLE IF NOT EXISTS moderation_warnings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
                    target_uid TEXT NOT NULL,
                    target_name TEXT NOT NULL,
                    moderator_uid TEXT NOT NULL,
                    moderator_name TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    removed_at REAL,
                    removed_by TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_warnings_room_target
                    ON moderation_warnings(room_id, target_uid, id DESC);
                CREATE INDEX IF NOT EXISTS idx_warnings_created
                    ON moderation_warnings(created_at);
                CREATE TABLE IF NOT EXISTS room_settings (
                    room_id TEXT NOT NULL,
                    setting_key TEXT NOT NULL,
                    setting_value TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(room_id, setting_key)
                );

                CREATE TABLE IF NOT EXISTS polls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
                    creator_uid TEXT NOT NULL,
                    question TEXT NOT NULL,
                    options_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    closed INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_polls_room ON polls(room_id, id DESC);
                CREATE TABLE IF NOT EXISTS poll_votes (
                    poll_id INTEGER NOT NULL REFERENCES polls(id) ON DELETE CASCADE,
                    voter_uid TEXT NOT NULL,
                    option_index INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(poll_id, voter_uid)
                );
                CREATE TABLE IF NOT EXISTS community_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
                    creator_uid TEXT NOT NULL,
                    title TEXT NOT NULL,
                    starts_at REAL NOT NULL,
                    location TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    closed INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_events_room ON community_events(room_id, starts_at);
                CREATE TABLE IF NOT EXISTS event_rsvps (
                    event_id INTEGER NOT NULL REFERENCES community_events(id) ON DELETE CASCADE,
                    user_uid TEXT NOT NULL,
                    nickname TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(event_id, user_uid)
                );
                CREATE TABLE IF NOT EXISTS community_notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
                    user_uid TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    dedupe_key TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    read_at REAL,
                    UNIQUE(room_id,user_uid,dedupe_key)
                );
                CREATE INDEX IF NOT EXISTS idx_notifications_inbox
                    ON community_notifications(room_id,user_uid,read_at,created_at DESC);
                CREATE TABLE IF NOT EXISTS activity_daily (
                    room_id TEXT NOT NULL,
                    user_uid TEXT NOT NULL,
                    day_key TEXT NOT NULL,
                    message_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(room_id, user_uid, day_key)
                );
                CREATE TABLE IF NOT EXISTS auto_replies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
                    trigger_text TEXT NOT NULL,
                    response_text TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1
                );
                CREATE INDEX IF NOT EXISTS idx_auto_replies_room ON auto_replies(room_id, enabled);
                CREATE TABLE IF NOT EXISTS point_wagers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
                    challenger_uid TEXT NOT NULL,
                    challenger_name TEXT NOT NULL,
                    target_uid TEXT NOT NULL,
                    target_name TEXT NOT NULL,
                    stake INTEGER NOT NULL,
                    stake_text TEXT NOT NULL DEFAULT '0',
                    status TEXT NOT NULL DEFAULT 'pending',
                    challenger_roll INTEGER,
                    target_roll INTEGER,
                    winner_uid TEXT,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    settled_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_point_wagers_pending ON point_wagers(room_id,status,expires_at);
                CREATE TABLE IF NOT EXISTS economy_operations (
                    operation_id TEXT PRIMARY KEY,
                    operation_type TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS work_reward_windows (
                    uid TEXT PRIMARY KEY,
                    window_started_at REAL NOT NULL,
                    earned INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS economy_transactions (
                    operation_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    deltas_json TEXT NOT NULL DEFAULT '[]',
                    bank_deltas_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_economy_transactions_created
                    ON economy_transactions(created_at DESC);
                CREATE TABLE IF NOT EXISTS economy_transaction_users (
                    operation_id TEXT NOT NULL REFERENCES economy_transactions(operation_id) ON DELETE CASCADE,
                    uid TEXT NOT NULL,
                    delta_text TEXT NOT NULL DEFAULT '0',
                    bank_delta_text TEXT NOT NULL DEFAULT '0',
                    PRIMARY KEY(operation_id,uid)
                );
                CREATE INDEX IF NOT EXISTS idx_economy_transaction_users_uid
                    ON economy_transaction_users(uid,operation_id);
                """
            )
            columns = {row["name"] for row in db.execute("PRAGMA table_info(users)")}
            if "custom_title" not in columns:
                db.execute("ALTER TABLE users ADD COLUMN custom_title TEXT NOT NULL DEFAULT ''")
            if "custom_title_unlocked" not in columns:
                db.execute("ALTER TABLE users ADD COLUMN custom_title_unlocked INTEGER NOT NULL DEFAULT 0")
            if "points_text" not in columns:
                db.execute("ALTER TABLE users ADD COLUMN points_text TEXT NOT NULL DEFAULT '0'")
                db.execute("UPDATE users SET points_text=CAST(points AS TEXT)")
            if "bank_points" not in columns:
                db.execute("ALTER TABLE users ADD COLUMN bank_points INTEGER NOT NULL DEFAULT 0")
            if "bank_points_text" not in columns:
                db.execute("ALTER TABLE users ADD COLUMN bank_points_text TEXT NOT NULL DEFAULT '0'")
                db.execute("UPDATE users SET bank_points_text=CAST(bank_points AS TEXT)")
            db.execute(
                "UPDATE users SET bank_points_text=CAST(bank_points AS TEXT) "
                "WHERE bank_points_text='0' AND bank_points<>0"
            )
            wager_columns = {row["name"] for row in db.execute("PRAGMA table_info(point_wagers)")}
            if "stake_text" not in wager_columns:
                db.execute("ALTER TABLE point_wagers ADD COLUMN stake_text TEXT NOT NULL DEFAULT '0'")
                db.execute("UPDATE point_wagers SET stake_text=CAST(stake AS TEXT) WHERE stake_text='0'")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_users_points_text ON users(length(points_text) DESC, points_text DESC)"
            )

    @staticmethod
    def _read_points(row: sqlite3.Row | dict[str, Any]) -> int:
        exact = str(row["points_text"]) if "points_text" in row.keys() else "0"
        legacy = int(row["points"]) if "points" in row.keys() else 0
        if exact == "0" and legacy != 0:
            return legacy
        return int(exact or "0")

    @staticmethod
    def _write_points(db: sqlite3.Connection, uid: str, value: int, *, now: float | None = None) -> None:
        exact = int(value)
        legacy = min(exact, MAX_SQLITE_INTEGER)
        if now is None:
            db.execute("UPDATE users SET points=?,points_text=? WHERE uid=?", (legacy, str(exact), str(uid)))
        else:
            db.execute(
                "UPDATE users SET points=?,points_text=?,last_seen=? WHERE uid=?",
                (legacy, str(exact), float(now), str(uid)),
            )

    @staticmethod
    def _read_bank_points(row: sqlite3.Row | dict[str, Any]) -> int:
        keys = row.keys()
        exact = str(row["bank_points_text"]) if "bank_points_text" in keys else "0"
        legacy = int(row["bank_points"]) if "bank_points" in keys else 0
        if exact == "0" and legacy != 0:
            return legacy
        return int(exact or "0")

    @staticmethod
    def _write_bank_points(
        db: sqlite3.Connection, uid: str, value: int, *, now: float | None = None
    ) -> None:
        exact = int(value)
        legacy = min(exact, MAX_SQLITE_INTEGER)
        if now is None:
            db.execute(
                "UPDATE users SET bank_points=?,bank_points_text=? WHERE uid=?",
                (legacy, str(exact), str(uid)),
            )
        else:
            db.execute(
                "UPDATE users SET bank_points=?,bank_points_text=?,last_seen=? WHERE uid=?",
                (legacy, str(exact), float(now), str(uid)),
            )

    def cleanup_expired(self, now: float | None = None) -> dict[str, int]:
        from stella.retention import cleanup_database_retention

        stamp = time.time() if now is None else float(now)
        with self._session(self.connect()) as db:
            return cleanup_database_retention(db, now=stamp, today=date.today())


    def touch_user(self, uid: str, nickname: str = "Usuario", now: float | None = None) -> None:
        stamp = time.time() if now is None else float(now)
        with self._session(self.connect()) as db:
            db.execute(
                """INSERT INTO users(uid,nickname,created_at,last_seen)
                   VALUES(?,?,?,?) ON CONFLICT(uid) DO UPDATE SET
                   nickname=excluded.nickname,last_seen=excluded.last_seen""",
                (str(uid), str(nickname)[:80], stamp, stamp),
            )

    @staticmethod
    def _normalize_member_nickname(value: str) -> str:
        normalized = unicodedata.normalize("NFKD", str(value or "")).casefold()
        normalized = "".join(
            char for char in normalized
            if unicodedata.category(char) not in {"Mn", "Cf", "Cc"}
        )
        return "".join(char for char in normalized if char.isalnum())

    def find_user_by_normalized_nickname(self, normalized_text: str) -> list[dict[str, str]]:
        """Return accounts only when the complete normalized nickname matches exactly.

        This is a label lookup, never a mention resolver. Account identity must
        come from Anarchy's structured UID metadata, not substring similarity.
        """
        needle = self._normalize_member_nickname(str(normalized_text or ""))
        if not needle:
            return []
        with self._session(self.connect()) as db:
            rows = db.execute("SELECT uid,nickname FROM users").fetchall()
        return [
            {"uid": str(row["uid"]), "nickname": str(row["nickname"] or "")}
            for row in rows
            if self._normalize_member_nickname(str(row["nickname"] or "")) == needle
        ]

    def remember_message_author(
        self,
        room_id: str,
        message_id: str,
        author_uid: str,
        author_name: str = "usuario",
        *,
        now: float | None = None,
    ) -> bool:
        """Persist an exact room/message -> author UID mapping from an Anarchy webhook."""
        room = str(room_id or "").strip()
        reference = str(message_id or "").strip()
        uid = str(author_uid or "").strip()
        if (
            not room or not reference or not uid
            or len(room) > 160 or len(reference) > 160 or len(uid) > 160
        ):
            return False
        name = " ".join(str(author_name or "usuario").split())[:80] or "usuario"
        stamp = time.time() if now is None else float(now)
        with self._session(self.connect()) as db:
            cursor = db.execute(
                """INSERT INTO message_authors
                   (room_id,message_id,author_uid,author_name,created_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(room_id,message_id) DO NOTHING""",
                (room, reference, uid, name, stamp),
            )
            # Keep the index bounded without relying on Qdrant or an AI service.
            db.execute(
                "DELETE FROM message_authors WHERE created_at < ?",
                (stamp - 30 * 86400,),
            )
            return cursor.rowcount > 0

    def find_message_author(
        self, room_id: str, message_ids: list[str] | tuple[str, ...] | str,
        *, now: float | None = None,
    ) -> dict[str, str] | None:
        """Find an exact author captured from a signed webhook, scoped to one room."""
        room = str(room_id or "").strip()
        if isinstance(message_ids, (str, int)):
            candidates = [str(message_ids).strip()]
        else:
            candidates = [
                str(value).strip() for value in (message_ids or [])
                if str(value or "").strip()
            ]
        candidates = list(dict.fromkeys(
            value for value in candidates if value and len(value) <= 160
        ))[:8]
        if not room or len(room) > 160 or not candidates:
            return None
        stamp = time.time() if now is None else float(now)
        placeholders = ",".join("?" for _ in candidates)
        with self._session(self.connect()) as db:
            rows = db.execute(
                f"""SELECT message_id,author_uid,author_name
                    FROM message_authors
                    WHERE room_id=? AND message_id IN ({placeholders})
                      AND created_at >= ?""",
                (room, *candidates, stamp - 30 * 86400),
            ).fetchall()
        found = {
            str(row["message_id"]): {
                "uid": str(row["author_uid"] or "").strip(),
                "name": str(row["author_name"] or "usuario"),
            }
            for row in rows
            if str(row["author_uid"] or "").strip()
        }
        return next((found[value] for value in candidates if value in found), None)

    def get_profile(self, uid: str) -> dict[str, Any] | None:
        with self._session(self.connect()) as db:
            row = db.execute(
                "SELECT uid,nickname,bio,status,custom_title,custom_title_unlocked,"
                "points,points_text,bank_points,bank_points_text,created_at,last_seen FROM users WHERE uid=?",
                (str(uid),),
            ).fetchone()
            if not row:
                return None
            profile = dict(row)
            profile["points"] = self._read_points(row)
            profile["bank_points"] = self._read_bank_points(row)
            return profile

    def update_profile(self, uid: str, *, bio: str | None = None, status: str | None = None) -> bool:
        fields = []
        values: list[Any] = []
        if bio is not None:
            fields.append("bio=?")
            values.append(str(bio)[:300])
        if status is not None:
            fields.append("status=?")
            values.append(str(status)[:80])
        if not fields:
            return False
        fields.append("profile_updated_at=?")
        values.extend([time.time(), str(uid)])
        with self._session(self.connect()) as db:
            cursor = db.execute(f"UPDATE users SET {','.join(fields)} WHERE uid=?", values)
            return cursor.rowcount > 0

    def set_custom_title(self, uid: str, title: str) -> tuple[str, str]:
        """Edit or clear a title after the one-time shop unlock."""
        raw = str(title or "")
        clean = " ".join(
            "".join(
                char for char in raw
                if unicodedata.category(char) not in {"Cc", "Cs", "Zl", "Zp"}
            ).split()
        ).strip()
        if clean == "-":
            clean = ""
        if len(clean) > 32:
            return "invalid", ""
        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT custom_title,custom_title_unlocked FROM users WHERE uid=?",
                (str(uid),),
            ).fetchone()
            if row is None:
                return "missing", ""
            if not bool(row["custom_title_unlocked"]):
                return "locked", str(row["custom_title"] or "")
            now = time.time()
            db.execute(
                "UPDATE users SET custom_title=?,profile_updated_at=?,last_seen=? WHERE uid=?",
                (clean, now, now, str(uid)),
            )
            self._persist_economy(db, user_ids=[str(uid)])
            return "ok", clean

    @staticmethod
    def _store_economy_transaction(
        db: sqlite3.Connection, event: dict[str, Any], operation_id: str | None = None
    ) -> dict[str, Any]:
        """Index a durable, user-addressable ledger event in the local read cache."""
        prepared = dict(event)
        op_id = str(prepared.get("operation_id") or operation_id or uuid.uuid4())
        created_at = float(prepared.get("created_at") or time.time())
        event_type = str(prepared.get("type") or "points_update")[:48]
        summary = " ".join(str(prepared.get("summary") or event_type).split())[:500]
        deltas = prepared.get("deltas") if isinstance(prepared.get("deltas"), list) else []
        bank_deltas = prepared.get("bank_deltas") if isinstance(prepared.get("bank_deltas"), list) else []
        prepared.update({
            "operation_id": op_id, "created_at": created_at,
            "type": event_type, "summary": summary,
            "deltas": deltas, "bank_deltas": bank_deltas,
        })
        cursor = db.execute(
            """INSERT OR IGNORE INTO economy_transactions(
                   operation_id,event_type,summary,deltas_json,bank_deltas_json,created_at
               ) VALUES(?,?,?,?,?,?)""",
            (op_id, event_type, summary, json.dumps(deltas, ensure_ascii=False),
             json.dumps(bank_deltas, ensure_ascii=False), created_at),
        )
        if cursor.rowcount:
            combined: dict[str, list[int]] = {}
            for field, index in ((deltas, 0), (bank_deltas, 1)):
                for item in field:
                    if not isinstance(item, dict):
                        continue
                    affected_uid = str(item.get("uid") or "").strip()
                    if not affected_uid:
                        continue
                    slot = combined.setdefault(affected_uid, [0, 0])
                    slot[index] += int(item.get("delta", 0))
            for affected_uid, (wallet_delta, bank_delta) in combined.items():
                db.execute(
                    """INSERT OR IGNORE INTO economy_transaction_users(
                           operation_id,uid,delta_text,bank_delta_text
                       ) VALUES(?,?,?,?)""",
                    (op_id, affected_uid, str(wallet_delta), str(bank_delta)),
                )
        return prepared

    def _restore_economy_transaction(self, db: sqlite3.Connection, payload: dict[str, Any]) -> None:
        """Restore one immutable ledger record received from Qdrant."""
        event = {
            "operation_id": str(payload.get("operation_id") or ""),
            "type": str(payload.get("event_type") or "points_update"),
            "summary": str(payload.get("summary") or "Movimiento de puntos"),
            "deltas": payload.get("deltas") if isinstance(payload.get("deltas"), list) else [],
            "bank_deltas": payload.get("bank_deltas") if isinstance(payload.get("bank_deltas"), list) else [],
            "created_at": float(payload.get("created_at") or time.time()),
        }
        if event["operation_id"]:
            self._store_economy_transaction(db, event)

    def _persist_economy(self, db: sqlite3.Connection, *, user_ids: tuple[str, ...] | list[str] = (),
                         wager_ids: tuple[int, ...] | list[int] = (),
                         event: dict[str, Any] | None = None,
                         operation_id: str | None = None) -> None:
        """Persist the local ledger and mirror exact records to Qdrant before commit."""
        prepared_event = (
            self._store_economy_transaction(db, event, operation_id=operation_id)
            if event is not None else None
        )
        memory = self.economy_memory
        if memory is None:
            return
        operation = None
        operation_key = operation_id or (
            prepared_event.get("operation_id") if prepared_event else None
        )
        if operation_key:
            row = db.execute(
                "SELECT operation_id,operation_type,result_json,created_at FROM economy_operations WHERE operation_id=?",
                (str(operation_key),),
            ).fetchone()
            if row:
                operation = dict(row)
        memory.persist(
            db, user_ids=user_ids, wager_ids=wager_ids,
            event=prepared_event, operation=operation,
        )

    def remove_points(self, uid: str, amount: int | None = None) -> tuple[str, int]:
        """Remove a positive amount (or clear one account) and mirror it to Qdrant."""
        if not str(uid).strip():
            return "invalid", 0
        if amount is not None:
            try:
                value = int(amount)
            except (TypeError, ValueError, OverflowError):
                return "invalid", 0
            if value <= 0:
                return "invalid", 0
        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT points,points_text FROM users WHERE uid=?", (str(uid),)).fetchone()
            if row is None:
                return "missing", 0
            previous = self._read_points(row)
            new_balance = 0 if amount is None else max(0, previous - value)
            removed = previous - new_balance
            self._write_points(db, str(uid), new_balance, now=time.time())
            self._persist_economy(
                db, user_ids=[str(uid)],
                event={"type": "owner_remove", "summary": f"El propietario retiró {removed} puntos", "deltas": [{"uid": str(uid), "delta": -removed}]},
            )
            return "ok", new_balance

    def clear_all_points(self) -> tuple[str, int]:
        """Set every registered user's balance to zero as one durable economy operation."""
        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT uid,points,points_text FROM users").fetchall()
            user_ids = [str(row["uid"]) for row in rows]
            deltas = []
            for row in rows:
                balance = self._read_points(row)
                if balance:
                    self._write_points(db, str(row["uid"]), 0, now=time.time())
                    deltas.append({"uid": str(row["uid"]), "delta": -balance})
            self._persist_economy(
                db, user_ids=user_ids,
                event={"type": "owner_clear_all", "summary": f"El propietario reinició los puntos de {len(rows)} cuentas", "deltas": deltas},
            )
            return "ok", len(rows)

    def remove_bank_points(
        self, uid: str, amount: int | None = None, *,
        operation_id: str | None = None,
    ) -> tuple[str, int, int, int]:
        """Remove points from one member's bank without touching their spendable wallet."""
        if not str(uid or "").strip():
            return "invalid", 0, 0, 0
        if amount is not None:
            try:
                value = int(amount)
            except (TypeError, ValueError, OverflowError):
                return "invalid", self.points_balance(uid), self.bank_balance(uid), 0
            if value <= 0:
                return "invalid", self.points_balance(uid), self.bank_balance(uid), 0

        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT points,points_text,bank_points,bank_points_text FROM users WHERE uid=?",
                (str(uid),),
            ).fetchone()
            if row is None:
                return "missing", 0, 0, 0

            wallet = self._read_points(row)
            bank = self._read_bank_points(row)
            if operation_id:
                prior = db.execute(
                    "SELECT operation_type,result_json FROM economy_operations WHERE operation_id=?",
                    (str(operation_id),),
                ).fetchone()
                if prior:
                    if str(prior["operation_type"]) != "owner_bank_remove":
                        return "duplicate", wallet, bank, 0
                    try:
                        result = json.loads(str(prior["result_json"] or "{}"))
                        return (
                            "ok",
                            int(result.get("wallet", wallet)),
                            int(result.get("bank", bank)),
                            int(result.get("removed", 0)),
                        )
                    except (TypeError, ValueError, json.JSONDecodeError):
                        return "duplicate", wallet, bank, 0

            value = bank if amount is None else int(amount)
            removed = min(bank, value)
            if removed <= 0:
                return "empty", wallet, bank, 0

            new_bank = bank - removed
            now = time.time()
            self._write_bank_points(db, str(uid), new_bank, now=now)
            op_id = str(operation_id or uuid.uuid4())
            result = {
                "uid": str(uid),
                "removed": str(removed),
                "wallet": str(wallet),
                "bank": str(new_bank),
            }
            db.execute(
                "INSERT INTO economy_operations(operation_id,operation_type,result_json,created_at) VALUES(?,?,?,?)",
                (op_id, "owner_bank_remove", json.dumps(result), now),
            )
            event = {
                "operation_id": op_id,
                "type": "owner_bank_remove",
                "summary": f"El propietario retiró {removed} puntos del banco",
                "bank_deltas": [{"uid": str(uid), "delta": -removed}],
            }
            self._persist_economy(
                db, user_ids=[str(uid)], event=event, operation_id=op_id
            )
            return "ok", wallet, new_bank, removed

    def points_balance(self, uid: str) -> int:
        """Return the spendable wallet balance; banked points are deliberately excluded."""
        with self._session(self.connect()) as db:
            row = db.execute("SELECT points,points_text FROM users WHERE uid=?", (str(uid),)).fetchone()
            return self._read_points(row) if row else 0

    def bank_balance(self, uid: str) -> int:
        with self._session(self.connect()) as db:
            row = db.execute(
                "SELECT bank_points,bank_points_text FROM users WHERE uid=?",
                (str(uid),),
            ).fetchone()
            return self._read_bank_points(row) if row else 0

    def total_points_balance(self, uid: str) -> int:
        with self._session(self.connect()) as db:
            row = db.execute(
                "SELECT points,points_text,bank_points,bank_points_text FROM users WHERE uid=?",
                (str(uid),),
            ).fetchone()
            return self._read_points(row) + self._read_bank_points(row) if row else 0

    def purchase_custom_title(
        self, uid: str, price: int = 1_000_000, *, operation_id: str | None = None
    ) -> tuple[str, int]:
        """Unlock permanent custom profile-title editing, charging the wallet once."""
        try:
            cost = int(price)
        except (TypeError, ValueError, OverflowError):
            return "invalid", 0
        if not str(uid or "").strip() or cost <= 0:
            return "invalid", 0
        now = time.time()
        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT points,points_text,custom_title_unlocked FROM users WHERE uid=?",
                (str(uid),),
            ).fetchone()
            if row is None:
                return "missing", 0
            balance = self._read_points(row)
            if operation_id:
                prior = db.execute(
                    "SELECT operation_type,result_json FROM economy_operations WHERE operation_id=?",
                    (str(operation_id),),
                ).fetchone()
                if prior:
                    try:
                        result = json.loads(str(prior["result_json"] or "{}"))
                    except (TypeError, ValueError, json.JSONDecodeError):
                        return "duplicate", balance
                    if (
                        str(prior["operation_type"]) != "custom_title_purchase"
                        or str(result.get("uid") or "") != str(uid)
                        or str(result.get("price") or "") != str(cost)
                    ):
                        return "duplicate", balance
                    return "duplicate", balance
            if bool(row["custom_title_unlocked"]):
                return "owned", balance
            if balance < cost:
                return "insufficient", balance
            new_balance = balance - cost
            self._write_points(db, str(uid), new_balance, now=now)
            db.execute(
                "UPDATE users SET custom_title_unlocked=1 WHERE uid=?",
                (str(uid),),
            )
            op_id = str(operation_id or uuid.uuid4())
            result = {
                "uid": str(uid), "price": str(cost), "balance": str(new_balance),
            }
            db.execute(
                """INSERT INTO economy_operations(operation_id,operation_type,result_json,created_at)
                   VALUES(?,?,?,?)""",
                (op_id, "custom_title_purchase", json.dumps(result), now),
            )
            self._persist_economy(
                db, user_ids=[str(uid)], operation_id=op_id,
                event={
                    "operation_id": op_id,
                    "type": "custom_title_purchase",
                    "summary": f"Desbloqueo de título personalizado: -{cost} puntos",
                    "deltas": [{"uid": str(uid), "delta": -cost}],
                },
            )
            return "ok", new_balance

    def deposit_points(
        self, uid: str, amount: int | None, *, operation_id: str | None = None
    ) -> tuple[str, int, int]:
        """Move wallet points into the bank atomically; None deposits the full wallet."""
        if not str(uid or "").strip():
            return "invalid", 0, 0
        if amount is not None:
            try:
                value = int(amount)
            except (TypeError, ValueError, OverflowError):
                return "invalid", self.points_balance(uid), self.bank_balance(uid)
            if value <= 0:
                return "invalid", self.points_balance(uid), self.bank_balance(uid)
        now = time.time()
        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT points,points_text,bank_points,bank_points_text FROM users WHERE uid=?",
                (str(uid),),
            ).fetchone()
            if row is None:
                return "missing", 0, 0
            wallet = self._read_points(row)
            bank = self._read_bank_points(row)
            if operation_id:
                prior = db.execute(
                    "SELECT operation_type,result_json FROM economy_operations WHERE operation_id=?",
                    (str(operation_id),),
                ).fetchone()
                if prior:
                    try:
                        prior_result = json.loads(str(prior["result_json"] or "{}"))
                    except (TypeError, ValueError, json.JSONDecodeError):
                        return "duplicate", wallet, bank
                    requested = "todo" if amount is None else str(int(amount))
                    stored_requested = prior_result.get("requested_amount")
                    stored_amount = str(prior_result.get("amount") or "")
                    if (
                        str(prior["operation_type"]) != "bank_deposit"
                        or str(prior_result.get("uid") or "") != str(uid)
                        or (str(stored_requested) != requested if stored_requested is not None
                            else (amount is not None and stored_amount != requested))
                    ):
                        return "duplicate", wallet, bank
                    return "ok", wallet, bank
            value = wallet if amount is None else int(amount)
            if value <= 0 or wallet < value:
                return ("insufficient" if value > 0 else "empty"), wallet, bank
            new_wallet, new_bank = wallet - value, bank + value
            self._write_points(db, uid, new_wallet, now=now)
            self._write_bank_points(db, uid, new_bank, now=now)
            op_id = str(operation_id or uuid.uuid4())
            db.execute(
                "INSERT OR IGNORE INTO economy_operations(operation_id,operation_type,result_json,created_at) VALUES(?,?,?,?)",
                (
                    op_id, "bank_deposit",
                    json.dumps({"uid": str(uid), "amount": str(value), "wallet": str(new_wallet), "bank": str(new_bank)}),
                    now,
                ),
            )
            event = {
                "operation_id": op_id,
                "type": "bank_deposit",
                "summary": f"Depósito bancario de {value} puntos",
                "deltas": [{"uid": str(uid), "delta": -value}],
                "bank_deltas": [{"uid": str(uid), "delta": value}],
            }
            self._persist_economy(db, user_ids=[uid], event=event, operation_id=op_id)
            return "ok", new_wallet, new_bank

    def withdraw_points(
        self, uid: str, amount: int | None, *, operation_id: str | None = None
    ) -> tuple[str, int, int]:
        """Move banked points into the spendable wallet atomically; None withdraws all."""
        if not str(uid or "").strip():
            return "invalid", 0, 0
        if amount is not None:
            try:
                value = int(amount)
            except (TypeError, ValueError, OverflowError):
                return "invalid", self.points_balance(uid), self.bank_balance(uid)
            if value <= 0:
                return "invalid", self.points_balance(uid), self.bank_balance(uid)
        now = time.time()
        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT points,points_text,bank_points,bank_points_text FROM users WHERE uid=?",
                (str(uid),),
            ).fetchone()
            if row is None:
                return "missing", 0, 0
            wallet = self._read_points(row)
            bank = self._read_bank_points(row)
            if operation_id:
                prior = db.execute(
                    "SELECT operation_type,result_json FROM economy_operations WHERE operation_id=?",
                    (str(operation_id),),
                ).fetchone()
                if prior:
                    try:
                        prior_result = json.loads(str(prior["result_json"] or "{}"))
                    except (TypeError, ValueError, json.JSONDecodeError):
                        return "duplicate", wallet, bank
                    requested = "todo" if amount is None else str(int(amount))
                    stored_requested = prior_result.get("requested_amount")
                    stored_amount = str(prior_result.get("amount") or "")
                    if (
                        str(prior["operation_type"]) != "bank_withdraw"
                        or str(prior_result.get("uid") or "") != str(uid)
                        or (str(stored_requested) != requested if stored_requested is not None
                            else (amount is not None and stored_amount != requested))
                    ):
                        return "duplicate", wallet, bank
                    return "ok", wallet, bank
            value = bank if amount is None else int(amount)
            if value <= 0 or bank < value:
                return ("insufficient" if value > 0 else "empty"), wallet, bank
            new_wallet, new_bank = wallet + value, bank - value
            self._write_points(db, uid, new_wallet, now=now)
            self._write_bank_points(db, uid, new_bank, now=now)
            op_id = str(operation_id or uuid.uuid4())
            db.execute(
                "INSERT OR IGNORE INTO economy_operations(operation_id,operation_type,result_json,created_at) VALUES(?,?,?,?)",
                (
                    op_id, "bank_withdraw",
                    json.dumps({"uid": str(uid), "amount": str(value), "wallet": str(new_wallet), "bank": str(new_bank)}),
                    now,
                ),
            )
            event = {
                "operation_id": op_id,
                "type": "bank_withdraw",
                "summary": f"Retiro bancario de {value} puntos",
                "deltas": [{"uid": str(uid), "delta": value}],
                "bank_deltas": [{"uid": str(uid), "delta": -value}],
            }
            self._persist_economy(db, user_ids=[uid], event=event, operation_id=op_id)
            return "ok", new_wallet, new_bank

    def claim_work_reward(
        self, uid: str, amount: int = 10_000, cooldown: float = 30, daily_cap: int = 50_000,
        *, operation_id: str | None = None,
    ) -> tuple[str, int, int, int, int]:
        """Pay work salary under a rolling 24-hour cap; an event ID can only pay once.

        Returns (status, wallet_balance, amount_paid, earned_in_window, cooldown_seconds).
        """
        try:
            reward, wait, cap = int(amount), float(cooldown), int(daily_cap)
        except (TypeError, ValueError, OverflowError):
            return "invalid", 0, 0, 0, 0
        if not str(uid).strip() or reward <= 0 or wait <= 0 or cap <= 0:
            return "invalid", 0, 0, 0, 0
        now = time.time()
        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            user = db.execute(
                "SELECT points,points_text FROM users WHERE uid=?", (str(uid),)
            ).fetchone()
            if not user:
                return "missing", 0, 0, 0, 0
            balance = self._read_points(user)
            window = db.execute(
                "SELECT window_started_at,earned FROM work_reward_windows WHERE uid=?",
                (str(uid),),
            ).fetchone()
            if window and now - float(window["window_started_at"]) < 86400:
                earned = int(window["earned"])
                window_started = float(window["window_started_at"])
            else:
                earned = 0
                window_started = now
            if operation_id:
                prior = db.execute(
                    "SELECT operation_type,result_json FROM economy_operations WHERE operation_id=?",
                    (str(operation_id),),
                ).fetchone()
                if prior:
                    try:
                        prior_result = json.loads(str(prior["result_json"] or "{}"))
                    except (TypeError, ValueError, json.JSONDecodeError):
                        return "duplicate", balance, 0, earned, 0
                    if (
                        str(prior["operation_type"]) != "work"
                        or str(prior_result.get("uid") or "") != str(uid)
                    ):
                        return "duplicate", balance, 0, earned, 0
                    return "duplicate", balance, 0, earned, 0
            claim = db.execute(
                "SELECT claimed_at FROM reward_claims WHERE uid=? AND action='work'",
                (str(uid),),
            ).fetchone()
            if claim and now - float(claim["claimed_at"]) < wait:
                remaining = max(1, int(wait - (now - float(claim["claimed_at"]))))
                return "cooldown", balance, 0, earned, remaining
            if earned >= cap:
                db.execute(
                    """INSERT INTO work_reward_windows(uid,window_started_at,earned) VALUES(?,?,?)
                       ON CONFLICT(uid) DO UPDATE SET
                       window_started_at=excluded.window_started_at,earned=excluded.earned""",
                    (str(uid), window_started, earned),
                )
                return "capped", balance, 0, earned, 0
            paid = min(reward, cap - earned)
            new_balance = balance + paid
            if new_balance < balance:
                return "overflow", balance, 0, earned, 0
            db.execute(
                """INSERT INTO reward_claims(uid,action,claimed_at) VALUES(?,'work',?)
                   ON CONFLICT(uid,action) DO UPDATE SET claimed_at=excluded.claimed_at""",
                (str(uid), now),
            )
            new_earned = earned + paid
            db.execute(
                """INSERT INTO work_reward_windows(uid,window_started_at,earned) VALUES(?,?,?)
                   ON CONFLICT(uid) DO UPDATE SET
                   window_started_at=excluded.window_started_at,earned=excluded.earned""",
                (str(uid), window_started, new_earned),
            )
            self._write_points(db, str(uid), new_balance, now=now)
            op_id = str(operation_id or uuid.uuid4())
            result = {
                "uid": str(uid), "reward": str(reward), "paid": str(paid),
                "balance": str(new_balance), "earned": str(new_earned),
            }
            db.execute(
                """INSERT INTO economy_operations(operation_id,operation_type,result_json,created_at)
                   VALUES(?,?,?,?)""",
                (op_id, "work", json.dumps(result), now),
            )
            self._persist_economy(
                db, user_ids=[str(uid)], operation_id=op_id,
                event={
                    "operation_id": op_id,
                    "type": "work",
                    "summary": f"Salario de trabajo: +{paid} puntos",
                    "deltas": [{"uid": str(uid), "delta": paid}],
                },
            )
            return "ok", new_balance, paid, new_earned, 0

    def claim_reward(
        self, uid: str, action: str, amount: int, cooldown: float, *,
        operation_id: str | None = None,
    ) -> tuple[bool, int]:
        try:
            reward, wait = int(amount), float(cooldown)
        except (TypeError, ValueError, OverflowError):
            return False, -1
        if not str(uid).strip() or not str(action).strip() or reward <= 0 or wait <= 0:
            return False, -1
        now = time.time()
        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            user = db.execute("SELECT points,points_text FROM users WHERE uid=?", (str(uid),)).fetchone()
            if not user:
                return False, -1
            balance = self._read_points(user)
            if operation_id:
                prior = db.execute(
                    "SELECT operation_type,result_json FROM economy_operations WHERE operation_id=?",
                    (str(operation_id),),
                ).fetchone()
                if prior:
                    return False, -3
            row = db.execute(
                "SELECT claimed_at FROM reward_claims WHERE uid=? AND action=?",
                (str(uid), str(action)),
            ).fetchone()
            if row and now - float(row["claimed_at"]) < wait:
                return False, max(1, int(wait - (now - float(row["claimed_at"]))))
            new_balance = balance + reward
            if new_balance < balance:
                return False, -2
            db.execute(
                """INSERT INTO reward_claims(uid,action,claimed_at) VALUES(?,?,?)
                   ON CONFLICT(uid,action) DO UPDATE SET claimed_at=excluded.claimed_at""",
                (str(uid), str(action), now),
            )
            self._write_points(db, uid, new_balance, now=now)
            op_id = str(operation_id or uuid.uuid4())
            result = {
                "uid": str(uid), "action": str(action),
                "reward": str(reward), "balance": str(new_balance),
            }
            db.execute(
                """INSERT INTO economy_operations(operation_id,operation_type,result_json,created_at)
                   VALUES(?,?,?,?)""",
                (op_id, str(action), json.dumps(result), now),
            )
            self._persist_economy(
                db, user_ids=[uid], operation_id=op_id,
                event={
                    "operation_id": op_id, "type": str(action),
                    "summary": f"Recompensa {action}: +{reward} puntos",
                    "deltas": [{"uid": uid, "delta": reward}],
                },
            )
            return True, new_balance

    def grant_points(self, uid: str, nickname: str, amount: int, *, operation_id: str | None = None) -> tuple[str, int]:
        try:
            value = int(amount)
        except (TypeError, ValueError, OverflowError):
            return "invalid", 0
        if not str(uid).strip() or value <= 0:
            return "invalid", 0
        now = time.time()
        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            if operation_id:
                prior = db.execute("SELECT result_json FROM economy_operations WHERE operation_id=?", (str(operation_id),)).fetchone()
                if prior:
                    return "ok", self.points_balance(uid)
            row = db.execute("SELECT points,points_text FROM users WHERE uid=?", (str(uid),)).fetchone()
            if row:
                balance = self._read_points(row) + value
                db.execute(
                    "UPDATE users SET nickname=?,last_seen=? WHERE uid=?",
                    (str(nickname)[:80] or "Usuario", now, str(uid)),
                )
                self._write_points(db, uid, balance, now=now)
            else:
                db.execute(
                    """INSERT INTO users(uid,nickname,points,points_text,created_at,last_seen)
                       VALUES(?,?,?,?,?,?)""",
                    (str(uid), str(nickname)[:80] or "Usuario",
                     min(value, MAX_SQLITE_INTEGER), str(value), now, now),
                )
                balance = value
            import json
            op_id = str(operation_id or uuid.uuid4())
            db.execute(
                "INSERT OR IGNORE INTO economy_operations(operation_id,operation_type,result_json,created_at) VALUES(?,?,?,?)",
                (op_id, "owner_grant", json.dumps({"uid": str(uid), "amount": str(value), "balance": str(balance)}), now),
            )
            self._persist_economy(db, user_ids=[uid], operation_id=op_id, event={"operation_id": op_id, "type": "owner_grant", "summary": f"Entrega del propietario: {value} puntos a {nickname}", "deltas": [{"uid": uid, "delta": value}]})
            return "ok", balance

    def transfer_points(
        self, sender_uid: str, target_uid: str, amount: int, *,
        operation_id: str | None = None,
    ) -> str:
        try:
            value = int(amount)
        except (TypeError, ValueError, OverflowError):
            return "invalid"
        if value <= 0 or str(sender_uid) == str(target_uid):
            return "invalid"
        now = time.time()
        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            if operation_id:
                prior = db.execute(
                    "SELECT 1 FROM economy_operations WHERE operation_id=?",
                    (str(operation_id),),
                ).fetchone()
                if prior:
                    return "ok"
            sender = db.execute(
                "SELECT points,points_text FROM users WHERE uid=?",
                (str(sender_uid),),
            ).fetchone()
            target = db.execute(
                "SELECT points,points_text FROM users WHERE uid=?",
                (str(target_uid),),
            ).fetchone()
            if not sender or not target:
                return "missing"
            sender_balance = self._read_points(sender)
            if sender_balance < value:
                return "insufficient"
            self._write_points(db, sender_uid, sender_balance - value, now=now)
            self._write_points(db, target_uid, self._read_points(target) + value, now=now)
            op_id = str(operation_id or uuid.uuid4())
            db.execute(
                "INSERT OR IGNORE INTO economy_operations(operation_id,operation_type,result_json,created_at) VALUES(?,?,?,?)",
                (
                    op_id, "transfer",
                    json.dumps({"sender_uid": str(sender_uid), "target_uid": str(target_uid), "amount": str(value)}),
                    now,
                ),
            )
            event = {
                "operation_id": op_id,
                "type": "transfer",
                "summary": f"Transferencia de {value} puntos",
                "deltas": [
                    {"uid": str(sender_uid), "delta": -value},
                    {"uid": str(target_uid), "delta": value},
                ],
            }
            self._persist_economy(
                db, user_ids=[sender_uid, target_uid], event=event, operation_id=op_id
            )
            return "ok"

    def _expire_point_wagers(self, db: sqlite3.Connection, now: float) -> int:
        rows = db.execute(
            "SELECT id,challenger_uid,stake,stake_text FROM point_wagers WHERE status='pending' AND expires_at<=?",
            (now,),
        ).fetchall()
        deltas: list[dict[str, Any]] = []
        for row in rows:
            user = db.execute(
                "SELECT points,points_text FROM users WHERE uid=?", (str(row["challenger_uid"]),)
            ).fetchone()
            if user:
                refund = int(row["stake_text"] or row["stake"])
                Store._write_points(db, row["challenger_uid"], Store._read_points(user) + refund)
                deltas.append({"uid": str(row["challenger_uid"]), "delta": refund})
            db.execute("UPDATE point_wagers SET status='expired',settled_at=? WHERE id=?", (now, int(row["id"])))
        if rows:
            self._persist_economy(
                db,
                user_ids=[item["uid"] for item in deltas],
                wager_ids=[int(row["id"]) for row in rows],
                event={"type": "wager_expired", "summary": f"Caducaron {len(rows)} apuesta(s)", "deltas": deltas},
            )
        return len(rows)

    def create_point_wager(self, room_id: str, challenger_uid: str, challenger_name: str,
                           target_uid: str, target_name: str, stake: int) -> tuple[str, int, int]:
        if stake < 10 or str(challenger_uid) == str(target_uid):
            return "invalid", 0, self.points_balance(challenger_uid)
        now = time.time()
        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire_point_wagers(db, now)
            challenger = db.execute("SELECT points,points_text FROM users WHERE uid=?", (str(challenger_uid),)).fetchone()
            target = db.execute("SELECT uid FROM users WHERE uid=?", (str(target_uid),)).fetchone()
            if not challenger or not target:
                return "missing", 0, self._read_points(challenger) if challenger else 0
            balance = self._read_points(challenger)
            if balance < stake:
                return "insufficient", 0, balance
            self._write_points(db, challenger_uid, balance - stake, now=now)
            cursor = db.execute(
                """INSERT INTO point_wagers(room_id,challenger_uid,challenger_name,target_uid,target_name,stake,stake_text,created_at,expires_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (str(room_id), str(challenger_uid), str(challenger_name)[:80], str(target_uid),
                 str(target_name)[:80], min(stake, 9_223_372_036_854_775_807), str(stake), now, now + 600),
            )
            wager_id = int(cursor.lastrowid)
            self._persist_economy(db, user_ids=[challenger_uid], wager_ids=[wager_id], event={"type": "wager_created", "summary": f"Reto de apuesta por {stake} puntos", "deltas": [{"uid": challenger_uid, "delta": -stake}]})
            return "ok", wager_id, balance - stake

    def accept_point_wager(self, room_id: str, wager_id: int, target_uid: str,
                           challenger_roll: int, target_roll: int) -> tuple[str, dict[str, Any]]:
        now = time.time()
        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire_point_wagers(db, now)
            row = db.execute("SELECT * FROM point_wagers WHERE id=? AND room_id=?", (int(wager_id), str(room_id))).fetchone()
            if not row:
                return "missing", {}
            wager = dict(row)
            wager["stake"] = int(wager.get("stake_text") or wager["stake"])
            if wager["status"] != "pending":
                return "closed", wager
            if str(wager["target_uid"]) != str(target_uid):
                return "not_target", wager
            target = db.execute("SELECT points,points_text FROM users WHERE uid=?", (str(target_uid),)).fetchone()
            if not target:
                return "missing_user", wager
            stake = int(wager["stake_text"] or wager["stake"])
            target_balance = self._read_points(target)
            if target_balance < stake:
                return "insufficient", wager
            challenger_uid = str(wager["challenger_uid"])
            challenger = db.execute("SELECT points,points_text FROM users WHERE uid=?", (challenger_uid,)).fetchone()
            if not challenger:
                return "missing_user", wager
            self._write_points(db, target_uid, target_balance - stake, now=now)
            challenger_balance = self._read_points(challenger)
            if challenger_roll == target_roll:
                self._write_points(db, challenger_uid, challenger_balance + stake, now=now)
                self._write_points(db, target_uid, target_balance, now=now)
                winner_uid, status = None, "tie"
                ledger_deltas = [{"uid": challenger_uid, "delta": stake}]
            else:
                winner_uid = challenger_uid if challenger_roll > target_roll else str(target_uid)
                winning_balance = challenger_balance if winner_uid == challenger_uid else target_balance - stake
                self._write_points(db, winner_uid, winning_balance + stake * 2, now=now)
                status = "settled"
                ledger_deltas = (
                    [{"uid": challenger_uid, "delta": stake * 2}, {"uid": str(target_uid), "delta": -stake}]
                    if winner_uid == challenger_uid
                    else [{"uid": str(target_uid), "delta": stake}]
                )
            db.execute(
                """UPDATE point_wagers SET status=?,challenger_roll=?,target_roll=?,winner_uid=?,settled_at=? WHERE id=?""",
                (status, int(challenger_roll), int(target_roll), winner_uid, now, int(wager_id)),
            )
            wager.update({"status": status, "challenger_roll": int(challenger_roll),
                          "target_roll": int(target_roll), "winner_uid": winner_uid})
            self._persist_economy(db, user_ids=[challenger_uid, str(target_uid)], wager_ids=[wager_id], event={"type": "wager_" + status, "summary": f"Apuesta #{wager_id} resuelta: {status}", "deltas": ledger_deltas})
            return "ok", wager

    def reject_point_wager(self, room_id: str, wager_id: int, target_uid: str) -> tuple[str, dict[str, Any]]:
        now = time.time()
        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire_point_wagers(db, now)
            row = db.execute("SELECT * FROM point_wagers WHERE id=? AND room_id=?", (int(wager_id), str(room_id))).fetchone()
            if not row:
                return "missing", {}
            wager = dict(row)
            wager["stake"] = int(wager.get("stake_text") or wager["stake"])
            if wager["status"] != "pending":
                return "closed", wager
            if str(wager["target_uid"]) != str(target_uid):
                return "not_target", wager
            user = db.execute("SELECT points,points_text FROM users WHERE uid=?", (str(wager["challenger_uid"]),)).fetchone()
            if user:
                self._write_points(db, wager["challenger_uid"], self._read_points(user) + wager["stake"])
            db.execute("UPDATE point_wagers SET status='rejected',settled_at=? WHERE id=?", (now, int(wager_id)))
            wager["status"] = "rejected"
            self._persist_economy(db, user_ids=[str(wager["challenger_uid"])], wager_ids=[wager_id], event={"type": "wager_rejected", "summary": f"Apuesta #{wager_id} rechazada", "deltas": [{"uid": str(wager["challenger_uid"]), "delta": int(wager["stake"])}]})
            return "ok", wager

    def point_wager_history(self, uid: str, limit: int = 5) -> list[dict[str, Any]]:
        with self._session(self.connect()) as db:
            rows = db.execute(
                """SELECT id,challenger_name,target_name,stake,stake_text,status,challenger_roll,target_roll,winner_uid,created_at
                   FROM point_wagers WHERE challenger_uid=? OR target_uid=? ORDER BY id DESC LIMIT ?""",
                (str(uid), str(uid), max(1, min(10, int(limit)))),
            ).fetchall()
            return [{**dict(row), "stake": int(row["stake_text"] or row["stake"])} for row in rows]

    def settle_roulette_once(
        self, uid: str, wager: int, payout: int, *,
        operation_id: str | None = None, details: dict[str, Any] | None = None,
    ) -> tuple[str, int, dict[str, Any]]:
        if wager <= 0 or payout < 0 or payout > wager * 36:
            return "invalid", self.points_balance(uid), {}
        op_id = str(operation_id or uuid.uuid4())
        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute(
                "SELECT operation_type,result_json FROM economy_operations WHERE operation_id=?",
                (op_id,),
            ).fetchone()
            if prior:
                current = db.execute(
                    "SELECT points,points_text FROM users WHERE uid=?", (str(uid),)
                ).fetchone()
                current_balance = self._read_points(current) if current else 0
                if str(prior["operation_type"]) != "roulette":
                    return "duplicate", current_balance, {}
                try:
                    result = json.loads(str(prior["result_json"] or "{}"))
                except (TypeError, ValueError):
                    result = {}
                return "ok", int(result.get("balance", current_balance)), result
            row = db.execute(
                "SELECT points,points_text FROM users WHERE uid=?", (str(uid),)
            ).fetchone()
            if not row:
                return "missing", 0, {}
            balance = self._read_points(row)
            if balance < wager:
                return "insufficient", balance, {}
            now = time.time()
            new_balance = balance - wager + payout
            settlement = {
                "uid": str(uid),
                "wager": str(wager),
                "payout": str(payout),
                "balance": str(new_balance),
                "details": dict(details or {}),
            }
            db.execute(
                """INSERT INTO economy_operations(operation_id,operation_type,result_json,created_at)
                   VALUES(?,?,?,?)""",
                (op_id, "roulette", json.dumps(settlement, ensure_ascii=False), now),
            )
            self._write_points(db, uid, new_balance, now=now)
            self._persist_economy(
                db, user_ids=[uid], operation_id=op_id,
                event={
                    "operation_id": op_id,
                    "type": "roulette",
                    "summary": f"Ruleta: apuesta {wager}, pago {payout}",
                    "deltas": [{"uid": uid, "delta": payout - wager}],
                },
            )
            return "ok", new_balance, settlement

    def settle_roulette(self, uid: str, wager: int, payout: int) -> tuple[str, int]:
        """Compatibility wrapper retaining the original two-value result."""
        status, balance, _ = self.settle_roulette_once(uid, wager, payout)
        return status, balance

    def points_ranking(self, limit: int = 10) -> list[dict[str, Any]]:
        """Rank total wealth (wallet plus bank) without SQLite integer truncation."""
        with self._session(self.connect()) as db:
            rows = db.execute(
                "SELECT nickname,points,points_text,bank_points,bank_points_text,last_seen FROM users"
            ).fetchall()
            ranked = [
                (
                    self._read_points(row) + self._read_bank_points(row),
                    float(row["last_seen"] or 0),
                    str(row["nickname"] or "Usuario"),
                )
                for row in rows
            ]
            ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
            return [
                {"nickname": nickname, "points": total}
                for total, _, nickname in ranked[:max(1, min(20, int(limit)))]
            ]

    def add_affinity(self, uid: str, target_uid: str, amount: int = 1) -> int:
        if uid == target_uid:
            return 0
        now = time.time()
        with self._session(self.connect()) as db:
            db.execute(
                """INSERT INTO affinities(uid,target_uid,score,last_at) VALUES(?,?,?,?)
                   ON CONFLICT(uid,target_uid) DO UPDATE SET
                   score=MIN(100,affinities.score+excluded.score),last_at=excluded.last_at""",
                (str(uid), str(target_uid), max(1, min(5, int(amount))), now),
            )
            row = db.execute(
                "SELECT score FROM affinities WHERE uid=? AND target_uid=?",
                (str(uid), str(target_uid)),
            ).fetchone()
            return int(row["score"]) if row else 0

    def get_affinity(self, uid: str, target_uid: str) -> int:
        with self._session(self.connect()) as db:
            row = db.execute(
                "SELECT score FROM affinities WHERE uid=? AND target_uid=?",
                (str(uid), str(target_uid)),
            ).fetchone()
            return int(row["score"]) if row else 0

    def send_gift(
        self, sender_uid: str, sender_name: str, target_uid: str, target_name: str,
        message: str = "", *, operation_id: str | None = None,
    ) -> tuple[str, int]:
        """Atomically transfer gift points, write the wall entry and award affinity."""
        if not str(sender_uid).strip() or not str(target_uid).strip() or str(sender_uid) == str(target_uid):
            return "invalid", 0
        op_id = str(operation_id or uuid.uuid4())
        now = time.time()
        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute(
                "SELECT operation_type,result_json FROM economy_operations WHERE operation_id=?",
                (op_id,),
            ).fetchone()
            if prior:
                current = db.execute(
                    "SELECT points,points_text FROM users WHERE uid=?", (str(sender_uid),)
                ).fetchone()
                current_balance = self._read_points(current) if current else 0
                if str(prior["operation_type"]) != "gift":
                    return "duplicate", current_balance
                try:
                    result = json.loads(str(prior["result_json"] or "{}"))
                    return "ok", int(result.get("sender_balance", current_balance))
                except (TypeError, ValueError):
                    return "ok", current_balance
            sender = db.execute(
                "SELECT points,points_text FROM users WHERE uid=?", (str(sender_uid),)
            ).fetchone()
            target = db.execute(
                "SELECT points,points_text FROM users WHERE uid=?", (str(target_uid),)
            ).fetchone()
            if not sender or not target:
                return "missing", self._read_points(sender) if sender else 0
            sender_balance = self._read_points(sender)
            if sender_balance < 20:
                return "insufficient", sender_balance
            target_balance = self._read_points(target)
            new_sender = sender_balance - 20
            new_target = target_balance + 20
            if new_target < target_balance:
                return "overflow", sender_balance
            self._write_points(db, str(sender_uid), new_sender, now=now)
            self._write_points(db, str(target_uid), new_target, now=now)
            db.execute(
                """INSERT INTO gifts(sender_uid,sender_name,target_uid,target_name,message,created_at)
                   VALUES(?,?,?,?,?,?)""",
                (str(sender_uid), str(sender_name)[:80], str(target_uid),
                 str(target_name)[:80], str(message)[:160], now),
            )
            db.execute(
                """DELETE FROM gifts WHERE target_uid=? AND id NOT IN
                   (SELECT id FROM gifts WHERE target_uid=? ORDER BY id DESC LIMIT 5)""",
                (str(target_uid), str(target_uid)),
            )
            db.execute(
                """INSERT INTO affinities(uid,target_uid,score,last_at) VALUES(?,?,2,?)
                   ON CONFLICT(uid,target_uid) DO UPDATE SET
                   score=MIN(100,affinities.score+2),last_at=excluded.last_at""",
                (str(sender_uid), str(target_uid), now),
            )
            result = {
                "sender_uid": str(sender_uid),
                "target_uid": str(target_uid),
                "amount": "20",
                "sender_balance": str(new_sender),
            }
            db.execute(
                """INSERT INTO economy_operations(operation_id,operation_type,result_json,created_at)
                   VALUES(?,?,?,?)""",
                (op_id, "gift", json.dumps(result, ensure_ascii=False), now),
            )
            self._persist_economy(
                db, user_ids=[str(sender_uid), str(target_uid)], operation_id=op_id,
                event={
                    "operation_id": op_id,
                    "type": "gift",
                    "summary": f"Regalo de {sender_name} a {target_name}: 20 puntos",
                    "deltas": [
                        {"uid": str(sender_uid), "delta": -20},
                        {"uid": str(target_uid), "delta": 20},
                    ],
                },
            )
            return "ok", new_sender

    def add_gift(self, sender_uid: str, sender_name: str, target_uid: str, target_name: str, message: str = "") -> int:
        now = time.time()
        with self._session(self.connect()) as db:
            cursor = db.execute(
                """INSERT INTO gifts(sender_uid,sender_name,target_uid,target_name,message,created_at)
                   VALUES(?,?,?,?,?,?)""",
                (str(sender_uid), str(sender_name)[:80], str(target_uid), str(target_name)[:80], str(message)[:160], now),
            )
            db.execute(
                """DELETE FROM gifts WHERE target_uid=? AND id NOT IN
                   (SELECT id FROM gifts WHERE target_uid=? ORDER BY id DESC LIMIT 5)""",
                (str(target_uid), str(target_uid)),
            )
            return int(cursor.lastrowid)

    def economy_transactions_for_user(self, uid: str, limit: int = 10) -> list[dict[str, Any]]:
        """Return the user's own recent wallet and bank movements."""
        with self._session(self.connect()) as db:
            rows = db.execute(
                """SELECT t.operation_id,t.event_type,t.summary,t.created_at,
                          u.delta_text,u.bank_delta_text
                   FROM economy_transaction_users u
                   JOIN economy_transactions t ON t.operation_id=u.operation_id
                   WHERE u.uid=? ORDER BY t.created_at DESC,t.operation_id DESC LIMIT ?""",
                (str(uid), max(1, min(20, int(limit)))),
            ).fetchall()
            return [
                {
                    **dict(row),
                    "delta": int(row["delta_text"] or "0"),
                    "bank_delta": int(row["bank_delta_text"] or "0"),
                }
                for row in rows
            ]

    def bank_transactions_for_user(self, uid: str, limit: int = 10) -> list[dict[str, Any]]:
        """Return only bank-related movements for one member."""
        with self._session(self.connect()) as db:
            rows = db.execute(
                """SELECT t.operation_id,t.event_type,t.summary,t.created_at,
                          u.delta_text,u.bank_delta_text
                   FROM economy_transaction_users u
                   JOIN economy_transactions t ON t.operation_id=u.operation_id
                   WHERE u.uid=? AND u.bank_delta_text<>'0'
                   ORDER BY t.created_at DESC,t.operation_id DESC LIMIT ?""",
                (str(uid), max(1, min(20, int(limit)))),
            ).fetchall()
            return [
                {
                    **dict(row),
                    "delta": int(row["delta_text"] or "0"),
                    "bank_delta": int(row["bank_delta_text"] or "0"),
                }
                for row in rows
            ]

    def economy_integrity_check(self) -> dict[str, int]:
        """Read-only consistency scan for account balances and work reward windows."""
        report = {
            "accounts": 0, "negative_wallets": 0, "negative_banks": 0,
            "invalid_balances": 0, "legacy_mismatches": 0,
            "invalid_work_windows": 0,
        }
        with self._session(self.connect()) as db:
            rows = db.execute(
                "SELECT points,points_text,bank_points,bank_points_text FROM users"
            ).fetchall()
            report["accounts"] = len(rows)
            for row in rows:
                try:
                    wallet = self._read_points(row)
                    bank = self._read_bank_points(row)
                    report["negative_wallets"] += int(wallet < 0)
                    report["negative_banks"] += int(bank < 0)
                    report["legacy_mismatches"] += int(
                        int(row["points"] or 0) != min(wallet, MAX_SQLITE_INTEGER)
                        or int(row["bank_points"] or 0) != min(bank, MAX_SQLITE_INTEGER)
                    )
                except (TypeError, ValueError, OverflowError):
                    report["invalid_balances"] += 1
            for row in db.execute(
                "SELECT window_started_at,earned FROM work_reward_windows"
            ).fetchall():
                try:
                    earned = int(row["earned"])
                    started = float(row["window_started_at"])
                    if earned < 0 or earned > 50_000 or started > time.time() + 300:
                        report["invalid_work_windows"] += 1
                except (TypeError, ValueError, OverflowError):
                    report["invalid_work_windows"] += 1
        return report

    def economy_stats(self) -> dict[str, Any]:
        """Calculate exact global totals and the last-24-hour ledger flow."""
        with self._session(self.connect()) as db:
            users = db.execute(
                "SELECT points,points_text,bank_points,bank_points_text FROM users"
            ).fetchall()
            wallet_total = sum(self._read_points(row) for row in users)
            bank_total = sum(self._read_bank_points(row) for row in users)
            cutoff = time.time() - 86400
            recent = db.execute(
                """SELECT u.delta_text,u.bank_delta_text
                   FROM economy_transaction_users u
                   JOIN economy_transactions t ON t.operation_id=u.operation_id
                   WHERE t.created_at>=?""",
                (cutoff,),
            ).fetchall()
            wallet_in = wallet_out = bank_in = bank_out = 0
            for row in recent:
                wallet_delta = int(row["delta_text"] or "0")
                bank_delta = int(row["bank_delta_text"] or "0")
                wallet_in += max(0, wallet_delta)
                wallet_out += max(0, -wallet_delta)
                bank_in += max(0, bank_delta)
                bank_out += max(0, -bank_delta)
            transaction_count = int(
                db.execute("SELECT COUNT(*) FROM economy_transactions").fetchone()[0]
            )
            return {
                "accounts": len(users),
                "wallet_total": wallet_total,
                "bank_total": bank_total,
                "total_wealth": wallet_total + bank_total,
                "transactions": transaction_count,
                "wallet_in_24h": wallet_in,
                "wallet_out_24h": wallet_out,
                "bank_in_24h": bank_in,
                "bank_out_24h": bank_out,
            }

    def received_gifts(self, uid: str, limit: int = 5) -> list[dict[str, Any]]:
        with self._session(self.connect()) as db:
            rows = db.execute(
                """SELECT sender_name,message,created_at FROM gifts
                   WHERE target_uid=? AND created_at>=? ORDER BY id DESC LIMIT ?""",
                (str(uid), time.time() - 30 * 86400, max(1, min(5, int(limit)))),
            ).fetchall()
            return [dict(row) for row in rows]


    def create_playlist(self, room_id: str, owner_uid: str, name: str) -> bool:
        clean = " ".join(str(name or "").split())[:48]
        if not clean:
            return False
        with self._session(self.connect()) as db:
            exists = db.execute(
                "SELECT 1 FROM dj_playlists WHERE room_id=? AND owner_uid=? AND name=? COLLATE NOCASE",
                (str(room_id), str(owner_uid), clean),
            ).fetchone()
            if exists:
                return False
            try:
                db.execute(
                    "INSERT INTO dj_playlists(room_id,owner_uid,name,created_at) VALUES(?,?,?,?)",
                    (str(room_id), str(owner_uid), clean, time.time()),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def list_playlists(self, room_id: str, owner_uid: str) -> list[dict[str, Any]]:
        with self._session(self.connect()) as db:
            rows = db.execute(
                """SELECT p.id,p.name,p.created_at,COUNT(t.id) AS tracks
                   FROM dj_playlists p LEFT JOIN dj_playlist_tracks t ON t.playlist_id=p.id
                   WHERE p.room_id=? AND p.owner_uid=? GROUP BY p.id ORDER BY p.name COLLATE NOCASE""",
                (str(room_id), str(owner_uid)),
            ).fetchall()
            return [dict(row) for row in rows]

    def add_playlist_track(self, room_id: str, owner_uid: str, name: str, track: dict[str, Any]) -> str:
        with self._session(self.connect()) as db:
            playlist = db.execute(
                "SELECT id FROM dj_playlists WHERE room_id=? AND owner_uid=? AND name=? COLLATE NOCASE",
                (str(room_id), str(owner_uid), str(name).strip()),
            ).fetchone()
            if not playlist:
                return "missing"
            count = db.execute("SELECT COUNT(*) AS n FROM dj_playlist_tracks WHERE playlist_id=?", (playlist["id"],)).fetchone()["n"]
            if int(count) >= 40:
                return "full"
            required = ("title", "creator", "license", "source", "url", "item_url")
            if any(not str(track.get(key) or "").strip() for key in required):
                return "invalid"
            db.execute(
                """INSERT INTO dj_playlist_tracks
                   (playlist_id,title,creator,license,source,url,item_url,identifier,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (playlist["id"], *(str(track.get(key) or "")[:1000] for key in required),
                 str(track.get("identifier") or "")[:120], time.time()),
            )
            return "ok"

    def playlist_tracks(self, room_id: str, owner_uid: str, name: str) -> list[dict[str, Any]]:
        with self._session(self.connect()) as db:
            playlist = db.execute(
                "SELECT id FROM dj_playlists WHERE room_id=? AND owner_uid=? AND name=? COLLATE NOCASE",
                (str(room_id), str(owner_uid), str(name).strip()),
            ).fetchone()
            if not playlist:
                return []
            rows = db.execute(
                """SELECT title,creator,license,source,url,item_url,identifier
                   FROM dj_playlist_tracks WHERE playlist_id=? ORDER BY id LIMIT 40""",
                (playlist["id"],),
            ).fetchall()
            return [dict(row) for row in rows]

    def remove_playlist_track(self, room_id: str, owner_uid: str, name: str, position: int) -> bool:
        """Remove one 1-based playlist position, scoped to its owning user and room."""
        try:
            index = int(position)
        except (TypeError, ValueError):
            return False
        if index < 1:
            return False
        with self._session(self.connect()) as db:
            playlist = db.execute(
                "SELECT id FROM dj_playlists WHERE room_id=? AND owner_uid=? AND name=? COLLATE NOCASE",
                (str(room_id), str(owner_uid), str(name).strip()),
            ).fetchone()
            if not playlist:
                return False
            row = db.execute(
                "SELECT id FROM dj_playlist_tracks WHERE playlist_id=? ORDER BY id LIMIT 1 OFFSET ?",
                (playlist["id"], index - 1),
            ).fetchone()
            if not row:
                return False
            db.execute("DELETE FROM dj_playlist_tracks WHERE id=? AND playlist_id=?", (row["id"], playlist["id"]))
            return True

    def delete_playlist(self, room_id: str, owner_uid: str, name: str) -> bool:
        with self._session(self.connect()) as db:
            row = db.execute(
                "SELECT id FROM dj_playlists WHERE room_id=? AND owner_uid=? AND name=? COLLATE NOCASE",
                (str(room_id), str(owner_uid), str(name).strip()),
            ).fetchone()
            if not row:
                return False
            db.execute("DELETE FROM dj_playlist_tracks WHERE playlist_id=?", (row["id"],))
            db.execute("DELETE FROM dj_playlists WHERE id=?", (row["id"],))
            return True

    def add_warning(
        self, room_id: str, target_uid: str, target_name: str,
        moderator_uid: str, moderator_name: str, reason: str,
    ) -> int:
        with self._session(self.connect()) as db:
            cursor = db.execute(
                """INSERT INTO moderation_warnings
                   (room_id,target_uid,target_name,moderator_uid,moderator_name,reason,created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (
                    str(room_id), str(target_uid), str(target_name)[:80],
                    str(moderator_uid), str(moderator_name)[:80],
                    str(reason or "Sin motivo indicado")[:240], time.time(),
                ),
            )
            return int(cursor.lastrowid)

    def warnings(self, room_id: str, target_uid: str | None = None) -> list[dict[str, Any]]:
        query = (
            "SELECT id,target_name,moderator_name,reason,active,created_at "
            "FROM moderation_warnings WHERE room_id=?"
        )
        params: list[Any] = [str(room_id)]
        if target_uid:
            query += " AND target_uid=?"
            params.append(str(target_uid))
        query += " ORDER BY id DESC LIMIT 15"
        with self._session(self.connect()) as db:
            return [dict(row) for row in db.execute(query, params).fetchall()]

    def remove_warning(self, room_id: str, warning_id: int, moderator_uid: str) -> bool:
        with self._session(self.connect()) as db:
            cursor = db.execute(
                """UPDATE moderation_warnings
                   SET active=0, removed_at=?, removed_by=?
                   WHERE id=? AND room_id=? AND active=1""",
                (time.time(), str(moderator_uid), int(warning_id), str(room_id)),
            )
            return cursor.rowcount > 0

    def get_setting(self, room_id: str, key: str, default: str) -> str:
        with self._session(self.connect()) as db:
            row = db.execute(
                "SELECT setting_value FROM room_settings WHERE room_id=? AND setting_key=?",
                (str(room_id), str(key)),
            ).fetchone()
            return str(row["setting_value"]) if row else default

    def set_setting(self, room_id: str, key: str, value: str) -> None:
        with self._session(self.connect()) as db:
            db.execute(
                """INSERT INTO room_settings(room_id,setting_key,setting_value,updated_at)
                   VALUES(?,?,?,?) ON CONFLICT(room_id,setting_key) DO UPDATE SET
                   setting_value=excluded.setting_value,updated_at=excluded.updated_at""",
                (str(room_id), str(key), str(value), time.time()),
            )


    def create_poll(self, room_id: str, creator_uid: str, question: str, options: list[str]) -> int:
        import json
        if not 2 <= len(options) <= 8:
            raise ValueError("A poll must have between 2 and 8 options.")
        now = time.time()
        with self._session(self.connect()) as db:
            cursor = db.execute(
                "INSERT INTO polls(room_id,creator_uid,question,options_json,created_at) VALUES(?,?,?,?,?)",
                (str(room_id), str(creator_uid), str(question)[:240], json.dumps(options, ensure_ascii=False), now),
            )
            return int(cursor.lastrowid)

    def get_poll(self, room_id: str, poll_id: int) -> dict[str, Any] | None:
        import json
        with self._session(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM polls WHERE id=? AND room_id=?",
                (int(poll_id), str(room_id)),
            ).fetchone()
            if not row:
                return None
            result = dict(row)
            result["options"] = json.loads(result.pop("options_json"))
            votes = db.execute(
                "SELECT option_index,COUNT(*) AS total FROM poll_votes WHERE poll_id=? GROUP BY option_index",
                (int(poll_id),),
            ).fetchall()
            result["results"] = {int(item["option_index"]): int(item["total"]) for item in votes}
            result["total_votes"] = sum(result["results"].values())
            return result

    def list_polls(self, room_id: str, limit: int = 10) -> list[dict[str, Any]]:
        with self._session(self.connect()) as db:
            rows = db.execute(
                "SELECT id,question,closed,created_at FROM polls WHERE room_id=? ORDER BY id DESC LIMIT ?",
                (str(room_id), max(1, min(20, int(limit)))),
            ).fetchall()
            return [dict(row) for row in rows]

    def vote_poll(self, room_id: str, poll_id: int, voter_uid: str, option_index: int) -> str:
        now = time.time()
        with self._session(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT options_json,closed FROM polls WHERE id=? AND room_id=?",
                (int(poll_id), str(room_id)),
            ).fetchone()
            if not row:
                return "missing"
            if row["closed"]:
                return "closed"
            import json
            options = json.loads(row["options_json"])
            if option_index < 0 or option_index >= len(options):
                return "invalid_option"
            db.execute(
                """INSERT INTO poll_votes(poll_id,voter_uid,option_index,created_at)
                   VALUES(?,?,?,?) ON CONFLICT(poll_id,voter_uid) DO UPDATE SET
                   option_index=excluded.option_index,created_at=excluded.created_at""",
                (int(poll_id), str(voter_uid), int(option_index), now),
            )
            return "ok"

    def close_poll(self, room_id: str, poll_id: int, requester_uid: str, is_admin: bool = False) -> str:
        with self._session(self.connect()) as db:
            row = db.execute(
                "SELECT creator_uid,closed FROM polls WHERE id=? AND room_id=?",
                (int(poll_id), str(room_id)),
            ).fetchone()
            if not row:
                return "missing"
            if row["closed"]:
                return "closed"
            if str(row["creator_uid"]) != str(requester_uid) and not is_admin:
                return "denied"
            db.execute("UPDATE polls SET closed=1 WHERE id=?", (int(poll_id),))
            return "ok"

    def create_event(
        self, room_id: str, creator_uid: str, title: str, starts_at: float,
        location: str = "", description: str = "",
    ) -> int:
        with self._session(self.connect()) as db:
            cursor = db.execute(
                """INSERT INTO community_events
                   (room_id,creator_uid,title,starts_at,location,description,created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (str(room_id), str(creator_uid), str(title)[:120], float(starts_at),
                 str(location)[:160], str(description)[:400], time.time()),
            )
            return int(cursor.lastrowid)

    def list_events(self, room_id: str, limit: int = 10) -> list[dict[str, Any]]:
        with self._session(self.connect()) as db:
            rows = db.execute(
                """SELECT e.id,e.title,e.starts_at,e.location,e.description,e.closed,
                          COUNT(r.user_uid) AS attendees
                   FROM community_events e LEFT JOIN event_rsvps r ON r.event_id=e.id
                   WHERE e.room_id=? AND e.closed=0
                   GROUP BY e.id ORDER BY e.starts_at LIMIT ?""",
                (str(room_id), max(1, min(20, int(limit)))),
            ).fetchall()
            return [dict(row) for row in rows]

    def rsvp_event(self, room_id: str, event_id: int, user_uid: str, nickname: str) -> str:
        with self._session(self.connect()) as db:
            row = db.execute(
                "SELECT id,creator_uid,title,closed FROM community_events WHERE id=? AND room_id=?",
                (int(event_id), str(room_id)),
            ).fetchone()
            if not row:
                return "missing"
            if row["closed"]:
                return "closed"
            existing = db.execute(
                "SELECT 1 FROM event_rsvps WHERE event_id=? AND user_uid=?",
                (int(event_id), str(user_uid)),
            ).fetchone()
            db.execute(
                """INSERT INTO event_rsvps(event_id,user_uid,nickname,created_at)
                   VALUES(?,?,?,?) ON CONFLICT(event_id,user_uid) DO UPDATE SET
                   nickname=excluded.nickname,created_at=excluded.created_at""",
                (int(event_id), str(user_uid), str(nickname)[:80], time.time()),
            )
            if not existing and str(row["creator_uid"]) != str(user_uid):
                db.execute(
                    """INSERT OR IGNORE INTO community_notifications
                       (room_id,user_uid,kind,title,body,dedupe_key,created_at)
                       VALUES(?,?,?,?,?,?,?)""",
                    (str(room_id), str(row["creator_uid"]), "event_rsvp",
                     "Nueva asistencia a tu evento",
                     f"{str(nickname)[:80]} se apuntó a {str(row['title'])[:120]}.",
                     f"event-rsvp:{int(event_id)}:{str(user_uid)}", time.time()),
                )
            return "ok"

    def close_event(self, room_id: str, event_id: int, requester_uid: str, is_admin: bool = False) -> str:
        with self._session(self.connect()) as db:
            row = db.execute(
                "SELECT creator_uid,closed FROM community_events WHERE id=? AND room_id=?",
                (int(event_id), str(room_id)),
            ).fetchone()
            if not row:
                return "missing"
            if row["closed"]:
                return "closed"
            if str(row["creator_uid"]) != str(requester_uid) and not is_admin:
                return "denied"
            db.execute("UPDATE community_events SET closed=1 WHERE id=?", (int(event_id),))
            return "ok"

    def create_notification(
        self, room_id: str, user_uid: str, kind: str, title: str, body: str,
        *, dedupe_key: str | None = None, now: float | None = None,
    ) -> bool:
        """Store a bounded, room-scoped inbox item; never sends a private message."""
        room, user = str(room_id).strip(), str(user_uid).strip()
        if not room or not user:
            return False
        key = str(dedupe_key or uuid.uuid4())[:180]
        with self._session(self.connect()) as db:
            cursor = db.execute(
                """INSERT OR IGNORE INTO community_notifications
                   (room_id,user_uid,kind,title,body,dedupe_key,created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (room, user, str(kind)[:40], str(title)[:120], str(body)[:500],
                 key, time.time() if now is None else float(now)),
            )
            return cursor.rowcount > 0

    def list_notifications(
        self, room_id: str, user_uid: str, *, unread_only: bool = True, limit: int = 10,
    ) -> list[dict[str, Any]]:
        condition = " AND read_at IS NULL" if unread_only else ""
        with self._session(self.connect()) as db:
            rows = db.execute(
                "SELECT id,kind,title,body,created_at,read_at FROM community_notifications "
                "WHERE room_id=? AND user_uid=?" + condition +
                " ORDER BY created_at DESC,id DESC LIMIT ?",
                (str(room_id), str(user_uid), max(1, min(20, int(limit)))),
            ).fetchall()
            return [dict(row) for row in rows]

    def mark_notifications_read(
        self, room_id: str, user_uid: str, notification_ids: list[int] | None = None,
        *, now: float | None = None,
    ) -> int:
        stamp = time.time() if now is None else float(now)
        with self._session(self.connect()) as db:
            if notification_ids:
                ids = [int(value) for value in notification_ids[:20]]
                placeholders = ",".join("?" for _ in ids)
                cursor = db.execute(
                    f"UPDATE community_notifications SET read_at=? WHERE room_id=? AND user_uid=? "
                    f"AND read_at IS NULL AND id IN ({placeholders})",
                    (stamp, str(room_id), str(user_uid), *ids),
                )
            else:
                cursor = db.execute(
                    "UPDATE community_notifications SET read_at=? WHERE room_id=? AND user_uid=? AND read_at IS NULL",
                    (stamp, str(room_id), str(user_uid)),
                )
            return max(0, cursor.rowcount)

    def clear_notifications(self, room_id: str, user_uid: str) -> int:
        with self._session(self.connect()) as db:
            cursor = db.execute(
                "DELETE FROM community_notifications WHERE room_id=? AND user_uid=?",
                (str(room_id), str(user_uid)),
            )
            return max(0, cursor.rowcount)

    def record_activity(self, room_id: str, user_uid: str, now: float | None = None) -> None:
        from datetime import datetime, timezone
        stamp = time.time() if now is None else float(now)
        day = datetime.fromtimestamp(stamp, timezone.utc).date().isoformat()
        with self._session(self.connect()) as db:
            db.execute(
                """INSERT INTO activity_daily(room_id,user_uid,day_key,message_count)
                   VALUES(?,?,?,1) ON CONFLICT(room_id,user_uid,day_key) DO UPDATE SET
                   message_count=activity_daily.message_count+1""",
                (str(room_id), str(user_uid), day),
            )

    def activity_summary(self, room_id: str, limit: int = 10, days: int = 7) -> list[dict[str, Any]]:
        from datetime import datetime, timedelta, timezone

        period = max(1, min(7, int(days)))
        today = datetime.now(timezone.utc).date()
        first_day = (today - timedelta(days=period - 1)).isoformat()
        last_day = today.isoformat()
        with self._session(self.connect()) as db:
            rows = db.execute(
                """SELECT user_uid,SUM(message_count) AS total_messages
                   FROM activity_daily
                   WHERE room_id=? AND day_key>=? AND day_key<=?
                   GROUP BY user_uid ORDER BY total_messages DESC LIMIT ?""",
                (str(room_id), first_day, last_day, max(1, min(20, int(limit)))),
            ).fetchall()
            return [dict(row) for row in rows]

    def add_auto_reply(self, room_id: str, trigger_text: str, response_text: str) -> int:
        with self._session(self.connect()) as db:
            cursor = db.execute(
                "INSERT INTO auto_replies(room_id,trigger_text,response_text,created_at) VALUES(?,?,?,?)",
                (str(room_id), str(trigger_text).strip()[:80], str(response_text).strip()[:500], time.time()),
            )
            return int(cursor.lastrowid)

    def auto_reply_rules(self, room_id: str) -> list[dict[str, Any]]:
        with self._session(self.connect()) as db:
            rows = db.execute(
                "SELECT id,trigger_text,response_text FROM auto_replies WHERE room_id=? AND enabled=1 ORDER BY id DESC LIMIT 30",
                (str(room_id),),
            ).fetchall()
            return [dict(row) for row in rows]

    def remove_auto_reply(self, room_id: str, rule_id: int) -> bool:
        with self._session(self.connect()) as db:
            cursor = db.execute(
                "DELETE FROM auto_replies WHERE room_id=? AND id=?",
                (str(room_id), int(rule_id)),
            )
            return cursor.rowcount > 0
