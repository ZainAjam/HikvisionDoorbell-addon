"""SQLite storage for paired devices, single-use pairing codes, and recent events."""

import hashlib
import json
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
                    sort_order INTEGER NOT NULL DEFAULT 0,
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
                CREATE TABLE IF NOT EXISTS call_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    call_id TEXT NOT NULL UNIQUE,
                    timestamp INTEGER NOT NULL,
                    outcome TEXT NOT NULL,
                    answered_by TEXT NOT NULL DEFAULT '',
                    snapshot_file TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS access_pins (
                    employee_no TEXT PRIMARY KEY,
                    kind TEXT NOT NULL DEFAULT 'permanent',
                    expires_at INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            self._ensure_devices_sort_order()

    def _ensure_devices_sort_order(self):
        cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(devices)").fetchall()
        }
        if "sort_order" not in cols:
            self._conn.execute(
                "ALTER TABLE devices ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0"
            )
            rows = self._conn.execute(
                "SELECT id FROM devices ORDER BY created_at ASC"
            ).fetchall()
            for idx, row in enumerate(rows):
                self._conn.execute(
                    "UPDATE devices SET sort_order = ? WHERE id = ?",
                    (idx, row["id"]),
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
            next_order = self._conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM devices"
            ).fetchone()[0]
            self._conn.execute(
                """
                INSERT INTO devices
                    (id, name, api_token_hash, fcm_token, alerts_enabled, sort_order, created_at, last_seen)
                VALUES (?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (device_id, clean_name, _hash_token(raw_token), clean_fcm, next_order, now, now),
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

    def rename_device(self, device_id, name):
        clean_name = (name or "").strip()[:80]
        if not clean_name:
            return None
        with self._conn:
            cur = self._conn.execute(
                "UPDATE devices SET name = ? WHERE id = ?",
                (clean_name, device_id),
            )
            return clean_name if cur.rowcount > 0 else None

    def remove_device(self, device_id):
        with self._conn:
            cur = self._conn.execute("DELETE FROM devices WHERE id = ?", (device_id,))
            return cur.rowcount > 0

    def reorder_devices(self, device_ids):
        existing_rows = self._conn.execute(
            "SELECT id FROM devices ORDER BY sort_order ASC, created_at ASC"
        ).fetchall()
        existing_ids = [r["id"] for r in existing_rows]
        existing_set = set(existing_ids)
        ordered = []
        seen = set()
        for raw_id in device_ids or []:
            did = str(raw_id).strip()
            if did in existing_set and did not in seen:
                ordered.append(did)
                seen.add(did)
        for did in existing_ids:
            if did not in seen:
                ordered.append(did)
        with self._conn:
            for idx, did in enumerate(ordered):
                self._conn.execute(
                    "UPDATE devices SET sort_order = ? WHERE id = ?",
                    (idx, did),
                )
        return ordered

    def list_devices(self):
        rows = self._conn.execute(
            "SELECT id, name, alerts_enabled, fcm_token, sort_order, created_at, last_seen "
            "FROM devices ORDER BY sort_order ASC, created_at ASC"
        ).fetchall()
        return [
            {
                "id": row["id"],
                "name": row["name"],
                "alerts_enabled": bool(row["alerts_enabled"]),
                "has_fcm_token": bool(row["fcm_token"]),
                "fcm_token_suffix": _token_suffix(row["fcm_token"]),
                "sort_order": row["sort_order"],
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
        query += " ORDER BY sort_order ASC, created_at ASC"
        rows = self._conn.execute(query, params).fetchall()
        return [{"id": r["id"], "name": r["name"], "fcm_token": r["fcm_token"]} for r in rows]

    def all_push_devices(self, exclude_device_id=None):
        query = "SELECT id, name, fcm_token FROM devices WHERE fcm_token != ''"
        params = []
        if exclude_device_id:
            query += " AND id != ?"
            params.append(exclude_device_id)
        query += " ORDER BY sort_order ASC, created_at ASC"
        rows = self._conn.execute(query, params).fetchall()
        return [{"id": r["id"], "name": r["name"], "fcm_token": r["fcm_token"]} for r in rows]

    def get_settings(self):
        rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
        out = {}
        for row in rows:
            try:
                out[row["key"]] = json.loads(row["value"])
            except (ValueError, TypeError):
                out[row["key"]] = row["value"]
        return out

    def save_settings(self, values):
        with self._conn:
            for key, value in values.items():
                self._conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(key), json.dumps(value)),
                )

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

    def record_call_history(self, call_id, outcome="missed", answered_by="", snapshot_file="", timestamp=None):
        ts = int(timestamp if timestamp is not None else time.time())
        clean_id = str(call_id or "").strip()[:64]
        if not clean_id:
            return
        clean_outcome = str(outcome or "missed").strip().lower()
        if clean_outcome not in ("answered", "rejected", "missed"):
            clean_outcome = "missed"
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO call_history (call_id, timestamp, outcome, answered_by, snapshot_file)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(call_id) DO UPDATE SET
                    outcome = excluded.outcome,
                    answered_by = CASE WHEN excluded.answered_by != '' THEN excluded.answered_by ELSE call_history.answered_by END,
                    snapshot_file = CASE WHEN excluded.snapshot_file != '' THEN excluded.snapshot_file ELSE call_history.snapshot_file END
                """,
                (clean_id, ts, clean_outcome, str(answered_by or "")[:80], str(snapshot_file or "")[:160]),
            )

    def update_call_outcome(self, call_id, outcome, answered_by=""):
        clean_id = str(call_id or "").strip()[:64]
        if not clean_id:
            return
        clean_outcome = str(outcome or "missed").strip().lower()
        if clean_outcome not in ("answered", "rejected", "missed"):
            clean_outcome = "missed"
        with self._conn:
            row = self._conn.execute(
                "SELECT outcome FROM call_history WHERE call_id = ?", (clean_id,)
            ).fetchone()
            if not row:
                self._conn.execute(
                    "INSERT INTO call_history (call_id, timestamp, outcome, answered_by, snapshot_file) "
                    "VALUES (?, ?, ?, ?, '')",
                    (clean_id, int(time.time()), clean_outcome, str(answered_by or "")[:80]),
                )
                return
            # Never overwrite an already-answered call with missed.
            if row["outcome"] == "answered" and clean_outcome == "missed":
                return
            self._conn.execute(
                """
                UPDATE call_history
                SET outcome = ?,
                    answered_by = CASE WHEN ? != '' THEN ? ELSE answered_by END
                WHERE call_id = ?
                """,
                (clean_outcome, str(answered_by or "")[:80], str(answered_by or "")[:80], clean_id),
            )

    def update_call_snapshot(self, call_id, snapshot_file):
        clean_id = str(call_id or "").strip()[:64]
        if not clean_id or not snapshot_file:
            return
        with self._conn:
            self._conn.execute(
                "UPDATE call_history SET snapshot_file = ? WHERE call_id = ?",
                (str(snapshot_file)[:160], clean_id),
            )

    def list_call_history(self, limit=200):
        rows = self._conn.execute(
            "SELECT call_id, timestamp, outcome, answered_by, snapshot_file "
            "FROM call_history ORDER BY timestamp DESC, id DESC LIMIT ?",
            (max(1, min(500, int(limit))),),
        ).fetchall()
        return [
            {
                "call_id": row["call_id"],
                "timestamp": row["timestamp"],
                "outcome": row["outcome"],
                "answered_by": row["answered_by"],
                "has_snapshot": bool(row["snapshot_file"]),
            }
            for row in rows
        ]

    def count_call_history(self):
        row = self._conn.execute("SELECT COUNT(*) AS cnt FROM call_history").fetchone()
        return int(row["cnt"]) if row else 0

    def get_call_snapshot_file(self, call_id):
        row = self._conn.execute(
            "SELECT snapshot_file FROM call_history WHERE call_id = ?",
            (str(call_id or "").strip()[:64],),
        ).fetchone()
        return row["snapshot_file"] if row and row["snapshot_file"] else ""

    def delete_call_history(self, call_id):
        clean_id = str(call_id or "").strip()
        if not clean_id:
            return None
        row = self._conn.execute(
            "SELECT snapshot_file FROM call_history WHERE call_id = ?",
            (clean_id,),
        ).fetchone()
        if not row:
            return None
        with self._conn:
            self._conn.execute("DELETE FROM call_history WHERE call_id = ?", (clean_id,))
        return row["snapshot_file"] or ""

    def clear_call_history(self):
        rows = self._conn.execute(
            "SELECT snapshot_file FROM call_history WHERE snapshot_file != ''"
        ).fetchall()
        files = [r["snapshot_file"] for r in rows]
        with self._conn:
            self._conn.execute("DELETE FROM call_history")
        return files

    def prune_call_history(self, history_days=30, snapshot_days=7, snapshots_dir=None):
        now = int(time.time())
        history_cutoff = now - max(1, int(history_days)) * 86400
        snapshot_cutoff = now - max(1, int(snapshot_days)) * 86400
        expired_history_files = [
            r["snapshot_file"]
            for r in self._conn.execute(
                "SELECT snapshot_file FROM call_history WHERE timestamp < ? AND snapshot_file != ''",
                (history_cutoff,),
            ).fetchall()
        ]
        expired_snapshot_files = [
            r["snapshot_file"]
            for r in self._conn.execute(
                "SELECT snapshot_file FROM call_history WHERE timestamp < ? AND snapshot_file != ''",
                (snapshot_cutoff,),
            ).fetchall()
        ]
        with self._conn:
            self._conn.execute("DELETE FROM call_history WHERE timestamp < ?", (history_cutoff,))
            self._conn.execute(
                "UPDATE call_history SET snapshot_file = '' WHERE timestamp < ?",
                (snapshot_cutoff,),
            )
        removed = set(expired_history_files) | set(expired_snapshot_files)
        if snapshots_dir is not None:
            base = Path(snapshots_dir)
            for name in removed:
                target = base / Path(name).name
                try:
                    if target.is_file():
                        target.unlink()
                except OSError:
                    pass
        return len(removed)

    def upsert_pin_meta(self, employee_no, kind="permanent", expires_at=0):
        clean_kind = str(kind or "permanent").strip().lower()
        if clean_kind not in ("permanent", "temporary", "one_time"):
            clean_kind = "permanent"
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO access_pins (employee_no, kind, expires_at, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(employee_no) DO UPDATE SET
                    kind = excluded.kind,
                    expires_at = excluded.expires_at
                """,
                (str(employee_no)[:32], clean_kind, int(expires_at or 0), int(time.time())),
            )

    def get_pin_meta_map(self):
        rows = self._conn.execute(
            "SELECT employee_no, kind, expires_at, created_at FROM access_pins"
        ).fetchall()
        return {
            r["employee_no"]: {
                "kind": r["kind"],
                "expires_at": int(r["expires_at"] or 0),
                "created_at": int(r["created_at"] or 0),
            }
            for r in rows
        }

    def delete_pin_meta(self, employee_no):
        with self._conn:
            self._conn.execute("DELETE FROM access_pins WHERE employee_no = ?", (str(employee_no)[:32],))

    def expired_pin_ids(self, now_sec=None):
        now = int(now_sec if now_sec is not None else time.time())
        rows = self._conn.execute(
            "SELECT employee_no FROM access_pins "
            "WHERE kind IN ('temporary', 'one_time') AND expires_at > 0 AND expires_at <= ?",
            (now,),
        ).fetchall()
        return [r["employee_no"] for r in rows]
