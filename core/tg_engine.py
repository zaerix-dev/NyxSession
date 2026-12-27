import asyncio
import datetime
import io
import re
from typing import Dict, List, Optional, Tuple

from telethon import TelegramClient, errors, functions, types
from telethon.crypto import AuthKey
from telethon.sessions import MemorySession

import config
from core.session_codec import SessionEntry

# Calibrated Telegram User ID -> approximate creation (year, month)
_ID_TIMELINE = [
    (10_000_000, (2013, 10)),
    (50_000_000, (2014, 6)),
    (100_000_000, (2015, 2)),
    (200_000_000, (2016, 1)),
    (350_000_000, (2017, 3)),
    (550_000_000, (2018, 4)),
    (800_000_000, (2019, 3)),
    (1_100_000_000, (2020, 3)),
    (1_550_000_000, (2021, 1)),
    (2_100_000_000, (2021, 11)),
    (5_200_000_000, (2022, 4)),
    (5_900_000_000, (2023, 1)),
    (6_500_000_000, (2023, 10)),
    (7_100_000_000, (2024, 5)),
    (7_600_000_000, (2025, 1)),
    (8_100_000_000, (2025, 10)),
    (8_700_000_000, (2026, 6)),
]

_OTP_RE = re.compile(r"\b(\d{5})\b")

_DEAD_ERRORS = (
    errors.AuthKeyUnregisteredError,
    errors.AuthKeyInvalidError,
    errors.AuthKeyDuplicatedError,
    errors.SessionRevokedError,
    errors.SessionExpiredError,
    errors.UserDeactivatedError,
    errors.UserDeactivatedBanError,
)


def build_client(entry: SessionEntry) -> TelegramClient:
    """Create a Telethon client in memory using Swiftgram iOS fingerprint and optional proxy."""
    session = MemorySession()
    ip, port, _ = config.DC_MAP.get(entry.dc_id, config.DC_MAP[2])
    session.set_dc(entry.dc_id, entry.server_address or ip, entry.port or port)
    session.auth_key = AuthKey(data=entry.auth_key)
    device_model, system_version, app_version = config.pick_iphone_profile()

    return TelegramClient(
        session,
        config.API_ID,
        config.API_HASH,
        device_model=device_model,
        system_version=system_version,
        app_version=app_version,
        lang_code=config.LANG_CODE,
        system_lang_code=config.SYSTEM_LANG_CODE,
        proxy=config.parse_telethon_proxy(),
        connection_retries=2,
        request_retries=1,
        auto_reconnect=False,
        timeout=config.CONNECT_TIMEOUT,
    )


def build_fresh_login_client():
    """Create a fresh Telethon client with a randomized iPhone + iOS + Swiftgram profile and optional proxy."""
    device_model, system_version, app_version = config.pick_iphone_profile()
    client = TelegramClient(
        MemorySession(),
        config.API_ID,
        config.API_HASH,
        device_model=device_model,
        system_version=system_version,
        app_version=app_version,
        lang_code=config.LANG_CODE,
        system_lang_code=config.SYSTEM_LANG_CODE,
        proxy=config.parse_telethon_proxy(),
        connection_retries=2,
        request_retries=1,
        auto_reconnect=False,
        timeout=config.CONNECT_TIMEOUT,
    )
    client._picked_profile = (device_model, system_version, app_version)
    return client


async def _connect_and_check(entry: SessionEntry) -> TelegramClient:
    client = build_client(entry)
    await asyncio.wait_for(client.connect(), timeout=config.CONNECT_TIMEOUT)
    if not await asyncio.wait_for(client.is_user_authorized(), timeout=config.CONNECT_TIMEOUT):
        await client.disconnect()
        raise errors.AuthKeyUnregisteredError(request=None)
    return client


def estimate_account_age(user_id: Optional[int]) -> str:
    if not user_id:
        return "Unknown"
    now = datetime.datetime.now(datetime.timezone.utc)
    est_year, est_month = (2026, 10)
    for threshold, ym in _ID_TIMELINE:
        if user_id <= threshold:
            est_year, est_month = ym
            break
    months_total = max(0, (now.year - est_year) * 12 + (now.month - est_month))
    years, months = divmod(months_total, 12)
    month_name = datetime.date(est_year, est_month, 1).strftime("%b %Y")
    if years > 0:
        return f"~{month_name} ({years}y {months}m)"
    return f"~{month_name} ({months}m)"


async def verify_session(entry: SessionEntry) -> SessionEntry:
    client = None
    try:
        client = await _connect_and_check(entry)
        me = await asyncio.wait_for(client.get_me(), timeout=config.ACTION_TIMEOUT)
        if not me:
            entry.status = "dead"
            entry.status_detail = "No user profile"
            return entry
        entry.user_id = me.id
        entry.phone = me.phone
        entry.username = me.username
        entry.first_name = me.first_name
        entry.last_name = me.last_name
        entry.is_premium = bool(getattr(me, "premium", False))
        entry.status = "active"
        entry.status_detail = "Active"
        return entry
    except _DEAD_ERRORS as exc:
        entry.status = "dead"
        entry.status_detail = type(exc).__name__
        return entry
    except Exception as exc:
        entry.status = "other"
        entry.status_detail = str(exc)[:60]
        return entry
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def verify_many(entries: List[SessionEntry]) -> List[SessionEntry]:
    sem = asyncio.Semaphore(config.MAX_CONCURRENT_CHECKS)

    async def _run(e: SessionEntry) -> SessionEntry:
        async with sem:
            return await verify_session(e)

    return await asyncio.gather(*[_run(e) for e in entries])


async def get_devices(entry: SessionEntry) -> Tuple[bool, str]:
    client = None
    try:
        client = await _connect_and_check(entry)
        res = await asyncio.wait_for(
            client(functions.account.GetAuthorizationsRequest()),
            timeout=config.ACTION_TIMEOUT,
        )
        lines = [f"<b>{entry.display_id}</b> ({len(res.authorizations)} devices)"]
        for auth in res.authorizations[:12]:
            cur = " [CURRENT]" if auth.current else ""
            loc = auth.country or auth.region or auth.ip
            lines.append(
                f"  • {auth.app_name} {auth.app_version} | {auth.device_model} ({auth.platform}) — {loc}{cur}"
            )
        return True, "\n".join(lines)
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: {type(exc).__name__}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def spam_scan(entry: SessionEntry) -> Tuple[bool, str]:
    client = None
    try:
        client = await _connect_and_check(entry)
        bot_entity = await asyncio.wait_for(client.get_entity("SpamBot"), timeout=config.ACTION_TIMEOUT)
        await asyncio.wait_for(client.send_message(bot_entity, "/start"), timeout=config.ACTION_TIMEOUT)
        await asyncio.sleep(2.2)
        msgs = await asyncio.wait_for(client.get_messages(bot_entity, limit=1), timeout=config.ACTION_TIMEOUT)
        if not msgs or not msgs[0].message:
            return True, f"<b>{entry.display_id}</b>: No reply from @SpamBot"
        text = msgs[0].message.strip()
        low = text.lower()
        if "good news" in low or "no limits" in low or "free as a bird" in low:
            badge = "CLEAN"
        elif "permanently" in low or "frozen" in low or "banned" in low:
            badge = "FROZEN / PERMANENT"
        elif "limited" in low or "until" in low:
            badge = "LIMITED"
        else:
            badge = "CHECK"
        first_line = text.splitlines()[0][:110]
        return True, f"<b>{entry.display_id}</b>: [{badge}] {first_line}"
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: {type(exc).__name__}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def check_mail(entry: SessionEntry) -> Tuple[bool, str]:
    client = None
    try:
        client = await _connect_and_check(entry)
        pwd = await asyncio.wait_for(
            client(functions.account.GetPasswordRequest()),
            timeout=config.ACTION_TIMEOUT,
        )
        has_2fa = "Enabled" if pwd.has_password else "Disabled"
        hint = pwd.hint or "None"
        rec_email = pwd.email_unconfirmed_pattern or ("Set" if pwd.has_recovery else "None")
        login_email = getattr(pwd, "login_email_pattern", None) or "None"
        return (
            True,
            f"<b>{entry.display_id}</b>: 2FA={has_2fa} | Hint={hint} | Recovery={rec_email} | LoginMail={login_email}",
        )
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: {type(exc).__name__}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


def get_dc_info(entry: SessionEntry) -> str:
    ip, port, region = config.DC_MAP.get(entry.dc_id, (entry.server_address, entry.port, f"DC{entry.dc_id}"))
    return (
        f"<b>{entry.display_id}</b>: DC{entry.dc_id} — {region} | "
        f"<code>{ip}:{port}</code> | KeyID: <code>{entry.auth_key_id}</code>"
    )


async def full_system_scan(entry: SessionEntry) -> Tuple[bool, str]:
    client = None
    try:
        client = await _connect_and_check(entry)
        me = await asyncio.wait_for(client.get_me(), timeout=config.ACTION_TIMEOUT)
        entry.user_id = me.id
        entry.phone = me.phone
        entry.username = me.username
        entry.first_name = me.first_name
        entry.is_premium = bool(getattr(me, "premium", False))
        entry.status = "active"

        auths = await asyncio.wait_for(
            client(functions.account.GetAuthorizationsRequest()), timeout=config.ACTION_TIMEOUT
        )
        pwd = await asyncio.wait_for(
            client(functions.account.GetPasswordRequest()), timeout=config.ACTION_TIMEOUT
        )

        # Quick SpamBot check
        spam_badge = "N/A"
        try:
            bot_entity = await asyncio.wait_for(client.get_entity("SpamBot"), timeout=12)
            await client.send_message(bot_entity, "/start")
            await asyncio.sleep(1.8)
            msgs = await client.get_messages(bot_entity, limit=1)
            if msgs and msgs[0].message:
                low = msgs[0].message.lower()
                if "good news" in low or "no limits" in low:
                    spam_badge = "Clean"
                elif "permanently" in low or "frozen" in low:
                    spam_badge = "Frozen"
                elif "limited" in low or "until" in low:
                    spam_badge = "Limited"
                else:
                    spam_badge = "Checked"
        except Exception:
            spam_badge = "Skipped"

        age = estimate_account_age(me.id)
        _, _, region = config.DC_MAP.get(entry.dc_id, ("", 443, f"DC{entry.dc_id}"))
        prem = "Yes" if entry.is_premium else "No"
        tfa = "ON" if pwd.has_password else "OFF"
        mail = getattr(pwd, "login_email_pattern", None) or ("Recovery Set" if pwd.has_recovery else "None")

        report = (
            f"<b>{entry.display_id}</b> (ID: <code>{me.id}</code>)\n"
            f"  • Status: Active | Spam: {spam_badge} | Premium: {prem}\n"
            f"  • Age: {age} | DC: {region}\n"
            f"  • Devices: {len(auths.authorizations)} | 2FA: {tfa} | Mail: {mail}"
        )
        return True, report
    except _DEAD_ERRORS as exc:
        entry.status = "dead"
        return False, f"<b>{entry.display_id}</b>: DEAD ({type(exc).__name__})"
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: Error ({type(exc).__name__})"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def fetch_otp(entry: SessionEntry) -> Tuple[bool, str]:
    client = None
    try:
        client = await _connect_and_check(entry)
        msgs = await asyncio.wait_for(client.get_messages(777000, limit=5), timeout=config.ACTION_TIMEOUT)
        for msg in msgs:
            if not msg.message:
                continue
            match = _OTP_RE.search(msg.message)
            if match:
                ts = msg.date.strftime("%Y-%m-%d %H:%M UTC") if msg.date else ""
                return True, f"<b>{entry.display_id}</b>: <code>{match.group(1)}</code> ({ts})"
        return True, f"<b>{entry.display_id}</b>: No recent login OTP found"
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: {type(exc).__name__}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def manage_2fa(
    entry: SessionEntry,
    action: str,
    current_password: Optional[str] = None,
    new_password: Optional[str] = None,
    hint: str = "",
) -> Tuple[bool, str]:
    client = None
    try:
        client = await _connect_and_check(entry)
        if action == "remove":
            await asyncio.wait_for(
                client.edit_2fa(current_password=current_password, new_password=None),
                timeout=config.ACTION_TIMEOUT,
            )
            return True, f"<b>{entry.display_id}</b>: 2FA removed"
        elif action == "set":
            await asyncio.wait_for(
                client.edit_2fa(
                    current_password=current_password or None,
                    new_password=new_password,
                    hint=hint or "",
                ),
                timeout=config.ACTION_TIMEOUT,
            )
            return True, f"<b>{entry.display_id}</b>: 2FA updated"
        return False, f"<b>{entry.display_id}</b>: Unknown 2FA action"
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: {exc}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def mark_all_read(entry: SessionEntry) -> Tuple[bool, str]:
    client = None
    try:
        client = await _connect_and_check(entry)
        count = 0
        async for dialog in client.iter_dialogs(limit=150):
            if dialog.unread_count > 0:
                await client.send_read_acknowledge(dialog.entity)
                count += 1
        return True, f"<b>{entry.display_id}</b>: Marked {count} chat(s) read"
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: {type(exc).__name__}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def clean_accounts(entry: SessionEntry) -> Tuple[bool, str]:
    client = None
    try:
        client = await _connect_and_check(entry)
        left = 0
        async for dialog in client.iter_dialogs(limit=100):
            if dialog.is_channel or dialog.is_group:
                try:
                    await client.delete_dialog(dialog.entity)
                    left += 1
                    await asyncio.sleep(0.25)
                except Exception:
                    pass
        return True, f"<b>{entry.display_id}</b>: Left/cleaned {left} channel(s)/group(s)"
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: {type(exc).__name__}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def set_name(entry: SessionEntry, first_name: str, last_name: str = "") -> Tuple[bool, str]:
    client = None
    try:
        client = await _connect_and_check(entry)
        await asyncio.wait_for(
            client(functions.account.UpdateProfileRequest(first_name=first_name, last_name=last_name)),
            timeout=config.ACTION_TIMEOUT,
        )
        entry.first_name = first_name
        entry.last_name = last_name
        return True, f"<b>{entry.display_id}</b>: Name updated"
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: {exc}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def set_bio(entry: SessionEntry, bio: str) -> Tuple[bool, str]:
    client = None
    try:
        client = await _connect_and_check(entry)
        await asyncio.wait_for(
            client(functions.account.UpdateProfileRequest(about=bio[:70])),
            timeout=config.ACTION_TIMEOUT,
        )
        return True, f"<b>{entry.display_id}</b>: Bio updated"
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: {exc}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def set_username(entry: SessionEntry, username: str) -> Tuple[bool, str]:
    client = None
    try:
        client = await _connect_and_check(entry)
        clean = username.strip().lstrip("@")
        await asyncio.wait_for(
            client(functions.account.UpdateUsernameRequest(username=clean)),
            timeout=config.ACTION_TIMEOUT,
        )
        entry.username = clean or None
        return True, f"<b>{entry.display_id}</b>: Username set to @{clean}" if clean else f"<b>{entry.display_id}</b>: Username cleared"
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: {exc}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def set_profile_photo(entry: SessionEntry, photo_bytes: bytes) -> Tuple[bool, str]:
    client = None
    try:
        client = await _connect_and_check(entry)
        bio = io.BytesIO(photo_bytes)
        bio.name = "avatar.jpg"
        uploaded = await asyncio.wait_for(client.upload_file(bio), timeout=config.ACTION_TIMEOUT)
        await asyncio.wait_for(
            client(functions.photos.UploadProfilePhotoRequest(file=uploaded)),
            timeout=config.ACTION_TIMEOUT,
        )
        return True, f"<b>{entry.display_id}</b>: Profile photo updated"
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: {exc}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def delete_profile_photos(entry: SessionEntry) -> Tuple[bool, str]:
    client = None
    try:
        client = await _connect_and_check(entry)
        photos = await asyncio.wait_for(client.get_profile_photos("me"), timeout=config.ACTION_TIMEOUT)
        if not photos:
            return True, f"<b>{entry.display_id}</b>: No photos to delete"
        input_photos = [
            types.InputPhoto(id=p.id, access_hash=p.access_hash, file_reference=p.file_reference)
            for p in photos
        ]
        await asyncio.wait_for(
            client(functions.photos.DeletePhotosRequest(id=input_photos)),
            timeout=config.ACTION_TIMEOUT,
        )
        return True, f"<b>{entry.display_id}</b>: Deleted {len(input_photos)} photo(s)"
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: {exc}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def terminate_others(entry: SessionEntry) -> Tuple[bool, str]:
    client = None
    try:
        client = await _connect_and_check(entry)
        await asyncio.wait_for(
            client(functions.auth.ResetAuthorizationsRequest()),
            timeout=config.ACTION_TIMEOUT,
        )
        return True, f"<b>{entry.display_id}</b>: Terminated all other sessions"
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: {exc}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def terminate_current_session(entry: SessionEntry) -> Tuple[bool, str]:
    client = None
    try:
        client = await _connect_and_check(entry)
        await asyncio.wait_for(client(functions.auth.LogOutRequest()), timeout=config.ACTION_TIMEOUT)
        entry.status = "dead"
        entry.status_detail = "Logged out"
        return True, f"<b>{entry.display_id}</b>: Session logged out"
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: {exc}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def fresh_reset(entry: SessionEntry) -> Tuple[bool, str]:
    client = None
    try:
        client = await _connect_and_check(entry)
        done = []
        # 1. Delete profile photos
        try:
            photos = await client.get_profile_photos("me")
            if photos:
                ips = [types.InputPhoto(id=p.id, access_hash=p.access_hash, file_reference=p.file_reference) for p in photos]
                await client(functions.photos.DeletePhotosRequest(id=ips))
                done.append(f"photos(-{len(ips)})")
        except Exception:
            pass
        # 2. Clear bio
        try:
            await client(functions.account.UpdateProfileRequest(about=""))
            done.append("bio cleared")
        except Exception:
            pass
        # 3. Mark dialogs read
        try:
            read_n = 0
            async for d in client.iter_dialogs(limit=80):
                if d.unread_count > 0:
                    await client.send_read_acknowledge(d.entity)
                    read_n += 1
            done.append(f"read({read_n})")
        except Exception:
            pass
        # 4. Terminate others
        try:
            await client(functions.auth.ResetAuthorizationsRequest())
            done.append("others terminated")
        except Exception:
            pass
        return True, f"<b>{entry.display_id}</b>: Fresh reset OK ({', '.join(done)})"
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: {exc}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass




async def fetch_otp_detailed(entry: SessionEntry) -> Tuple[bool, Optional[str], str]:
    """Fetch latest login OTP from 777000 and return (ok, raw_code_or_none, formatted_line)."""
    client = None
    try:
        client = await _connect_and_check(entry)
        msgs = await asyncio.wait_for(client.get_messages(777000, limit=5), timeout=config.ACTION_TIMEOUT)
        for msg in msgs:
            if not msg.message:
                continue
            match = _OTP_RE.search(msg.message)
            if match:
                code = match.group(1)
                ts = msg.date.strftime("%H:%M UTC") if msg.date else ""
                return True, code, f"🔑 <b>{entry.display_id}</b>: <code>{code}</code> ({ts})"
        return True, None, f"ℹ️ <b>{entry.display_id}</b>: No recent login OTP found"
    except Exception as exc:
        return False, None, f"❌ <b>{entry.display_id}</b>: {type(exc).__name__}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def apply_privacy_lock(entry: SessionEntry) -> Tuple[bool, str]:
    """Hide phone number and last seen (set both to Nobody)."""
    client = None
    try:
        client = await _connect_and_check(entry)
        await asyncio.wait_for(
            client(
                functions.account.SetPrivacyRequest(
                    key=types.InputPrivacyKeyPhoneNumber(),
                    rules=[types.InputPrivacyValueDisallowAll()],
                )
            ),
            timeout=config.ACTION_TIMEOUT,
        )
        await asyncio.wait_for(
            client(
                functions.account.SetPrivacyRequest(
                    key=types.InputPrivacyKeyStatusTimestamp(),
                    rules=[types.InputPrivacyValueDisallowAll()],
                )
            ),
            timeout=config.ACTION_TIMEOUT,
        )
        return True, f"🔒 <b>{entry.display_id}</b>: Phone & Last Seen set to Nobody"
    except Exception as exc:
        return False, f"<b>{entry.display_id}</b>: {type(exc).__name__}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def run_bulk(entries: List[SessionEntry], coro_fn, *args) -> List[Tuple[bool, str]]:
    sem = asyncio.Semaphore(config.MAX_CONCURRENT_CHECKS)

    async def _worker(e: SessionEntry):
        async with sem:
            return await coro_fn(e, *args)

    return await asyncio.gather(*[_worker(e) for e in entries])


# ---------------------------------------------------------------------------
# V 2.1  Structured Diagnostics & Single-Device Termination
# ---------------------------------------------------------------------------

def _fmt_ago(dt) -> str:
    if not dt:
        return "—"
    try:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        sec = max(0, int((now - dt).total_seconds()))
        if sec < 60:
            return f"{sec}s ago"
        mins = sec // 60
        if mins < 60:
            return f"{mins}m ago"
        hrs = mins // 60
        if hrs < 24:
            return f"{hrs}h ago"
        days = hrs // 24
        if days < 30:
            return f"{days}d ago"
        months = days // 30
        if months < 12:
            return f"{months}mo ago"
        return f"{days // 365}y ago"
    except Exception:
        return "—"


def _fmt_utc(dt) -> str:
    if not dt:
        return ""
    try:
        return dt.strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        return ""


def _auth_to_dict(auth, idx: int = 0) -> dict:
    loc_parts = [p for p in [getattr(auth, "region", ""), getattr(auth, "country", "")] if p]
    location = ", ".join(loc_parts) or "—"
    plat = " ".join(p for p in [getattr(auth, "platform", ""), getattr(auth, "system_version", "")] if p).strip() or "—"
    app = " ".join(p for p in [getattr(auth, "app_name", ""), getattr(auth, "app_version", "")] if p).strip() or "—"
    active_ago = _fmt_ago(getattr(auth, "date_active", None))
    active_utc = _fmt_utc(getattr(auth, "date_active", None))
    created_ago = _fmt_ago(getattr(auth, "date_created", None))
    created_utc = _fmt_utc(getattr(auth, "date_created", None))
    return {
        "index": idx,
        "hash": int(getattr(auth, "hash", 0) or 0),
        "current": bool(getattr(auth, "current", False)),
        "model": getattr(auth, "device_model", "") or "Unknown Device",
        "platform": plat,
        "app": app,
        "api_id": getattr(auth, "api_id", "—"),
        "ip": getattr(auth, "ip", "") or "—",
        "location": location,
        "active": f"{active_ago} ({active_utc})" if active_utc else active_ago,
        "active_short": active_ago,
        "created": f"{created_ago} ({created_utc})" if created_utc else created_ago,
        "created_short": created_ago,
        "official": bool(getattr(auth, "official_app", False)),
    }


async def get_devices_structured(entry: SessionEntry) -> Tuple[bool, dict]:
    """Fetch full current + numbered other sessions with auth hashes for device-wise termination."""
    client = None
    try:
        client = await _connect_and_check(entry)
        res = await asyncio.wait_for(
            client(functions.account.GetAuthorizationsRequest()),
            timeout=config.ACTION_TIMEOUT,
        )
        current = None
        others = []
        idx = 1
        for auth in res.authorizations:
            if auth.current:
                current = _auth_to_dict(auth, idx=0)
            else:
                others.append(_auth_to_dict(auth, idx=idx))
                idx += 1
        return True, {
            "entry": entry,
            "current": current,
            "others": others,
            "total": (1 if current else 0) + len(others),
        }
    except Exception as exc:
        return False, {"entry": entry, "error": type(exc).__name__, "current": None, "others": [], "total": 0}
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def terminate_single_device(entry: SessionEntry, auth_hash: int) -> Tuple[bool, str]:
    """Terminate a single specific logged-in device by its authorization hash."""
    client = None
    try:
        client = await _connect_and_check(entry)
        await asyncio.wait_for(
            client(functions.account.ResetAuthorizationRequest(hash=int(auth_hash))),
            timeout=config.ACTION_TIMEOUT,
        )
        return True, "Device terminated successfully."
    except Exception as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:80]}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def spam_scan_structured(entry: SessionEntry) -> Tuple[bool, str, str]:
    """Return (ok, bucket['clean'|'limited'|'frozen'|'other'], raw_reply)."""
    client = None
    try:
        client = await _connect_and_check(entry)
        bot_entity = await asyncio.wait_for(client.get_entity("SpamBot"), timeout=config.ACTION_TIMEOUT)
        await asyncio.wait_for(client.send_message(bot_entity, "/start"), timeout=config.ACTION_TIMEOUT)
        await asyncio.sleep(2.0)
        msgs = await asyncio.wait_for(client.get_messages(bot_entity, limit=1), timeout=config.ACTION_TIMEOUT)
        if not msgs or not msgs[0].message:
            return True, "other", "No reply from @SpamBot."
        raw = msgs[0].message.strip()
        low = raw.lower()
        if "good news" in low or "no limits" in low or "free as a bird" in low:
            bucket = "clean"
        elif "permanently" in low or "frozen" in low or "banned" in low:
            bucket = "frozen"
        elif "limited" in low or "until" in low:
            bucket = "limited"
        else:
            bucket = "other"
        return True, bucket, raw[:320]
    except Exception as exc:
        return False, "other", f"{type(exc).__name__}"
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def check_mail_structured(entry: SessionEntry) -> Tuple[bool, dict]:
    client = None
    try:
        client = await _connect_and_check(entry)
        pwd = await asyncio.wait_for(
            client(functions.account.GetPasswordRequest()),
            timeout=config.ACTION_TIMEOUT,
        )
        return True, {
            "has_2fa": bool(pwd.has_password),
            "hint": pwd.hint or "",
            "recovery_email": pwd.email_unconfirmed_pattern or ("Set" if pwd.has_recovery else "None"),
            "login_email": getattr(pwd, "login_email_pattern", None) or "None",
        }
    except Exception as exc:
        return False, {"error": type(exc).__name__}
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def get_dc_info_live(entry: SessionEntry) -> Tuple[bool, dict]:
    ip, port, region = config.DC_MAP.get(entry.dc_id, (entry.server_address, entry.port, f"DC{entry.dc_id}"))
    nearest_dc = entry.dc_id
    nearest_region = region
    client = None
    try:
        client = await _connect_and_check(entry)
        ndc = await asyncio.wait_for(
            client(functions.help.GetNearestDcRequest()),
            timeout=config.ACTION_TIMEOUT,
        )
        nearest_dc = getattr(ndc, "nearest_dc", entry.dc_id) or entry.dc_id
        nearest_region = config.DC_MAP.get(nearest_dc, ("", 443, f"DC{nearest_dc}"))[2]
        return True, {
            "home_dc": entry.dc_id,
            "home_region": region,
            "endpoint": f"{ip}:{port}",
            "nearest_dc": nearest_dc,
            "nearest_region": nearest_region,
            "routing": "On-DC" if nearest_dc == entry.dc_id else f"Off-DC (home DC{entry.dc_id} · nearest DC{nearest_dc})",
            "premium": entry.is_premium,
        }
    except Exception as exc:
        return False, {
            "home_dc": entry.dc_id,
            "home_region": region,
            "endpoint": f"{ip}:{port}",
            "nearest_dc": entry.dc_id,
            "nearest_region": region,
            "routing": f"Offline ({type(exc).__name__})",
            "premium": entry.is_premium,
        }
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass


async def fetch_otp_exact(entry: SessionEntry) -> Tuple[bool, Optional[str], str, str]:
    """Fetch latest 777000 message returning (ok, otp_code_or_none, exact_raw_message, ts_utc)."""
    client = None
    try:
        client = await _connect_and_check(entry)
        msgs = await asyncio.wait_for(client.get_messages(777000, limit=5), timeout=config.ACTION_TIMEOUT)
        for msg in msgs:
            if not msg.message:
                continue
            match = _OTP_RE.search(msg.message)
            if match:
                code = match.group(1)
                ts = msg.date.strftime("%H:%M UTC") if msg.date else ""
                return True, code, msg.message.strip(), ts
        # Fallback: return most recent 777000 message even if no OTP code inside
        for msg in msgs:
            if msg.message:
                ts = msg.date.strftime("%H:%M UTC") if msg.date else ""
                return True, None, msg.message.strip(), ts
        return True, None, "No messages found in 777000.", ""
    except Exception as exc:
        return False, None, f"{type(exc).__name__}", ""
    finally:
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass
