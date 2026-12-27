import base64
import hashlib
import io
import ipaddress
import json
import os
import re
import sqlite3
import struct
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import config

# Pyrogram string session binary layouts
_PYRO_V2_STRUCT = ">BI?256sQ?"
_PYRO_V1_STRUCT = ">B?256sI?"
_PYRO_LEGACY_STRUCT = ">B256sI?"
_HEX_KEY_RE = re.compile(r"^[0-9a-fA-F]{512}$")


@dataclass
class SessionEntry:
    dc_id: int
    auth_key: bytes
    source_format: str = "unknown"  # telethon | pyrogram | hex | json
    label: str = ""
    server_address: str = ""
    port: int = 443
    api_id: int = config.API_ID
    user_id: Optional[int] = None
    phone: Optional[str] = None
    username: Optional[str] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    is_premium: bool = False
    status: str = "pending"  # pending | active | dead | other
    status_detail: str = ""
    extra: dict = field(default_factory=dict)

    def __post_init__(self):
        if not self.server_address:
            ip, port, _ = config.DC_MAP.get(self.dc_id, config.DC_MAP[2])
            self.server_address = ip
            self.port = port

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(self.auth_key).hexdigest()[:16]

    @property
    def auth_key_id(self) -> str:
        return hashlib.sha1(self.auth_key).digest()[-8:].hex()

    @property
    def display_id(self) -> str:
        if self.phone:
            return f"+{self.phone.lstrip('+')}"
        if self.username:
            return f"@{self.username}"
        if self.user_id:
            return str(self.user_id)
        return self.label or f"DC{self.dc_id}-{self.fingerprint[:6]}"


def _b64_decode_padded(data: str) -> bytes:
    clean = data.strip()
    pad = "=" * (-len(clean) % 4)
    return base64.urlsafe_b64decode(clean + pad)


def parse_telethon_string(raw: str, label: str = "") -> Optional[SessionEntry]:
    s = raw.strip()
    if len(s) < 340 or not s.startswith("1"):
        return None
    try:
        blob = _b64_decode_padded(s[1:])
        if len(blob) == 263:  # 1 + 4 + 2 + 256 (IPv4)
            dc_id, ip_bytes, port, auth_key = struct.unpack(">B4sH256s", blob)
            ip_str = str(ipaddress.IPv4Address(ip_bytes))
        elif len(blob) == 275:  # 1 + 16 + 2 + 256 (IPv6)
            dc_id, ip_bytes, port, auth_key = struct.unpack(">B16sH256s", blob)
            ip_str = str(ipaddress.IPv6Address(ip_bytes))
        else:
            return None
        if not (1 <= dc_id <= 5) or len(auth_key) != 256:
            return None
        return SessionEntry(
            dc_id=dc_id,
            auth_key=auth_key,
            source_format="telethon",
            label=label,
            server_address=ip_str,
            port=port or 443,
        )
    except Exception:
        return None


def parse_pyrogram_string(raw: str, label: str = "") -> Optional[SessionEntry]:
    s = raw.strip()
    if len(s) < 330 or len(s) > 420:
        return None
    try:
        blob = _b64_decode_padded(s)
    except Exception:
        return None

    for fmt in (_PYRO_V2_STRUCT, _PYRO_V1_STRUCT, _PYRO_LEGACY_STRUCT):
        if len(blob) == struct.calcsize(fmt):
            try:
                vals = struct.unpack(fmt, blob)
                if fmt == _PYRO_V2_STRUCT:
                    dc_id, api_id, _test, auth_key, user_id, _is_bot = vals
                elif fmt == _PYRO_V1_STRUCT:
                    dc_id, _test, auth_key, user_id, _is_bot = vals
                    api_id = config.API_ID
                else:
                    dc_id, auth_key, user_id, _is_bot = vals
                    api_id = config.API_ID
                if not (1 <= dc_id <= 5) or len(auth_key) != 256:
                    continue
                return SessionEntry(
                    dc_id=dc_id,
                    auth_key=auth_key,
                    source_format="pyrogram",
                    label=label,
                    api_id=api_id or config.API_ID,
                    user_id=user_id if user_id else None,
                )
            except Exception:
                continue
    return None


def parse_hex_line(raw: str, label: str = "") -> Optional[SessionEntry]:
    line = raw.strip()
    if not line:
        return None
    dc_id = 2
    hex_str = ""

    if ":" in line:
        a, b = [p.strip() for p in line.split(":", 1)]
        if _HEX_KEY_RE.match(a) and b.isdigit():
            hex_str, dc_id = a, int(b)
        elif _HEX_KEY_RE.match(b) and a.isdigit():
            hex_str, dc_id = b, int(a)
        else:
            return None
    elif _HEX_KEY_RE.match(line):
        hex_str = line
        dc_id = 2
    else:
        return None

    if not (1 <= dc_id <= 5):
        return None
    try:
        auth_key = bytes.fromhex(hex_str)
    except ValueError:
        return None
    return SessionEntry(
        dc_id=dc_id,
        auth_key=auth_key,
        source_format="hex",
        label=label,
    )


def parse_text_block(text: str, label: str = "") -> List[SessionEntry]:
    entries: List[SessionEntry] = []
    # Try JSON first if text looks like JSON
    stripped = text.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        json_entries = parse_json_bytes(stripped.encode("utf-8"), label=label)
        if json_entries:
            return json_entries

    for idx, line in enumerate(text.splitlines(), 1):
        token = line.strip()
        if not token or token.startswith("#"):
            continue
        item_label = f"{label}:{idx}" if label else f"line-{idx}"
        entry = (
            parse_telethon_string(token, item_label)
            or parse_pyrogram_string(token, item_label)
            or parse_hex_line(token, item_label)
        )
        if entry:
            entries.append(entry)
    return entries


def parse_json_bytes(data: bytes, label: str = "") -> List[SessionEntry]:
    entries: List[SessionEntry] = []
    try:
        obj = json.loads(data.decode("utf-8", errors="ignore"))
    except Exception:
        return entries

    items = obj if isinstance(obj, list) else [obj]
    for idx, item in enumerate(items, 1):
        if not isinstance(item, dict):
            continue
        item_label = item.get("phone") or item.get("label") or (f"{label}-{idx}" if label else f"json-{idx}")
        # Check string session fields
        for key in ("session_string", "string_session", "session", "telethon", "pyrogram"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                found = parse_telethon_string(val, str(item_label)) or parse_pyrogram_string(val, str(item_label))
                if found:
                    if item.get("phone"):
                        found.phone = str(item["phone"])
                    entries.append(found)
                    break
        else:
            # Check raw hex key + dc_id
            hex_val = item.get("auth_key") or item.get("auth_key_hex") or item.get("hex_key") or item.get("key")
            dc_val = item.get("dc_id") or item.get("dc") or 2
            if isinstance(hex_val, str) and _HEX_KEY_RE.match(hex_val.strip()):
                dc_int = int(dc_val) if str(dc_val).isdigit() else 2
                if 1 <= dc_int <= 5:
                    entry = SessionEntry(
                        dc_id=dc_int,
                        auth_key=bytes.fromhex(hex_val.strip()),
                        source_format="json",
                        label=str(item_label),
                        api_id=int(item.get("api_id") or config.API_ID),
                        user_id=int(item["user_id"]) if str(item.get("user_id", "")).isdigit() else None,
                        phone=str(item["phone"]) if item.get("phone") else None,
                    )
                    entries.append(entry)
    return entries


def parse_sqlite_session_bytes(data: bytes, filename: str = "") -> Optional[SessionEntry]:
    if not data.startswith(b"SQLite format 3"):
        return None
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".session", delete=False) as tf:
            tf.write(data)
            tmp_path = tf.name

        conn = sqlite3.connect(f"file:{tmp_path}?mode=ro", uri=True)
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sessions'")
        if not cur.fetchone():
            conn.close()
            return None

        cur.execute("PRAGMA table_info(sessions)")
        cols = [row[1] for row in cur.fetchall()]
        cur.execute("SELECT * FROM sessions LIMIT 1")
        row = cur.fetchone()
        conn.close()
        if not row:
            return None

        record = dict(zip(cols, row))
        auth_key = record.get("auth_key")
        dc_id = record.get("dc_id")
        if not isinstance(auth_key, (bytes, bytearray)) or len(auth_key) != 256:
            return None
        if not isinstance(dc_id, int) or not (1 <= dc_id <= 5):
            return None

        label = os.path.splitext(os.path.basename(filename))[0] if filename else ""
        if "server_address" in cols:
            return SessionEntry(
                dc_id=dc_id,
                auth_key=bytes(auth_key),
                source_format="telethon",
                label=label,
                server_address=str(record.get("server_address") or ""),
                port=int(record.get("port") or 443),
            )
        else:
            return SessionEntry(
                dc_id=dc_id,
                auth_key=bytes(auth_key),
                source_format="pyrogram",
                label=label,
                api_id=int(record.get("api_id") or config.API_ID),
                user_id=record.get("user_id") if record.get("user_id") else None,
            )
    except Exception:
        return None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def parse_file_bytes(filename: str, data: bytes) -> List[SessionEntry]:
    ext = os.path.splitext(filename.lower())[1]
    entries: List[SessionEntry] = []

    if ext == ".zip":
        try:
            with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
                total_uncomp = 0
                file_count = 0
                for info in zf.infolist():
                    if info.is_dir() or info.file_size > 15 * 1024 * 1024:
                        continue
                    file_count += 1
                    total_uncomp += info.file_size
                    if file_count > 200 or total_uncomp > 100 * 1024 * 1024:
                        break
                    inner_name = info.filename
                    if "__MACOSX" in inner_name or os.path.basename(inner_name).startswith("."):
                        continue
                    inner_ext = os.path.splitext(inner_name.lower())[1]
                    if inner_ext in (".session", ".txt", ".json", ".pdf"):
                        inner_bytes = zf.read(info)
                        entries.extend(parse_file_bytes(inner_name, inner_bytes))
        except Exception:
            return entries
        return entries

    if ext == ".session" or data.startswith(b"SQLite format 3"):
        entry = parse_sqlite_session_bytes(data, filename)
        if entry:
            entries.append(entry)
            return entries
        try:
            text_entries = parse_text_block(data.decode("utf-8", errors="ignore"), label=filename)
            if text_entries:
                entries.extend(text_entries)
        except Exception:
            pass
        return entries

    if ext == ".json":
        entries.extend(parse_json_bytes(data, os.path.basename(filename)))
        return entries

    if ext == ".pdf":
        # Extract embedded session strings or 512-char hex keys from PDF bytes/streams
        text_chunks = re.findall(rb"[A-Za-z0-9_=-]{340,420}|[0-9a-fA-F]{512}(?::[1-5])?", data)
        combined = "\n".join(c.decode("ascii", errors="ignore") for c in text_chunks)
        if combined:
            entries.extend(parse_text_block(combined, os.path.basename(filename)))
        return entries

    if ext in (".txt", ".key", ".str", ""):
        text = data.decode("utf-8", errors="ignore")
        entries.extend(parse_text_block(text, os.path.basename(filename)))
        return entries

    return entries


# ---------------------------------------------------------------------------
# Encoders / Exporters
# ---------------------------------------------------------------------------

def to_telethon_string(entry: SessionEntry) -> str:
    ip_str = entry.server_address or config.DC_MAP.get(entry.dc_id, config.DC_MAP[2])[0]
    ip_obj = ipaddress.ip_address(ip_str)
    ip_bytes = ip_obj.packed
    fmt = ">B4sH256s" if len(ip_bytes) == 4 else ">B16sH256s"
    packed = struct.pack(fmt, entry.dc_id, ip_bytes, entry.port or 443, entry.auth_key)
    return "1" + base64.urlsafe_b64encode(packed).decode("ascii")


def to_pyrogram_string(entry: SessionEntry) -> str:
    packed = struct.pack(
        _PYRO_V2_STRUCT,
        entry.dc_id,
        entry.api_id or config.API_ID,
        False,
        entry.auth_key,
        entry.user_id or 0,
        False,
    )
    return base64.urlsafe_b64encode(packed).decode("ascii").rstrip("=")


def to_telethon_sqlite_bytes(entry: SessionEntry) -> bytes:
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".session", delete=False) as tf:
            tmp_path = tf.name
        conn = sqlite3.connect(tmp_path)
        cur = conn.cursor()
        cur.execute("CREATE TABLE version (version integer primary key)")
        cur.execute("INSERT INTO version VALUES (7)")
        cur.execute(
            "CREATE TABLE sessions (dc_id integer primary key, server_address text, port integer, auth_key blob, takeout_id integer)"
        )
        cur.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, NULL)",
            (entry.dc_id, entry.server_address, entry.port or 443, entry.auth_key),
        )
        cur.execute(
            "CREATE TABLE entities (id integer primary key, hash integer not null, username text, phone integer, name text, date integer)"
        )
        cur.execute(
            "CREATE TABLE sent_files (md5_digest blob, file_size integer, type integer, id integer, hash integer, primary key(md5_digest, file_size, type))"
        )
        cur.execute(
            "CREATE TABLE update_state (id integer primary key, pts integer, qts integer, date integer, seq integer)"
        )
        conn.commit()
        conn.close()
        with open(tmp_path, "rb") as f:
            return f.read()
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def to_pyrogram_sqlite_bytes(entry: SessionEntry) -> bytes:
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".session", delete=False) as tf:
            tmp_path = tf.name
        conn = sqlite3.connect(tmp_path)
        cur = conn.cursor()
        cur.execute(
            "CREATE TABLE sessions (dc_id INTEGER PRIMARY KEY, api_id INTEGER, test_mode INTEGER, auth_key BLOB, date INTEGER NOT NULL, user_id INTEGER, is_bot INTEGER)"
        )
        cur.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                entry.dc_id,
                entry.api_id or config.API_ID,
                0,
                entry.auth_key,
                int(time.time()),
                entry.user_id or 0,
                0,
            ),
        )
        cur.execute(
            "CREATE TABLE peers (id INTEGER PRIMARY KEY, access_hash INTEGER, type TEXT NOT NULL, username TEXT, phone_number TEXT, last_update_on INTEGER NOT NULL DEFAULT (CAST(STRFTIME('%s', 'now') AS INTEGER)))"
        )
        cur.execute("CREATE TABLE version (number INTEGER PRIMARY KEY)")
        cur.execute("INSERT INTO version VALUES (3)")
        conn.commit()
        conn.close()
        with open(tmp_path, "rb") as f:
            return f.read()
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def to_hex_dc(entry: SessionEntry) -> str:
    return f"{entry.auth_key.hex()}:{entry.dc_id}"


def to_json_descriptor(entry: SessionEntry) -> dict:
    return {
        "dc_id": entry.dc_id,
        "auth_key": entry.auth_key.hex(),
        "api_id": entry.api_id or config.API_ID,
        "user_id": entry.user_id,
        "phone": entry.phone,
        "username": entry.username,
        "first_name": entry.first_name,
        "source_format": entry.source_format,
    }


def _safe_filename(entry: SessionEntry, index: int) -> str:
    base = entry.phone or (str(entry.user_id) if entry.user_id else entry.label) or f"account_{index}"
    clean = re.sub(r"[^a-zA-Z0-9_+-]", "_", str(base)).strip("_")
    return clean or f"account_{index}"


def build_export_zip(entries: List[SessionEntry], fmt: str = "telethon") -> bytes:
    """
    Build a ZIP archive matching the exact pack layout:
    - Root: {phone}_{fmt}.session (plain string session — opens cleanly in any text editor / MT Manager)
    - sqlite/{phone}_{fmt}.session (native SQLite .session file for Telethon / Pyrogram)
    - strings.txt & accounts.json
    """
    buf = io.BytesIO()
    tele_lines: List[str] = []
    pyro_lines: List[str] = []
    json_records: List[dict] = []
    used_names = set()

    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for idx, entry in enumerate(entries, 1):
            stem = _safe_filename(entry, idx)
            if stem in used_names:
                stem = f"{stem}_{idx}"
            used_names.add(stem)

            if fmt in ("pyrogram", "both"):
                p_bytes = to_pyrogram_sqlite_bytes(entry)
                p_str = to_pyrogram_string(entry)
                pyro_lines.append(p_str)
                zf.writestr(f"{stem}_pyrogram.session", p_str + "\n")
                zf.writestr(f"sqlite/{stem}_pyrogram.session", p_bytes)

            if fmt in ("telethon", "both"):
                t_bytes = to_telethon_sqlite_bytes(entry)
                t_str = to_telethon_string(entry)
                tele_lines.append(t_str)
                zf.writestr(f"{stem}_telethon.session", t_str + "\n")
                zf.writestr(f"sqlite/{stem}_telethon.session", t_bytes)

            json_records.append(to_json_descriptor(entry))

        if fmt == "both":
            zf.writestr("pyrogram_strings.txt", "\n".join(pyro_lines) + "\n")
            zf.writestr("telethon_strings.txt", "\n".join(tele_lines) + "\n")
        elif fmt == "pyrogram":
            zf.writestr("strings.txt", "\n".join(pyro_lines) + "\n")
        else:
            zf.writestr("strings.txt", "\n".join(tele_lines) + "\n")
        zf.writestr("accounts.json", json.dumps(json_records, indent=2))

    return buf.getvalue()


def build_hex_export_zip(entries: List[SessionEntry]) -> bytes:
    """Build a ZIP archive containing hex_keys.txt (HEX:DC) and per-account JSON descriptors."""
    buf = io.BytesIO()
    hex_lines: List[str] = []
    json_records: List[dict] = []

    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for idx, entry in enumerate(entries, 1):
            hex_lines.append(to_hex_dc(entry))
            rec = to_json_descriptor(entry)
            json_records.append(rec)
            stem = _safe_filename(entry, idx)
            zf.writestr(f"json/{stem}.json", json.dumps(rec, indent=2))

        zf.writestr("hex_keys.txt", "\n".join(hex_lines) + "\n")
        zf.writestr("all_descriptors.json", json.dumps(json_records, indent=2))
    return buf.getvalue()
