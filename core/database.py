import os
import json
import sqlite3
import threading
import time
from typing import Dict, Tuple

from core.session_codec import (
    SessionEntry,
    to_hex_dc,
    to_json_descriptor,
    to_pyrogram_string,
    to_telethon_string,
)


class NyxDatabase:
    """Crash-safe SQLite WAL persistence storing structured block-wise user & session data."""

    def __init__(self, db_path: str = "nyx_data.db"):
        self.db_path = db_path
        self._lock = threading.RLock()
        self._init_db()
        try:
            if os.path.exists(self.db_path):
                os.chmod(self.db_path, 0o600)
        except Exception:
            pass

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self):
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        user_id INTEGER PRIMARY KEY,
                        mode TEXT NOT NULL DEFAULT 'idle',
                        dead_count INTEGER NOT NULL DEFAULT 0,
                        other_count INTEGER NOT NULL DEFAULT 0,
                        first_seen INTEGER NOT NULL,
                        last_seen INTEGER NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS user_sessions (
                        user_id INTEGER NOT NULL,
                        fingerprint TEXT NOT NULL,
                        dc_id INTEGER NOT NULL,
                        auth_key BLOB NOT NULL,
                        telethon_string TEXT NOT NULL DEFAULT '',
                        pyrogram_string TEXT NOT NULL DEFAULT '',
                        hex_dc TEXT NOT NULL DEFAULT '',
                        session_json TEXT NOT NULL DEFAULT '{}',
                        source_format TEXT NOT NULL,
                        label TEXT NOT NULL DEFAULT '',
                        server_address TEXT NOT NULL DEFAULT '',
                        port INTEGER NOT NULL DEFAULT 443,
                        api_id INTEGER NOT NULL,
                        tg_user_id INTEGER,
                        phone TEXT,
                        username TEXT,
                        first_name TEXT,
                        last_name TEXT,
                        is_premium INTEGER NOT NULL DEFAULT 0,
                        status TEXT NOT NULL DEFAULT 'pending',
                        status_detail TEXT NOT NULL DEFAULT '',
                        added_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (user_id, fingerprint)
                    );

                    CREATE TABLE IF NOT EXISTS bot_stats (
                        key TEXT PRIMARY KEY,
                        value INTEGER NOT NULL DEFAULT 0
                    );

                    CREATE TABLE IF NOT EXISTS bot_settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL DEFAULT ''
                    );
                    """
                )
                # Safe migrations for existing databases
                existing_cols = {
                    r[1] for r in conn.execute("PRAGMA table_info(user_sessions)").fetchall()
                }
                migrations = [
                    ("telethon_string", "TEXT NOT NULL DEFAULT ''"),
                    ("pyrogram_string", "TEXT NOT NULL DEFAULT ''"),
                    ("hex_dc", "TEXT NOT NULL DEFAULT ''"),
                    ("session_json", "TEXT NOT NULL DEFAULT '{}'"),
                    ("updated_at", "INTEGER NOT NULL DEFAULT 0"),
                ]
                for col, ddl in migrations:
                    if col not in existing_cols:
                        conn.execute(f"ALTER TABLE user_sessions ADD COLUMN {col} {ddl}")
                conn.commit()
            finally:
                conn.close()

    def touch_user(self, user_id: int) -> Tuple[str, int, int]:
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT mode, dead_count, other_count FROM users WHERE user_id = ?",
                    (user_id,),
                ).fetchone()
                if row:
                    conn.execute("UPDATE users SET last_seen = ? WHERE user_id = ?", (now, user_id))
                    conn.commit()
                    return row["mode"], row["dead_count"], row["other_count"]
                conn.execute(
                    "INSERT INTO users (user_id, mode, dead_count, other_count, first_seen, last_seen) VALUES (?, 'idle', 0, 0, ?, ?)",
                    (user_id, now, now),
                )
                conn.commit()
                return "idle", 0, 0
            finally:
                conn.close()

    def update_user_meta(self, user_id: int, mode: str, dead_count: int, other_count: int):
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO users (user_id, mode, dead_count, other_count, first_seen, last_seen)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        mode = excluded.mode,
                        dead_count = excluded.dead_count,
                        other_count = excluded.other_count,
                        last_seen = excluded.last_seen
                    """,
                    (user_id, mode, dead_count, other_count, now, now),
                )
                conn.commit()
            finally:
                conn.close()

    def save_session(self, user_id: int, entry: SessionEntry):
        now = int(time.time())
        t_str = to_telethon_string(entry)
        p_str = to_pyrogram_string(entry)
        h_dc = to_hex_dc(entry)
        s_json = json.dumps(to_json_descriptor(entry), ensure_ascii=False)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO user_sessions (
                        user_id, fingerprint, dc_id, auth_key,
                        telethon_string, pyrogram_string, hex_dc, session_json,
                        source_format, label, server_address, port, api_id,
                        tg_user_id, phone, username, first_name, last_name,
                        is_premium, status, status_detail, added_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, fingerprint) DO UPDATE SET
                        dc_id = excluded.dc_id,
                        telethon_string = excluded.telethon_string,
                        pyrogram_string = excluded.pyrogram_string,
                        hex_dc = excluded.hex_dc,
                        session_json = excluded.session_json,
                        source_format = excluded.source_format,
                        label = excluded.label,
                        server_address = excluded.server_address,
                        port = excluded.port,
                        api_id = excluded.api_id,
                        tg_user_id = excluded.tg_user_id,
                        phone = excluded.phone,
                        username = excluded.username,
                        first_name = excluded.first_name,
                        last_name = excluded.last_name,
                        is_premium = excluded.is_premium,
                        status = excluded.status,
                        status_detail = excluded.status_detail,
                        updated_at = excluded.updated_at
                    """,
                    (
                        user_id,
                        entry.fingerprint,
                        entry.dc_id,
                        entry.auth_key,
                        t_str,
                        p_str,
                        h_dc,
                        s_json,
                        entry.source_format,
                        entry.label or "",
                        entry.server_address or "",
                        entry.port or 443,
                        entry.api_id,
                        entry.user_id,
                        entry.phone,
                        entry.username,
                        entry.first_name,
                        entry.last_name,
                        1 if entry.is_premium else 0,
                        entry.status,
                        entry.status_detail or "",
                        now,
                        now,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    def load_user_sessions(self, user_id: int) -> Dict[str, SessionEntry]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM user_sessions WHERE user_id = ? ORDER BY added_at ASC",
                    (user_id,),
                ).fetchall()
                result: Dict[str, SessionEntry] = {}
                for r in rows:
                    entry = SessionEntry(
                        dc_id=r["dc_id"],
                        auth_key=bytes(r["auth_key"]),
                        source_format=r["source_format"],
                        label=r["label"],
                        server_address=r["server_address"],
                        port=r["port"],
                        api_id=r["api_id"],
                        user_id=r["tg_user_id"],
                        phone=r["phone"],
                        username=r["username"],
                        first_name=r["first_name"],
                        last_name=r["last_name"],
                        is_premium=bool(r["is_premium"]),
                        status=r["status"],
                        status_detail=r["status_detail"],
                    )
                    result[entry.fingerprint] = entry
                return result
            finally:
                conn.close()

    def delete_session(self, user_id: int, fingerprint: str):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "DELETE FROM user_sessions WHERE user_id = ? AND fingerprint = ?",
                    (user_id, fingerprint),
                )
                conn.commit()
            finally:
                conn.close()

    def clear_user_sessions(self, user_id: int):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
                conn.execute(
                    "UPDATE users SET mode = 'idle', dead_count = 0, other_count = 0 WHERE user_id = ?",
                    (user_id,),
                )
                conn.commit()
            finally:
                conn.close()

    def increment_stat(self, key: str, delta: int = 1) -> int:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO bot_stats (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = value + excluded.value
                    """,
                    (key, delta),
                )
                row = conn.execute("SELECT value FROM bot_stats WHERE key = ?", (key,)).fetchone()
                conn.commit()
                return row["value"] if row else delta
            finally:
                conn.close()

    def get_summary_stats(self) -> Dict[str, int]:
        with self._lock:
            conn = self._connect()
            try:
                total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                active_ws = conn.execute("SELECT COUNT(DISTINCT user_id) FROM user_sessions").fetchone()[0]
                total_sessions = conn.execute("SELECT COUNT(*) FROM user_sessions").fetchone()[0]
                row = conn.execute("SELECT value FROM bot_stats WHERE key = 'total_ops'").fetchone()
                total_ops = row["value"] if row else 0
                return {
                    "total_users": total_users,
                    "active_workspaces": active_ws,
                    "total_sessions": total_sessions,
                    "total_ops": total_ops,
                }
            finally:
                conn.close()

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
                return row["value"] if row else default
            finally:
                conn.close()

    def set_setting(self, key: str, value: str):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO bot_settings (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, str(value)),
                )
                conn.commit()
            finally:
                conn.close()

    def get_all_user_ids(self) -> list:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT user_id FROM users ORDER BY last_seen DESC").fetchall()
                return [int(r["user_id"]) for r in rows]
            finally:
                conn.close()

    def get_analytics(self) -> Dict[str, int]:
        now = int(time.time())
        day_ago = now - 86400
        week_ago = now - 7 * 86400
        with self._lock:
            conn = self._connect()
            try:
                total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                active_24h = conn.execute("SELECT COUNT(*) FROM users WHERE last_seen >= ?", (day_ago,)).fetchone()[0]
                active_7d = conn.execute("SELECT COUNT(*) FROM users WHERE last_seen >= ?", (week_ago,)).fetchone()[0]
                active_ws = conn.execute("SELECT COUNT(DISTINCT user_id) FROM user_sessions").fetchone()[0]
                total_sess = conn.execute("SELECT COUNT(*) FROM user_sessions").fetchone()[0]
                active_sess = conn.execute("SELECT COUNT(*) FROM user_sessions WHERE status = 'active'").fetchone()[0]
                dead_sess = conn.execute("SELECT COUNT(*) FROM user_sessions WHERE status = 'dead'").fetchone()[0]
                row = conn.execute("SELECT value FROM bot_stats WHERE key = 'total_ops'").fetchone()
                total_ops = row["value"] if row else 0
                return {
                    "total_users": total_users,
                    "active_24h": active_24h,
                    "active_7d": active_7d,
                    "active_workspaces": active_ws,
                    "total_sessions": total_sess,
                    "active_sessions": active_sess,
                    "dead_sessions": dead_sess,
                    "total_ops": total_ops,
                }
            finally:
                conn.close()

    def optimize_db(self) -> Dict[str, int]:
        def _disk_bytes() -> int:
            total = 0
            for suffix in ("", "-wal", "-shm"):
                p = f"{self.db_path}{suffix}"
                if os.path.exists(p):
                    total += os.path.getsize(p)
            return total

        with self._lock:
            before = _disk_bytes()
            conn = self._connect()
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.execute("VACUUM")
                conn.commit()
            finally:
                conn.close()
            after = _disk_bytes()
            return {"before_bytes": before, "after_bytes": after}

    def get_db_overview(self) -> Dict[str, object]:
        def _sz(path: str) -> int:
            return os.path.getsize(path) if os.path.exists(path) else 0

        with self._lock:
            conn = self._connect()
            try:
                jmode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                users_n = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                sess_total = conn.execute("SELECT COUNT(*) FROM user_sessions").fetchone()[0]
                sess_active = conn.execute("SELECT COUNT(*) FROM user_sessions WHERE status = 'active'").fetchone()[0]
                sess_dead = conn.execute("SELECT COUNT(*) FROM user_sessions WHERE status = 'dead'").fetchone()[0]
                settings_n = conn.execute("SELECT COUNT(*) FROM bot_settings").fetchone()[0]
            finally:
                conn.close()
            main_b = _sz(self.db_path)
            wal_b = _sz(f"{self.db_path}-wal")
            shm_b = _sz(f"{self.db_path}-shm")
            return {
                "journal_mode": str(jmode).upper(),
                "total_size_kb": round((main_b + wal_b + shm_b) / 1024.0, 2),
                "wal_size_kb": round(wal_b / 1024.0, 2),
                "users": users_n,
                "sessions_total": sess_total,
                "sessions_active": sess_active,
                "sessions_dead": sess_dead,
                "settings_keys": settings_n,
            }

    def purge_all_dead_sessions(self) -> int:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM user_sessions WHERE status = 'dead'")
                conn.commit()
                return int(cur.rowcount or 0)
            finally:
                conn.close()

    def reset_stats(self):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("UPDATE bot_stats SET value = 0")
                conn.commit()
            finally:
                conn.close()

    def export_safe_config_backup(self) -> Dict[str, object]:
        """Export non-sensitive bot settings, stats, and user IDs only (zero session keys)."""
        with self._lock:
            conn = self._connect()
            try:
                settings = {
                    r["key"]: r["value"]
                    for r in conn.execute("SELECT key, value FROM bot_settings ORDER BY key").fetchall()
                }
                stats = {
                    r["key"]: r["value"]
                    for r in conn.execute("SELECT key, value FROM bot_stats ORDER BY key").fetchall()
                }
                users = [
                    {
                        "user_id": int(r["user_id"]),
                        "first_seen": int(r["first_seen"]),
                        "last_seen": int(r["last_seen"]),
                    }
                    for r in conn.execute("SELECT user_id, first_seen, last_seen FROM users ORDER BY last_seen DESC").fetchall()
                ]
                return {
                    "exported_at": int(time.time()),
                    "note": "Sanitized operational backup (no session auth keys included).",
                    "settings": settings,
                    "stats": stats,
                    "users_count": len(users),
                    "users": users,
                }
            finally:
                conn.close()
