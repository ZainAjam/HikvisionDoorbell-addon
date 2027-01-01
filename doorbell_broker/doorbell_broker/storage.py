"""SQLite storage for paired devices, single-use pairing codes, and recent events."""

import hashlib
import secrets
import sqlite3
import time
from pathlib import Path

PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
MAX_EVENTS = 200


def _hash_token(raw_token):
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _normalize_code(code):
    return "".join(ch for ch in (code or "").upper() if ch.isalnum())


def _token_suffix(token):
    return token[-6:] if token else ""


class BrokerStorage:
    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self):
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    api_token_hash TEXT NOT NULL UNIQUE,
                    fcm_token TEXT NOT NULL,
                    alerts_enabled INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL,
                    last_seen INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pairing_codes (
                    code TEXT PRIMARY KEY,
                    expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    detail TEXT NOT NULL
                );
                """
            )

    def close(self):
        self._conn.close()

    def create_pairing_code(self, ttl_seconds=600):
        now = int(time.time())
        expires_at = now + int(ttl_seconds)
        with self._conn:
            self._conn.execute("DELETE FROM pairing_codes WHERE expires_at <= ?", (now,))
            for _ in range(10):
                code = "".join(secrets.choice(PAIR_ALPHABET) for _ in range(6))
                try:
                    self._conn.execute(
                        "INSERT INTO pairing_codes (code, expires_at) VALUES (?, ?)",
                        (code, expires_at),
                    )
                    return {"code": code, "expires_at": expires_at}
                except sqlite3.IntegrityError:
                    continue
        raise RuntimeError("could not generate a unique pairing code")

    def consume_pairing_code(self, code):
        normalized = _normalize_code(code)
        if not normalized:
            return False
        now = int(time.time())
        with self._conn:
            self._conn.execute("DELETE FROM pairing_codes WHERE expires_at <= ?", (now,))
            row = self._conn.execute(
                "SELECT code FROM pairing_codes WHERE code = ? AND expires_at > ?",
                (normalized, now),
            ).fetchone()
            if not row:
                return False
            self._conn.execute("DELETE FROM pairing_codes WHERE code = ?", (normalized,))
            return True

    def register_device(self, name, fcm_token):
        now = int(time.time())
        device_id = secrets.token_hex(8)
        raw_token = secrets.token_urlsafe(32)
        clean_name = (name or "Android Phone").strip()[:80] or "Android Phone"
        clean_fcm = (fcm_token or "").strip()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO devices
                    (id, name, api_token_hash, fcm_token, alerts_enabled, created_at, last_seen)
                VALUES (?, ?, ?, ?, 1, ?, ?)
                """,
                (device_id, clean_name, _hash_token(raw_token), clean_fcm, now, now),
            )
        return device_id, raw_token

    def authenticate(self, raw_token):
        if not raw_token:
            return None
        token_hash = _hash_token(raw_token)
        now = int(time.time())
        row = self._conn.execute(
            "SELECT id, name, alerts_enabled, fcm_token, created_at, last_seen "
            "FROM devices WHERE api_token_hash = ?",
            (token_hash,),
        ).fetchone()
        if not row:
            return None
        with self._conn:
            self._conn.execute("UPDATE devices SET last_seen = ? WHERE id = ?", (now, row["id"]))
        return {
            "id": row["id"],
            "name": row["name"],
            "alerts_enabled": bool(row["alerts_enabled"]),
            "has_fcm_token": bool(row["fcm_token"]),
            "fcm_token_suffix": _token_suffix(row["fcm_token"]),
            "created_at": row["created_at"],
            "last_seen": now,
        }

    def update_push_token(self, device_id, fcm_token):
        with self._conn:
            cur = self._conn.execute(
                "UPDATE devices SET fcm_token = ?, last_seen = ? WHERE id = ?",
                ((fcm_token or "").strip(), int(time.time()), device_id),
            )
            return cur.rowcount > 0

    def clear_push_token(self, device_id):
        with self._conn:
            self._conn.execute(
                "UPDATE devices SET fcm_token = '' WHERE id = ?",
                (device_id,),
            )

    def set_alerts_enabled(self, device_id, enabled):
        with self._conn:
            cur = self._conn.execute(
                "UPDATE devices SET alerts_enabled = ?, last_seen = ? WHERE id = ?",
                (1 if enabled else 0, int(time.time()), device_id),
            )
            return cur.rowcount > 0

    def remove_device(self, device_id):
        with self._conn:
            cur = self._conn.execute("DELETE FROM devices WHERE id = ?", (device_id,))
            return cur.rowcount > 0

    def list_devices(self):
        rows = self._conn.execute(
            "SELECT id, name, alerts_enabled, fcm_token, created_at, last_seen "
            "FROM devices ORDER BY created_at ASC"
        ).fetchall()
        return [
            {
                "id": row["id"],
                "name": row["name"],
                "alerts_enabled": bool(row["alerts_enabled"]),
                "has_fcm_token": bool(row["fcm_token"]),
                "fcm_token_suffix": _token_suffix(row["fcm_token"]),
                "created_at": row["created_at"],
                "last_seen": row["last_seen"],
            }
            for row in rows
        ]

    def get_device_for_push(self, device_id):
        row = self._conn.execute(
            "SELECT id, name, fcm_token, alerts_enabled FROM devices WHERE id = ?",
            (device_id,),
        ).fetchone()
        if not row or not row["fcm_token"]:
            return None
        return {
            "id": row["id"],
            "name": row["name"],
            "fcm_token": row["fcm_token"],
            "alerts_enabled": bool(row["alerts_enabled"]),
        }

    def active_push_devices(self, exclude_device_id=None):
        query = (
            "SELECT id, name, fcm_token FROM devices "
            "WHERE alerts_enabled = 1 AND fcm_token != ''"
        )
        params = []
        if exclude_device_id:
            query += " AND id != ?"
            params.append(exclude_device_id)
        rows = self._conn.execute(query, params).fetchall()
        return [{"id": r["id"], "name": r["name"], "fcm_token": r["fcm_token"]} for r in rows]

    def all_push_devices(self, exclude_device_id=None):
        query = "SELECT id, name, fcm_token FROM devices WHERE fcm_token != ''"
        params = []
        if exclude_device_id:
            query += " AND id != ?"
            params.append(exclude_device_id)
        rows = self._conn.execute(query, params).fetchall()
        return [{"id": r["id"], "name": r["name"], "fcm_token": r["fcm_token"]} for r in rows]

    def add_event(self, kind, detail):
        now = int(time.time())
        with self._conn:
            self._conn.execute(
                "INSERT INTO events (timestamp, kind, detail) VALUES (?, ?, ?)",
                (now, str(kind)[:40], str(detail)[:400]),
            )
            self._conn.execute(
                "DELETE FROM events WHERE id NOT IN "
                "(SELECT id FROM events ORDER BY id DESC LIMIT ?)",
                (MAX_EVENTS,),
            )

    def recent_events(self, limit=50):
        rows = self._conn.execute(
            "SELECT id, timestamp, kind, detail FROM events ORDER BY id DESC LIMIT ?",
            (max(1, min(MAX_EVENTS, int(limit))),),
        ).fetchall()
        return [
            {
                "id": row["id"],
                "timestamp": row["timestamp"],
                "kind": row["kind"],
                "detail": row["detail"],
            }
            for row in rows
        ]
