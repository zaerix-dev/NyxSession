import asyncio
import collections
import gc
import html
import io
import json
import logging
import math
import os
import re
import shutil
import time
from typing import Dict, List, Optional

from telethon import Button, TelegramClient, errors, events, functions, types

import config
from core import session_codec as codec
from core import tg_engine as engine
from core.workspace import LoginFlowState, UserWorkspace, WorkspaceManager
from utils.security import RateLimiter, is_user_authorized, parse_allowed_users
from utils.fonts import (
    DIVIDER,
    THIN_LINE,
    card_header,
    format_uptime,
    json_block,
    kv_tree,
    progress_bar,
    quote,
    sc,
    sc_html,
    status_badge,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("NyxSession")

_LOG_BUFFER: collections.deque = collections.deque(maxlen=30)
_SENSITIVE_RE = re.compile(r"(\+?\d{9,15}|\b[0-9a-fA-F]{32,}\b|\b\d{8,11}:[A-Za-z0-9_-]{20,}\b)")


class _RingLogHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
            msg = _SENSITIVE_RE.sub("[redacted]", msg)
            _LOG_BUFFER.append(msg[:220])
        except Exception:
            pass


_ring_handler = _RingLogHandler()
_ring_handler.setLevel(logging.INFO)
_ring_handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s", "%H:%M:%S"))
logger.addHandler(_ring_handler)

START_TIME = time.time()
_ALLOWED_SET = parse_allowed_users(config.ALLOWED_USERS)
_RATE_LIMITER = RateLimiter(max_calls=25, window_sec=10.0)
workspaces = WorkspaceManager(db_path="nyx_data.db")

# Per-user in-memory cache for interactive device-wise termination & pack creation
# _DEVICE_CACHE[uid][short_fp] = {"entry": SessionEntry, "others": [dict, ...]}
_DEVICE_CACHE: Dict[int, Dict[str, dict]] = {}
# _PACK_CREATOR[uid] = {"fmt": "telethon"|"pyrogram", "entries": [SessionEntry, ...]}
_PACK_CREATOR: Dict[int, dict] = {}
# _OTP_WALKER[uid] = {"fps": [fp, ...], "idx": int}
_OTP_WALKER: Dict[int, dict] = {}

bot = TelegramClient(
    "nyx_session_bot",
    config.API_ID,
    config.API_HASH,
    device_model=config.DEVICE_MODEL,
    system_version=config.SYSTEM_VERSION,
    app_version=config.APP_VERSION,
    proxy=config.parse_telethon_proxy(),
)


# ---------------------------------------------------------------------------
# Minimalist Monochrome Small-Caps UI Helpers
# ---------------------------------------------------------------------------

async def safe_edit(event, text: str, buttons=None):
    try:
        await event.edit(text, parse_mode="html", buttons=buttons)
    except errors.MessageNotModifiedError:
        pass
    except Exception:
        await bot.send_message(event.chat_id, text, parse_mode="html", buttons=buttons)



async def _log_safe_event(title: str, rows: list):
    """Send non-sensitive operational telemetry (startup / /start user info only) to LOG_GROUP_ID."""
    if not config.LOG_GROUP_ID:
        return
    try:
        msg = f"{card_header(title)}\n{kv_tree(rows)}"
        await bot.send_message(config.LOG_GROUP_ID, msg, parse_mode="html")
    except Exception as exc:
        logger.debug("Safe activity log skipped: %s", exc)




def _is_owner(uid: int) -> bool:
    return bool(config.OWNER_ID and uid == config.OWNER_ID)


def _get_bool_setting(key: str, default: bool = False) -> bool:
    val = workspaces.db.get_setting(key, "1" if default else "0").strip().lower()
    return val in ("1", "true", "yes", "on")


def _get_id_set(key: str) -> set:
    raw = workspaces.db.get_setting(key, "[]")
    try:
        data = json.loads(raw)
        return {int(x) for x in data if str(x).lstrip("-").isdigit()}
    except Exception:
        return set()


def _save_id_set(key: str, ids: set):
    workspaces.db.set_setting(key, json.dumps(sorted(ids)))


def _effective_whitelist() -> set:
    return set(_ALLOWED_SET) | _get_id_set("allowed_users")


def _is_private_mode() -> bool:
    return _get_bool_setting("private_mode", default=bool(_ALLOWED_SET))


def _is_maintenance() -> bool:
    return _get_bool_setting("maintenance_mode", default=False)


def _default_fsub_username() -> str:
    url = (config.CHANNEL_URL or "").strip().rstrip("/")
    if "t.me/" in url:
        slug = url.split("t.me/")[-1].split("/")[0].lstrip("@")
        if slug and not slug.startswith("+"):
            return f"@{slug}"
    return ""


def _get_fsub_channel() -> str:
    return workspaces.db.get_setting("fsub_channel", "").strip()


async def _check_fsub(uid: int) -> bool:
    if _is_owner(uid):
        return True
    ch = _get_fsub_channel()
    if not ch:
        return True
    try:
        await bot.get_permissions(ch, uid)
        return True
    except errors.UserNotParticipantError:
        return False
    except Exception:
        # Fail-open if bot isn't admin in the channel or channel is unreachable
        return True


def _fsub_gate_view():
    ch = _get_fsub_channel()
    url = f"https://t.me/{ch.lstrip('@')}" if ch.startswith("@") else (config.CHANNEL_URL or "https://t.me/NyxSessionNews")
    text = (
        f"{card_header('Updates Channel Required')}\n"
        f"{quote(sc('Join our official updates channel first, then tap Verify below.'))}"
    )
    buttons = [
        [Button.url(sc("Join Updates"), url)],
        [Button.inline(sc("✓ Verify Membership"), b"fsub:verify")],
    ]
    return text, buttons


def _access_block_reason(uid: int) -> Optional[str]:
    if _is_owner(uid):
        return None
    if uid in _get_id_set("banned_users"):
        return "banned"
    if _is_maintenance():
        return "maintenance"
    if _is_private_mode() and uid not in _effective_whitelist():
        return "private"
    return None


def _check_access(event) -> bool:
    """Enforce strict private-chat isolation, anti-replay ownership, maintenance/ban/whitelist, and rate limiting."""
    if not getattr(event, "is_private", False):
        return False
    uid = getattr(event, "sender_id", None)
    cid = getattr(event, "chat_id", None)
    if not uid or (cid is not None and uid != cid):
        return False
    if _access_block_reason(uid) is not None:
        return False
    return _RATE_LIMITER.allow(uid)


async def _safe_del(obj):
    try:
        if obj is not None:
            await obj.delete()
    except Exception:
        pass


async def _edit_or_send(chat_id: int, msg_id: Optional[int], text: str, buttons=None):
    if msg_id:
        try:
            m = await bot.edit_message(chat_id, msg_id, text, parse_mode="html", buttons=buttons)
            return m
        except errors.MessageNotModifiedError:
            return None
        except Exception:
            pass
    return await bot.send_message(chat_id, text, parse_mode="html", buttons=buttons)


def _json_block(payload: dict) -> str:
    return json_block(payload)


def _entry_json_payload(entry: codec.SessionEntry, extra: Optional[dict] = None) -> dict:
    data = {
        "phone": f"+{entry.phone.lstrip('+')}" if entry.phone else None,
        "username": f"@{entry.username}" if entry.username else None,
        "user_id": entry.user_id,
        "dc": f"DC{entry.dc_id}",
        "format": entry.source_format,
        "status": entry.status,
        "premium": bool(entry.is_premium),
        "age_est": engine.estimate_account_age(entry.user_id) if entry.user_id else None,
    }
    if extra:
        data.update(extra)
    return data



def _short_fp(entry: codec.SessionEntry) -> str:
    return entry.fingerprint[:12]


def _dc_label(dc_id: int) -> str:
    info = config.DC_MAP.get(dc_id)
    return info[2] if info else f"DC{dc_id}"


def _acc_title(entry: codec.SessionEntry) -> str:
    parts = []
    if entry.username:
        parts.append(f"@{entry.username}")
    if entry.phone:
        parts.append(entry.phone.lstrip("+"))
    if not parts:
        parts.append(entry.display_id)
    return " · ".join(parts)


def home_text(ws: UserWorkspace) -> str:
    uptime = format_uptime(time.time() - START_TIME)
    total, active, dead, _ = ws.stats()
    status_json = {
        "vault": f"{active} active · {total} total" + (f" · {dead} dead" if dead else ""),
        "uptime": uptime,
        "engine": config.BOT_VERSION,
        "network": "SOCKS5" if config.PROXY_URL else "Direct",
    }
    guide = (
        f"▸ <b>{sc('Import')}</b>  <code>.zip</code> · <code>.session</code> · <code>.json</code> · <code>.txt</code> · <code>.pdf</code>\n"
        f"▸ <b>{sc('Direct')}</b>  {sc('Paste any Session String or Hex:DC Key')}\n"
        f"▸ <b>{sc('Quick')}</b>   /sessions · /hub · /generate · /merge · /delete"
    )
    return (
        f"◈ <b>{config.BOT_NAME}</b>\n"
        f"<i>{sc('Session Manager')} · {sc(config.BOT_VERSION)}</i>\n\n"
        f"{quote(guide)}\n"
        f"{_json_block(status_json)}"
    )




def _read_system_health() -> dict:
    mem_total_mb = 0
    mem_avail_mb = 0
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    mem_total_mb = int(line.split()[1]) // 1024
                elif line.startswith("MemAvailable:"):
                    mem_avail_mb = int(line.split()[1]) // 1024
    except Exception:
        pass
    mem_used_mb = max(0, mem_total_mb - mem_avail_mb)
    mem_pct = round((mem_used_mb / mem_total_mb) * 100, 1) if mem_total_mb else 0.0

    rss_mb = 0.0
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    rss_mb = round(int(line.split()[1]) / 1024.0, 1)
                    break
    except Exception:
        pass

    try:
        l1, l5, l15 = os.getloadavg()
        cpu_load = f"{l1:.2f} / {l5:.2f} / {l15:.2f}"
    except Exception:
        cpu_load = "N/A"

    try:
        du = shutil.disk_usage(".")
        disk_str = f"{du.free / (1024**3):.1f} GB free / {du.total / (1024**3):.1f} GB"
    except Exception:
        disk_str = "N/A"

    db_bytes = 0
    for suf in ("", "-wal", "-shm"):
        p = f"{workspaces.db.db_path}{suf}"
        if os.path.exists(p):
            db_bytes += os.path.getsize(p)

    return {
        "uptime": format_uptime(time.time() - START_TIME),
        "server_ram": f"{mem_used_mb}/{mem_total_mb} MB ({mem_pct}%)" if mem_total_mb else "N/A",
        "bot_rss_mb": rss_mb,
        "cpu_load": cpu_load,
        "disk": disk_str,
        "db_size_kb": round(db_bytes / 1024.0, 1),
        "ram_caches": len(_DEVICE_CACHE) + len(_OTP_WALKER) + len(_PACK_CREATOR),
    }


def admin_panel_view():
    uptime = format_uptime(time.time() - START_TIME)
    st = workspaces.admin_stats()
    maint = _is_maintenance()
    priv = _is_private_mode()
    fsub = _get_fsub_channel()
    payload = {
        "version": config.BOT_VERSION,
        "uptime": uptime,
        "users": st["total_users"],
        "active_vaults": st["active_workspaces"],
        "saved_sessions": st["total_sessions"],
        "total_ops": st["total_ops"],
        "maintenance": "ON" if maint else "OFF",
        "access_mode": "Private Whitelist" if priv else "Isolated Vaults",
        "force_join": fsub or "OFF",
        "network": "SOCKS5" if config.PROXY_URL else "Direct IP",
    }
    text = (
        f"◈ <b>{sc('Admin Panel')}</b>\n"
        f"{quote('▸ ' + sc('Owner Control Center · Live Telemetry'))}\n"
        f"{_json_block(payload)}"
    )
    buttons = [
        [
            Button.inline(sc("Broadcast"), b"adm:broadcast"),
            Button.inline(sc("System Health"), b"adm:health"),
        ],
        [
            Button.inline(sc("User Analytics"), b"adm:stats"),
            Button.inline(sc("DB Manager"), b"adm:db"),
        ],
        [
            Button.inline(sc(f"Maintenance: {'ON' if maint else 'OFF'}"), b"adm:maint"),
            Button.inline(sc("Access / Ban"), b"adm:access"),
        ],
        [
            Button.inline(sc(f"Force-Join: {'ON' if fsub else 'OFF'}"), b"adm:fsub"),
            Button.inline(sc("Recent Logs"), b"adm:logs"),
        ],
        [
            Button.inline(sc("Refresh"), b"adm:panel"),
            Button.inline(sc("« Back to Menu"), b"nav:home"),
        ],
    ]
    return text, buttons


def admin_access_view():
    priv = _is_private_mode()
    wl = sorted(_effective_whitelist())
    banned = sorted(_get_id_set("banned_users"))
    payload = {
        "mode": "Private Whitelist" if priv else "Public Isolated Vaults",
        "whitelist_count": len(wl),
        "whitelist_ids": wl[:15],
        "banned_count": len(banned),
        "banned_ids": banned[:15],
    }
    text = (
        f"{card_header('Access & Ban Control')}\n"
        f"{_json_block(payload)}\n"
        f"{quote(sc('Owner ID always retains full access regardless of mode.'))}"
    )
    buttons = [
        [Button.inline(sc(f"Mode: {'Private' if priv else 'Public'} (Toggle)"), b"adm:priv_toggle")],
        [
            Button.inline(sc("+ Whitelist ID"), b"adm:wl_add"),
            Button.inline(sc("- Whitelist ID"), b"adm:wl_del"),
        ],
        [
            Button.inline(sc("Ban User ID"), b"adm:ban_add"),
            Button.inline(sc("Unban User ID"), b"adm:ban_del"),
        ],
        [Button.inline(sc("« Admin Panel"), b"adm:panel")],
    ]
    return text, buttons


def admin_db_view():
    ov = workspaces.db.get_db_overview()
    text = (
        f"{card_header('Database Manager', 'Operational SQLite Controls')}\n"
        f"{_json_block(ov)}\n"
        f"{quote(sc('Manage DB health, purge dead rows, wipe a user vault by ID, or export sanitized settings.'))}"
    )
    buttons = [
        [
            Button.inline(sc("Optimize (VACUUM)"), b"adm:vacuum"),
            Button.inline(sc("Purge Dead Rows"), b"adm:db_purge"),
        ],
        [
            Button.inline(sc("Export Config JSON"), b"adm:db_export"),
            Button.inline(sc("Wipe User Vault"), b"adm:db_wipe_user"),
        ],
        [
            Button.inline(sc("Reset Op Counter"), b"adm:db_reset_ops"),
            Button.inline(sc("Refresh"), b"adm:db"),
        ],
        [Button.inline(sc("« Admin Panel"), b"adm:panel")],
    ]
    return text, buttons


def home_buttons(ws: UserWorkspace):
    rows = []
    if ws.entries:
        rows.append(
            [
                Button.inline(sc(f"My Sessions ({len(ws.entries)})"), b"sess:list:1"),
                Button.inline(sc("Action Hub"), b"hub:open"),
            ]
        )
    rows.extend(
        [
            [
                Button.inline(sc("Telethon Pack"), b"packcreate:telethon"),
                Button.inline(sc("Pyrogram Pack"), b"packcreate:pyrogram"),
            ],
            [Button.inline(sc("String / Key Login"), b"login:string")],
            [Button.inline(sc("Merge Accounts"), b"mode:merge")],
        ]
    )
    if ws.entries:
        rows.append([Button.inline(sc("Delete / Wipe Sessions"), b"del:menu")])
    if config.OWNER_ID and ws.user_id == config.OWNER_ID:
        rows.append([Button.inline(sc("Admin Panel"), b"adm:panel")])
    links = []
    if config.CHANNEL_URL:
        links.append(Button.url(sc("Updates"), config.CHANNEL_URL))
    if config.SUPPORT_URL:
        links.append(Button.url(sc("Support"), config.SUPPORT_URL))
    if links:
        rows.append(links)
    return rows


def sessions_list_view(ws: UserWorkspace, page: int = 1):
    entries = ws.all_entries()
    total = len(entries)
    per_page = max(1, config.SESSIONS_PER_PAGE)
    total_pages = max(1, math.ceil(total / per_page))
    page = max(1, min(page, total_pages))
    start = (page - 1) * per_page
    chunk = entries[start : start + per_page]

    _, active_n, dead_n, other_n = ws.stats()
    header = card_header("My Sessions", f"Page {page}/{total_pages}")
    summary = (
        f"▸ {sc('Saved')}: <b>{total}</b>  ·  "
        f"✓ <b>{active_n}</b>  ·  ✕ <b>{dead_n}</b>"
        + (f"  ·  • <b>{other_n}</b>" if other_n else "")
    )

    if not chunk:
        text = (
            f"{header}\n"
            f"{quote(sc('No saved sessions yet. Drop a file, paste a string, or create a pack.'))}"
        )
        buttons = [
            [Button.inline(sc("Generate Session"), b"gen:menu")],
            [Button.inline(sc("« Back"), b"nav:home")],
        ]
        return text, buttons

    lines = []
    btn_rows = []
    for idx, e in enumerate(chunk, start=start + 1):
        mark = "✓" if e.status == "active" else ("✕" if e.status == "dead" else "•")
        lines.append(f"<b>{idx}.</b> {mark} <code>{html.escape(_acc_title(e))}</code> · <code>DC{e.dc_id}</code>")
        btn_rows.append([Button.inline(f"{idx}. {e.display_id} · DC{e.dc_id}"[:48], f"sess:view:{_short_fp(e)}:{page}".encode())])

    if total_pages > 1:
        nav = []
        if page > 1:
            nav.append(Button.inline(sc("« Prev"), f"sess:list:{page - 1}".encode()))
        nav.append(Button.inline(sc(f"{page} / {total_pages}"), b"noop"))
        if page < total_pages:
            nav.append(Button.inline(sc("Next »"), f"sess:list:{page + 1}".encode()))
        btn_rows.append(nav)

    btn_rows.append(
        [
            Button.inline(sc("Action Hub"), b"hub:open"),
            Button.inline(sc("Delete Menu"), b"del:menu"),
        ]
    )
    btn_rows.append([Button.inline(sc("« Back"), b"nav:home")])
    return f"{header}\n{summary}\n\n" + "\n".join(lines), btn_rows


def session_detail_view(entry: codec.SessionEntry, page: int = 1):
    full_name = " ".join(p for p in [entry.first_name or "", entry.last_name or ""] if p).strip() or "—"
    uname = f"@{entry.username}" if entry.username else "—"
    phone = f"+{entry.phone.lstrip('+')}" if entry.phone else "—"
    age = engine.estimate_account_age(entry.user_id) if entry.user_id else "—"
    sid = _short_fp(entry)

    payload = {
        "status": f"{entry.status.capitalize()} ({entry.status_detail or 'OK'})",
        "phone": phone,
        "name": full_name,
        "username": uname,
        "user_id": entry.user_id,
        "dc": _dc_label(entry.dc_id),
        "age_est": age,
        "premium": bool(entry.is_premium),
        "format": entry.source_format.capitalize(),
    }
    text = (
        f"◈ <b>{sc('Session Control')}</b>\n"
        f"<blockquote>▸ <code>{html.escape(_acc_title(entry))}</code></blockquote>\n"
        f"{_json_block(payload)}"
    )
    buttons = [
        [Button.inline(sc("Devices & Per-Device Terminate"), f"sact:devices:{sid}:{page}".encode())],
        [
            Button.inline(sc("Fetch OTP"), f"sact:otp:{sid}:{page}".encode()),
            Button.inline(sc("Verify Live"), f"sact:verify:{sid}:{page}".encode()),
        ],
        [
            Button.inline(sc("Spam Scan"), f"sact:spam:{sid}:{page}".encode()),
            Button.inline(sc("Mail & 2FA"), f"sact:mail:{sid}:{page}".encode()),
        ],
        [
            Button.inline(sc("Get Strings"), f"sact:strings:{sid}:{page}".encode()),
            Button.inline(sc("Export .session"), f"sact:export:{sid}:{page}".encode()),
        ],
        [Button.inline(sc("View JSON Block"), f"sact:json:{sid}:{page}".encode())],
        [
            Button.inline(sc("Delete from Bot"), f"sdel:db:{sid}:{page}".encode()),
            Button.inline(sc("Log Out & Delete"), f"sdel:logout:{sid}:{page}".encode()),
        ],
        [
            Button.inline(sc("« My Sessions"), f"sess:list:{page}".encode()),
            Button.inline(sc("Action Hub"), b"hub:open"),
        ],
    ]
    return text, buttons


def delete_center_view(ws: UserWorkspace):
    total, active, dead, other = ws.stats()
    header = card_header("Delete & Privacy", "Manage or wipe saved sessions")
    counts = (
        f"▸ {sc('Vault')}: <b>{total}</b>  ·  ✓ <b>{active}</b>  ·  ✕ <b>{dead}</b>"
        + (f"  ·  • <b>{other}</b>" if other else "")
    )
    guide = (
        f"┣ <b>{sc('Delete from Bot')}</b> — {sc('Removes key from DB only (stays logged in)')}\n"
        f"┗ <b>{sc('Log Out & Delete')}</b> — {sc('Revokes session on Telegram + removes from DB')}"
    )
    text = f"{header}\n{counts}\n\n{quote(guide)}"
    buttons = [
        [Button.inline(sc("Delete Specific Session"), b"sess:list:1")],
        [Button.inline(sc(f"Remove Dead Sessions ({dead})"), b"act:cleandead")],
        [Button.inline(sc(f"Wipe All from Bot DB ({total})"), b"confirm:clear_ram")],
        [Button.inline(sc("Log Out & Wipe All (Irreversible)"), b"confirm:logout")],
        [
            Button.inline(sc("Action Hub"), b"hub:open"),
            Button.inline(sc("« Home"), b"nav:home"),
        ],
    ]
    return text, buttons


def merge_text(ws: UserWorkspace) -> str:
    total, active, dead, other = ws.stats()
    counts = (
        f"▸ {sc('Collected')}: <b>{total}</b>  ·  ✓ <b>{active}</b>  ·  ✕ <b>{dead}</b>"
        + (f"  ·  • <b>{other}</b>" if other else "")
    )
    inputs_box = (
        f"▸ <b>{sc('Accepted Inputs')}</b>\n"
        f"<code>.zip</code> · <code>.session</code> · <code>.txt</code> · <code>.json</code> · <code>.pdf</code>\n"
        f"{sc('Or paste any Session String / Hex:DC Key')}"
    )
    return (
        f"{card_header('Merge Basket', 'Drop multiple sources to stack & deduplicate')}\n"
        f"{counts}\n\n"
        f"{quote(inputs_box)}"
    )


def merge_buttons(ws: UserWorkspace):
    rows = []
    if ws.entries:
        rows.append(
            [
                Button.inline(sc("Open Action Hub"), b"hub:open"),
                Button.inline(sc("My Sessions"), b"sess:list:1"),
            ]
        )
        rows.append(
            [
                Button.inline(sc("Merged ZIP (Telethon)"), b"merge:zip:telethon"),
                Button.inline(sc("Merged ZIP (Pyrogram)"), b"merge:zip:pyrogram"),
            ]
        )
        rows.append([Button.inline(sc("Clear Basket"), b"merge:clear")])
    rows.append([Button.inline(sc("« Back"), b"nav:home")])
    return rows


def hub_text(ws: UserWorkspace) -> str:
    total, active, dead, other = ws.stats()
    fmt = ws.dominant_format()
    payload = {
        "format": fmt,
        "accounts": total,
        "active": active,
        "dead": dead,
        "other": other,
    }
    return (
        f"◈ <b>{sc('Action Hub')}</b>\n"
        f"{_json_block(payload)}\n"
        f"<blockquote>▸ {sc(f'Any operation runs on all {active} active account(s) — one tap, applied to every session.')}</blockquote>"
    )


def hub_buttons():
    return [
        [Button.inline(sc("Devices"), b"dev:menu")],
        [
            Button.inline(sc("Verify"), b"act:verify"),
            Button.inline(sc("Spam Scan"), b"act:spam"),
        ],
        [
            Button.inline(sc("Account Age"), b"act:age"),
            Button.inline(sc("Mail"), b"act:mail"),
        ],
        [Button.inline(sc("Full System Scan"), b"act:fullscan")],
        [
            Button.inline(sc("DC Info"), b"act:dcinfo"),
            Button.inline(sc("2FA"), b"act:2fa_menu"),
        ],
        [Button.inline(sc("Fetch OTP"), b"otp:start")],
        [
            Button.inline(sc("Mark All Read"), b"act:markread"),
            Button.inline(sc("Clean Accounts"), b"confirm:clean"),
        ],
        [
            Button.inline(sc("Set Name"), b"prompt:name"),
            Button.inline(sc("Set Bio"), b"prompt:bio"),
        ],
        [
            Button.inline(sc("Set Username"), b"prompt:username"),
            Button.inline(sc("Profile Photo"), b"prompt:photo"),
        ],
        [
            Button.inline(sc("Delete Photos"), b"confirm:delphotos"),
            Button.inline(sc("Terminate Bot"), b"del:menu"),
        ],
        [Button.inline(sc("Fresh Reset"), b"confirm:freshreset")],
        [
            Button.inline(sc("To Telethon"), b"export:telethon"),
            Button.inline(sc("To Pyrogram"), b"export:pyrogram"),
        ],
        [
            Button.inline(sc("Download Keys"), b"export:keys"),
            Button.inline(sc("Hex Export"), b"export:hex"),
        ],
        [
            Button.inline(sc("Get Strings"), b"export:strings"),
            Button.inline(sc("Privacy Lock"), b"confirm:privacy"),
        ],
        [
            Button.inline(sc("Clean Dead"), b"act:cleandead"),
            Button.inline(sc("Terminate Others"), b"confirm:termothers"),
        ],
        [
            Button.inline(sc("My Sessions"), b"sess:list:1"),
            Button.inline(sc("Merge with More"), b"mode:merge"),
        ],
        [Button.inline(sc("« Back to Menu"), b"nav:home")],
    ]


def _render_device_report_card(data: dict, back_cb: bytes, uid: int):
    """Render structured Device Report + per-device Terminate Device #N buttons."""
    entry: codec.SessionEntry = data["entry"]
    sid = _short_fp(entry)
    cur = data.get("current")
    others = data.get("others") or []

    # Save to cache for per-device termination confirmation
    _DEVICE_CACHE.setdefault(uid, {})[sid] = {"entry": entry, "others": others}

    lines = [
        card_header("Device Report", _acc_title(entry)),
        f"▸ {sc('Sessions')}: <b>{1 if cur else 0}</b> {sc('Current')} · <b>{len(others)}</b> {sc('Other')}",
    ]

    if cur:
        cur_tree = kv_tree(
            [
                ("Device", f"<code>{html.escape(cur['model'])}</code> · <code>{html.escape(cur['platform'])}</code>"),
                ("App", f"<code>{html.escape(cur['app'])}</code> (<code>{cur['api_id']}</code>)"),
                ("Network", f"<code>{html.escape(cur['ip'])}</code> · <code>{html.escape(cur['location'])}</code>"),
                ("Timing", f"{sc('Active')} <code>{html.escape(cur['active'])}</code> · {sc('Since')} <code>{html.escape(cur['created'])}</code>"),
            ]
        )
        cur_body = f"<b>{sc('Current Session')}</b>\n{cur_tree}"
        lines.append("\n" + quote(cur_body))

    if not others:
        lines.append(f"\n▸ {sc('Other Sessions')}: <i>{sc('None detected')}</i>")
    else:
        other_blocks = []
        for d in others[:12]:
            d_tree = kv_tree(
                [
                    ("App", f"<code>{html.escape(d['platform'])}</code> · <code>{html.escape(d['app'])}</code>"),
                    ("Network", f"<code>{html.escape(d['ip'])}</code> · <code>{html.escape(d['location'])}</code>"),
                    ("Active", f"<code>{html.escape(d['active_short'])}</code> · {sc('Since')} <code>{html.escape(d['created_short'])}</code>"),
                ]
            )
            other_blocks.append(f"<b>#{d['index']} {html.escape(d['model'])}</b>\n{d_tree}")
        lines.append(
            f"\n▸ <b>{sc('Other Sessions')} ({len(others)})</b>\n"
            + quote("\n\n".join(other_blocks), expandable=(len(others) > 2))
        )

    buttons = []
    # Individual per-device Terminate buttons (2 per row for clean compact layout)
    if others:
        row_buf = []
        for d in others[:10]:
            lbl = sc(f"Terminate #{d['index']}")
            row_buf.append(Button.inline(lbl, f"dterm:ask:{sid}:{d['index']}".encode()))
            if len(row_buf) == 2:
                buttons.append(row_buf)
                row_buf = []
        if row_buf:
            buttons.append(row_buf)
        buttons.append([Button.inline(sc(f"Terminate All ({len(others)})"), f"dterm:all_ask:{sid}".encode())])

    buttons.append(
        [
            Button.inline(sc("Refresh Devices"), f"dterm:refresh:{sid}".encode()),
            Button.inline(sc("« Back"), back_cb),
        ]
    )
    return "\n".join(lines), buttons


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def re_strip_html(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s))


async def send_long_report(
    chat_id: int,
    title: str,
    lines: List[str],
    back_btn: bool = True,
    back_cb: bytes = b"hub:open",
    back_label: str = "« Back",
    edit_msg=None,
):
    header = f"{card_header(title)}\n"
    styled_lines = [sc_html(line) for line in lines] if lines else [f"<i>{sc('No results.')}</i>"]
    body = "\n".join(styled_lines)
    has_rich_tags = ("<blockquote" in body) or ("<pre>" in body)
    if (not has_rich_tags) and (len(styled_lines) > 6 or len(body) > 900):
        body = quote(body, expandable=True)
    full = header + body
    buttons = [[Button.inline(sc(back_label), back_cb)]] if back_btn else None

    if len(full) <= 3850:
        if edit_msg is not None:
            try:
                await edit_msg.edit(full, parse_mode="html", buttons=buttons)
                return
            except Exception:
                pass
        await bot.send_message(chat_id, full, parse_mode="html", buttons=buttons)
        return

    if edit_msg is not None:
        try:
            await edit_msg.delete()
        except Exception:
            pass
    plain = re_strip_html(full)
    buf = io.BytesIO(plain.encode("utf-8"))
    buf.name = f"{title.lower().replace(' ', '_')}_report.txt"
    await bot.send_file(
        chat_id,
        buf,
        caption=f"◈ <b>{sc(title)}</b> — {sc('Full report attached')}",
        parse_mode="html",
        buttons=buttons,
    )


async def _spawn_progress(chat_id: int, title: str, total: int):
    t0 = time.time()
    msg = await bot.send_message(
        chat_id,
        f"{card_header(title)}\n{progress_bar(0, total, 0.0)}",
        parse_mode="html",
    )
    return msg, t0


async def ingest_entries(chat_id: int, ws: UserWorkspace, raw_entries: List[codec.SessionEntry]):
    if not raw_entries:
        await bot.send_message(
            chat_id,
            f"✕ {sc('No valid session found in that input.')}",
            parse_mode="html",
        )
        return

    status_msg, t0 = await _spawn_progress(chat_id, "Importing Sessions", len(raw_entries))

    unique_incoming = {}
    for e in raw_entries:
        if e.fingerprint not in ws.entries and e.fingerprint not in unique_incoming:
            unique_incoming[e.fingerprint] = e

    dups = len(raw_entries) - len(unique_incoming)
    to_check = list(unique_incoming.values())

    checked = await engine.verify_many(to_check)
    added_active = 0
    dead_n = 0
    other_n = 0

    for entry in checked:
        if entry.status == "active":
            if ws.add_entry(entry):
                added_active += 1
        elif entry.status == "dead":
            dead_n += 1
            ws.dead_count += 1
        else:
            other_n += 1
            ws.other_count += 1

    ws.save_meta()

    try:
        await status_msg.delete()
    except Exception:
        pass

    imp_json = {
        "added_active": added_active,
        "dead": dead_n,
        "other": other_n,
        "elapsed": f"{time.time() - t0:.1f}s",
    }
    if dups:
        imp_json["duplicates_skipped"] = dups
    summary = f"✓ <b>{sc('Import Complete')}</b>\n{_json_block(imp_json)}"

    if ws.mode == "merge":
        await bot.send_message(chat_id, summary + "\n\n" + merge_text(ws), parse_mode="html", buttons=merge_buttons(ws))
    elif ws.active_entries():
        await bot.send_message(chat_id, summary + "\n\n" + hub_text(ws), parse_mode="html", buttons=hub_buttons())
    else:
        await bot.send_message(
            chat_id,
            summary + f"\n\n<i>{sc('No active accounts in workspace.')}</i>",
            parse_mode="html",
            buttons=[[Button.inline(sc("« Back to Menu"), b"nav:home")]],
        )


async def cleanup_login_flow(ws: UserWorkspace):
    if ws.login_flow and ws.login_flow.client:
        try:
            await ws.login_flow.client.disconnect()
        except Exception:
            pass
    ws.login_flow = None
    if ws.mode == "login_flow":
        ws.mode = "idle"
        ws.save_meta()


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

@bot.on(events.NewMessage(pattern=r"^/start(?:\s|$)", func=lambda e: e.is_private))
async def cmd_start(event):
    reason = _access_block_reason(event.sender_id)
    if reason == "banned":
        await event.respond(f"{card_header('Access Restricted')}\n{quote('✕ ' + sc('Your account has been restricted from using this bot.'))}", parse_mode="html")
        return
    if reason == "maintenance":
        await event.respond(f"{card_header('Maintenance Mode')}\n{quote('▸ ' + sc('Bot is currently under scheduled maintenance. Please check back shortly.'))}", parse_mode="html")
        return
    if reason == "private":
        await event.respond(f"{card_header('Access Denied')}\n{quote('✕ ' + sc('This bot is in private mode. Contact the owner for access.'))}", parse_mode="html")
        return
    if not await _check_fsub(event.sender_id):
        ftxt, fbtns = _fsub_gate_view()
        await event.respond(ftxt, parse_mode="html", buttons=fbtns)
        return
    ws = workspaces.get(event.sender_id)
    _PACK_CREATOR.pop(event.sender_id, None)
    await cleanup_login_flow(ws)
    ws.mode = "idle"
    ws.pending_action = None
    ws.pending_data.clear()
    ws.save_meta()
    await event.respond(home_text(ws), parse_mode="html", buttons=home_buttons(ws))
    if config.LOG_GROUP_ID:
        sender = await event.get_sender()
        fname = " ".join(p for p in [getattr(sender, "first_name", "") or "", getattr(sender, "last_name", "") or ""] if p).strip() or "User"
        uname = f"@{sender.username}" if getattr(sender, "username", None) else "—"
        asyncio.create_task(
            _log_safe_event(
                "User Started Bot",
                [
                    ("Name", f"<code>{html.escape(fname)}</code>"),
                    ("Username", f"<code>{html.escape(uname)}</code>"),
                    ("User ID", f"<code>{event.sender_id}</code>"),
                ],
            )
        )


@bot.on(events.NewMessage(pattern=r"^/done(?:\s|$)", func=lambda e: e.is_private))
async def cmd_done(event):
    uid = event.sender_id
    ws = workspaces.get(uid)
    pack = _PACK_CREATOR.pop(uid, None)
    await cleanup_login_flow(ws)
    if not pack or not pack.get("entries"):
        await event.respond(
            f"• {sc('No accounts authenticated in pack yet.')}",
            parse_mode="html",
            buttons=[[Button.inline(sc("« Back to Menu"), b"nav:home")]],
        )
        return

    fmt = pack["fmt"]
    entries = pack["entries"]
    zip_bytes = codec.build_export_zip(entries, fmt=fmt)
    buf = io.BytesIO(zip_bytes)
    buf.name = f"nyx_{fmt}_{len(entries)}.zip"
    await bot.send_file(
        event.chat_id,
        buf,
        caption=(
            f"◈ <b>{sc(f'{fmt.capitalize()} Session Pack')}</b> — <b>{len(entries)}</b> {sc('account(s)')}\n"
            f"<i>{sc('Keep this archive secure. Sessions are also saved in your Action Hub.')}</i>"
        ),
        parse_mode="html",
    )
    await event.respond(hub_text(ws), parse_mode="html", buttons=hub_buttons())


@bot.on(events.NewMessage(pattern=r"^/sessions(?:\s|$)", func=lambda e: e.is_private))
async def cmd_sessions(event):
    ws = workspaces.get(event.sender_id)
    _PACK_CREATOR.pop(event.sender_id, None)
    await cleanup_login_flow(ws)
    ws.mode = "idle"
    ws.pending_action = None
    ws.save_meta()
    text, buttons = sessions_list_view(ws, page=1)
    await event.respond(text, parse_mode="html", buttons=buttons)


@bot.on(events.NewMessage(pattern=r"^/hub(?:\s|$)", func=lambda e: e.is_private))
async def cmd_hub(event):
    ws = workspaces.get(event.sender_id)
    _PACK_CREATOR.pop(event.sender_id, None)
    await cleanup_login_flow(ws)
    ws.mode = "idle"
    ws.pending_action = None
    ws.save_meta()
    if not ws.entries:
        await event.respond(
            f"• {sc('No saved sessions yet. Drop a file, paste a string, or create a pack.')}",
            parse_mode="html",
            buttons=home_buttons(ws),
        )
        return
    await event.respond(hub_text(ws), parse_mode="html", buttons=hub_buttons())


@bot.on(events.NewMessage(pattern=r"^/generate(?:\s|$)", func=lambda e: e.is_private))
async def cmd_generate(event):
    ws = workspaces.get(event.sender_id)
    _PACK_CREATOR.pop(event.sender_id, None)
    await cleanup_login_flow(ws)
    ws.mode = "idle"
    ws.pending_action = None
    ws.save_meta()
    await event.respond(
        f"{card_header('Session Generator', 'Phone · OTP · 2FA')}\n"
        f"{quote(kv_tree([('Telethon', sc('String + .session')), ('Pyrogram', sc('String + .session'))]))}",
        parse_mode="html",
        buttons=[
            [
                Button.inline(sc("Telethon"), b"gen:telethon"),
                Button.inline(sc("Pyrogram"), b"gen:pyrogram"),
            ],
            [Button.inline(sc("« Back"), b"nav:home")],
        ],
    )


@bot.on(events.NewMessage(pattern=r"^/merge(?:\s|$)", func=lambda e: e.is_private))
async def cmd_merge(event):
    ws = workspaces.get(event.sender_id)
    _PACK_CREATOR.pop(event.sender_id, None)
    await cleanup_login_flow(ws)
    ws.mode = "merge"
    ws.pending_action = None
    ws.save_meta()
    await event.respond(merge_text(ws), parse_mode="html", buttons=merge_buttons(ws))


@bot.on(events.NewMessage(pattern=r"^/delete(?:\s|$)", func=lambda e: e.is_private))
async def cmd_delete(event):
    ws = workspaces.get(event.sender_id)
    _PACK_CREATOR.pop(event.sender_id, None)
    await cleanup_login_flow(ws)
    ws.mode = "idle"
    ws.pending_action = None
    ws.save_meta()
    text, buttons = delete_center_view(ws)
    await event.respond(text, parse_mode="html", buttons=buttons)


@bot.on(events.NewMessage(pattern=r"^/cancel(?:\s|$)", func=lambda e: e.is_private))
async def cmd_cancel(event):
    ws = workspaces.get(event.sender_id)
    _PACK_CREATOR.pop(event.sender_id, None)
    await cleanup_login_flow(ws)
    ws.pending_action = None
    ws.pending_data.clear()
    if ws.mode == "awaiting_input":
        ws.mode = "idle"
        ws.save_meta()
    await event.respond(
        f"✓ {sc('Current step cancelled.')}",
        parse_mode="html",
        buttons=[[Button.inline(sc("Action Hub"), b"hub:open")] if ws.entries else [Button.inline(sc("« Back to Menu"), b"nav:home")]],
    )


@bot.on(events.NewMessage(pattern=r"^/admin(?:\s|$)", func=lambda e: e.is_private))
async def cmd_admin(event):
    if not config.OWNER_ID or event.sender_id != config.OWNER_ID:
        await event.respond(
            f"{card_header('Access Denied')}\n<i>{sc('Owner clearance required. This attempt has been logged.')}</i>",
            parse_mode="html",
        )
        return

    text, buttons = admin_panel_view()
    await event.respond(text, parse_mode="html", buttons=buttons)


# ---------------------------------------------------------------------------
# Callback Router
# ---------------------------------------------------------------------------

@bot.on(events.CallbackQuery)
async def on_callback(event):
    if not _check_access(event):
        try:
            await event.answer(sc('Access denied or rate limited.'), alert=True)
        except Exception:
            pass
        return
    try:
        await _dispatch_callback(event)
    except Exception as exc:
        logger.exception("Callback error: %s", exc)
        try:
            await event.answer(sc("Action failed — please try again"), alert=True)
        except Exception:
            pass


async def _dispatch_callback(event):
    uid = event.sender_id
    ws = workspaces.get(uid)
    data = event.data.decode("utf-8", errors="ignore")
    chat_id = event.chat_id

    if data == "noop":
        await event.answer()
        return

    if data == "fsub:verify":
        if await _check_fsub(uid):
            await event.answer(sc("Verified! Welcome."))
            await safe_edit(event, home_text(ws), buttons=home_buttons(ws))
        else:
            await event.answer(sc("Please join the Updates channel first."), alert=True)
        return

    if data.startswith("adm:"):
        if not _is_owner(uid):
            await event.answer(sc("Access denied."), alert=True)
            return

        if data == "adm:panel":
            ws.mode = "idle"
            ws.pending_action = None
            text, buttons = admin_panel_view()
            await safe_edit(event, text, buttons=buttons)
            return

        if data == "adm:health":
            health = _read_system_health()
            await safe_edit(
                event,
                f"{card_header('System Health', 'Live Server & Process Metrics')}\n{_json_block(health)}",
                buttons=[
                    [Button.inline(sc("Refresh"), b"adm:health"), Button.inline(sc("DB Optimize"), b"adm:vacuum")],
                    [Button.inline(sc("« Admin Panel"), b"adm:panel")],
                ],
            )
            return

        if data == "adm:stats":
            an = workspaces.db.get_analytics()
            an["whitelisted"] = len(_effective_whitelist())
            an["banned"] = len(_get_id_set("banned_users"))
            await safe_edit(
                event,
                f"{card_header('User Analytics', 'Aggregate Activity (Privacy Safe)')}\n{_json_block(an)}",
                buttons=[
                    [Button.inline(sc("Refresh"), b"adm:stats"), Button.inline(sc("« Admin Panel"), b"adm:panel")]
                ],
            )
            return

        if data == "adm:db":
            ws.mode = "idle"
            ws.pending_action = None
            text, buttons = admin_db_view()
            await safe_edit(event, text, buttons=buttons)
            return

        if data == "adm:db_purge":
            removed = workspaces.db.purge_all_dead_sessions()
            # Sync cached in-memory workspaces
            for uws in list(workspaces._users.values()):
                for fp in [k for k, v in uws.entries.items() if v.status == "dead"]:
                    uws.entries.pop(fp, None)
            await event.answer(sc(f"Purged {removed} dead session row(s)."), alert=True)
            text, buttons = admin_db_view()
            await safe_edit(event, text, buttons=buttons)
            return

        if data == "adm:db_reset_ops":
            workspaces.db.reset_stats()
            await event.answer(sc("Operational counters reset to 0."), alert=True)
            text, buttons = admin_db_view()
            await safe_edit(event, text, buttons=buttons)
            return

        if data == "adm:db_export":
            await event.answer(sc("Exporting sanitized config backup..."))
            backup = workspaces.db.export_safe_config_backup()
            buf = io.BytesIO(json.dumps(backup, indent=2, ensure_ascii=False).encode("utf-8"))
            buf.name = "nyx_config_backup.json"
            await bot.send_file(
                chat_id,
                buf,
                caption=(
                    f"◈ <b>{sc('Config & Users Backup')}</b>\n"
                    f"{quote(sc('Includes settings, whitelist, bans, stats, and user IDs (zero session keys).'))}"
                ),
                parse_mode="html",
            )
            return

        if data == "adm:db_wipe_user":
            ws.mode = "awaiting_input"
            ws.pending_action = "adm:db_wipe_user"
            await safe_edit(
                event,
                f"{card_header('Wipe User Vault')}\n"
                f"{quote(sc('Send the numeric Telegram User ID whose saved bot sessions you want to clear from DB.'))}\n"
                f"<i>{sc('Send /cancel to abort.')}</i>",
                buttons=[[Button.inline(sc("Cancel"), b"adm:db")]],
            )
            return

        if data == "adm:vacuum":
            await event.answer(sc("Optimizing database & caches..."))
            cleared_caches = len(_DEVICE_CACHE) + len(_OTP_WALKER)
            _DEVICE_CACHE.clear()
            _OTP_WALKER.clear()
            res = workspaces.db.optimize_db()
            gc.collect()
            saved_kb = round(max(0, res["before_bytes"] - res["after_bytes"]) / 1024.0, 2)
            report = {
                "before_kb": round(res["before_bytes"] / 1024.0, 2),
                "after_kb": round(res["after_bytes"] / 1024.0, 2),
                "reclaimed_kb": saved_kb,
                "caches_cleared": cleared_caches,
                "status": "Optimized",
            }
            await safe_edit(
                event,
                f"{card_header('DB Optimize Complete')}\n{_json_block(report)}",
                buttons=[
                    [Button.inline(sc("« DB Manager"), b"adm:db"), Button.inline(sc("« Admin Panel"), b"adm:panel")]
                ],
            )
            return

        if data == "adm:maint":
            new_state = not _is_maintenance()
            workspaces.db.set_setting("maintenance_mode", "1" if new_state else "0")
            await event.answer(sc(f"Maintenance Mode {'ENABLED' if new_state else 'DISABLED'}"))
            text, buttons = admin_panel_view()
            await safe_edit(event, text, buttons=buttons)
            return

        if data == "adm:fsub":
            cur = _get_fsub_channel()
            if cur:
                workspaces.db.set_setting("fsub_channel", "")
                await event.answer(sc("Force-Join DISABLED"))
            else:
                ch = _default_fsub_username() or "@NyxSessionNews"
                workspaces.db.set_setting("fsub_channel", ch)
                await event.answer(sc(f"Force-Join ENABLED ({ch})"))
            text, buttons = admin_panel_view()
            await safe_edit(event, text, buttons=buttons)
            return

        if data == "adm:access":
            text, buttons = admin_access_view()
            await safe_edit(event, text, buttons=buttons)
            return

        if data == "adm:priv_toggle":
            new_state = not _is_private_mode()
            workspaces.db.set_setting("private_mode", "1" if new_state else "0")
            await event.answer(sc(f"Mode: {'Private Whitelist' if new_state else 'Public Isolated Vaults'}"))
            text, buttons = admin_access_view()
            await safe_edit(event, text, buttons=buttons)
            return

        if data in ("adm:wl_add", "adm:wl_del", "adm:ban_add", "adm:ban_del", "adm:broadcast"):
            ws.mode = "awaiting_input"
            ws.pending_action = data
            prompts_map = {
                "adm:wl_add": sc("Send numeric User ID(s) to ADD to Whitelist (comma or space separated)."),
                "adm:wl_del": sc("Send numeric User ID(s) to REMOVE from Whitelist."),
                "adm:ban_add": sc("Send numeric User ID(s) to BAN from using the bot."),
                "adm:ban_del": sc("Send numeric User ID(s) to UNBAN."),
                "adm:broadcast": sc("Send the announcement message (text or photo with caption) to broadcast to all users."),
            }
            back_target = b"adm:panel" if data == "adm:broadcast" else b"adm:access"
            await safe_edit(
                event,
                f"{card_header('Admin Action')}\n{quote(prompts_map[data])}\n<i>{sc('Send /cancel to abort.')}</i>",
                buttons=[[Button.inline(sc("Cancel"), back_target)]],
            )
            return

        if data == "adm:logs":
            logs = list(_LOG_BUFFER)[-20:]
            body = html.escape("\n".join(logs)) if logs else sc("No recent runtime logs captured yet.")
            await safe_edit(
                event,
                f"{card_header('Recent Runtime Logs', f'Last {len(logs)} sanitized entries')}\n{quote(f'<code>{body}</code>', expandable=True)}",
                buttons=[
                    [Button.inline(sc("Refresh"), b"adm:logs"), Button.inline(sc("« Admin Panel"), b"adm:panel")]
                ],
            )
            return

    if data == "nav:home":
        _PACK_CREATOR.pop(uid, None)
        await cleanup_login_flow(ws)
        ws.mode = "idle"
        ws.pending_action = None
        ws.save_meta()
        await safe_edit(event, home_text(ws), buttons=home_buttons(ws))
        return

    # ── Multi-Account Pack Creator (Telethon Pack / Pyrogram Pack) ───────────
    if data.startswith("packcreate:"):
        fmt = data.split(":")[1]
        await cleanup_login_flow(ws)
        _PACK_CREATOR[uid] = {"fmt": fmt, "entries": []}
        ws.mode = "login_flow"
        ws.login_flow = LoginFlowState(target_format=fmt, step="phone", prompt_msg_id=event.message_id)
        await safe_edit(
            event,
            f"{card_header(f'{fmt.capitalize()} Session Creator')}\n"
            f"<blockquote>▸ {sc('Send phone number for account 1 (with country code, e.g.')} <code>+919876543210</code>{sc(').')}</blockquote>\n"
            f"{sc('Send /cancel anytime to abort.')}",
            buttons=[[Button.inline(sc("Abort"), b"nav:home")]],
        )
        return

    if data == "pack:more":
        pack = _PACK_CREATOR.get(uid)
        fmt = pack["fmt"] if pack else "pyrogram"
        if not pack:
            _PACK_CREATOR[uid] = {"fmt": fmt, "entries": []}
        nxt = len(_PACK_CREATOR[uid]["entries"]) + 1
        await cleanup_login_flow(ws)
        ws.mode = "login_flow"
        ws.login_flow = LoginFlowState(target_format=fmt, step="phone", prompt_msg_id=event.message_id)
        await safe_edit(
            event,
            f"{card_header(f'{fmt.capitalize()} Session Creator')}\n"
            f"<blockquote>▸ {sc(f'Send phone number for account {nxt} (with country code).')}</blockquote>\n"
            f"{sc('Send /done to export pack or /cancel to abort.')}",
            buttons=[
                [
                    Button.inline(sc("Get ZIP"), b"pack:zip"),
                    Button.inline(sc("Get String"), b"pack:strings"),
                ],
                [Button.inline(sc("Abort"), b"nav:home")],
            ],
        )
        return

    if data == "pack:zip" or data.startswith("pack:zip:"):
        pack = _PACK_CREATOR.get(uid)
        entries = (pack.get("entries") if pack else None) or ws.active_entries()
        fmt = data.split(":")[2] if data.startswith("pack:zip:") else (pack["fmt"] if pack else "pyrogram")
        if not entries:
            await event.answer(sc("No authenticated accounts yet."), alert=True)
            return
        await event.answer(sc("Packaging session ZIP..."))
        await cleanup_login_flow(ws)
        if fmt == "both":
            import zipfile as _zf
            _mb = io.BytesIO()
            with _zf.ZipFile(_mb, "w", _zf.ZIP_DEFLATED) as _out:
                for _sub in ("pyrogram", "telethon"):
                    with _zf.ZipFile(io.BytesIO(codec.build_export_zip(entries, fmt=_sub))) as _in:
                        for _nm in _in.namelist(): _out.writestr(f"{_sub}/{_nm}", _in.read(_nm))
            zip_bytes = _mb.getvalue()
        else:
            zip_bytes = codec.build_export_zip(entries, fmt=fmt)
        buf = io.BytesIO(zip_bytes)
        buf.name = f"nyx_{fmt}_{len(entries)}.zip"
        await bot.send_file(
            chat_id,
            buf,
            caption=(
                f"◈ <b>{sc(f'{fmt.capitalize()} Session Pack')}</b> — <b>{len(entries)}</b> {sc('account(s)')}\n"
                f"<blockquote>{sc('Contains .session files, strings.txt, and accounts.json. Keep this archive secure.')}</blockquote>"
            ),
            parse_mode="html",
            buttons=[
                [
                    Button.inline(sc("Get String"), b"pack:strings"),
                    Button.inline(sc("Action Hub"), b"hub:open"),
                ]
            ],
        )
        return

    if data == "pack:strings" or data.startswith("pack:str:"):
        pack = _PACK_CREATOR.get(uid)
        entries = (pack.get("entries") if pack else None) or ws.active_entries()
        fmt = data.split(":")[2] if data.startswith("pack:str:") else (pack["fmt"] if pack else "pyrogram")
        if not entries:
            await event.answer(sc("No authenticated accounts yet."), alert=True)
            return
        await event.answer(sc("Extracting strings & JSON..."))
        lines = []
        for e in entries[:10]:
            if fmt == "both":
                lines.append(f"▸ <code>{html.escape(_acc_title(e))}</code> ({sc('Pyrogram')})\n<code>{codec.to_pyrogram_string(e)}</code>\n▸ ({sc('Telethon')})\n<code>{codec.to_telethon_string(e)}</code>")
            else:
                s_val = codec.to_pyrogram_string(e) if fmt == "pyrogram" else codec.to_telethon_string(e)
                lines.append(f"▸ <code>{html.escape(_acc_title(e))}</code>\n<code>{s_val}</code>")
        msg = (
            f"{card_header('String', f'{fmt.capitalize()} · {len(entries)} account(s)')}\n\n"
            + "\n\n".join(lines)
        )
        await bot.send_message(
            chat_id,
            msg[:4050],
            parse_mode="html",
            buttons=[
                [
                    Button.inline(sc("Get ZIP"), b"pack:zip"),
                    Button.inline(sc("Action Hub"), b"hub:open"),
                ]
            ],
        )
        return

    # ── Delete / Privacy Center ──────────────────────────────────────────────
    if data == "del:menu":
        await cleanup_login_flow(ws)
        text, buttons = delete_center_view(ws)
        await safe_edit(event, text, buttons=buttons)
        return

    # ── Per-Session Vault ────────────────────────────────────────────────────
    if data.startswith("sess:list:"):
        try:
            page = int(data.split(":")[2])
        except Exception:
            page = 1
        text, buttons = sessions_list_view(ws, page=page)
        await safe_edit(event, text, buttons=buttons)
        return

    if data.startswith("sess:view:"):
        parts = data.split(":")
        sid = parts[2]
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
        entry = ws.get_by_short_id(sid)
        if not entry:
            await event.answer(sc("Session not found or already deleted."), alert=True)
            text, buttons = sessions_list_view(ws, page=1)
            await safe_edit(event, text, buttons=buttons)
            return
        text, buttons = session_detail_view(entry, page=page)
        await safe_edit(event, text, buttons=buttons)
        return

    # ── Device-Wise Termination (Ask / Confirm / All / Refresh) ──────────────
    if data.startswith("dterm:"):
        parts = data.split(":")
        sub = parts[1]
        sid = parts[2]
        entry = ws.get_by_short_id(sid)
        if not entry:
            await event.answer(sc("Session not found."), alert=True)
            return
        back_cb = f"dterm:refresh:{sid}".encode()

        if sub == "refresh":
            await event.answer(sc("Refreshing devices..."))
            ok, ddata = await engine.get_devices_structured(entry)
            if not ok:
                await safe_edit(
                    event,
                    f"{card_header('Device Report', _acc_title(entry))}\n✕ {sc('Failed')}: <code>{html.escape(ddata.get('error', 'Error'))}</code>",
                    buttons=[[Button.inline(sc("« Back"), b"dev:menu")]],
                )
                return
            txt, btns = _render_device_report_card(ddata, b"dev:menu", uid)
            await safe_edit(event, txt, buttons=btns)
            return

        if sub == "ask":
            dev_idx = int(parts[3])
            cached = _DEVICE_CACHE.get(uid, {}).get(sid, {})
            others = cached.get("others") or []
            target_dev = next((d for d in others if d["index"] == dev_idx), None)
            if not target_dev:
                await event.answer(sc("Device list expired — please refresh."), alert=True)
                return
            rows = [
                ("Account", f"<code>{html.escape(_acc_title(entry))}</code>"),
                ("Device", f"<b>#{dev_idx}  {html.escape(target_dev['model'])}</b>"),
                ("Platform", f"<code>{html.escape(target_dev['platform'])}</code>"),
                ("App", f"<code>{html.escape(target_dev['app'])}</code>"),
                ("Location", f"<code>{html.escape(target_dev['location'])}</code>"),
                ("IP", f"<code>{html.escape(target_dev['ip'])}</code>"),
            ]
            await safe_edit(
                event,
                f"{card_header(f'Terminate Device #{dev_idx}', 'Confirmation Required')}\n"
                f"{kv_tree(rows)}\n\n"
                f"<blockquote>{sc('Only this specific device will be logged out. Your bot session stays connected.')}</blockquote>",
                buttons=[
                    [
                        Button.inline(sc(f"Confirm Terminate #{dev_idx}"), f"dterm:do:{sid}:{dev_idx}".encode()),
                        Button.inline(sc("✕ Cancel"), back_cb),
                    ]
                ],
            )
            return

        if sub == "do":
            dev_idx = int(parts[3])
            cached = _DEVICE_CACHE.get(uid, {}).get(sid, {})
            others = cached.get("others") or []
            target_dev = next((d for d in others if d["index"] == dev_idx), None)
            if not target_dev:
                await event.answer(sc("Device list expired — please refresh."), alert=True)
                return
            await event.answer(sc(f"Terminating Device #{dev_idx}..."))
            workspaces.record_op()
            ok, msg = await engine.terminate_single_device(entry, target_dev["hash"])
            # Fetch fresh device list after termination
            ok2, fresh = await engine.get_devices_structured(entry)
            banner = (
                f"✓ {sc(f'Terminated Device #{dev_idx}')} (<code>{html.escape(target_dev['model'])}</code>)\n\n"
                if ok
                else f"✕ {sc(f'Could not terminate Device #{dev_idx}')}: <code>{html.escape(msg)}</code>\n\n"
            )
            if ok2:
                txt, btns = _render_device_report_card(fresh, b"dev:menu", uid)
                await safe_edit(event, banner + txt, buttons=btns)
            else:
                await safe_edit(event, banner, buttons=[[Button.inline(sc("« Back"), b"dev:menu")]])
            return

        if sub == "all_ask":
            await safe_edit(
                event,
                f"{card_header('Terminate All Devices', _acc_title(entry))}\n"
                f"{quote(sc('Every other logged-in device will be logged out. Only this bot session stays connected.'))}",
                buttons=[
                    [
                        Button.inline(sc("✓ Confirm Terminate All"), f"dterm:all_do:{sid}".encode()),
                        Button.inline(sc("✕ Cancel"), back_cb),
                    ]
                ],
            )
            return

        if sub == "all_do":
            await event.answer(sc("Terminating all other devices..."))
            workspaces.record_op()
            ok, note = await engine.terminate_others(entry)
            ok2, fresh = await engine.get_devices_structured(entry)
            banner = f"✓ {sc_html(note)}\n\n" if ok else f"✕ {sc_html(note)}\n\n"
            if ok2:
                txt, btns = _render_device_report_card(fresh, b"dev:menu", uid)
                await safe_edit(event, banner + txt, buttons=btns)
            else:
                await safe_edit(event, banner, buttons=[[Button.inline(sc("« Back"), b"dev:menu")]])
            return

    # ── Single-Session Actions ───────────────────────────────────────────────
    if data.startswith("sact:"):
        parts = data.split(":")
        action = parts[1]
        sid = parts[2]
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
        entry = ws.get_by_short_id(sid)
        if not entry:
            await event.answer(sc("Session not found."), alert=True)
            return
        workspaces.record_op()
        back_cb = f"sess:view:{sid}:{page}".encode()

        if action == "devices":
            await event.answer(sc("Fetching devices..."))
            ok, ddata = await engine.get_devices_structured(entry)
            if not ok:
                await safe_edit(
                    event,
                    f"{card_header('Device Report', _acc_title(entry))}\n✕ {sc('Failed')}: <code>{html.escape(ddata.get('error', 'Error'))}</code>",
                    buttons=[[Button.inline(sc("« Back"), back_cb)]],
                )
                return
            txt, btns = _render_device_report_card(ddata, back_cb, uid)
            await safe_edit(event, txt, buttons=btns)
            return

        if action == "otp":
            ok, code_val, raw_msg, ts_str = await engine.fetch_otp_exact(entry)
            if code_val:
                await event.answer(f"OTP ({entry.display_id}): {code_val}", alert=True)
                esc_msg = html.escape(raw_msg).replace(code_val, f"<code>{code_val}</code>", 1)
                ts_part = f"  ({ts_str})" if ts_str else ""
                body = (
                    f"▸ <code>+{entry.phone.lstrip('+') if entry.phone else entry.display_id}</code>\n"
                    f"▸ {sc('Code')}: <code>{code_val}</code>{ts_part}\n\n"
                    f"<blockquote>{esc_msg[:1200]}</blockquote>"
                )
            else:
                await event.answer(sc("No recent login OTP found in 777000."), alert=True)
                body = (
                    f"▸ <code>+{entry.phone.lstrip('+') if entry.phone else entry.display_id}</code>\n"
                    f"<blockquote>{html.escape(raw_msg)[:1200]}</blockquote>"
                )
            await bot.send_message(
                chat_id,
                f"{card_header('Fetch OTP', _acc_title(entry))}\n{body}",
                parse_mode="html",
                buttons=[
                    [Button.inline(sc("Refresh OTP"), f"sact:otp:{sid}:{page}".encode())],
                    [Button.inline(sc("« Back"), back_cb)],
                ],
            )
            return

        if action == "verify":
            await event.answer(sc("Verifying live..."))
            await engine.verify_session(entry)
            ws.sync_entry(entry)
            text, buttons = session_detail_view(entry, page=page)
            await safe_edit(event, text, buttons=buttons)
            return

        if action == "spam":
            await event.answer(sc("Running Spam Scan..."))
            ok, bucket, raw = await engine.spam_scan_structured(entry)
            label = "Non-Spam" if bucket == "clean" else bucket.capitalize()
            msg = (
                f"{card_header('Spam Status Audit', _acc_title(entry))}\n"
                f"▸ <b>{sc(label)}</b>\n"
                f"<blockquote>{html.escape(raw)}</blockquote>"
            )
            await bot.send_message(chat_id, msg, parse_mode="html", buttons=[[Button.inline(sc("« Back"), back_cb)]])
            return

        if action == "mail":
            await event.answer(sc("Checking Mail & 2FA..."))
            ok, info = await engine.check_mail_structured(entry)
            if ok:
                mail_json = {
                    "2fa": "Enabled" if info["has_2fa"] else "Disabled",
                    "hint": info["hint"] or "None",
                    "login_mail": info["login_email"],
                    "recovery_mail": info["recovery_email"],
                }
                body = _json_block(mail_json)
            else:
                body = quote(f"✕ <code>{html.escape(info.get('error', 'Error'))}</code>")
            await bot.send_message(
                chat_id,
                f"{card_header('Mail & 2FA', _acc_title(entry))}\n{body}",
                parse_mode="html",
                buttons=[[Button.inline(sc("« Back"), back_cb)]],
            )
            return

        if action == "strings":
            await event.answer(sc("Extracting strings..."))
            t_str = codec.to_telethon_string(entry)
            p_str = codec.to_pyrogram_string(entry)
            msg = (
                f"{card_header('Session Strings', _acc_title(entry))}\n\n"
                f"<b>{sc('Telethon String')}:</b>\n<code>{t_str}</code>\n\n"
                f"<b>{sc('Pyrogram String')}:</b>\n<code>{p_str}</code>"
            )
            await bot.send_message(chat_id, msg, parse_mode="html", buttons=[[Button.inline(sc("« Back"), back_cb)]])
            return

        if action == "json":
            await event.answer(sc("Building JSON block..."))
            payload = _entry_json_payload(entry, extra={"key_id": _short_fp(entry)})
            msg = (
                f"{card_header('Session JSON', _acc_title(entry))}\n"
                f"<blockquote>{sc('Tap the JSON block below to copy structured session metadata.')}</blockquote>\n"
                f"{_json_block(payload)}"
            )
            await bot.send_message(chat_id, msg, parse_mode="html", buttons=[[Button.inline(sc("« Back"), back_cb)]])
            return

        if action == "export":
            await event.answer(sc("Preparing .session files..."))
            stem = (entry.phone or str(entry.user_id) or sid).lstrip("+")
            t_buf = io.BytesIO(codec.to_telethon_sqlite_bytes(entry))
            t_buf.name = f"{stem}_telethon.session"
            await bot.send_file(chat_id, t_buf, caption=f"◈ <b>{sc('Telethon .session')}</b> — <code>{html.escape(entry.display_id)}</code>", parse_mode="html")
            p_buf = io.BytesIO(codec.to_pyrogram_sqlite_bytes(entry))
            p_buf.name = f"{stem}_pyrogram.session"
            await bot.send_file(chat_id, p_buf, caption=f"◈ <b>{sc('Pyrogram .session')}</b> — <code>{html.escape(entry.display_id)}</code>", parse_mode="html")
            return

    # ── Single-Session Self-Delete ───────────────────────────────────────────
    if data.startswith("sdel:"):
        parts = data.split(":")
        mode = parts[1]
        sid = parts[2]
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
        entry = ws.get_by_short_id(sid)
        if not entry:
            await event.answer(sc("Session already deleted."), alert=True)
            text, buttons = sessions_list_view(ws, page=1)
            await safe_edit(event, text, buttons=buttons)
            return

        if mode == "db":
            await safe_edit(
                event,
                f"{card_header('Delete from Bot', _acc_title(entry))}\n"
                f"{quote(sc('Removes this session from bot DB only. Your Telegram account stays logged in.'))}",
                buttons=[
                    [
                        Button.inline(sc("✓ Confirm Delete"), f"sdel:ok_db:{sid}:{page}".encode()),
                        Button.inline(sc("✕ Cancel"), f"sess:view:{sid}:{page}".encode()),
                    ]
                ],
            )
            return

        if mode == "logout":
            await safe_edit(
                event,
                f"{card_header('Log Out & Delete', _acc_title(entry))}\n"
                f"{quote(sc('Permanently logs out this session on Telegram and removes it from bot DB. Irreversible.'))}",
                buttons=[
                    [
                        Button.inline(sc("✓ Confirm Log Out"), f"sdel:ok_logout:{sid}:{page}".encode()),
                        Button.inline(sc("✕ Cancel"), f"sess:view:{sid}:{page}".encode()),
                    ]
                ],
            )
            return

        if mode == "ok_db":
            ws.remove_entry(entry.fingerprint)
            workspaces.record_op()
            await event.answer(sc("Session deleted from bot DB."))
            text, buttons = sessions_list_view(ws, page=page)
            await safe_edit(event, f"✓ {sc('Deleted')} <code>{html.escape(entry.display_id)}</code> {sc('from bot DB.')}\n\n" + text, buttons=buttons)
            return

        if mode == "ok_logout":
            await event.answer(sc("Logging out on Telegram..."))
            ok, note = await engine.terminate_current_session(entry)
            ws.remove_entry(entry.fingerprint)
            workspaces.record_op()
            text, buttons = sessions_list_view(ws, page=page)
            status_line = (
                f"✓ {sc('Logged out & deleted')} <code>{html.escape(entry.display_id)}</code>."
                if ok
                else f"• {sc('Deleted from DB')} (<code>{html.escape(entry.display_id)}</code>) — {sc_html(note)}"
            )
            await safe_edit(event, status_line + "\n\n" + text, buttons=buttons)
            return

    # ── Merge Mode ───────────────────────────────────────────────────────────
    if data == "mode:merge":
        await cleanup_login_flow(ws)
        ws.mode = "merge"
        ws.pending_action = None
        ws.save_meta()
        await safe_edit(event, merge_text(ws), buttons=merge_buttons(ws))
        return

    if data == "merge:clear":
        ws.clear()
        ws.mode = "merge"
        ws.save_meta()
        await event.answer(sc("Basket cleared"))
        await safe_edit(event, merge_text(ws), buttons=merge_buttons(ws))
        return

    if data.startswith("merge:zip:"):
        fmt = data.split(":")[-1]
        active = ws.active_entries()
        if not active:
            await event.answer(sc("No active sessions to merge"), alert=True)
            return
        await event.answer(sc("Building merged ZIP..."))
        zip_bytes = codec.build_export_zip(active, fmt=fmt)
        buf = io.BytesIO(zip_bytes)
        buf.name = f"nyx_merged_{fmt}_{len(active)}.zip"
        await bot.send_file(chat_id, buf, caption=f"◈ <b>{sc(f'Merged {fmt.capitalize()} ZIP')}</b> ({len(active)} {sc('account(s)')})", parse_mode="html")
        return

    if data == "hub:open":
        await cleanup_login_flow(ws)
        ws.mode = "idle"
        ws.pending_action = None
        ws.save_meta()
        if not ws.entries:
            await event.answer(sc("No sessions loaded yet"), alert=True)
            return
        await safe_edit(event, hub_text(ws), buttons=hub_buttons())
        return

    if data == "login:string":
        ws.mode = "idle"
        ws.pending_action = None
        ws.save_meta()
        await safe_edit(
            event,
            f"{card_header('Session Manager')}\n"
            f"{sc('Send one of the following to manage an account:')}\n\n"
            f"  • {sc('A Telethon string session')}\n"
            f"  • {sc('A Pyrogram string session')}\n"
            f"  • {sc('A hex auth key (512 hex characters)')}\n"
            f"  • <code>dc_id:hex_key</code>  ({sc('e.g.')} <code>2:aabbcc...</code>)\n\n"
            f"{quote(sc('You will get the full operations menu — spam check, OTP, profiles, 2FA, and more.'))}\n\n"
            f"{sc('Send /cancel to abort.')}",
            buttons=[[Button.inline(sc("Abort"), b"nav:home")]],
        )
        return

    if data == "gen:menu":
        await cleanup_login_flow(ws)
        _PACK_CREATOR.pop(uid, None)
        await safe_edit(
            event,
            f"{card_header('Session Generator', 'Phone · OTP · 2FA')}\n"
            f"{quote(kv_tree([('Telethon', sc('String + .session')), ('Pyrogram', sc('String + .session'))]))}",
            buttons=[
                [
                    Button.inline(sc("Telethon"), b"gen:telethon"),
                    Button.inline(sc("Pyrogram"), b"gen:pyrogram"),
                ],
                [Button.inline(sc("« Back"), b"nav:home")],
            ],
        )
        return

    if data.startswith("gen:"):
        fmt = data.split(":")[1]
        await cleanup_login_flow(ws)
        _PACK_CREATOR.pop(uid, None)
        ws.mode = "login_flow"
        ws.login_flow = LoginFlowState(target_format=fmt, step="phone")
        await safe_edit(
            event,
            f"{card_header(f'Generate {fmt.capitalize()} Session')}\n"
            f"{sc('Send the phone number with country code (e.g.')} <code>+919876543210</code>{sc(').')}\n"
            f"<i>{sc('Send /cancel anytime to abort.')}</i>",
            buttons=[[Button.inline(sc("Abort"), b"nav:home")]],
        )
        return

    active = ws.active_entries()
    if (
        data.startswith(("dev:", "otp:", "act:", "prompt:", "confirm:", "do:", "export:"))
        and not active
        and data not in ("act:verify", "act:cleandead", "confirm:clear_ram", "do:clear_ram")
    ):
        await event.answer(sc("No active accounts loaded!"), alert=True)
        return

    # ── Device Operations Submenu (Show / Revoke / Sort by Devices) ──────────
    if data == "dev:menu":
        await safe_edit(
            event,
            f"{card_header('Device Operations', f'Pack ({len(active)} account(s))')}\n"
            f"{sc('Choose what to do across every account in this batch:')}",
            buttons=[
                [
                    Button.inline(sc("Show Devices"), b"dev:show"),
                    Button.inline(sc("Revoke Devices"), b"confirm:termothers"),
                ],
                [
                    Button.inline(sc("Sort by Devices"), b"dev:sort"),
                    Button.inline(sc("« Back"), b"hub:open"),
                ],
            ],
        )
        return

    if data == "dev:show":
        await event.answer(sc("Fetching devices..."))
        workspaces.record_op()
        pmsg, t0 = await _spawn_progress(chat_id, "Fetching Devices", len(active))
        results = await engine.run_bulk(active, engine.get_devices_structured)
        elapsed = time.time() - t0
        try:
            await pmsg.edit(
                f"{card_header(f'Device Report — {len(results)}/{len(active)}')}\n"
                f"{progress_bar(len(active), len(active), elapsed)}\n"
                f"<i>{sc('Detailed per-account device cards with per-device terminate buttons posted below.')}</i>",
                parse_mode="html",
                buttons=[[Button.inline(sc("« Back"), b"dev:menu")]],
            )
        except Exception:
            pass
        for ok, ddata in results:
            if ok:
                txt, btns = _render_device_report_card(ddata, b"dev:menu", uid)
                await bot.send_message(chat_id, txt, parse_mode="html", buttons=btns)
            else:
                e_obj = ddata["entry"]
                await bot.send_message(
                    chat_id,
                    f"{card_header('Device Report', _acc_title(e_obj))}\n✕ {sc('Error')}: <code>{html.escape(ddata.get('error', 'Failed'))}</code>",
                    parse_mode="html",
                    buttons=[[Button.inline(sc("« Back"), b"dev:menu")]],
                )
        return

    if data == "dev:sort":
        await event.answer(sc("Sorting by device count..."))
        workspaces.record_op()
        pmsg, t0 = await _spawn_progress(chat_id, "Sorting by Devices", len(active))
        results = await engine.run_bulk(active, engine.get_devices_structured)
        ranked = sorted(
            [(len(d.get("others") or []) + (1 if d.get("current") else 0), d["entry"]) for ok, d in results if ok],
            key=lambda x: x[0],
            reverse=True,
        )
        lines = [f"<b>{cnt}</b> · <code>{html.escape(_acc_title(e))}</code>" for cnt, e in ranked]
        await send_long_report(
            chat_id,
            f"Sort by Devices — {len(active)} account(s)",
            lines,
            back_cb=b"dev:menu",
            back_label="« Back",
            edit_msg=pmsg,
        )
        return

    # ── Interactive Account-by-Account Fetch OTP (Fetch / Skip / Cancel) ─────
    if data == "otp:start":
        _OTP_WALKER[uid] = {"fps": [e.fingerprint for e in active], "idx": 0}
        e0 = active[0]
        phone_disp = f"+{e0.phone.lstrip('+')}" if e0.phone else e0.display_id
        await safe_edit(
            event,
            f"{card_header(f'Account 1/{len(active)}')}\n"
            f"▸ {sc('Number')}: <code>{html.escape(phone_disp)}</code>\n\n"
            f"<i>{sc('Tap Fetch OTP to read the latest login code.')}</i>",
            buttons=[
                [Button.inline(sc("Fetch OTP"), b"otp:fetch")],
                [Button.inline(sc("Skip"), b"otp:skip")],
                [Button.inline(sc("Cancel"), b"hub:open")],
            ],
        )
        return

    if data == "otp:skip":
        st = _OTP_WALKER.get(uid)
        if not st or not st["fps"]:
            await safe_edit(event, hub_text(ws), buttons=hub_buttons())
            return
        st["idx"] = (st["idx"] + 1) % len(st["fps"])
        ent = ws.get_entry(st["fps"][st["idx"]])
        if not ent:
            await safe_edit(event, hub_text(ws), buttons=hub_buttons())
            return
        phone_disp = f"+{ent.phone.lstrip('+')}" if ent.phone else ent.display_id
        await safe_edit(
            event,
            f"{card_header('Account ' + str(st['idx'] + 1) + '/' + str(len(st['fps'])))}\n"
            f"▸ {sc('Number')}: <code>{html.escape(phone_disp)}</code>\n\n"
            f"<i>{sc('Tap Fetch OTP to read the latest login code.')}</i>",
            buttons=[
                [Button.inline(sc("Fetch OTP"), b"otp:fetch")],
                [Button.inline(sc("Skip"), b"otp:skip")],
                [Button.inline(sc("Cancel"), b"hub:open")],
            ],
        )
        return

    if data == "otp:fetch":
        st = _OTP_WALKER.get(uid)
        ent = ws.get_entry(st["fps"][st["idx"]]) if (st and st["fps"]) else (active[0] if active else None)
        if not ent:
            await event.answer(sc("No account selected."), alert=True)
            return
        workspaces.record_op()
        ok, code_val, raw_msg, ts_str = await engine.fetch_otp_exact(ent)
        phone_disp = f"+{ent.phone.lstrip('+')}" if ent.phone else ent.display_id
        if code_val:
            await event.answer(f"OTP: {code_val}", alert=True)
            esc_msg = html.escape(raw_msg).replace(code_val, f"<code>{code_val}</code>", 1)
            ts_part = f"  ({ts_str})" if ts_str else ""
            body = (
                f"▸ <code>{html.escape(phone_disp)}</code>\n"
                f"▸ {sc('Code')}: <code>{code_val}</code>{ts_part}\n\n"
                f"<blockquote>{esc_msg[:1200]}</blockquote>"
            )
        else:
            await event.answer(sc("No recent login OTP found in 777000."), alert=True)
            body = (
                f"▸ <code>{html.escape(phone_disp)}</code>\n"
                f"<blockquote>{html.escape(raw_msg)[:1200]}</blockquote>"
            )
        await bot.send_message(
            chat_id,
            f"{card_header('Fetch OTP')}\n{body}",
            parse_mode="html",
            buttons=[
                [
                    Button.inline(sc("Refresh OTP"), b"otp:fetch"),
                    Button.inline(sc("Next Account"), b"otp:skip"),
                ],
                [Button.inline(sc("« Back"), b"hub:open")],
            ],
        )
        return

    # ── Bulk Action Hub Operations ───────────────────────────────────────────
    if data == "act:verify":
        all_e = ws.all_entries()
        if not all_e:
            await event.answer(sc("No accounts loaded"), alert=True)
            return
        await event.answer(sc("Verifying..."))
        workspaces.record_op()
        pmsg, _ = await _spawn_progress(chat_id, "Verify", len(all_e))
        checked = await engine.verify_many(all_e)
        ws.sync_all()
        lines = []
        for idx, e in enumerate(checked, 1):
            mark = "✓" if e.status == "active" else ("✕" if e.status == "dead" else "•")
            lines.append(f"<b>{idx}.</b> <code>{html.escape(_acc_title(e))}</code>\n  {mark} {sc(e.status_detail)}")
        await send_long_report(chat_id, f"Verify — Batch Result ({len(checked)}/{len(all_e)})", lines, edit_msg=pmsg)
        return

    if data == "act:spam":
        await event.answer(sc("Running Spam Audit..."))
        workspaces.record_op()
        pmsg, _ = await _spawn_progress(chat_id, "Spam Audit", len(active))
        results = await engine.run_bulk(active, engine.spam_scan_structured)
        clean_n = sum(1 for _, b, _ in results if b == "clean")
        lim_n = sum(1 for _, b, _ in results if b in ("limited", "frozen"))
        oth_n = len(results) - clean_n - lim_n
        summary_line = f"{sc('Total')}: <b>{len(results)}</b> · ✓ <b>{clean_n}</b> · ✕ <b>{lim_n}</b> · • <b>{oth_n}</b>"
        lines = [summary_line, THIN_LINE]
        for idx, (e, (_, bucket, raw)) in enumerate(zip(active, results), 1):
            tag = "Non-Spam" if bucket == "clean" else bucket.capitalize()
            lines.append(f"<b>{idx}.</b> <code>{html.escape(_acc_title(e))}</code> — <b>{sc(tag)}</b>\n<blockquote>{html.escape(raw)}</blockquote>")
        await send_long_report(chat_id, "Spam Status Audit", lines, edit_msg=pmsg)
        return

    if data == "act:age":
        await event.answer(sc("Calculating account age..."))
        workspaces.record_op()
        lines = [
            f"<b>{idx}.</b> <code>{html.escape(_acc_title(e))}</code>\n  ▸ <code>{html.escape(engine.estimate_account_age(e.user_id))}</code>"
            for idx, e in enumerate(active, 1)
        ]
        await send_long_report(chat_id, "Account Age — Batch Result", lines)
        return

    if data == "act:mail":
        await event.answer(sc("Checking Mail..."))
        workspaces.record_op()
        pmsg, _ = await _spawn_progress(chat_id, "Mail", len(active))
        results = await engine.run_bulk(active, engine.check_mail_structured)
        lines = []
        for idx, (e, (ok, info)) in enumerate(zip(active, results), 1):
            if ok:
                mail_val = info["login_email"] if info["login_email"] != "None" else info["recovery_email"]
                lines.append(f"<b>{idx}.</b> <code>{html.escape(_acc_title(e))}</code>\n  ▸ <code>{html.escape(mail_val)}</code>")
            else:
                lines.append(f"<b>{idx}.</b> <code>{html.escape(_acc_title(e))}</code>\n  ✕ <code>{html.escape(info.get('error', 'Error'))}</code>")
        await send_long_report(chat_id, "Mail — Batch Result", lines, edit_msg=pmsg)
        return

    if data == "act:fullscan":
        await event.answer(sc("Running Full System Scan..."))
        workspaces.record_op()
        pmsg, _ = await _spawn_progress(chat_id, "Full System Scan", len(active))
        # Gather spam + mail in parallel per account
        spam_res = await engine.run_bulk(active, engine.spam_scan_structured)
        mail_res = await engine.run_bulk(active, engine.check_mail_structured)
        ws.sync_all()
        lines = []
        for idx, (e, (_, sp_b, _), (m_ok, m_info)) in enumerate(zip(active, spam_res, mail_res), 1):
            sp_lbl = "Clean" if sp_b == "clean" else sp_b.capitalize()
            twofa_lbl = (
                f"Enabled · hint {m_info['hint']}" if (m_ok and m_info.get("has_2fa") and m_info.get("hint"))
                else ("Enabled" if (m_ok and m_info.get("has_2fa")) else "Disabled")
            )
            login_mail = m_info.get("login_email", "None") if m_ok else "—"
            tree = kv_tree(
                [
                    ("Session", status_badge(e.status)),
                    ("Username", f"<code>@{e.username}</code>" if e.username else "—"),
                    ("User ID", f"<code>{e.user_id or '—'}</code>"),
                    ("DC", f"<code>{_dc_label(e.dc_id)}</code>"),
                    ("Spam", f"<b>{sc(sp_lbl)}</b>"),
                    ("2FA", f"<code>{html.escape(twofa_lbl)}</code>"),
                    ("Login Mail", f"<code>{html.escape(login_mail)}</code>"),
                    ("Age (est)", f"<code>{html.escape(engine.estimate_account_age(e.user_id))}</code>"),
                ],
                indent=" ",
            )
            lines.append(f"<b>{idx}.</b> <code>{html.escape(_acc_title(e))}</code>\n{tree}")
        await send_long_report(chat_id, f"Full System Scan — Results ({len(active)})", lines, edit_msg=pmsg)
        return

    if data == "act:dcinfo":
        await event.answer(sc("Scanning DC Info..."))
        workspaces.record_op()
        pmsg, _ = await _spawn_progress(chat_id, "DC Info", len(active))
        results = await engine.run_bulk(active, engine.get_dc_info_live)
        lines = []
        spread: Dict[int, int] = {}
        ok_n = 0
        for idx, (e, (ok, info)) in enumerate(zip(active, results), 1):
            if ok:
                ok_n += 1
            spread[info["home_dc"]] = spread.get(info["home_dc"], 0) + 1
            tree = kv_tree(
                [
                    ("Home DC", f"<code>{html.escape(info['home_region'])}</code>"),
                    ("Endpoint", f"<code>{html.escape(info['endpoint'])}</code>"),
                    ("Nearest DC", f"<code>{html.escape(info['nearest_region'])}</code>"),
                    ("Routing", f"<code>{html.escape(info['routing'])}</code>"),
                    ("Premium", sc("Yes") if info["premium"] else sc("No")),
                ],
                indent=" ",
            )
            lines.append(f"<b>{idx}.</b> <code>{html.escape(_acc_title(e))}</code>\n{tree}")
        dc_summary = {
            "resolved": ok_n,
            "errors": len(active) - ok_n,
            "spread": {f"DC{k}": v for k, v in sorted(spread.items())},
        }
        lines.append(f"\n{_json_block(dc_summary)}")
        await send_long_report(chat_id, f"DC Info ({len(active)})", lines, edit_msg=pmsg)
        return

    if data == "act:cleandead":
        removed = ws.remove_dead()
        await event.answer(sc(f"Removed {removed} dead session(s)."), alert=True)
        if ws.entries:
            await safe_edit(event, hub_text(ws), buttons=hub_buttons())
        else:
            await safe_edit(event, home_text(ws), buttons=home_buttons(ws))
        return

    if data == "act:markread":
        await event.answer(sc("Marking all chats read..."))
        workspaces.record_op()
        pmsg, _ = await _spawn_progress(chat_id, "Mark All Read", len(active))
        results = await engine.run_bulk(active, engine.mark_all_read)
        await send_long_report(chat_id, "Mark All Read", [r[1] for r in results], edit_msg=pmsg)
        return

    if data == "act:2fa_menu":
        await safe_edit(
            event,
            f"{card_header(f'2FA — Batch ({len(active)} account(s))')}\n"
            f"{sc('Actions apply to every account in this batch:')}",
            buttons=[
                [Button.inline(sc("Check 2FA"), b"act:2fa_check")],
                [
                    Button.inline(sc("Enable 2FA"), b"prompt:2fa_set"),
                    Button.inline(sc("Change 2FA"), b"prompt:2fa_set"),
                ],
                [Button.inline(sc("Disable 2FA"), b"prompt:2fa_remove")],
                [Button.inline(sc("« Back"), b"hub:open")],
            ],
        )
        return

    if data == "act:2fa_check":
        await event.answer(sc("Checking 2FA status..."))
        workspaces.record_op()
        pmsg, _ = await _spawn_progress(chat_id, "2FA Status", len(active))
        results = await engine.run_bulk(active, engine.check_mail_structured)
        lines = []
        for idx, (e, (ok, info)) in enumerate(zip(active, results), 1):
            if ok:
                st_txt = f"✓ {sc('Enabled')}" + (f" ({html.escape(info['hint'])})" if info["hint"] else "") if info["has_2fa"] else f"✕ {sc('Disabled')}"
            else:
                st_txt = f"✕ <code>{html.escape(info.get('error', 'Error'))}</code>"
            lines.append(f"<b>{idx}.</b> <code>{html.escape(_acc_title(e))}</code>\n  {st_txt}")
        await send_long_report(chat_id, "2FA Status — Batch Result", lines, back_cb=b"act:2fa_menu", edit_msg=pmsg)
        return

    if data.startswith("confirm:"):
        target = data.split(":")[1]
        labels = {
            "clean": "Leave all groups and channels on all active account(s)?",
            "delphotos": "Delete all profile photos on all active account(s)?",
            "freshreset": "Run Fresh Reset (delete photos, clear bio, mark read, terminate other sessions)?",
            "termothers": "Every foreign session on all active accounts will be terminated. Only this bot's connection stays.",
            "logout": "Permanently LOG OUT all loaded session keys from Telegram AND wipe bot DB?",
            "privacy": "Set Phone Number & Last Seen to Nobody on all active account(s)?",
            "clear_ram": "Delete ALL saved sessions from this bot database? (Accounts remain logged in on Telegram.)",
        }
        msg = labels.get(target, "Confirm this action?")
        count_target = len(ws.entries) if target == "clear_ram" else len(active)
        target_str = f"<b>{count_target}</b> {sc('account(s)')}"
        await safe_edit(
            event,
            f"{card_header('Confirm Action')}\n"
            f"▸ {sc('Target')}: {target_str}\n\n"
            f"{quote(sc(msg))}",

            buttons=[
                [
                    Button.inline(sc("✓ Confirm"), f"do:{target}".encode()),
                    Button.inline(sc("✕ Cancel"), b"hub:open" if ws.entries else b"nav:home"),
                ]
            ],
        )
        return

    if data.startswith("do:"):
        target = data.split(":")[1]
        workspaces.record_op()
        if target == "clear_ram":
            ws.clear()
            await safe_edit(
                event,
                f"{card_header('Workspace Wiped')}\n"
                f"✓ {sc('All saved sessions have been deleted from your bot database.')}",
                buttons=[[Button.inline(sc("« Back to Menu"), b"nav:home")]],
            )
            return
        await event.answer(sc("Executing..."))
        mapping = {
            "clean": ("Clean Accounts", engine.clean_accounts),
            "delphotos": ("Delete Photos", engine.delete_profile_photos),
            "freshreset": ("Fresh Reset", engine.fresh_reset),
            "termothers": ("Revoke Other Devices", engine.terminate_others),
            "logout": ("Log Out Sessions", engine.terminate_current_session),
            "privacy": ("Privacy Lock", engine.apply_privacy_lock),
        }
        title, fn = mapping[target]
        pmsg, _ = await _spawn_progress(chat_id, title, len(active))
        results = await engine.run_bulk(active, fn)
        if target == "logout":
            ws.clear()
            await send_long_report(chat_id, title, [r[1] for r in results], back_cb=b"nav:home", back_label="« Back to Menu", edit_msg=pmsg)
        else:
            ws.sync_all()
            await send_long_report(chat_id, title, [r[1] for r in results], edit_msg=pmsg)
        return

    if data.startswith("prompt:"):
        action = data.split(":")[1]
        ws.mode = "awaiting_input"
        ws.pending_action = action
        prompts = {
            "name": f"{sc('Send the new name in format:')} <code>FirstName | LastName</code> ({sc('or just FirstName')})",
            "bio": f"{sc('Send the new bio text (max 70 chars). Send')} <code>clear</code> {sc('to empty bio.')}",
            "username": f"{sc('Send the new username (without @). Send')} <code>clear</code> {sc('to remove username.')}",
            "photo": f"{sc('Send the photo you want to set as profile picture.')}",
            "2fa_set": (
                f"{sc('Send 2FA details in one line:')}\n"
                f"  ┣ <code>new_password</code> ({sc('if no 2FA currently set')})\n"
                f"  ┗ <code>current_password | new_password | hint</code>"
            ),
            "2fa_remove": f"{sc('Send the current 2FA password to remove 2FA.')}",
        }
        await safe_edit(
            event,
            f"{card_header('Input Required')}\n{quote(prompts[action])}\n<i>{sc('Send /cancel to abort.')}</i>",
            buttons=[[Button.inline(sc("Cancel"), b"hub:open")]],
        )
        return

    if data.startswith("export:"):
        kind = data.split(":")[1]
        await event.answer(sc("Generating export..."))
        workspaces.record_op()

        if kind in ("telethon", "pyrogram"):
            zip_bytes = codec.build_export_zip(active, fmt=kind)
            buf = io.BytesIO(zip_bytes)
            buf.name = f"{config.BOT_SLUG}_{kind}_{len(active)}.zip"
            await bot.send_file(
                chat_id,
                buf,
                caption=f"◈ <b>{sc(f'Converted to {kind.capitalize()}')}</b> ({len(active)} {sc('account(s)')})\n<i>{sc('Includes .session files, strings.txt, and accounts.json')}</i>",
                parse_mode="html",
            )
            return

        if kind == "keys":
            fmt = "pyrogram" if ws.dominant_format().lower() == "pyrogram" else "telethon"
            zip_bytes = codec.build_export_zip(active, fmt=fmt)
            buf = io.BytesIO(zip_bytes)
            buf.name = f"{config.BOT_SLUG}_keys_{len(active)}.zip"
            await bot.send_file(chat_id, buf, caption=f"◈ <b>{sc('Keys Pack')}</b> ({len(active)} {sc('account(s)')})", parse_mode="html")
            return

        if kind == "strings":
            await safe_edit(
                event,
                f"{card_header('Get Session Strings', f'{len(active)} active account(s)')}\n"
                f"<blockquote>▸ {sc('Choose which string format to extract:')}</blockquote>",
                buttons=[
                    [
                        Button.inline(sc("Pyrogram Strings"), b"export:str_pyrogram"),
                        Button.inline(sc("Telethon Strings"), b"export:str_telethon"),
                    ],
                    [Button.inline(sc("« Back"), b"hub:open")],
                ],
            )
            return

        if kind in ("str_pyrogram", "str_telethon", "str_both"):
            lines = []
            for e in active[:12]:
                if kind in ("str_pyrogram", "str_both"):
                    lines.append(f"<b><code>{html.escape(_acc_title(e))}</code></b> ({sc('Pyrogram')}):\n<code>{codec.to_pyrogram_string(e)}</code>")
                if kind in ("str_telethon", "str_both"):
                    lines.append(f"<b><code>{html.escape(_acc_title(e))}</code></b> ({sc('Telethon')}):\n<code>{codec.to_telethon_string(e)}</code>")
            if len(active) > 12:
                lines.append(f"<i>+{len(active) - 12} {sc('more — use To Pyrogram / To Telethon for full ZIP.')}</i>")
            lbl = kind.replace("str_", "").capitalize()
            await send_long_report(chat_id, f"Session Strings ({lbl})", lines)
            return

        if kind == "hex":
            zip_bytes = codec.build_hex_export_zip(active)
            buf = io.BytesIO(zip_bytes)
            buf.name = f"{config.BOT_SLUG}_hex_{len(active)}.zip"
            await bot.send_file(chat_id, buf, caption=f"◈ <b>{sc('Hex & JSON Export')}</b> ({len(active)} {sc('account(s)')})", parse_mode="html")
            return


# ---------------------------------------------------------------------------
# Message Handler
# ---------------------------------------------------------------------------

@bot.on(events.NewMessage(func=lambda e: e.is_private and not (e.raw_text or "").startswith("/")))
async def on_message(event):
    if not _check_access(event):
        return
    try:
        await _dispatch_message(event)
    except Exception as exc:
        logger.exception("Message handler error: %s", exc)
        await event.respond(f"✕ {sc('Something went wrong. Please try again.')}", parse_mode="html")


async def _dispatch_message(event):
    uid = event.sender_id
    ws = workspaces.get(uid)
    chat_id = event.chat_id
    text = (event.raw_text or "").strip()

    if ws.mode == "login_flow" and ws.login_flow:
        await handle_phone_login(event, ws, text)
        return

    if ws.mode == "awaiting_input" and ws.pending_action:
        await handle_pending_input(event, ws, text)
        return

    if event.document:
        size_mb = (event.document.size or 0) / (1024 * 1024)
        if size_mb > config.MAX_UPLOAD_MB:
            await event.respond(f"✕ {sc(f'File too large. Max allowed size is {config.MAX_UPLOAD_MB} MB.')}", parse_mode="html")
            return
        filename = event.file.name or "upload.bin"
        raw_bytes = await event.download_media(bytes)
        if not raw_bytes:
            await event.respond(f"✕ {sc('Failed to download file.')}", parse_mode="html")
            return
        entries = codec.parse_file_bytes(filename, raw_bytes)
        await ingest_entries(chat_id, ws, entries)
        return

    if text:
        entries = codec.parse_text_block(text, label="paste")
        if entries:
            await ingest_entries(chat_id, ws, entries)
            return

    if ws.mode == "merge":
        await event.respond(f"✕ {sc('Not a valid session file, string, or Hex key.')}", parse_mode="html")


async def handle_pending_input(event, ws: UserWorkspace, text: str):
    action = ws.pending_action
    chat_id = event.chat_id

    # Owner-only Admin Panel input flows (do not require loaded user sessions)
    if action and action.startswith("adm:"):
        if not _is_owner(ws.user_id):
            ws.mode = "idle"
            ws.pending_action = None
            return
        ws.mode = "idle"
        ws.pending_action = None

        if action == "adm:broadcast":
            user_ids = workspaces.db.get_all_user_ids()
            pmsg, t0 = await _spawn_progress(chat_id, "Broadcasting", len(user_ids))
            sent_n = 0
            blocked_n = 0
            failed_n = 0
            for target_uid in user_ids:
                try:
                    if event.photo or event.document:
                        await bot.send_file(target_uid, event.media, caption=event.text or "", parse_mode="html")
                    else:
                        await bot.send_message(target_uid, text, parse_mode="html")
                    sent_n += 1
                except (errors.UserIsBlockedError, errors.InputUserDeactivatedError):
                    blocked_n += 1
                except Exception:
                    failed_n += 1
                await asyncio.sleep(0.05)
            rep = {
                "total_users": len(user_ids),
                "sent": sent_n,
                "blocked": blocked_n,
                "failed": failed_n,
                "elapsed": f"{time.time() - t0:.1f}s",
            }
            await _edit_or_send(
                chat_id,
                pmsg.id,
                f"{card_header('Broadcast Complete')}\n{_json_block(rep)}",
                buttons=[[Button.inline(sc("« Admin Panel"), b"adm:panel")]],
            )
            return

        # Parse numeric User IDs for whitelist / ban operations
        ids = [int(x) for x in re.findall(r"\b\d{5,15}\b", text)]
        if not ids:
            await event.respond(
                f"{card_header('Invalid User ID')}\n{quote('✕ ' + sc('No valid numeric Telegram User ID found.'))}",
                parse_mode="html",
                buttons=[[Button.inline(sc("« Access Control"), b"adm:access")]],
            )
            return
        if action in ("adm:wl_add", "adm:wl_del"):
            cur = _get_id_set("allowed_users")
            if action == "adm:wl_add":
                cur.update(ids)
            else:
                cur.difference_update(ids)
            _save_id_set("allowed_users", cur)
        elif action in ("adm:ban_add", "adm:ban_del"):
            cur = _get_id_set("banned_users")
            if action == "adm:ban_add":
                cur.update(i for i in ids if not _is_owner(i))
            else:
                cur.difference_update(ids)
            _save_id_set("banned_users", cur)
        elif action == "adm:db_wipe_user":
            for target_uid in ids:
                workspaces.reset_user(target_uid)
            dtxt, dbtns = admin_db_view()
            await event.respond(
                f"✓ {sc(f'Cleared vault for {len(ids)} user ID(s).')}\n\n" + dtxt,
                parse_mode="html",
                buttons=dbtns,
            )
            return
        atxt, abtns = admin_access_view()
        await event.respond(atxt, parse_mode="html", buttons=abtns)
        return

    if action in ('2fa_set', '2fa_remove', 'name', 'bio', 'username'):
        await _safe_del(event)
    active = ws.active_entries()

    if not active:
        ws.mode = "idle"
        ws.pending_action = None
        ws.save_meta()
        await event.respond(f"✕ {sc('No active accounts in workspace.')}", parse_mode="html")
        return

    if action == "photo":
        if not (event.photo or (event.document and (event.document.mime_type or "").startswith("image/"))):
            await event.respond(f"✕ {sc('Please send an image/photo, or /cancel.')}", parse_mode="html")
            return
        photo_bytes = await event.download_media(bytes)
        ws.mode = "idle"
        ws.pending_action = None
        ws.save_meta()
        workspaces.record_op()
        pmsg, _ = await _spawn_progress(chat_id, "Profile Photo", len(active))
        results = await engine.run_bulk(active, engine.set_profile_photo, photo_bytes)
        await send_long_report(chat_id, "Profile Photo", [r[1] for r in results], edit_msg=pmsg)
        return

    if not text:
        await event.respond(f"✕ {sc('Please send text input, or /cancel.')}", parse_mode="html")
        return

    ws.mode = "idle"
    ws.pending_action = None
    ws.save_meta()
    workspaces.record_op()

    if action == "name":
        first, last = [p.strip() for p in text.split("|", 1)] if "|" in text else (text.strip(), "")
        pmsg, _ = await _spawn_progress(chat_id, "Set Name", len(active))
        results = await engine.run_bulk(active, engine.set_name, first, last)
        ws.sync_all()
        await send_long_report(chat_id, "Set Name", [r[1] for r in results], edit_msg=pmsg)
        return

    if action == "bio":
        bio_val = "" if text.lower() == "clear" else text
        pmsg, _ = await _spawn_progress(chat_id, "Set Bio", len(active))
        results = await engine.run_bulk(active, engine.set_bio, bio_val)
        await send_long_report(chat_id, "Set Bio", [r[1] for r in results], edit_msg=pmsg)
        return

    if action == "username":
        uname = "" if text.lower() == "clear" else text
        pmsg, _ = await _spawn_progress(chat_id, "Set Username", len(active))
        results = await engine.run_bulk(active, engine.set_username, uname)
        ws.sync_all()
        await send_long_report(chat_id, "Set Username", [r[1] for r in results], edit_msg=pmsg)
        return

    if action == "2fa_set":
        parts = [p.strip() for p in text.split("|")]
        if len(parts) == 1:
            cur_pwd, new_pwd, hint = None, parts[0], ""
        elif len(parts) == 2:
            cur_pwd, new_pwd, hint = parts[0] or None, parts[1], ""
        else:
            cur_pwd, new_pwd, hint = parts[0] or None, parts[1], parts[2]
        pmsg, _ = await _spawn_progress(chat_id, "2FA Update", len(active))
        results = await engine.run_bulk(active, engine.manage_2fa, "set", cur_pwd, new_pwd, hint)
        await send_long_report(chat_id, "2FA Update", [r[1] for r in results], edit_msg=pmsg)
        return

    if action == "2fa_remove":
        pmsg, _ = await _spawn_progress(chat_id, "2FA Remove", len(active))
        results = await engine.run_bulk(active, engine.manage_2fa, "remove", text, None, "")
        await send_long_report(chat_id, "2FA Remove", [r[1] for r in results], edit_msg=pmsg)
        return


async def handle_phone_login(event, ws: UserWorkspace, text: str):
    flow = ws.login_flow
    chat_id = event.chat_id
    # Auto-delete raw user input (phone / OTP / 2FA password) for spotless, secure chat
    await _safe_del(event)

    if flow.step == "phone":
        phone = text.replace(" ", "").replace("-", "")
        if phone.isdigit() and len(phone) >= 8:
            phone = "+" + phone
        if not phone.startswith("+") or not phone[1:].isdigit():
            m = await _edit_or_send(
                chat_id,
                flow.prompt_msg_id,
                f"{card_header('Invalid Phone Format')}\n"
                f"<blockquote>✕ {sc('Send a valid phone with country code, e.g.')} <code>+919876543210</code></blockquote>",
                buttons=[[Button.inline(sc("Abort"), b"nav:home")]],
            )
            if m:
                flow.prompt_msg_id = m.id
            return
        m_wait = await _edit_or_send(
            chat_id,
            flow.prompt_msg_id,
            f"{card_header('Sending Verification Code')}\n"
            f"<blockquote>▸ <code>{html.escape(phone)}</code> · {sc('Connecting...')}</blockquote>",
            buttons=[[Button.inline(sc("Abort"), b"nav:home")]],
        )
        if m_wait:
            flow.prompt_msg_id = m_wait.id
        try:
            client = engine.build_fresh_login_client()
            await client.connect()
            sent = await client.send_code_request(phone)
            flow.client = client
            flow.phone = phone
            flow.phone_code_hash = sent.phone_code_hash
            flow.step = "code"
            m = await _edit_or_send(
                chat_id,
                flow.prompt_msg_id,
                f"{card_header('Verification Code Sent')}\n"
                f"<blockquote>▸ <code>{phone}</code>\n{sc('Enter the OTP code here (spaces optional).')}</blockquote>",
                buttons=[[Button.inline(sc("Abort"), b"nav:home")]],
            )
            if m:
                flow.prompt_msg_id = m.id
        except Exception as exc:
            pid = flow.prompt_msg_id
            await cleanup_login_flow(ws)
            await _edit_or_send(
                chat_id,
                pid,
                f"{card_header('Login Failed')}\n<blockquote>✕ <code>{html.escape(str(exc))}</code></blockquote>",
                buttons=[[Button.inline(sc("« Back to Menu"), b"nav:home")]],
            )
        return

    if flow.step == "code":
        code = "".join(ch for ch in text if ch.isdigit())
        if len(code) < 5:
            m = await _edit_or_send(
                chat_id,
                flow.prompt_msg_id,
                f"{card_header('Verification Code Sent')}\n"
                f"<blockquote>✕ {sc('Enter a valid 5-digit OTP code.')}</blockquote>",
                buttons=[[Button.inline(sc("Abort"), b"nav:home")]],
            )
            if m:
                flow.prompt_msg_id = m.id
            return
        m_v = await _edit_or_send(
            chat_id,
            flow.prompt_msg_id,
            f"{card_header('Verifying OTP')}\n<blockquote>▸ <code>{html.escape(flow.phone)}</code> · {sc('Authenticating...')}</blockquote>",
            buttons=[[Button.inline(sc("Abort"), b"nav:home")]],
        )
        if m_v:
            flow.prompt_msg_id = m_v.id
        try:
            await flow.client.sign_in(phone=flow.phone, code=code, phone_code_hash=flow.phone_code_hash)
            await finish_phone_login(chat_id, ws, flow)
        except errors.SessionPasswordNeededError:
            flow.step = "password"
            m = await _edit_or_send(
                chat_id,
                flow.prompt_msg_id,
                f"{card_header('Two-Step Auth Detected')}\n"
                f"<blockquote>▸ {sc('Enter the 2FA cloud password (auto-deleted immediately).')}</blockquote>",
                buttons=[[Button.inline(sc("Abort"), b"nav:home")]],
            )
            if m:
                flow.prompt_msg_id = m.id
        except errors.PhoneCodeInvalidError:
            m = await _edit_or_send(
                chat_id,
                flow.prompt_msg_id,
                f"{card_header('Wrong OTP Code')}\n<blockquote>✕ {sc('Please enter the correct 5-digit code or tap Abort.')}</blockquote>",
                buttons=[[Button.inline(sc("Abort"), b"nav:home")]],
            )
            if m:
                flow.prompt_msg_id = m.id
        except errors.PhoneCodeExpiredError:
            pid = flow.prompt_msg_id
            await cleanup_login_flow(ws)
            await _edit_or_send(
                chat_id,
                pid,
                f"{card_header('OTP Expired')}\n<blockquote>✕ {sc('Code expired. Please start again.')}</blockquote>",
                buttons=[[Button.inline(sc("« Back to Menu"), b"nav:home")]],
            )
        except Exception as exc:
            pid = flow.prompt_msg_id
            await cleanup_login_flow(ws)
            await _edit_or_send(
                chat_id,
                pid,
                f"{card_header('Sign In Failed')}\n<blockquote>✕ <code>{html.escape(str(exc))}</code></blockquote>",
                buttons=[[Button.inline(sc("« Back to Menu"), b"nav:home")]],
            )
        return

    if flow.step == "password":
        m_a = await _edit_or_send(
            chat_id,
            flow.prompt_msg_id,
            f"{card_header('Authenticating 2FA')}\n<blockquote>▸ <code>{html.escape(flow.phone)}</code> · {sc('Verifying password...')}</blockquote>",
            buttons=[[Button.inline(sc("Abort"), b"nav:home")]],
        )
        if m_a:
            flow.prompt_msg_id = m_a.id
        try:
            await flow.client.sign_in(password=text)
            await finish_phone_login(chat_id, ws, flow)
        except errors.PasswordHashInvalidError:
            m = await _edit_or_send(
                chat_id,
                flow.prompt_msg_id,
                f"{card_header('Wrong 2FA Password')}\n<blockquote>✕ {sc('Please send the correct 2FA password or tap Abort.')}</blockquote>",
                buttons=[[Button.inline(sc("Abort"), b"nav:home")]],
            )
            if m:
                flow.prompt_msg_id = m.id
        except Exception as exc:
            pid = flow.prompt_msg_id
            await cleanup_login_flow(ws)
            await _edit_or_send(
                chat_id,
                pid,
                f"{card_header('2FA Failed')}\n<blockquote>✕ <code>{html.escape(str(exc))}</code></blockquote>",
                buttons=[[Button.inline(sc("« Back to Menu"), b"nav:home")]],
            )
        return


async def finish_phone_login(chat_id: int, ws: UserWorkspace, flow: LoginFlowState):
    client = flow.client
    me = await client.get_me()
    pid = flow.prompt_msg_id
    target_fmt = "pyrogram" if flow.target_format == "pyrogram" else "telethon"
    entry = codec.SessionEntry(
        dc_id=client.session.dc_id,
        auth_key=client.session.auth_key.key,
        source_format=target_fmt,
        label=me.phone or str(me.id),
        server_address=client.session.server_address,
        port=client.session.port,
        api_id=config.API_ID,
        user_id=me.id,
        phone=me.phone,
        username=me.username,
        first_name=me.first_name,
        last_name=me.last_name,
        is_premium=bool(getattr(me, "premium", False)),
        status="active",
        status_detail="Active",
    )
    await cleanup_login_flow(ws)
    ws.add_entry(entry)
    ws.save_meta()

    # Track in pack creator so Get Session ZIP / Get Strings buttons work instantaneously
    pack = _PACK_CREATOR.get(ws.user_id)
    if pack is None:
        _PACK_CREATOR[ws.user_id] = {"fmt": target_fmt if target_fmt in ("pyrogram", "telethon", "both") else "pyrogram", "entries": [entry]}
        pack = _PACK_CREATOR[ws.user_id]
    else:
        pack["entries"].append(entry)

    payload = _entry_json_payload(entry, extra={"pack_count": len(pack["entries"])})
    card_txt = (
        f"{card_header('Account Authenticated', _acc_title(entry))}\n"
        f"<blockquote>✓ {sc('Session saved to your Vault. Tap a button below to download ZIP, copy String, or add another account.')}</blockquote>\n"
        f"{_json_block(payload)}"
    )
    n_cnt = len(pack["entries"])
    p_fmt = pack["fmt"]
    btns = [
        [
            Button.inline(sc("Get ZIP"), f"pack:zip:{p_fmt}".encode()),
            Button.inline(sc("Get String"), f"pack:str:{p_fmt}".encode()),
        ],
        [
            Button.inline(sc("+ Add Another"), b"pack:more"),
            Button.inline(sc("Action Hub"), b"hub:open"),
        ],
        [Button.inline(sc("My Sessions"), b"sess:list:1")],
    ]
    await _edit_or_send(chat_id, pid, card_txt, buttons=btns)


# ---------------------------------------------------------------------------
# Startup & Minimal Menu Commands Registration
# ---------------------------------------------------------------------------

async def register_menu_commands():
    commands = [
        types.BotCommand(command="start", description=sc("Home Dashboard")),
        types.BotCommand(command="sessions", description=sc("My Saved Sessions & Delete")),
        types.BotCommand(command="hub", description=sc("Open Bulk Action Hub")),
        types.BotCommand(command="generate", description=sc("Generate Session / String")),
        types.BotCommand(command="merge", description=sc("Multi-Session Merge Basket")),
        types.BotCommand(command="delete", description=sc("Delete / Wipe My Sessions")),
        types.BotCommand(command="done", description=sc("Finish & Package Session Pack")),
        types.BotCommand(command="cancel", description=sc("Cancel Active Step")),
    ]
    await bot(
        functions.bots.SetBotCommandsRequest(
            scope=types.BotCommandScopeDefault(),
            lang_code="",
            commands=commands,
        )
    )
    logger.info("Registered Small Caps Telegram Menu commands.")


async def main():
    if not config.BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing! Copy .env.example to .env and set BOT_TOKEN.")
    await bot.start(bot_token=config.BOT_TOKEN)
    await register_menu_commands()
    me = await bot.get_me()
    try:
        import os as _os
        if _os.path.exists("nyx_session_bot.session"):
            _os.chmod("nyx_session_bot.session", 0o600)
    except Exception:
        pass
    logger.info("NyxSession %s started as @%s | SQLite WAL active (nyx_data.db)", config.BOT_VERSION, me.username)
    await _log_safe_event(
        "Bot Online",
        [
            ("Bot", f"<code>@{me.username}</code>"),
            ("Version", f"<code>{config.BOT_VERSION}</code>"),
            ("Proxy", f"<code>{'Enabled' if config.PROXY_URL else 'Direct IP'}</code>"),
        ],
    )
    await bot.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
