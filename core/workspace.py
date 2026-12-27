from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from core.database import NyxDatabase
from core.session_codec import SessionEntry


@dataclass
class LoginFlowState:
    target_format: str = "telethon"
    step: str = "phone"  # phone | code | password
    phone: str = ""
    phone_code_hash: str = ""
    client: object = None
    prompt_msg_id: Optional[int] = None


@dataclass
class UserWorkspace:
    user_id: int
    db: NyxDatabase
    mode: str = "idle"  # idle | merge | awaiting_input | login_flow
    pending_action: Optional[str] = None
    pending_data: dict = field(default_factory=dict)
    entries: Dict[str, SessionEntry] = field(default_factory=dict)
    dead_count: int = 0
    other_count: int = 0
    login_flow: Optional[LoginFlowState] = None

    def save_meta(self):
        persist_mode = self.mode if self.mode in ("idle", "merge") else "idle"
        self.db.update_user_meta(self.user_id, persist_mode, self.dead_count, self.other_count)

    def add_entry(self, entry: SessionEntry) -> bool:
        """Add entry if not already present and persist immediately to SQLite."""
        fp = entry.fingerprint
        if fp in self.entries:
            return False
        self.entries[fp] = entry
        self.db.save_session(self.user_id, entry)
        return True

    def get_entry(self, fingerprint: str) -> Optional[SessionEntry]:
        return self.entries.get(fingerprint)

    def get_by_short_id(self, short_id: str) -> Optional[SessionEntry]:
        """Resolve a session by its fingerprint prefix (used in compact callback data)."""
        if not short_id:
            return None
        if short_id in self.entries:
            return self.entries[short_id]
        for fp, entry in self.entries.items():
            if fp.startswith(short_id):
                return entry
        return None

    def remove_entry(self, fingerprint: str) -> Optional[SessionEntry]:
        """Delete a single specific session from memory and SQLite immediately."""
        removed = self.entries.pop(fingerprint, None)
        if removed is not None:
            self.db.delete_session(self.user_id, fingerprint)
            self.save_meta()
        return removed

    def sync_entry(self, entry: SessionEntry):
        """Persist updated session metadata (name, username, status, etc.) to SQLite."""
        if entry.fingerprint in self.entries:
            self.entries[entry.fingerprint] = entry
            self.db.save_session(self.user_id, entry)

    def sync_all(self):
        for entry in self.entries.values():
            self.db.save_session(self.user_id, entry)
        self.save_meta()

    def active_entries(self) -> List[SessionEntry]:
        return [e for e in self.entries.values() if e.status == "active"]

    def all_entries(self) -> List[SessionEntry]:
        return list(self.entries.values())

    def stats(self) -> Tuple[int, int, int, int]:
        total = len(self.entries)
        active = sum(1 for e in self.entries.values() if e.status == "active")
        dead = self.dead_count + sum(1 for e in self.entries.values() if e.status == "dead")
        other = self.other_count + sum(1 for e in self.entries.values() if e.status not in ("active", "dead", "pending"))
        return total, active, dead, other

    def dominant_format(self) -> str:
        formats = {e.source_format for e in self.entries.values()}
        if not formats:
            return "Mixed"
        if len(formats) == 1:
            return next(iter(formats)).capitalize()
        return "Mixed"

    def remove_dead(self) -> int:
        dead_fps = [fp for fp, e in self.entries.items() if e.status == "dead"]
        for fp in dead_fps:
            self.entries.pop(fp, None)
            self.db.delete_session(self.user_id, fp)
        removed = len(dead_fps)
        self.dead_count = 0
        self.save_meta()
        return removed

    def clear(self):
        self.entries.clear()
        self.dead_count = 0
        self.other_count = 0
        self.mode = "idle"
        self.pending_action = None
        self.pending_data.clear()
        self.db.clear_user_sessions(self.user_id)


class WorkspaceManager:
    def __init__(self, db_path: str = "nyx_data.db"):
        self.db = NyxDatabase(db_path=db_path)
        self._users: Dict[int, UserWorkspace] = {}

    def get(self, user_id: int) -> UserWorkspace:
        if user_id not in self._users:
            mode, dead_count, other_count = self.db.touch_user(user_id)
            entries = self.db.load_user_sessions(user_id)
            self._users[user_id] = UserWorkspace(
                user_id=user_id,
                db=self.db,
                mode=mode,
                entries=entries,
                dead_count=dead_count,
                other_count=other_count,
            )
        return self._users[user_id]

    def record_op(self):
        self.db.increment_stat("total_ops", 1)

    def admin_stats(self) -> Dict[str, int]:
        return self.db.get_summary_stats()

    def reset_user(self, user_id: int):
        ws = self.get(user_id)
        ws.clear()
